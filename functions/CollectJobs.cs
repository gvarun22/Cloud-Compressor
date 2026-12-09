using Azure;
using Azure.Data.Tables;
using Azure.ResourceManager;
using Azure.ResourceManager.ContainerInstance;
using Azure.ResourceManager.Resources;
using Azure.Storage.Blobs;
using Azure.Storage.Blobs.Models;
using Microsoft.Azure.Functions.Worker;
using Microsoft.Extensions.Logging;

namespace CloudCompressor;

public class CollectJobs(BlobServiceClient blobService, TableServiceClient tableService, ArmClient armClient)
{
    private readonly TableClient _table      = tableService.GetTableClient("CompressionJobs");
    private readonly string _saName         = Environment.GetEnvironmentVariable("STORAGE_ACCOUNT_NAME")!;
    private readonly string _rg             = Environment.GetEnvironmentVariable("RESOURCE_GROUP_NAME")!;
    private readonly string _subscriptionId = Environment.GetEnvironmentVariable("ACI_SUBSCRIPTION_ID")!;
    private const int TimeoutMinutes        = 180;

    [Function("Collect-Jobs")]
    public async Task Run([TimerTrigger("0 */15 * * * *")] TimerInfo timer, FunctionContext ctx)
    {
        var log = ctx.GetLogger<CollectJobs>();
        log.LogInformation("Collect-Jobs triggered at {time}", DateTimeOffset.UtcNow);

        var activeJobs = new List<TableEntity>();
        await foreach (var job in _table.QueryAsync<TableEntity>(filter:
            "PartitionKey eq 'jobs' and (status eq 'pending' or status eq 'submitted' or status eq 'processing')"))
            activeJobs.Add(job);

        if (activeJobs.Count == 0) { log.LogInformation("No active jobs."); return; }
        log.LogInformation("Found {count} active job(s).", activeJobs.Count);

        foreach (var job in activeJobs)
        {
            var jobId   = job.RowKey;
            var aciName = job.GetString("aciName");

            if (job.GetString("status") == "pending" && string.IsNullOrEmpty(aciName))
            {
                // Blob never arrived — time out after 2 hours so the job doesn't stick forever.
                var pendingAge = (DateTimeOffset.UtcNow - DateTimeOffset.Parse(job.GetString("startedAt")!)).TotalMinutes;
                if (pendingAge < 120)
                {
                    log.LogInformation("Job {jobId}: pending, no ACI yet ({age:F0}min) — skipping.", jobId, pendingAge);
                    continue;
                }
                log.LogWarning("Job {jobId}: pending for {age:F0}min with no blob — marking failed.", jobId, pendingAge);
                await MarkFailed(job, "blob never uploaded — upload timed out");
                continue;
            }

            if (job.GetString("status") != "processing")
            {
                job["status"] = "processing";
                try { await _table.UpdateEntityAsync(job, job.ETag, TableUpdateMode.Replace); }
                catch (RequestFailedException ex) when (ex.Status == 412)
                {
                    log.LogInformation("Job {jobId} already claimed — skipping.", jobId);
                    continue;
                }
            }

            if (string.IsNullOrEmpty(aciName))
            {
                log.LogWarning("Job {jobId}: no aciName — marking failed.", jobId);
                await MarkFailed(job, "No ACI name — Start-Encoding failed before creating ACI");
                continue;
            }

            var clockBase   = job.GetString("aciStartedAt") ?? job.GetString("startedAt")!;
            var baseTime    = DateTimeOffset.Parse(clockBase);
            var ageMinutes  = (DateTimeOffset.UtcNow - baseTime).TotalMinutes;
            var timedOut    = ageMinutes > TimeoutMinutes;

            ContainerGroupResource? aci = null;
            try
            {
                var aciId = ContainerGroupResource.CreateResourceIdentifier(_subscriptionId, _rg, aciName);
                aci = (await armClient.GetContainerGroupResource(aciId).GetAsync()).Value;
            }
            catch (RequestFailedException ex) when (ex.Status == 404) { }

            var aciState = aci?.Data?.InstanceView?.State;
            var exitCode  = aci?.Data?.Containers?.FirstOrDefault()?.InstanceView?.CurrentState?.ExitCode;

            log.LogInformation("Job {jobId}: aciState={state} exitCode={exit} age={age:F1}min",
                jobId, aciState, exitCode, ageMinutes);

            var succeeded = aciState == "Succeeded";
            var failed    = aci == null || timedOut || aciState == "Failed" ||
                            (aciState == "Terminated" && exitCode != 0);

            if (succeeded)
                await HandleSuccess(job, aci!, log);
            else if (failed)
            {
                var reason = aci == null        ? "ACI not found"
                           : timedOut           ? $"timed out after {ageMinutes:F0}min"
                           :                      $"exit code {exitCode}";
                await HandleFailure(job, aci, reason, log, skipped: exitCode == 20);
            }
            else
                log.LogInformation("Job {jobId} still running ({age:F1}min).", jobId, ageMinutes);
        }
    }

