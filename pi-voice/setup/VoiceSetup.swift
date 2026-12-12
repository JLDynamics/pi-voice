import SwiftUI

@main
struct PiVoiceSetup: App {
    var body: some Scene {
        Window("Pi Voice Setup", id: "setup") {
            SetupView()
                .onAppear { NSApp.activate(ignoringOtherApps: true) }
        }
        .windowResizability(.contentSize)
        .windowStyle(.hiddenTitleBar)
    }
}

@MainActor
final class SetupModel: ObservableObject {
    @Published var update = EnrollmentUpdate(state: .idle)
    private var worker: Process?
    private var control: FileHandle?

    func start() {
        discard()
        let root = Bundle.main.bundleURL.deletingLastPathComponent()
            .deletingLastPathComponent().deletingLastPathComponent()
        let process = Process()
        let input = Pipe()
        let output = Pipe()
        process.currentDirectoryURL = root
        process.executableURL = URL(fileURLWithPath: "/bin/bash")
        process.arguments = ["-c", """
            set -e
            export CHATBOT_ENV="${CHATBOT_ENV:-$HOME/.config/chatbot/env}"
            if [[ -f "$CHATBOT_ENV" ]]; then source "$CHATBOT_ENV"; fi
            exec .venv/bin/python scripts/enroll-voice-gui.py \(EnrollmentUpdate.workerFlag)
            """]
        process.standardInput = input
        process.standardOutput = output
        update = EnrollmentUpdate(state: .starting)
        do {
            try process.run()
        } catch {
            fail("Couldn’t open the recorder. Rebuild Pi Voice Setup in your project.")
            return
        }
        worker = process
        control = input.fileHandleForWriting
        Task {
            do {
                for try await line in output.fileHandleForReading.bytes.lines {
                    guard worker === process else { return }
                    update = try JSONDecoder().decode(EnrollmentUpdate.self, from: Data(line.utf8))
                }
            } catch {
                if worker === process { fail("Lost the connection to the recorder. Try recording again.") }
            }
            guard worker === process else { return }
            if update.state != .saved && update.state != .error {
                fail("Recorder stopped. Check the project's Python environment and microphone access.")
            }
            worker = nil
            control = nil
        }
    }

    func save() {
        guard update.state == .ready, let control else { return }
        update = EnrollmentUpdate(state: .saving)
        do { try control.write(contentsOf: Data(EnrollmentUpdate.saveLine.utf8)) }
        catch { fail("Couldn’t save your profile. Please try again.") }
    }

    func discard() {
        try? control?.close()
        control = nil
        worker = nil
        update = EnrollmentUpdate(state: .idle)
    }

    private func fail(_ message: String) {
        discard()
        update = EnrollmentUpdate(state: .error, message: message)
    }
}

