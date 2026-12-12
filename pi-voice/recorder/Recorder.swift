import SwiftUI

@main
struct RecorderApp: App {
    @NSApplicationDelegateAdaptor(RecorderDelegate.self) private var delegate

    init() { umask(0o077) }

    var body: some Scene {
        Window("Pi Conversation Recorder", id: "recorder") {
            RecorderView(model: delegate.model)
                .onAppear { NSApp.activate(ignoringOtherApps: true) }
        }
        .windowResizability(.contentSize)
        .windowStyle(.hiddenTitleBar)
    }
}

@MainActor
final class RecorderDelegate: NSObject, NSApplicationDelegate {
    let model = RecorderModel()
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }
    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        guard model.busy else { return .terminateNow }
        model.closing = true
        if model.phase == .recording { model.stop() }
        return .terminateLater
    }
}

@MainActor
final class RecorderModel: ObservableObject {
    enum Phase { case ready, starting, recording, saving, saved, error }
    @Published var phase: Phase = .ready
    @Published var source: Source = .chat
    @Published var sample = Snapshot()
    @Published var message: String?
    @Published var saved: URL?
    var closing = false
    private var capture: Capture?
    var busy: Bool { [.starting, .recording, .saving].contains(phase) }

    func start() {
        guard !busy else { return }
        phase = .starting
        message = nil
        saved = nil
        sample = Snapshot()
        let current = Capture()
        capture = current
        Task {
            do {
                try await current.start(source)
                phase = .recording
                if closing { stop(); return }
                let began = Date()
                while phase == .recording && capture === current {
                    sample = current.snapshot()
                    if let error = sample.error {
                        stop(warning: error)
                        return
                    }
                    if Date().timeIntervalSince(began) - sample.duration > 5 {
                        stop(warning: "The audio device stopped sending samples. Check your sound settings.")
                        return
                    }
                    try await Task.sleep(for: .milliseconds(80))
                }
            } catch {
                _ = try? await current.stop()
                finish(error.localizedDescription)
            }
        }
    }

    func stop(warning: String? = nil) {
        guard phase == .recording, let capture else { return }
        phase = .saving
        Task {
            do {
                saved = try await capture.stop()
                sample = capture.snapshot()
                finish(warning ?? sample.error)
            } catch { finish(error.localizedDescription) }
        }
    }

    private func finish(_ warning: String?) {
        capture = nil
        phase = saved == nil ? .error : .saved
        message = warning
        if closing { NSApp.reply(toApplicationShouldTerminate: true) }
    }
}

struct RecorderView: View {
    @ObservedObject var model: RecorderModel
    private let violet = Color(red: 0.36, green: 0.26, blue: 0.89)
    private var active: Bool { model.phase == .recording }
    private var elapsed: String {
        let seconds = Int(model.sample.duration)
        return String(format: "%02d:%02d", seconds / 60, seconds % 60)
    }
    private var status: String {
        switch model.phase {
        case .ready: "Ready to record"
        case .starting: "Checking access…"
        case .recording: "Recording"
        case .saving: "Saving…"
        case .saved: "Saved to Desktop"
        case .error: "Recording stopped"
        }
    }
    private var label: String {
        switch model.phase {
        case .starting: "Starting…"
        case .recording: "Stop & Save"
        case .saving: "Saving…"
        case .saved: "Record another"
        case .error: "Try again"
        case .ready: "Start recording"
        }
    }
    private var note: String {
        if let message = model.message { return message }
        if model.phase == .starting { return "Allow microphone access and, for Mac audio, screen and system audio access." }
        if model.phase == .saved {
            if !model.sample.heard[0] { return "Very little microphone sound was detected. Check the file before continuing." }
            if model.source != .room && !model.sample.heard[1] { return "No clear Mac audio detected. Try All Mac audio or use speakers with Microphone only." }
            return "Tell Codex “recording saved” to review the conversation together."
        }
        if active {
            if model.sample.duration > 15 && !model.sample.heard[0] { return "Your mic is quiet. Check your Mac’s input device." }
            if model.sample.duration > 15 && model.source != .room && !model.sample.heard[1] {
                return "No Mac audio yet. If ChatGPT is speaking, check the source you selected."
            }
            return "Talk naturally. Take your usual pauses and let ChatGPT respond."
        }
        return model.source.hint
    }