    private async Task HandleSuccess(TableEntity job, ContainerGroupResource aci, ILogger log)
    {
        var jobId    = job.RowKey;
        var blobName = $"{jobId}.{job.GetString("extension") ?? "mp4"}";

        try
        {
            var outputBlob = blobService.GetBlobContainerClient("output").GetBlobClient(blobName);
            if (!await outputBlob.ExistsAsync())
                throw new Exception("Output blob missing — curl upload may have failed");

            var properties = (await outputBlob.GetPropertiesAsync()).Value;
            var outputSize = properties.ContentLength;
            if (outputSize == 0) throw new Exception("Output blob is empty");
            var metadata = properties.Metadata;
            if (!TryParseValidationMetadata(metadata, out var mode, out var sha256))
            {
                await HandleFailure(job, aci, "Encoder output has no valid validation record", log);
                return;
            }

            var originalSize = job.GetInt64("originalSizeBytes") ?? 0L;
            log.LogInformation("Output blob: {size} bytes (original: {orig} bytes)",
                outputSize, originalSize);

            // If encoding didn't reduce the file size, discard the output — no point replacing
            // the original with a larger or equal file. Mark no_gain so the iOS app acknowledges
            // and permanently skips the original without downloading anything.
            if (ShouldDiscardNoGain(originalSize, outputSize))
            {
                log.LogWarning("Job {jobId}: output ({out} bytes) >= original ({orig} bytes) — discarding.",
                    jobId, outputSize, originalSize);

                await aci.DeleteAsync(WaitUntil.Started);
                try { await blobService.GetBlobContainerClient("input").GetBlobClient(blobName).DeleteAsync(); }
                catch { }
                try { await outputBlob.DeleteAsync(); } catch { }

                var noGain = new TableEntity("jobs", jobId)
                {
                    ["status"]              = "no_gain",
                    ["compressedSizeBytes"] = outputSize,
                    ["completedAt"]         = DateTimeOffset.UtcNow.ToString("o")
                };
                await _table.UpdateEntityAsync(noGain, ETag.All, TableUpdateMode.Merge);
                return;
            }

            var originalName = job.GetString("originalName") ?? blobName;
            await outputBlob.SetHttpHeadersAsync(new BlobHttpHeaders
            {
                ContentDisposition = $"attachment; filename=\"{originalName}\""
            });

            await aci.DeleteAsync(WaitUntil.Started);
            try { await blobService.GetBlobContainerClient("input").GetBlobClient(blobName).DeleteAsync(); }
            catch { }

            var update = new TableEntity("jobs", jobId)
            {
                ["status"]              = "ready",
                ["outputBlobName"]      = blobName,
                ["compressedSizeBytes"] = outputSize,
                ["outputSha256"]        = sha256,
                ["colorMode"]           = mode,
                ["validationVersion"]   = 1,
                ["completedAt"]         = DateTimeOffset.UtcNow.ToString("o")
            };
            await _table.UpdateEntityAsync(update, ETag.All, TableUpdateMode.Merge);

            log.LogInformation("Job {jobId} complete. Saved {saved:F1} MB.", jobId,
                ((job.GetInt64("originalSizeBytes") ?? 0) - outputSize) / 1_048_576.0);
        }
        catch (Exception ex)
        {
            log.LogError("Job {jobId} output processing failed: {error}", jobId, ex.Message);
        }
    }