struct SetupView: View {
    @StateObject private var model = SetupModel()
    @Environment(\.colorScheme) var scheme
    private var phase: EnrollmentUpdate.Phase { model.update.state }
    private let violet = Color(red: 0.36, green: 0.26, blue: 0.89)
    private var accent: Color { scheme == .dark ? Color(red: 0.7, green: 0.65, blue: 1) : violet }
    private var complete: Bool { [.ready, .saving, .saved].contains(phase) }
    private var active: Bool { [.starting, .recording].contains(phase) }
    private var title: String {
        switch phase {
        case .starting: "Getting the microphone ready…"
        case .recording: "Recording"
        case .ready: "Sample ready · Microphone off"
        case .saving: "Saving on this Mac…"
        case .saved: "Voice profile saved"
        case .error: "Setup needs attention"
        case .idle: "Microphone off"
        }
    }
    private var note: String {
        switch phase {
        case .idle: "Recording stops after 20 seconds of clear speech. Pauses don’t count."
        case .starting: "Allow microphone access if prompted. Wait for Recording before you read."
        case .recording: "Keep reading until the bar fills. Repeat a paragraph if you need more time."
        case .ready: "Save to replace your previous profile and enable voice filtering in Pi."
        case .saving: "Updating your voice profile…"
        case .saved: "Filtering is on. Start your next conversation with /voice in Pi."
        case .error: model.update.message ?? "Please try again."
        }
    }
    private var button: (String, String) {
        switch phase {
        case .ready: ("Save voice profile", "checkmark")
        case .saved: ("Done", "checkmark")
        case .saving: ("Saving…", "hourglass")
        case .error: ("Try again", "arrow.clockwise")
        case .recording, .starting: ("Cancel recording", "xmark")
        case .idle: ("Start recording", "mic.fill")
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 22) {
            HStack(spacing: 15) {
                Image(systemName: "waveform")
                    .font(.system(size: 25, weight: .semibold)).foregroundStyle(.white)
                    .frame(width: 52, height: 52)
                    .background(LinearGradient(colors: [violet, .indigo], startPoint: .topLeading, endPoint: .bottomTrailing),
                                in: RoundedRectangle(cornerRadius: 15))
                VStack(alignment: .leading, spacing: 4) {
                    Text("Set up your voice").font(.system(size: 26, weight: .bold))
                    Text("Find a quiet spot and speak at your usual distance from the mic.")
                        .font(.system(size: 14)).foregroundStyle(.secondary)
                }
            }
            VStack(alignment: .leading, spacing: 16) {
                HStack {
                    Label("Read aloud", systemImage: "text.quote").foregroundStyle(accent).fontWeight(.semibold)
                    Spacer()
                    Text("About 40 seconds").foregroundStyle(.secondary)
                }
                Group {
                    Text("This morning, I opened the kitchen window and heard a few birds in the trees. The air was cool, so I made a cup of coffee and sat down to plan my day.")
                    Text("What’s the weather going to be like this afternoon? If the sky stays clear, I’d like to take a walk by the river. Maybe I’ll bring my camera this time.")
                    Text("Before I go, remind me to pick up some fresh bread, call a friend, and check what time the train leaves tomorrow.")
                }
                .font(.system(size: 18)).lineSpacing(5).fixedSize(horizontal: false, vertical: true)
            }
            .padding(22)
            .background(.background, in: RoundedRectangle(cornerRadius: 18))
            .overlay(RoundedRectangle(cornerRadius: 18).stroke(.primary.opacity(0.08)))
            VStack(alignment: .leading, spacing: 10) {
                let target = Int(model.update.target ?? 20)
                let seconds = complete ? target : Int(model.update.seconds ?? 0)
                HStack(spacing: 8) {
                    Circle().fill(complete ? .green : (phase == .recording || phase == .error ? .red : .secondary)).frame(width: 9)
                    Text(title).font(.system(size: 14, weight: .semibold))
                    if phase == .recording {
                        HStack(spacing: 2) {
                            ForEach(0..<10, id: \.self) { i in
                                Capsule().fill(Double(i) < sqrt(model.update.level ?? 0) * 16 ? accent : .secondary.opacity(0.2))
                                    .frame(width: 3, height: 12)
                            }
                        }.accessibilityLabel("Microphone level")
                    }
                    Spacer()
                    Text("\(seconds) / \(target) sec").monospacedDigit().foregroundStyle(.secondary)
                }
                ProgressView(value: complete ? Double(target) : model.update.seconds ?? 0, total: Double(target))
                    .tint(complete ? .green : accent)
                Text(note).foregroundStyle(phase == .error ? .red : .secondary)
                    .fixedSize(horizontal: false, vertical: true).frame(minHeight: 32, alignment: .topLeading)
            }.padding(.horizontal, 3)
            HStack {
                if phase == .ready {
                    Button("Discard and retry") { model.discard() }.buttonStyle(.link)
                } else {
                    Label("Only your voice profile is saved on this Mac.", systemImage: "lock.fill")
                        .font(.system(size: 12)).foregroundStyle(.secondary)
                }
                Spacer()
                Button {
                    switch phase {
                    case .ready: model.save()
                    case .saved: NSApp.terminate(nil)
                    case .starting, .recording: model.discard()
                    default: model.start()
                    }
                } label: {
                    Label(button.0, systemImage: button.1)
                        .font(.system(size: 15, weight: .semibold))
                        .frame(width: 185, height: 44)
                        .foregroundStyle(active ? Color.primary : .white)
                        .background(active ? Color.secondary.opacity(0.15) : violet, in: RoundedRectangle(cornerRadius: 12))
                        .contentShape(Rectangle())
                }.buttonStyle(.plain).disabled(phase == .saving)
            }
        }
        .padding(.horizontal, 30).padding(.top, 36).padding(.bottom, 26)
        .frame(width: 650)
        .background(violet.opacity(scheme == .dark ? 0.08 : 0.035))
        .onDisappear { model.discard(); NSApp.terminate(nil) }
    }
}
