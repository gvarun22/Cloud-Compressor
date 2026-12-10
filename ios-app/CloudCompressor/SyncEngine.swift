import BackgroundTasks
import CryptoKit
import Photos

// MARK: - State types

enum SyncStatus: Equatable {
    case idle
    case running(String)
    case completed(Date)
    case failed(String)
}

// MARK: - SyncEngine

@Observable
@MainActor
final class SyncEngine {
    static let shared = SyncEngine()
    private init() {}

    var status: SyncStatus = .idle
    var uploadStates: [String: UploadState] = [:]     // contentHash → state
    var uploadFilenames: [String: String] = [:]       // contentHash → filename
    var lastSyncResults: [SyncedVideo] = {
        guard let data = Defaults.shared.data(forKey: "lastSyncResults"),
              let saved = try? JSONDecoder().decode([SyncedVideo].self, from: data) else { return [] }
        return saved
    }()

    var isRunning: Bool {
        if case .running = status { return true }
        return false
    }

    private var lastAutoDownload: Date = .distantPast

    // Calls downloadOnly() only if not already running and > 5 min since last auto-download.
    func downloadIfDue() async {
        guard !isRunning, Date().timeIntervalSince(lastAutoDownload) > 300 else { return }
        lastAutoDownload = Date()
        await downloadOnly()
    }

    private let settings     = Settings.shared
    private let photo        = PhotoLibraryService.shared
    private let azure        = AzureService.shared

    private var syncTask: Task<Void, Never>?

    // MARK: - Public entry points

    // Called on app open — pulls remote hash state, downloads completed jobs.
    func downloadOnly() async {
        guard !isRunning else { return }
        status = .running("Syncing…")
        await pullRemoteHashes()
        await downloadPhase()
        await pushPendingHashes()
        if case .running = status { status = .completed(Date()) }
    }

    // Called by Upload Batch button and background task — uploads a batch, no downloads.
    func startUploadBatch() {
        guard !isRunning, syncTask == nil else { return }
        syncTask = Task {
            defer { syncTask = nil }
            await uploadBatch()
        }
    }

    func cancelSync() {
        syncTask?.cancel()
        syncTask = nil
        status = .idle
        uploadStates = [:]
        uploadFilenames = [:]
    }

    func uploadBatch() async {
        guard !isRunning else { return }
        status = .running("Starting upload batch…")
        uploadStates = [:]
        uploadFilenames = [:]
        // Pull the latest remote hashes before doing dedup — otherwise a fresh install
        // (or a launch via the AppIntent that bypasses the ContentView .task block)
        // would run uploadPhase against an empty processedHashes dict and re-upload
        // everything.
        await pullRemoteHashes()
        // Then scrub the queue against the now-current processedHashes. uploadPhase
        // only walks maxUploadsPerSync items per run, so without this proactive pass
        // a queue full of already-processed items takes many batches to drain.
        await purgeQueueAgainstProcessed()
        await uploadPhase()
        if case .running = status { status = .completed(Date()) }
    }

    // MARK: - Queue scrub
    // Walks every item in the queue (operating on a snapshot to survive mid-iteration
    // removals) and drops anything whose hash is already in processedHashes. Bandwidth
    // cost: ~4 MB per iCloud-only item (the contentHash read). Fast and free for
    // locally-cached files.
    private func purgeQueueAgainstProcessed() async {
        let snapshot = settings.uploadQueue
        guard !snapshot.isEmpty else { return }
        status = .running("Checking \(snapshot.count) queued video(s) against processed history…")

        // Server-side cache: localId → known hash. Avoids the 4 MB iCloud read for
        // anything the server has seen before on this device (originals from prior
        // uploads, compressed copies from prior downloads). Survives reinstalls because
        // it lives on Azure, not in UserDefaults.
        let deviceMap: [String: DeviceMapEntry] = (try? await azure.getDeviceMap(
            deviceId: settings.deviceId)) ?? [:]
        if !deviceMap.isEmpty {
            print("[SyncEngine] Pulled \(deviceMap.count) localId→hash mapping(s) from server cache.")
        }

        var removed       = 0
        var cacheHits     = 0
        var hashesFetched = 0
        for item in snapshot {
            guard !Task.isCancelled else { break }

            // Server-side localId sanitisation: '/' and '\' replaced with '_'.
            let cacheKey = item.localId.replacingOccurrences(of: "/", with: "_")
                                       .replacingOccurrences(of: "\\", with: "_")
            if let cached = deviceMap[cacheKey] {
                cacheHits += 1
                if let storedCrf = settings.processedHashes[cached.hash],
                   storedCrf == 0 || storedCrf == settings.crf {
                    settings.markProcessedLocal(item.localId)
                    removed += 1
                }
                continue   // cache hit — known hash, no need to fetch bytes
            }

            // Cache miss: fall back to hashing (4 MB iCloud read for evicted files).
            guard let (_, resource) = await photo.fetchAssetAndResource(localIdentifier: item.localId) else {
                settings.markProcessedLocal(item.localId)
                removed += 1
                continue
            }
            guard let hash = try? await photo.contentHash(for: resource) else { continue }
            hashesFetched += 1
            if let storedCrf = settings.processedHashes[hash],
               storedCrf == 0 || storedCrf == settings.crf {
                settings.markProcessedLocal(item.localId)
                removed += 1
            }
        }
        print("[SyncEngine] Queue purge: removed \(removed) of \(snapshot.count); cache hits=\(cacheHits), bytes-hashed=\(hashesFetched).")
    }

