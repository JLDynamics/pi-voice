import AVFoundation

/// Microphone capture and playback on one engine.
/// Taps the hardware input format and mixes to mono in the PCM path.
final class AudioEngine {

    /// Record which microphone mode macOS is applying to our capture.
    ///
    /// Voice Isolation is the only thing on this Mac that separates the person
    /// at the laptop from a voice in another room: it beamforms the built-in
    /// array rather than judging loudness. No app can switch it on — Apple
    /// makes the user choose it in Control Centre — so the useful thing a
    /// build can do is say which mode was actually in force, and let a session
    /// that behaved differently be explained afterwards.
    ///
    /// It is also unverified whether the mode reaches an AVAudioEngine capture
    /// at all; the documented control is AVCaptureDevice's. If this always
    /// logs `standard` while Control Centre says otherwise, that is the answer.
    static func logMicrophoneMode() {
        let describe: (AVCaptureDevice.MicrophoneMode) -> String = { mode in
            switch mode {
            case .standard: return "standard"
            case .wideSpectrum: return "wideSpectrum"
            case .voiceIsolation: return "voiceIsolation"
            @unknown default: return "unknown(\(mode.rawValue))"
            }
        }
        let active = describe(AVCaptureDevice.activeMicrophoneMode)
        let preferred = describe(AVCaptureDevice.preferredMicrophoneMode)
        NSLog("[AudioEngine] microphone mode: active=\(active) preferred=\(preferred)")
    }

    var onBuffer: ((AVAudioPCMBuffer) -> Void)?
    var onPlaybackDrained: (() -> Void)?
    private var headphones = false
    private let playback = PlaybackTracker()

    /// Created on first `start()`, after microphone permission. `stop()` must
    /// not create it — Voice tears down before start, and constructing
    /// AVAudioEngine while TCC is `.notDetermined` raises a sheet of its own.
    private var engine: AVAudioEngine?

    @discardableResult
    private func requireEngine() -> AVAudioEngine {
        if let engine { return engine }
        let created = AVAudioEngine()
        engine = created
        NotificationCenter.default.addObserver(
            self,
            selector: #selector(handleConfigChange),
            name: .AVAudioEngineConfigurationChange,
            object: created
        )
        return created
    }
    private let player = AVAudioPlayerNode()
    private var shouldBeRunning = false
    private var tapped = false
    private var muted = false
    private(set) var voiceProcessingEnabled = false
    private var ioFormat: AVAudioFormat?
    private var watchdog: Timer?

    var playbackFormat: AVAudioFormat {
        ioFormat
            ?? AVAudioFormat(
                commonFormat: .pcmFormatFloat32,
                sampleRate: 48_000,
                channels: 1,
                interleaved: false
            )!
    }

    private var isAudioIORendering: Bool {
        engine?.outputNode.lastRenderTime?.isSampleTimeValid == true
    }

    /// The only caller of `AVAudioPlayerNode.play()`. Before the engine has rendered once it raises an
    /// uncatchable `player did not see an IO cycle` exception. Returns false when IO is not rendering yet.
    @discardableResult
    private func startPlayerIfRendering() -> Bool {
        guard isAudioIORendering else { return false }
        if !player.isPlaying { player.play() }
        return true
    }

    enum AudioError: LocalizedError, FatalStartError {
        case microphoneDenied
        case engineFailed
        case noAudioIO

        var errorDescription: String? {
            switch self {
            case .microphoneDenied: return "Microphone access is off"
            case .engineFailed: return "Couldn't start audio"
            case .noAudioIO: return AudioIOProbe.noIOMessage
            }
        }
    }

    deinit {
        watchdog?.invalidate()
        NotificationCenter.default.removeObserver(self)
    }

