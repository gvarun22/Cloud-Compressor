using System.Text.Json;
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