    // MARK: - Remote hash sync

    private func pullRemoteHashes() async {
        // Keychain survives app reinstall but UserDefaults does not. After a reinstall
        // lastSyncedAt is stale relative to an empty processedHashes — a delta pull
        // would miss every hash older than that timestamp. Force a full pull whenever
        // the local store is empty.
        let since = settings.processedHashes.isEmpty ? nil : Settings.loadLastSyncedAt()
        do {
            let entries = try await azure.pullProcessedHashes(since: since)
            if !entries.isEmpty { settings.mergeRemoteHashes(entries) }

            // First-ever sync: push any locally-known hashes not yet in the remote store.
            // This migrates existing processedHashes data so other devices see it immediately.
            if since == nil && !settings.processedHashes.isEmpty {
                let remoteKeys = Set(entries.map { $0.thumbprint })
                let toMigrate  = settings.processedHashes
                    .filter { !remoteKeys.contains($0.key) }
                    .map    { ProcessedHashEntry(thumbprint: $0.key, crf: $0.value,
                                                processedAt: Settings.iso8601.string(from: Date()),
                                                filename: nil) }
                if !toMigrate.isEmpty { try? await azure.pushProcessedHashes(toMigrate) }
            }

            Settings.saveLastSyncedAt(Date())
        } catch {
            print("[SyncEngine] Hash pull failed: \(error)")
        }
    }

    private func pushPendingHashes() async {
        let pending = settings.takePendingHashPushes()
        guard !pending.isEmpty else { return }
        do    { try await azure.pushProcessedHashes(pending) }
        catch { print("[SyncEngine] Hash push failed: \(error)") }
    }

    // MARK: - Download phase

    private func downloadPhase() async {
        status = .running("Checking for completed jobs…")

        let jobs: [CompletedJob]
        do { jobs = try await azure.getCompletedJobs() }
        catch { status = .failed("Download check failed: \(error.localizedDescription)"); return }

        // Re-queue transient failures — encoding failed once or twice; try again next batch.
        // Server promotes these to permanent_failure after 3 attempts (handled below).
        let failedJobs = jobs.filter { $0.status == "failed" }
        for job in failedJobs {
            if let localId = job.localId, !localId.isEmpty {
                settings.removeProcessedLocal(localId)
            }
        }

        // Permanently skip jobs the pipeline cannot help with:
        //   no_gain           → encoding made the file larger; keep the original
        //   permanent_failure → encoding failed 3+ times; likely unsupported codec
        let skipPermanentlyJobs = jobs.filter { $0.status == "no_gain" || $0.status == "permanent_failure" }
        for job in skipPermanentlyJobs {
            if let localId = job.localId, !localId.isEmpty {
                settings.markProcessedLocal(localId)
            }
            if let photoId = job.photoId, !photoId.isEmpty {
                settings.markProcessed(photoId, crf: 0, localId: job.localId)
            }
            try? await azure.acknowledgeJob(jobId: job.jobId)
        }

        let readyJobs = jobs.filter {
            $0.status != "failed" && $0.status != "no_gain" && $0.status != "permanent_failure"
        }
        guard !readyJobs.isEmpty else { return }

        status = .running("Downloading \(readyJobs.count) job(s)…")
        var failures: [String] = []
        var pendingDeleteIds: [String] = []
        for job in readyJobs {
            guard !Task.isCancelled else { break }
            do {
                if let deleteId = try await downloadAndSave(job) {
                    pendingDeleteIds.append(deleteId)
                }
            } catch {
                failures.append("\(job.originalName ?? job.jobId): \(error.localizedDescription)")
                print("[SyncEngine] Download failed for job \(job.jobId): \(error)")
            }
        }
        if !pendingDeleteIds.isEmpty {
            do {
                let deleted = try await photo.deleteAssets(localIdentifiers: pendingDeleteIds)
                print("[SyncEngine] Deleted \(deleted) of \(pendingDeleteIds.count) verified original(s) in one batch.")
            } catch {
                print("[SyncEngine] Replacements imported, but batched original deletion failed: \(error)")
            }
        }
        if !failures.isEmpty {
            status = .failed("\(failures.count) of \(readyJobs.count) download(s) failed. \(failures[0])")
        }
    }