    @objc private func handleConfigChange(_ note: Notification) {
        guard let engine else { return }
        NSLog("[AudioEngine] config changed; isRunning=\(engine.isRunning) shouldBeRunning=\(shouldBeRunning)")
        guard shouldBeRunning else { return }
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.1) { [weak self] in
            guard let self, self.shouldBeRunning, self.engine?.isRunning == false else { return }
            self.restartEngine()
        }
    }

    private func restartEngine() {
        guard shouldBeRunning, let engine, !engine.isRunning else { return }
        playback.clear()

        wireIO(format: nil)
        engine.prepare()
        do {
            try engine.start()
            if !startPlayerIfRendering() {
                NSLog("[AudioEngine] audio IO unavailable during restart; skipping player.play")
            }
            NSLog("[AudioEngine] restarted engine after config change; running=\(engine.isRunning)")
        } catch {
            NSLog("[AudioEngine] failed to restart engine after config change: \(error.localizedDescription)")
        }
    }

    private static var permissionTask: Task<Bool, Never>?

    /// One prompt, one API. Mixing `AVCaptureDevice.requestAccess` with
    /// `AVAudioEngine.start` shows two microphone sheets after a rebuild,
    /// when TCC is `.notDetermined` again.
    static func requestMicrophoneAccess() async -> Bool {
        if let permissionTask { return await permissionTask.value }
        let task = Task { await performMicrophoneRequest() }
        permissionTask = task
        let granted = await task.value
        permissionTask = nil
        return granted
    }

    private static func performMicrophoneRequest() async -> Bool {
        if #available(macOS 14.0, *) {
            switch AVAudioApplication.shared.recordPermission {
            case .granted: return true
            case .denied: return false
            default:
                return await withCheckedContinuation { continuation in
                    AVAudioApplication.requestRecordPermission { allowed in
                        continuation.resume(returning: allowed)
                    }
                }
            }
        }
        switch AVCaptureDevice.authorizationStatus(for: .audio) {
        case .authorized: return true
        case .notDetermined: return await AVCaptureDevice.requestAccess(for: .audio)
        default: return false
        }
    }

    func start() async throws {
        guard await AudioEngine.requestMicrophoneAccess() else {
            throw AudioError.microphoneDenied
        }

        let engine = requireEngine()
        if engine.isRunning { stop() }
        playback.resetForSession()
        shouldBeRunning = true

        let input = engine.inputNode
        let mode = UserDefaults.standard.string(forKey: "voice.audioMode") ?? "automatic"
        headphones = mode == "headphones"
        let enableVPIO = mode == "automatic"
        AudioEngine.logMicrophoneMode()

        if enableVPIO {
            do {
                try input.setVoiceProcessingEnabled(true)
                voiceProcessingEnabled = true
                // Keep AEC + Apple noise suppress. AGC boosts upstairs / other-room
                // speech to near-field level and defeats any loudness gate.
                input.isVoiceProcessingAGCEnabled = false
            } catch {
                voiceProcessingEnabled = false
                try? input.setVoiceProcessingEnabled(false)
                NSLog("[AudioEngine] voice processing unavailable: \(error.localizedDescription)")
            }
        } else {
            voiceProcessingEnabled = false
            try? input.setVoiceProcessingEnabled(false)
        }

        wireIO(format: nil)
        engine.prepare()
        do {
            try engine.start()
        } catch {
            // Some input chains (e.g. this Mac's built-in mic/speakers)
            // accept the voice-processing flag but fail engine start with
            // -10875. Fall back to plain input + software ducking rather
            // than leaving the session dead.
            if voiceProcessingEnabled {
                NSLog("[AudioEngine] VPIO start failed (%@); retrying without voice processing", error.localizedDescription)
                voiceProcessingEnabled = false
                try? input.setVoiceProcessingEnabled(false)
                wireIO(format: nil)
                engine.prepare()
                do {
                    try engine.start()
                } catch {
                    NSLog("[AudioEngine] start failed: \(error.localizedDescription)")
                    shouldBeRunning = false
                    throw AudioError.engineFailed
                }
            } else {
                NSLog("[AudioEngine] start failed: \(error.localizedDescription)")
                shouldBeRunning = false
                throw AudioError.engineFailed
            }
        }

        if !voiceProcessingEnabled && !headphones {
            NSLog("[AudioEngine] speaker compatibility mode suppresses the mic during playback")
        }

        // Test seam: set via launch argument `-voice.simulateNoAudioIO YES`
        // so the verification harness can exercise this path with the lid open.
        let simulateNoIO = UserDefaults.standard.bool(forKey: "voice.simulateNoAudioIO")
        let ioWaitStart = Date()
        let seen = await AudioIOProbe.waitForFirstCycle(
            rendered: { engine.outputNode.lastRenderTime?.isSampleTimeValid == true && !simulateNoIO },
            sleep: { try? await Task.sleep(nanoseconds: UInt64($0 * 1_000_000_000)) }
        )
        if !seen {
            NSLog("[AudioEngine] no IO cycle in \(AudioIOProbe.timeout)s; audio device unavailable")
            stop()
            shouldBeRunning = false
            throw AudioError.noAudioIO
        }
        let waitMs = Int((Date().timeIntervalSince(ioWaitStart) * 1000).rounded())
        NSLog("[AudioEngine] first IO cycle after \(waitMs) ms")

        startPlayerIfRendering()
        let inFmt = engine.inputNode.inputFormat(forBus: 0)
        ioFormat = AVAudioFormat(
            commonFormat: .pcmFormatFloat32,
            sampleRate: inFmt.sampleRate > 0 ? inFmt.sampleRate : 48_000,
            channels: 1,
            interleaved: false
        ) ?? inFmt
        NSLog(
            "[AudioEngine] running rate=%.0f ch=%d vpe=%d",
            inFmt.sampleRate,
            inFmt.channelCount,
            voiceProcessingEnabled ? 1 : 0
        )
        armWatchdog()
    }

    func stop() {
        shouldBeRunning = false
        disarmWatchdog()
        guard let engine else {
            player.stop()
            playback.clear()
            ioFormat = nil
            return
        }
        if tapped {
            engine.inputNode.removeTap(onBus: 0)
            tapped = false
        }
        player.stop()
        playback.clear()
        engine.stop()
        ioFormat = nil
    }

    /// The engine can die silently (no configuration notice), leaving the tap
    /// dead while the session looks connected. Poll cheaply and restart.
    private func armWatchdog() {
        disarmWatchdog()
        watchdog = Timer.scheduledTimer(withTimeInterval: 2.0, repeats: true) { [weak self] _ in
            guard let self, self.shouldBeRunning else { return }
            if self.engine?.isRunning == false {
                NSLog("[AudioEngine] watchdog: engine stopped unexpectedly; restarting")
                self.restartEngine()
            }
        }
    }

    private func disarmWatchdog() {
        watchdog?.invalidate()
        watchdog = nil
    }

    func setMuted(_ muted: Bool) {
        self.muted = muted
    }

    var isPlaying: Bool { playback.isAudible }

    var supportsListeningCue: Bool { headphones || voiceProcessingEnabled }

    /// A short quiet cue must never trigger the first-reply microphone mute,
    /// a playback-drained callback or a change in the conversation state.
    func playListeningCue(_ buffer: AVAudioPCMBuffer) {
        guard supportsListeningCue, !muted, !isPlaying, startPlayerIfRendering() else { return }
        player.scheduleBuffer(buffer)
    }

    func play(_ buffer: AVAudioPCMBuffer) {
        startPlayerIfRendering()
        let token = playback.enqueue()
        // dataPlayedBack tracks the speakers, not merely data consumed by the engine.
        player.scheduleBuffer(buffer, completionCallbackType: .dataPlayedBack) { [weak self] _ in
            guard let self else { return }
            if self.playback.complete(token) { self.onPlaybackDrained?() }
        }
    }

    func clearPlayback() {
        // Invalidate callbacks before stop() releases old scheduled buffers.
        playback.clear()
        player.stop()
        if engine?.isRunning == true { startPlayerIfRendering() }
    }

    private func wireIO(format: AVAudioFormat?) {
        let engine = requireEngine()
        let input = engine.inputNode
        let hw = input.inputFormat(forBus: 0)
        let playFmt = format ?? AVAudioFormat(
            commonFormat: .pcmFormatFloat32,
            sampleRate: hw.sampleRate > 0 ? hw.sampleRate : 48_000,
            channels: 1,
            interleaved: false
        ) ?? hw
        if player.engine == nil {
            engine.attach(player)
        }
        engine.disconnectNodeOutput(player)
        engine.connect(player, to: engine.mainMixerNode, format: playFmt)
        // VPIO requires matching client-side capture and render formats.
        // Leaving the output at hardware stereo while tapping mono fails
        // initialization with -10875 on the built-in MacBook device pair.
        engine.disconnectNodeOutput(engine.mainMixerNode)
        engine.connect(engine.mainMixerNode, to: engine.outputNode,
                       format: voiceProcessingEnabled ? playFmt : nil)
        ioFormat = playFmt
        if tapped {
            input.removeTap(onBus: 0)
            tapped = false
        }
        // Ask the voice-processing output for mono, rather than averaging its
        // aggregate hardware channels (which diluted the processed microphone).
        let processed = input.outputFormat(forBus: 0)
        let tapFormat = voiceProcessingEnabled ? AVAudioFormat(
            commonFormat: .pcmFormatFloat32, sampleRate: processed.sampleRate,
            channels: 1, interleaved: false
        ) : nil
        input.installTap(onBus: 0, bufferSize: 1024, format: tapFormat) { [weak self] buffer, _ in
            guard let self, !self.muted else { return }
            // If hardware AEC is unavailable and audio is actively playing through speakers,
            // duck the tap buffer so speaker audio cannot loop back to the server VAD.
            if !self.headphones && self.playback.needsEchoGuard() &&
                (!self.voiceProcessingEnabled || self.playback.needsFirstReplyGuard()) {
                return
            }
            self.onBuffer?(buffer)
        }
        tapped = true
    }

}
