using System.Text.Json;
using Azure;
using Azure.Data.Tables;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Mvc;
using Microsoft.Azure.Functions.Worker;

namespace CloudCompressor;

public class SyncProcessed(TableServiceClient tableService)
{
    private readonly TableClient _table     = tableService.GetTableClient("ProcessedHashes");
    private readonly TableClient _deviceMap = tableService.GetTableClient("DeviceVideoMap");

    // GET /api/Sync-Processed?since=2026-05-11T09:00:00Z
    // Returns all hashes, or only those newer than `since`.
    [Function("Sync-Processed-Get")]
    public async Task<IActionResult> Get(
        [HttpTrigger(AuthorizationLevel.Function, "get", Route = "Sync-Processed")] HttpRequest req)
    {
        await _table.CreateIfNotExistsAsync();

        var sinceStr = req.Query["since"].ToString();
        var filter   = string.IsNullOrEmpty(sinceStr)
            ? "PartitionKey eq 'hashes'"
            : $"PartitionKey eq 'hashes' and processedAt ge '{sinceStr}'";

        var results = new List<object>();
        await foreach (var entity in _table.QueryAsync<TableEntity>(filter: filter))
        {
            results.Add(new
            {
                thumbprint  = entity.RowKey,
                crf         = entity.GetInt32("crf") ?? 0,
                processedAt = entity.GetString("processedAt") ?? "",
                filename    = entity.GetString("filename")
            });
        }
        return new OkObjectResult(results);
    }

    // POST /api/Sync-Processed  body: [{thumbprint, crf, processedAt, filename, deviceId?, localId?}]
    // Upserts each entry. Idempotent — safe to call multiple times with the same data.
    // When deviceId+localId are provided, also writes to DeviceVideoMap so that the
    // device can later look up "what's the hash of localId X" without hashing it
    // (saves 4 MB iCloud reads on fresh installs).
    [Function("Sync-Processed-Post")]
    public async Task<IActionResult> Post(
        [HttpTrigger(AuthorizationLevel.Function, "post", Route = "Sync-Processed")] HttpRequest req)
    {
        await _table.CreateIfNotExistsAsync();
        await _deviceMap.CreateIfNotExistsAsync();

        var body    = await new StreamReader(req.Body).ReadToEndAsync();
        var entries = JsonSerializer.Deserialize<List<ProcessedHashDto>>(body,
            new JsonSerializerOptions { PropertyNameCaseInsensitive = true });

        if (entries == null || entries.Count == 0)
            return new BadRequestObjectResult("Empty or invalid body");

        foreach (var entry in entries)
        {
            if (string.IsNullOrEmpty(entry.Thumbprint)) continue;
            var entity = new TableEntity("hashes", entry.Thumbprint)
            {
                ["crf"]         = entry.Crf,
                ["processedAt"] = entry.ProcessedAt ?? DateTimeOffset.UtcNow.ToString("yyyy-MM-ddTHH:mm:ssZ"),
                ["filename"]    = entry.Filename ?? ""
            };
            await _table.UpsertEntityAsync(entity, TableUpdateMode.Replace);

            if (!string.IsNullOrEmpty(entry.DeviceId) && !string.IsNullOrEmpty(entry.LocalId))
            {
                // RowKey can't contain '/' or '\' — sanitise the iOS localIdentifier.
                var rk = entry.LocalId.Replace('/', '_').Replace('\\', '_');
                var mapEntity = new TableEntity(entry.DeviceId, rk)
                {
                    ["hash"]      = entry.Thumbprint,
                    ["crf"]       = entry.Crf,
                    ["recordedAt"] = entry.ProcessedAt ?? DateTimeOffset.UtcNow.ToString("yyyy-MM-ddTHH:mm:ssZ")
                };
                await _deviceMap.UpsertEntityAsync(mapEntity, TableUpdateMode.Replace);
            }
        }

        return new OkObjectResult(new { upserted = entries.Count });
    }