    private func downloadAndSave(_ job: CompletedJob) async throws -> String? {
        guard let urlString = job.downloadUrl, let downloadURL = URL(string: urlString),
              downloadURL.scheme == "https", downloadURL.host != nil else {
            throw DownloadError.invalidURL
        }
        do {
            let (tempURL, response) = try await URLSession.shared.download(from: downloadURL)
            defer { try? FileManager.default.removeItem(at: tempURL) }
            guard let http = response as? HTTPURLResponse, (200..<300).contains(http.statusCode) else {
                throw AzureService.AzureError.httpError((response as? HTTPURLResponse)?.statusCode ?? -1)
            }
            if let expectedHash = job.outputSha256 {
                let actualHash = try await Self.fileSHA256(tempURL)
                guard actualHash == expectedHash else {
                    throw DownloadError.checksumMismatch
                }
            }

            // Use original filename so Photos stores it correctly.
            // Sanitise in case originalName contains path separators.
            let rawName  = job.originalName ?? "\(job.jobId).mov"
            let filename = rawName.replacingOccurrences(of: "/", with: "_")
            let named    = FileManager.default.temporaryDirectory.appendingPathComponent(filename)
            if FileManager.default.fileExists(atPath: named.path) {
                try FileManager.default.removeItem(at: named)
            }
            try FileManager.default.moveItem(at: tempURL, to: named)
            defer { try? FileManager.default.removeItem(at: named) }

            // Verify the local source before copying its Photos metadata. A job can
            // arrive through the server's cross-device fallback, so localId alone
            // must not associate a replacement with an unrelated asset.
            var originalAsset: PHAsset?
            if let localId = job.localId, !localId.isEmpty,
               let expectedHash = job.photoId, !expectedHash.isEmpty,
               let (asset, resource) = await photo.fetchAssetAndResource(localIdentifier: localId),
               let actualHash = try? await photo.contentHash(for: resource),
               actualHash == expectedHash {
                originalAsset = asset
            }
            let savedId = try await photo.saveVideoToLibrary(
                from: named, preservingMetadataFrom: originalAsset)
            // If save returned nil, the compressed copy is NOT in the library — likely an
            // out-of-storage or iCloud-sync failure. Bail before any destructive step: do
            // not delete the original, do not mark anything processed, do not acknowledge.
            // The job stays 'ready' server-side and will be retried on the next sync.
            guard let savedId else {
                throw DownloadError.saveFailed
            }

            let usedCrf = job.crf ?? settings.crf
            settings.markCompressed(savedId, crf: usedCrf)
            // Hash the compressed copy so it's recognised even if evicted from local storage.
            if let (_, res) = await photo.fetchAssetAndResource(localIdentifier: savedId),
               let compHash = try? await photo.contentHash(for: res) {
                settings.markProcessed(compHash, crf: usedCrf, filename: filename, localId: savedId)
            }
            lastSyncResults.insert(SyncedVideo(
                filename: filename,
                originalSizeBytes: job.originalSizeBytes,
                compressedSizeBytes: job.compressedSizeBytes,
                localIdentifier: savedId,
                savedAt: Date()
            ), at: 0)
            if lastSyncResults.count > 50 {
                lastSyncResults = Array(lastSyncResults.prefix(50))
            }
            if let data = try? JSONEncoder().encode(lastSyncResults) {
                Defaults.shared.set(data, forKey: "lastSyncResults")
            }

            // Mark original's hash processed (guard if deletion fails — crf=0 means "skip always").
            if let photoId = job.photoId, !photoId.isEmpty {
                settings.markProcessed(photoId, crf: 0, filename: filename, localId: job.localId)
            }
            var verifiedDeleteId: String?
            if job.outputSha256 != nil, let localId = job.localId, !localId.isEmpty {
                settings.markProcessedLocal(localId)
                if let expectedHash = job.photoId, !expectedHash.isEmpty,
                   let (_, resource) = await photo.fetchAssetAndResource(localIdentifier: localId),
                   let actualHash = try? await photo.contentHash(for: resource), actualHash == expectedHash {
                    verifiedDeleteId = localId
                } else {
                    print("[SyncEngine] Replacement imported, but could not verify the original for job \(job.jobId) — original kept.")
                }
            }

            try await azure.acknowledgeJob(jobId: job.jobId)
            return verifiedDeleteId
        } catch {
            throw error
        }
    }