    private async Task HandleFailure(TableEntity job, ContainerGroupResource? aci, string reason, ILogger log,
                                     bool skipped = false)
    {
        var jobId   = job.RowKey;
        var photoId = job.GetString("photoId");
        log.LogWarning("Job {jobId} failed: {reason}", jobId, reason);

        if (aci != null)
        {
            try
            {
                var logs = await aci.GetContainerLogsAsync("ffmpeg", tail: 25);
                // Only forward our stage-specific diagnostics, not tool output or source metadata.
                var diagnostic = logs.Value.Content?.Split('\n')
                    .LastOrDefault(line => line.StartsWith("Encoder failed: ") ||
                                           line.StartsWith("Encoder skipped: "))?.TrimEnd();
                if (!string.IsNullOrEmpty(diagnostic))
                {
                    reason = diagnostic;
                    log.LogWarning("Job {jobId}: {diagnostic}", jobId, diagnostic);
                }
            }
            catch (RequestFailedException ex)
            {
                log.LogWarning("Could not retrieve encoder log for job {jobId}: {status}", jobId, ex.Status);
            }
            try { await aci.DeleteAsync(WaitUntil.Started); } catch { }
        }

        var blobName = $"{jobId}.{job.GetString("extension") ?? "mp4"}";
        try { await blobService.GetBlobContainerClient("input").GetBlobClient(blobName).DeleteAsync(); }
        catch { }

        // Count prior failed/permanent_failure jobs for the same content. If this is the
        // 3rd attempt (2 priors + this one), give up permanently so iOS stops re-queueing.
        var priorFailures = 0;
        if (!string.IsNullOrEmpty(photoId))
        {
            var filter = $"PartitionKey eq 'jobs' and photoId eq '{photoId}' and " +
                         $"(status eq 'failed' or status eq 'permanent_failure') and RowKey ne '{jobId}'";
            await foreach (var _ in _table.QueryAsync<TableEntity>(filter: filter, select: new[] { "RowKey" }))
                priorFailures++;
        }

        var finalStatus = skipped || priorFailures >= 2 ? "permanent_failure" : "failed";
        if (priorFailures >= 2)
            log.LogWarning("Job {jobId}: 3rd failure for photoId {photoId} — marking permanent_failure.",
                jobId, photoId);

        var update = new TableEntity("jobs", jobId)
        {
            ["status"]        = finalStatus,
            ["failedAt"]      = DateTimeOffset.UtcNow.ToString("o"),
            ["failureReason"] = reason,
            ["failureCount"]  = priorFailures + 1
        };
        await _table.UpdateEntityAsync(update, ETag.All, TableUpdateMode.Merge);
    }

    private async Task MarkFailed(TableEntity job, string reason)
    {
        var update = new TableEntity("jobs", job.RowKey)
        {
            ["status"]        = "failed",
            ["failedAt"]      = DateTimeOffset.UtcNow.ToString("o"),
            ["failureReason"] = reason
        };
        await _table.UpdateEntityAsync(update, ETag.All, TableUpdateMode.Merge);
    }

    internal static bool TryParseValidationMetadata(
        IDictionary<string, string> metadata, out string colorMode, out string sha256)
    {
        colorMode = "";
        sha256 = "";
        if (!metadata.TryGetValue("validationversion", out var version) || version != "1")
            return false;
        if (!metadata.TryGetValue("colormode", out var mode) || mode is not ("sdr" or "pq" or "hlg"))
            return false;
        if (!metadata.TryGetValue("sha256", out var hash) || hash.Length != 64 || !hash.All(Uri.IsHexDigit))
            return false;

        colorMode = mode;
        sha256 = hash;
        return true;
    }

    internal static bool ShouldDiscardNoGain(long originalSize, long outputSize) =>
        originalSize > 0 && outputSize >= originalSize;
}
