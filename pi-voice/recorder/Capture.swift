import AVFoundation
import ScreenCaptureKit

enum Source: String, CaseIterable {
    case chat = "ChatGPT app"
    case mac = "All Mac audio"
    case room = "Microphone only"

    var hint: String {
        switch self {
        case .chat: return "Open the ChatGPT app first. Headphones help keep the two voices separate."
        case .mac: return "For ChatGPT in a browser. Other apps and notifications can be heard too."
        case .room: return "For ChatGPT on another device. Use its speaker near your Mac, without headphones."
        }
    }
}

struct Snapshot {
    var levels: [Float] = [0, 0]
    var heard = [false, false]
    var duration: Double = 0
    var error: String?
}

// Only audio outputs are registered. The microphone and Mac audio arrive
// independently and share a serial writer, separate from the UI thread.
final class Capture: NSObject, AVCaptureAudioDataOutputSampleBufferDelegate, SCStreamOutput, SCStreamDelegate {
    private let queue = DispatchQueue(label: "pi.recorder.audio")
    private let mic = AVCaptureSession()
    private var stream: SCStream?
    private var file: ConversationFile?
    private var failure: String?

    func start(_ source: Source) async throws {
        guard await AVCaptureDevice.requestAccess(for: .audio) else {
            throw RecorderError("Allow Pi Conversation Recorder in System Settings → Privacy & Security → Microphone.")
        }
        if source != .room {
            let content: SCShareableContent
            do {
                content = try await SCShareableContent.excludingDesktopWindows(true, onScreenWindowsOnly: false)
            } catch {
                throw RecorderError("Allow Screen & System Audio Recording in Privacy & Security, then reopen the recorder. You can also use Microphone only with speakers.")
            }
            guard let display = content.displays.first else { throw RecorderError("No active Mac display found.") }
            let filter: SCContentFilter
            if source == .chat {
                let apps = content.applications.filter {
                    $0.applicationName == "ChatGPT" || $0.bundleIdentifier == "com.openai.chat"
                }
                guard !apps.isEmpty else {
                    throw RecorderError("Open ChatGPT first. For a web browser, choose All Mac audio.")
                }
                filter = SCContentFilter(display: display, including: apps, exceptingWindows: [])
            } else {
                filter = SCContentFilter(display: display, excludingWindows: [])
            }
            let config = SCStreamConfiguration()
            config.capturesAudio = true
            config.excludesCurrentProcessAudio = true
            config.sampleRate = 48000
            config.channelCount = 2
            let output = SCStream(filter: filter, configuration: config, delegate: self)
            try output.addStreamOutput(self, type: .audio, sampleHandlerQueue: queue)
            try await output.startCapture()
            stream = output
        }
        guard let device = AVCaptureDevice.default(for: .audio) else { throw RecorderError("No microphone found.") }
        let input = try AVCaptureDeviceInput(device: device)
        let output = AVCaptureAudioDataOutput()
        guard mic.canAddInput(input) else { throw RecorderError("Microphone unavailable.") }
        mic.addInput(input)
        guard mic.canAddOutput(output) else { throw RecorderError("Couldn’t open the microphone output.") }
        mic.addOutput(output)
        output.setSampleBufferDelegate(self, queue: queue)
        mic.startRunning()
        guard mic.isRunning else { throw RecorderError("The microphone didn’t start. Check Sound settings.") }
        let desktop = try FileManager.default.url(for: .desktopDirectory, in: .userDomainMask, appropriateFor: nil, create: true)
        let writer = try ConversationFile(directory: desktop, stereo: source != .room)
        queue.sync { file = writer }
    }

    func captureOutput(_ output: AVCaptureOutput, didOutput sampleBuffer: CMSampleBuffer, from connection: AVCaptureConnection) {
        accept(sampleBuffer, channel: 0)
    }

    func stream(_ stream: SCStream, didOutputSampleBuffer sampleBuffer: CMSampleBuffer, of type: SCStreamOutputType) {
        if type == .audio { accept(sampleBuffer, channel: 1) }
    }

    func stream(_ stream: SCStream, didStopWithError error: Error) {
        queue.async { self.failure = error.localizedDescription }
    }

    private func accept(_ sample: CMSampleBuffer, channel: Int) {
        guard failure == nil else { return }
        do { try file?.append(sample, channel: channel, receivedAt: CMClock.hostTimeClock.time.seconds) }
        catch { failure = error.localizedDescription }
    }

    func snapshot() -> Snapshot {
        queue.sync {
            guard let file else { return Snapshot(error: failure) }
            return Snapshot(levels: file.meters(), heard: file.heard,
                            duration: Double(file.frames) / Double(ConversationFile.rate), error: failure)
        }
    }

    func stop() async throws -> URL? {
        if mic.isRunning { mic.stopRunning() }
        if let stream { try? await stream.stopCapture() }
        stream = nil
        return try queue.sync {
            guard let file else { return nil }
            try file.finish()
            return file.url
        }
    }
}