    func requeueSelectedAssets(localIdentifiers: [String]) async throws -> Int {
        var hashes: [String] = []
        var items: [UploadQueueItem] = []
        var validIds: [String] = []

        for localId in localIdentifiers {
            guard let (_, resource) = await photo.fetchAssetAndResource(localIdentifier: localId) else { continue }
            guard let hash = try? await photo.contentHash(for: resource) else { continue }
            let size = (resource.value(forKey: "fileSize") as? Int64) ?? 0
            hashes.append(hash)
            validIds.append(localId)
            items.append(UploadQueueItem(localId: localId, sizeBytes: size,
                                         filename: resource.originalFilename, previousCrf: nil))
        }
        guard !validIds.isEmpty else { return 0 }

        _ = try await azure.resetSelectedVideos(thumbprints: hashes, localIds: validIds)
        let sanitizedIds = validIds.map {
            $0.replacingOccurrences(of: "/", with: "_").replacingOccurrences(of: "\\", with: "_")
        }
        settings.removeProcessed(thumbprints: hashes, sanitizedLocalIds: sanitizedIds)
        settings.prependToUploadQueue(items)
        return items.count
    }

    private enum DownloadError: LocalizedError {
        case invalidURL, checksumMismatch, saveFailed

        var errorDescription: String? {
            switch self {
            case .invalidURL: return "The server supplied an invalid download URL."
            case .checksumMismatch: return "Download checksum mismatch. The original was kept; retry the download."
            case .saveFailed: return "Photos could not save the video. Check Photos permission and available storage."
            }
        }
    }

    private nonisolated static func fileSHA256(_ url: URL) async throws -> String {
        let file = try FileHandle(forReadingFrom: url)
        defer { try? file.close() }
        var digest = SHA256()
        while let chunk = try file.read(upToCount: 1024 * 1024), !chunk.isEmpty {
            digest.update(data: chunk)
        }
        return digest.finalize().map { String(format: "%02x", $0) }.joined()
    }

    // MARK: - Upload phase

    private func uploadPhase() async {
        let authStatus = PHPhotoLibrary.authorizationStatus(for: .readWrite)
        guard authStatus == .authorized || authStatus == .limited else { return }

        status = .running("Updating upload queue…")
        await refreshUploadQueue()

        guard !settings.uploadQueue.isEmpty, !Task.isCancelled else {
            if !Task.isCancelled {
                status = .running("All videos up to date.")
                try? await Task.sleep(for: .seconds(1))
            }
            return
        }

        let activeLocks: Set<String>
        do { activeLocks = Set(try await azure.getActivePhotoIds()) }
        catch { activeLocks = [] }

        // Walk a SNAPSHOT of the queue front-to-back. Iterating settings.uploadQueue
        // directly is unsafe because markProcessedLocal removes items, which shifts
        // the array indices and silently skips items.
        var toUpload: [(localId: String, filename: String, hash: String)] = []
        let queueSnapshot = settings.uploadQueue
        for item in queueSnapshot {
            guard !Task.isCancelled else { break }
            if toUpload.count >= settings.maxUploadsPerSync { break }

            guard let (asset, resource) = await photo.fetchAssetAndResource(localIdentifier: item.localId) else {
                settings.markProcessedLocal(item.localId)   // gone from library
                continue
            }
            if let tag = await photo.readEncodeTag(for: asset),
               let tagCrf = Settings.parseCrf(from: tag) {
                if tagCrf == settings.crf {
                    settings.markCompressed(item.localId, crf: tagCrf)  // same quality — done permanently
                    continue
                }
                // tag exists but different CRF — fall through to re-encode
            }
            guard let hash = try? await photo.contentHash(for: resource) else { continue }
            if activeLocks.contains(hash) { continue }      // in-flight from previous session
            if let storedCrf = settings.processedHashes[hash] {
                if storedCrf == 0 || storedCrf == settings.crf {
                    settings.markProcessedLocal(item.localId)
                    continue
                }
                // storedCrf > 0 and != settings.crf → compressed at different quality, re-encode
            }
            toUpload.append((localId: item.localId, filename: item.filename, hash: hash))
        }

        guard !toUpload.isEmpty, !Task.isCancelled else {
            if !Task.isCancelled {
                status = .running("All videos up to date.")
                try? await Task.sleep(for: .seconds(1))
            }
            return
        }

        status = .running("Uploading \(toUpload.count) of \(settings.uploadQueue.count) remaining…")

        let maxConcurrent = settings.maxConcurrentUploads
        await withTaskGroup(of: Void.self) { group in
            var inFlight = 0
            for item in toUpload {
                guard !Task.isCancelled else { break }
                if inFlight >= maxConcurrent { await group.next(); inFlight -= 1 }
                let (localId, filename, hash) = (item.localId, item.filename, item.hash)
                group.addTask { await SyncEngine.shared.uploadOne(hash: hash, filename: filename, localId: localId) }
                inFlight += 1
            }
            await group.waitForAll()
        }
    }

