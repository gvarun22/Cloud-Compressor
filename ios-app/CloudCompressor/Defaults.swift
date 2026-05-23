import Foundation

// Shared UserDefaults suite used by both the host app and the AppIntent extension
// that runs the background "Upload Batch" / "Sync Now" shortcuts. Both processes
// must see the same processedLocalIds, processedHashes, uploadQueue, etc., otherwise
// uploads done in the extension would be re-attempted by the host app on next launch.
//
// IMPORTANT: This file must be a member of BOTH targets:
//   - CloudCompressor (the main app)
//   - CloudCompressorIntents (the AppIntents extension)
// Both targets must also have the same App Group capability enabled:
//   group.cloudcompressor.shared

enum Defaults {
    static let groupId = "group.cloudcompressor.shared"

    static let shared: UserDefaults = {
        guard let suite = UserDefaults(suiteName: groupId) else {
            print("[Defaults] App Group '\(groupId)' missing — falling back to .standard.")
            return .standard
        }
        // One-time migration: copy existing keys from .standard into the suite so the
        // user doesn't lose their queue, processed hashes, settings, etc.
        if suite.object(forKey: "migratedFromStandard") == nil {
            let keys = [
                "baseURL", "functionKey",
                "autoSyncOnOpen", "maxConcurrentUploads", "maxUploadsPerSync", "crf",
                "processedLocalIds", "processedHashes", "processedPhotoIds",
                "compressedCrfs", "uploadQueue", "lastSyncResults",
                "quietWindowEnabled",
                "quietWindowStartHour", "quietWindowStartMinute",
                "quietWindowEndHour",   "quietWindowEndMinute"
            ]
            for key in keys {
                if let value = UserDefaults.standard.object(forKey: key) {
                    suite.set(value, forKey: key)
                }
            }
            suite.set(true, forKey: "migratedFromStandard")
        }
        return suite
    }()
}