    // DELETE /api/Sync-Processed?last=5&deviceId=X
    //   OR
    // DELETE /api/Sync-Processed  body: {thumbprints: [...], deviceId?, localIds?: [...]}
    // Removes either the most recent N processed videos or specific selected videos from
    // ProcessedHashes and DeviceVideoMap, returning the deleted thumbprints and localIds
    // so the iOS app removes the exact same items locally.
    [Function("Sync-Processed-Delete")]
    public async Task<IActionResult> Delete(
        [HttpTrigger(AuthorizationLevel.Function, "delete", Route = "Sync-Processed")] HttpRequest req)
    {
        await _table.CreateIfNotExistsAsync();
        await _deviceMap.CreateIfNotExistsAsync();

        var lastParam = req.Query["last"].ToString();
        if (!string.IsNullOrEmpty(lastParam))
        {
            if (!int.TryParse(lastParam, out var count) || count < 1 || count > 50)
                return new BadRequestObjectResult("Query param 'last' must be an integer between 1 and 50");

            var deviceId = req.Query["deviceId"].ToString();
            var allHashes = new List<ProcessedHashRecord>();
            await foreach (var entity in _table.QueryAsync<TableEntity>(filter: "PartitionKey eq 'hashes'"))
            {
                allHashes.Add(new ProcessedHashRecord(
                    entity.RowKey,
                    entity.GetString("processedAt") ?? "",
                    entity.GetString("filename") ?? ""
                ));
            }

            var (selectedHashes, selectedFilenames) = SelectRecentHashesToDelete(allHashes, count);
            var hashSet = new HashSet<string>(selectedHashes);
            var deletedThumbprints = new List<string>();

            foreach (var thumbprint in selectedHashes)
            {
                try
                {
                    await _table.DeleteEntityAsync("hashes", thumbprint, ETag.All);
                    deletedThumbprints.Add(thumbprint);
                }
                catch (RequestFailedException ex) when (ex.Status == 404) { }
            }

            var deletedLocalIds = new List<string>();
            if (!string.IsNullOrEmpty(deviceId) && hashSet.Count > 0)
            {
                await foreach (var row in _deviceMap.QueryAsync<TableEntity>(filter: $"PartitionKey eq '{deviceId}'"))
                {
                    var hash = row.GetString("hash");
                    if (string.IsNullOrEmpty(hash) || !hashSet.Contains(hash)) continue;
                    try
                    {
                        await _deviceMap.DeleteEntityAsync(deviceId, row.RowKey, ETag.All);
                        deletedLocalIds.Add(row.RowKey);
                    }
                    catch (RequestFailedException ex) when (ex.Status == 404) { }
                }
            }

            return new OkObjectResult(new
            {
                videosReset = selectedFilenames.Count,
                thumbprints = deletedThumbprints,
                localIds    = deletedLocalIds,
                filenames   = selectedFilenames
            });
        }

        var body = await new StreamReader(req.Body).ReadToEndAsync();
        var request = JsonSerializer.Deserialize<DeleteSelectedHashesDto>(body,
            new JsonSerializerOptions { PropertyNameCaseInsensitive = true });

        if (request == null || ((request.Thumbprints == null || request.Thumbprints.Count == 0) &&
                                (request.LocalIds == null || request.LocalIds.Count == 0)))
            return new BadRequestObjectResult("Query param 'last' or JSON body with thumbprints/localIds is required");

        var deletedHashes = new List<string>();
        foreach (var thumbprint in (request.Thumbprints ?? []).Distinct(StringComparer.Ordinal))
        {
            if (string.IsNullOrEmpty(thumbprint)) continue;
            try
            {
                await _table.DeleteEntityAsync("hashes", thumbprint, ETag.All);
                deletedHashes.Add(thumbprint);
            }
            catch (RequestFailedException ex) when (ex.Status == 404) { }
        }

        var deletedIds = new List<string>();
        if (!string.IsNullOrEmpty(request.DeviceId))
        {
            foreach (var localId in (request.LocalIds ?? []).Distinct(StringComparer.Ordinal))
            {
                if (string.IsNullOrEmpty(localId)) continue;
                var rk = localId.Replace('/', '_').Replace('\\', '_');
                try
                {
                    await _deviceMap.DeleteEntityAsync(request.DeviceId, rk, ETag.All);
                    deletedIds.Add(rk);
                }
                catch (RequestFailedException ex) when (ex.Status == 404) { }
            }
        }

        return new OkObjectResult(new
        {
            videosReset = Math.Max(request.Thumbprints?.Count ?? 0, request.LocalIds?.Count ?? 0),
            thumbprints = deletedHashes,
            localIds    = deletedIds,
            filenames   = Array.Empty<string>()
        });
    }