    // Merges the current photo library into the persistent queue.
    // fetchVideos() returns assets sorted by size desc with no hash I/O —
    // only new assets (not queued, not processed) are inserted.
    private func refreshUploadQueue() async {
        let allVideos = await photo.fetchVideos()
        let queuedIds = Set(settings.uploadQueue.map { $0.localId })

        let newItems: [UploadQueueItem] = allVideos.compactMap { video in
            guard !queuedIds.contains(video.id),
                  !settings.processedLocalIds.contains(video.id) else { return nil }
            let prevCrf = settings.compressedCrfs[video.id]
            return UploadQueueItem(localId: video.id, sizeBytes: video.fileSize,
                                   filename: video.filename, previousCrf: prevCrf)
        }
        guard !newItems.isEmpty else { return }

        var updated = settings.uploadQueue + newItems
        // Two-tier sort: never-encoded first, re-encode candidates second — largest first within each tier.
        updated.sort {
            if ($0.previousCrf == nil) != ($1.previousCrf == nil) { return $0.previousCrf == nil }
            return $0.sizeBytes > $1.sizeBytes
        }
        settings.setUploadQueue(updated)
    }

    // MARK: - Single upload (nonisolated so tasks run off the main actor concurrently)

    nonisolated func uploadOne(hash: String, filename: String, localId: String) async {
        await MainActor.run {
            SyncEngine.shared.uploadStates[hash] = .uploading(0)
            SyncEngine.shared.uploadFilenames[hash] = filename
        }
        do {
            let resp = try await AzureService.shared.getUploadUrl(filename: filename, photoId: hash, localId: localId)
            guard let sasURL = URL(string: resp.uploadUrl) else {
                throw NSError(domain: "CloudCompressor", code: 1,
                    userInfo: [NSLocalizedDescriptionKey: "Bad SAS URL: \(resp.uploadUrl.prefix(80))"])
            }

            let tempURL = try await PhotoLibraryService.shared.exportOriginalVideo(localIdentifier: localId)
            defer { try? FileManager.default.removeItem(at: tempURL) }

            try await AzureService.shared.uploadFile(at: tempURL, to: sasURL) { progress in
                Task { @MainActor in
                    SyncEngine.shared.uploadStates[hash] = .uploading(progress)
                }
            }

            await MainActor.run {
                SyncEngine.shared.uploadStates[hash] = .done(Date())
                Settings.shared.markProcessedLocal(localId)
            }
        } catch AzureService.AzureError.httpError(409) {
            // Another concurrent upload or Shortcut already queued this exact video.
            await MainActor.run {
                SyncEngine.shared.uploadStates[hash] = .done(Date())
                Settings.shared.markProcessedLocal(localId)
            }
        } catch {
            await MainActor.run {
                SyncEngine.shared.uploadStates[hash] = .failed(error.localizedDescription)
            }
        }
    }

    // MARK: - Background task scheduling

    static let bgTaskIdentifier = "cloudcompressor.bgsync"

    func scheduleBackgroundSync() {
        let request = BGProcessingTaskRequest(identifier: Self.bgTaskIdentifier)
        request.requiresNetworkConnectivity = true
        request.requiresExternalPower       = true
        request.earliestBeginDate           = settings.quietWindowEnabled
            ? settings.nextQuietWindowStart()
            : Date(timeIntervalSinceNow: 15 * 60)
        try? BGTaskScheduler.shared.submit(request)
    }
}
