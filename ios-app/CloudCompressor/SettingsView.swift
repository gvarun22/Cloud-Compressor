import Photos
import PhotosUI
import SwiftUI

struct SettingsView: View {
    @Bindable private var settings = Settings.shared
    @State private var showClearConfirm = false
    @State private var pendingBatchResetCount: Int?
    @State private var isResettingBatch = false
    @State private var batchResetStatus: String?
    @State private var pickedVideos: [PhotosPickerItem] = []

    var body: some View {
        NavigationStack {
            Form {
                // MARK: Azure
                Section {
                    TextField("https://func-name.azurewebsites.net/api", text: $settings.baseURL)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                        .keyboardType(.URL)
                } header: { Text("Function App Base URL") }

                Section {
                    SecureField("Function key", text: $settings.functionKey)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                } header: { Text("Function Key") }
                  footer: { Text("Found in Azure Portal → Function App → App keys → default.") }

                // MARK: Sync
                Section {
                    Toggle("Auto-sync on app open", isOn: $settings.autoSyncOnOpen)
                    Stepper(
                        "Max concurrent uploads: \(settings.maxConcurrentUploads)",
                        value: $settings.maxConcurrentUploads, in: 1...5
                    )
                    Stepper(
                        "Max uploads per sync: \(settings.maxUploadsPerSync)",
                        value: $settings.maxUploadsPerSync, in: 1...50
                    )
                    Picker("Encode quality (CRF)", selection: $settings.crf) {
                        Text("High (CRF 18)").tag(18)
                        Text("Balanced (CRF 22)").tag(22)
                        Text("Efficient (CRF 24)").tag(24)
                    }
                } header: { Text("Sync Behaviour") }
                  footer: { Text("Background sync also runs automatically when idle on WiFi. Changing quality only affects new uploads — already-queued videos keep their original setting.") }

                // MARK: Quiet window
                Section {
                    Toggle("Restrict background sync to quiet hours", isOn: $settings.quietWindowEnabled)

                    if settings.quietWindowEnabled {
                        timePicker(
                            label: "Start",
                            hour: $settings.quietWindowStartHour,
                            minute: $settings.quietWindowStartMinute
                        )
                        timePicker(
                            label: "End",
                            hour: $settings.quietWindowEndHour,
                            minute: $settings.quietWindowEndMinute
                        )
                    }
                } header: { Text("Quiet Window") }
                  footer: { Text("Background tasks will only be scheduled within these hours. Foreground sync always runs.") }

                // MARK: Processed history
                Section {
                    HStack {
                        VStack(alignment: .leading, spacing: 2) {
                            Text("Processed videos")
                            Text("\(settings.processedHashes.count) video(s) in processed history")
                                .font(.caption).foregroundStyle(.secondary)
                        }
                        Spacer()
                        Button("Reset All Local", role: .destructive) { showClearConfirm = true }
                    }
                    Button("Reset Last 5 Videos (Local + Azure)", role: .destructive) {
                        pendingBatchResetCount = 5
                    }
                    .disabled(isResettingBatch)
                    Button("Reset Last 10 Videos (Local + Azure)", role: .destructive) {
                        pendingBatchResetCount = 10
                    }
                    .disabled(isResettingBatch)
                    PhotosPicker(
                        selection: $pickedVideos,
                        maxSelectionCount: 20,
                        matching: .videos,
                        photoLibrary: .shared()
                    ) {
                        Label("Reset Selected Videos…", systemImage: "arrow.counterclockwise")
                    }
                    .disabled(isResettingBatch)
                    .onChange(of: pickedVideos) { _, items in
                        let ids = items.compactMap { $0.itemIdentifier }
                        guard !ids.isEmpty else { return }
                        pickedVideos = []
                        Task { await performSelectedReset(localIdentifiers: ids) }
                    }
                    if let batchResetStatus {
                        Text(batchResetStatus)
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    }
                } footer: { Text("Resetting the last 5 or 10 videos clears both local and Azure tracking so restored originals or skipped videos re-queue on your next sync.") }
                .confirmationDialog(
                    "Reset local processed history?",
                    isPresented: $showClearConfirm,
                    titleVisibility: .visible
                ) {
                    Button("Reset", role: .destructive) { settings.clearProcessed() }
                    Button("Cancel", role: .cancel) {}
                } message: {
                    Text("The next sync will re-evaluate all videos. Already-compressed videos with the encode tag embedded will still be skipped.")
                }
                .confirmationDialog(
                    "Reset last \(pendingBatchResetCount ?? 5) videos?",
                    isPresented: Binding(
                        get: { pendingBatchResetCount != nil },
                        set: { if !$0 { pendingBatchResetCount = nil } }
                    ),
                    titleVisibility: .visible
                ) {
                    if let count = pendingBatchResetCount {
                        Button("Reset Last \(count) Videos", role: .destructive) {
                            Task { await performBatchReset(count: count) }
                        }
                    }
                    Button("Cancel", role: .cancel) { pendingBatchResetCount = nil }
                } message: {
                    Text("This removes the last \(pendingBatchResetCount ?? 5) videos from both local storage and Azure ProcessedHashes so restored originals can be re-encoded.")
                }


            }
            .navigationTitle("Settings")
        }
    }

    @MainActor
    private func performBatchReset(count: Int) async {
        pendingBatchResetCount = nil
        isResettingBatch = true
        batchResetStatus = "Resetting last \(count) videos…"
        defer { isResettingBatch = false }
        do {
            let result = try await AzureService.shared.resetLastProcessedVideos(count: count)
            settings.removeProcessed(thumbprints: result.thumbprints, sanitizedLocalIds: result.localIds)
            batchResetStatus = "Reset \(result.videosReset) video(s) locally and in Azure. Tap Upload Batch to re-queue."
        } catch {
            batchResetStatus = "Reset failed: \(error.localizedDescription)"
        }
    }

    @MainActor
    private func performSelectedReset(localIdentifiers: [String]) async {
        isResettingBatch = true
        batchResetStatus = "Resetting \(localIdentifiers.count) selected video(s)…"
        defer { isResettingBatch = false }
        do {
            let count = try await SyncEngine.shared.requeueSelectedAssets(localIdentifiers: localIdentifiers)
            batchResetStatus = "Reset & queued \(count) selected video(s) at front of queue. Tap Upload Batch to encode."
        } catch {
            batchResetStatus = "Reset failed: \(error.localizedDescription)"
        }
    }

    @ViewBuilder
    private func timePicker(label: String, hour: Binding<Int>, minute: Binding<Int>) -> some View {
        HStack {
            Text(label).frame(width: 44, alignment: .leading)
            Stepper(
                "\(String(format: "%02d", hour.wrappedValue)):\(String(format: "%02d", minute.wrappedValue))",
                onIncrement: {
                    var h = hour.wrappedValue, m = minute.wrappedValue
                    m += 15; if m >= 60 { m = 0; h = (h + 1) % 24 }
                    hour.wrappedValue = h; minute.wrappedValue = m
                },
                onDecrement: {
                    var h = hour.wrappedValue, m = minute.wrappedValue
                    m -= 15; if m < 0 { m = 45; h = (h - 1 + 24) % 24 }
                    hour.wrappedValue = h; minute.wrappedValue = m
                }
            )
        }
    }
}