    internal static (List<string> Thumbprints, List<string> VideoKeys) SelectRecentHashesToDelete(
        IEnumerable<ProcessedHashRecord> records, int videoCount)
    {
        var ordered = records
            .OrderByDescending(r => r.ProcessedAt, StringComparer.Ordinal)
            .ToList();

        var selectedKeys = new List<string>();
        var selectedKeySet = new HashSet<string>(StringComparer.Ordinal);
        foreach (var record in ordered)
        {
            var key = string.IsNullOrEmpty(record.Filename) ? record.Thumbprint : record.Filename;
            if (selectedKeySet.Add(key))
            {
                selectedKeys.Add(key);
                if (selectedKeys.Count >= videoCount) break;
            }
        }

        var thumbprints = ordered
            .Where(r => selectedKeySet.Contains(string.IsNullOrEmpty(r.Filename) ? r.Thumbprint : r.Filename))
            .Select(r => r.Thumbprint)
            .Distinct(StringComparer.Ordinal)
            .ToList();

        return (thumbprints, selectedKeys);
    }

    // GET /api/Sync-Device-Map?deviceId=X
    // Returns every known localId → hash mapping for this device, sourced from both
    // the DeviceVideoMap table (compressed copies + recent uploads) and the legacy
    // CompressionJobs table (older uploads where the iOS app didn't push localId).
    [Function("Sync-Device-Map")]
    public async Task<IActionResult> GetDeviceMap(
        [HttpTrigger(AuthorizationLevel.Function, "get", Route = "Sync-Device-Map")] HttpRequest req)
    {
        var deviceId = req.Query["deviceId"].ToString();
        if (string.IsNullOrEmpty(deviceId))
            return new BadRequestObjectResult("Required query param: deviceId");

        await _deviceMap.CreateIfNotExistsAsync();

        var map = new Dictionary<string, object>();

        // Primary source: DeviceVideoMap — populated by Sync-Processed POST whenever
        // iOS knows {deviceId, localId, hash}. Stores BOTH originals (localId at upload
        // time) and compressed copies (savedId after PHAssetChangeRequest).
        await foreach (var row in _deviceMap.QueryAsync<TableEntity>(
            filter: $"PartitionKey eq '{deviceId}'"))
        {
            map[row.RowKey] = new
            {
                hash = row.GetString("hash"),
                crf  = row.GetInt32("crf") ?? 0
            };
        }

        // Backfill: legacy uploads from before DeviceVideoMap existed. CompressionJobs
        // already carries {deviceId, localId, photoId} for every original this device
        // has ever uploaded; treat photoId as the hash.
        var jobsTable = tableService.GetTableClient("CompressionJobs");
        await foreach (var job in jobsTable.QueryAsync<TableEntity>(
            filter: $"PartitionKey eq 'jobs' and deviceId eq '{deviceId}'"))
        {
            var localId = job.GetString("localId");
            var photoId = job.GetString("photoId");
            if (string.IsNullOrEmpty(localId) || string.IsNullOrEmpty(photoId)) continue;
            var rk = localId.Replace('/', '_').Replace('\\', '_');
            if (map.ContainsKey(rk)) continue;   // newer DeviceVideoMap entry wins
            map[rk] = new { hash = photoId, crf = 0 };
        }

        return new OkObjectResult(map);
    }
}

public class ProcessedHashDto
{
    public string  Thumbprint  { get; set; } = "";
    public int     Crf         { get; set; }
    public string? ProcessedAt { get; set; }
    public string? Filename    { get; set; }
    public string? DeviceId    { get; set; }
    public string? LocalId     { get; set; }
}

public record ProcessedHashRecord(string Thumbprint, string ProcessedAt, string Filename);

public class DeleteSelectedHashesDto
{
    public List<string>? Thumbprints { get; set; }
    public string?       DeviceId    { get; set; }
    public List<string>? LocalIds    { get; set; }
}