    private func meter(_ name: String, icon: String, index: Int, tint: Color) -> some View {
        let level = active ? min(1, pow(Double(model.sample.levels[index]), 0.36)) : 0
        return HStack(spacing: 12) {
            Image(systemName: icon).frame(width: 18).foregroundStyle(tint)
            Text(name).fontWeight(.medium).frame(width: 105, alignment: .leading)
            HStack(spacing: 3) {
                ForEach(0..<32, id: \.self) { bar in
                    Capsule().fill(Double(bar) < level * 32 ? tint : .secondary.opacity(0.15))
                        .frame(maxWidth: .infinity).frame(height: 18)
                }
            }
            Image(systemName: model.sample.heard[index] ? "checkmark.circle.fill" : "circle")
                .foregroundStyle(model.sample.heard[index] ? .green : Color.secondary.opacity(0.4))
        }.accessibilityElement(children: .ignore).accessibilityLabel(name)
            .accessibilityValue(model.sample.heard[index] ? "Sound detected" : "No sound yet")
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 20) {
            HStack(spacing: 14) {
                Image(systemName: "waveform.and.mic").font(.system(size: 24, weight: .semibold))
                    .foregroundStyle(.white).frame(width: 50, height: 50)
                    .background(violet.gradient, in: RoundedRectangle(cornerRadius: 15))
                VStack(alignment: .leading, spacing: 3) {
                    Text("Conversation recorder").font(.system(size: 23, weight: .bold))
                    Text("Capture a few minutes of natural conversation.").foregroundStyle(.secondary)
                }
            }
            if let saved = model.saved {
                Button { NSWorkspace.shared.activateFileViewerSelecting([saved]) } label: {
                    Label(saved.lastPathComponent, systemImage: "folder.fill")
                }.buttonStyle(.link)
            } else {
                Picker("Audio source", selection: $model.source) {
                    ForEach(Source.allCases, id: \.self) { option in Text(option == .room ? option.rawValue : "Mic + " + option.rawValue).tag(option) }
                }.disabled(model.busy)
            }
            VStack(spacing: 16) {
                HStack {
                    Circle().fill(active ? .red : model.phase == .saved ? .green : .secondary).frame(width: 9, height: 9)
                    Text(status).fontWeight(.semibold)
                    Spacer()
                    Text(elapsed).font(.system(size: 32, weight: .medium, design: .rounded)).monospacedDigit()
                }
                Divider()
                meter(model.source == .room ? "Room mic" : "Your mic", icon: "mic.fill", index: 0, tint: .purple)
                if model.source != .room {
                    meter(model.source == .chat ? "ChatGPT" : "Mac audio", icon: "speaker.wave.2.fill", index: 1, tint: .teal)
                }
            }.padding(20).background(.background, in: RoundedRectangle(cornerRadius: 17))
                .overlay(RoundedRectangle(cornerRadius: 17).stroke(.primary.opacity(0.09)))
            Text(note).font(.system(size: 14)).lineSpacing(3).fixedSize(horizontal: false, vertical: true)
                .foregroundStyle(model.message == nil ? Color.primary : .orange)
                .frame(minHeight: 38, alignment: .topLeading)
            HStack {
                if let saved = model.saved {
                    Button("Play recording") { NSWorkspace.shared.open(saved) }
                    Button("Show in Finder") { NSWorkspace.shared.activateFileViewerSelecting([saved]) }
                } else {
                    VStack(alignment: .leading, spacing: 4) {
                        Label("Desktop · WAV audio", systemImage: "folder").fontWeight(.medium)
                        Text("No video or automatic upload").foregroundStyle(.secondary)
                    }.font(.system(size: 12))
                }
                Spacer()
                Button {
                    if active { model.stop() }
                    else if model.phase == .saved { model.sample = Snapshot(); model.saved = nil; model.phase = .ready; model.message = nil }
                    else { model.start() }
                } label: {
                    Label(label, systemImage: active ? "stop.fill" : "record.circle")
                        .font(.system(size: 15, weight: .semibold)).foregroundStyle(.white)
                        .frame(width: 185, height: 44)
                        .background(active ? Color(red: 0.8, green: 0.13, blue: 0.19) : violet, in: RoundedRectangle(cornerRadius: 12))
                        .contentShape(Rectangle())
                }.buttonStyle(.plain).disabled(model.busy && !active)
            }
        }.padding(.horizontal, 28).padding(.top, 34).padding(.bottom, 25)
            .frame(width: 555).background(violet.opacity(0.045))
    }
}
