using Azure.Data.Tables;
using Azure.Storage.Blobs;
using Azure.Storage.Sas;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Mvc;
using Microsoft.Azure.Functions.Worker;

namespace CloudCompressor;

public class GetCompletedJobs(BlobServiceClient blobService, TableServiceClient tableService)
{
    private readonly TableClient _table = tableService.GetTableClient("CompressionJobs");
    private readonly string _saName    = Environment.GetEnvironmentVariable("STORAGE_ACCOUNT_NAME")!;

    [Function("Get-CompletedJobs")]
    public async Task<IActionResult> Run(
        [HttpTrigger(AuthorizationLevel.Function, "get")] HttpRequest req)
    {
        var delegationKey = (await blobService.GetUserDelegationKeyAsync(
            DateTimeOffset.UtcNow, DateTimeOffset.UtcNow.AddHours(24))).Value;

        var deviceId    = req.Query["deviceId"].ToString();
        var validatesDownloads = req.Query["validationVersion"].ToString() == "1";
        var baseFilter  = "PartitionKey eq 'jobs' and status eq 'ready'";
        var deviceFilter = string.IsNullOrEmpty(deviceId)
            ? baseFilter
            : $"{baseFilter} and deviceId eq '{deviceId}'";

        var results = new List<object>();

        // Filter expired output before device fallback; stale rows must not hide
        // downloadable jobs uploaded under a previous signing context.
        async Task<List<TableEntity>> FindDownloadable(string filter)
        {
            var available = new List<TableEntity>();
            await foreach (var job in _table.QueryAsync<TableEntity>(filter: filter))
            {
                var name = job.GetString("outputBlobName");
                if (!string.IsNullOrEmpty(name) &&
                    (await blobService.GetBlobContainerClient("output").GetBlobClient(name).ExistsAsync()).Value)
                    available.Add(job);
            }
            return available;
        }

        // Try device-scoped query first; fall back to all ready jobs if nothing matches.
        // This handles signing-context mismatches (Xcode debug vs AltStore vs App Store)
        // where the same physical device may upload under different deviceIds.
        var readyJobs = await FindDownloadable(deviceFilter);
        if (readyJobs.Count == 0 && !string.IsNullOrEmpty(deviceId))
            readyJobs = await FindDownloadable(baseFilter);

        foreach (var job in readyJobs)
        {
            // Withhold deletion IDs for legacy encodes and clients without download validation.
            var validationVersion = job.GetInt32("validationVersion");
            var sha256 = validationVersion == 1 ? job.GetString("outputSha256") : null;
            var colorMode = job.GetString("colorMode");
            var originalSize = job.GetInt64("originalSizeBytes") ?? 0L;
            var compressedSize = job.GetInt64("compressedSizeBytes") ?? 0L;
            var canReplaceOriginal = CanReplaceOriginal(
                validatesDownloads, validationVersion, sha256, colorMode, originalSize, compressedSize);
            var blobName   = job.GetString("outputBlobName")!;
            var outputBlob = blobService.GetBlobContainerClient("output").GetBlobClient(blobName);

            var sas = new BlobSasBuilder
            {
                BlobContainerName = "output",
                BlobName          = blobName,
                Resource          = "b",
                ExpiresOn         = DateTimeOffset.UtcNow.AddHours(24)
            };
            sas.SetPermissions(BlobSasPermissions.Read);
            var downloadUrl = new BlobUriBuilder(outputBlob.Uri)
                { Sas = sas.ToSasQueryParameters(delegationKey, _saName) }.ToUri();

            results.Add(new
            {
                status              = "ready",
                jobId               = job.RowKey,
                downloadUrl         = downloadUrl.ToString(),
                photoId             = job.GetString("photoId"),
                localId             = canReplaceOriginal ? job.GetString("localId") : null,
                outputSha256        = sha256,
                originalName        = job.GetString("originalName"),
                originalSizeBytes   = originalSize,
                compressedSizeBytes = compressedSize,
                completedAt         = job.GetString("completedAt"),
                crf                 = job.GetInt32("crf") ?? 24
            });
        }

        // Return failed jobs so the iOS app can re-queue those videos for upload.
        var failedFilter = string.IsNullOrEmpty(deviceId)
            ? "PartitionKey eq 'jobs' and status eq 'failed'"
            : $"PartitionKey eq 'jobs' and status eq 'failed' and deviceId eq '{deviceId}'";
        await foreach (var job in _table.QueryAsync<TableEntity>(filter: failedFilter))
        {
            results.Add(new
            {
                status              = "failed",
                jobId               = job.RowKey,
                downloadUrl         = (string?)null,
                photoId             = job.GetString("photoId"),
                localId             = job.GetString("localId"),
                originalName        = job.GetString("originalName"),
                originalSizeBytes   = job.GetInt64("originalSizeBytes") ?? 0L,
                compressedSizeBytes = 0L,
                completedAt         = (string?)null
            });
        }

        // Return no_gain jobs so the iOS app can permanently skip these originals (encoding
        // increased the file size — not worth downloading).
        var noGainFilter = string.IsNullOrEmpty(deviceId)
            ? "PartitionKey eq 'jobs' and status eq 'no_gain'"
            : $"PartitionKey eq 'jobs' and status eq 'no_gain' and deviceId eq '{deviceId}'";
        await foreach (var job in _table.QueryAsync<TableEntity>(filter: noGainFilter))
        {
            results.Add(new
            {
                status              = "no_gain",
                jobId               = job.RowKey,
                downloadUrl         = (string?)null,
                photoId             = job.GetString("photoId"),
                localId             = job.GetString("localId"),
                originalName        = job.GetString("originalName"),
                originalSizeBytes   = job.GetInt64("originalSizeBytes") ?? 0L,
                compressedSizeBytes = job.GetInt64("compressedSizeBytes") ?? 0L,
                completedAt         = job.GetString("completedAt")
            });
        }

        // Return permanent_failure jobs so iOS can permanently skip files that have failed
        // encoding 3+ times or that the encoder intentionally skipped.
        var permFailFilter = string.IsNullOrEmpty(deviceId)
            ? "PartitionKey eq 'jobs' and status eq 'permanent_failure'"
            : $"PartitionKey eq 'jobs' and status eq 'permanent_failure' and deviceId eq '{deviceId}'";
        await foreach (var job in _table.QueryAsync<TableEntity>(filter: permFailFilter))
        {
            results.Add(new
            {
                status              = "permanent_failure",
                jobId               = job.RowKey,
                downloadUrl         = (string?)null,
                photoId             = job.GetString("photoId"),
                localId             = job.GetString("localId"),
                originalName        = job.GetString("originalName"),
                originalSizeBytes   = job.GetInt64("originalSizeBytes") ?? 0L,
                compressedSizeBytes = 0L,
                completedAt         = job.GetString("failedAt")
            });
        }

        return new OkObjectResult(results);
    }

    internal static bool CanReplaceOriginal(
        bool validatesDownloads, int? validationVersion, string? outputSha256,
        string? colorMode, long originalSize, long compressedSize) =>
        validatesDownloads &&
        validationVersion == 1 &&
        !string.IsNullOrEmpty(outputSha256) &&
        colorMode is "sdr" or "pq" or "hlg" &&
        compressedSize > 0 &&
        compressedSize < originalSize;
}
