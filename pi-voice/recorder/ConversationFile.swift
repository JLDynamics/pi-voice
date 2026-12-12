import AVFoundation
import Foundation

struct RecorderError: LocalizedError {
    let message: String
    init(_ message: String) { self.message = message }
    var errorDescription: String? { message }
}

// Both capture callbacks use the same serial queue and host timebase. Keep
// two seconds of blocks for late packets. Silent periods stay in the file.
final class ConversationFile {
    static let rate = 24000
    let url: URL
    private let origin: Double
    private var offsets = [Double?](repeating: nil, count: 2)
    private var file: AVAudioFile?
    private let format: AVAudioFormat
    private var converters: [Int: AVAudioConverter] = [:]
    private var blocks: [Int: AVAudioPCMBuffer] = [:]
    private var written = 0
    private(set) var frames = 0
    private(set) var peaks: [Float] = [0, 0]
    private(set) var heard = [false, false]

    init(directory: URL, stereo: Bool, origin: Double? = nil) throws {
        let date = DateFormatter()
        date.locale = Locale(identifier: "en_US_POSIX")
        date.dateFormat = "yyyy-MM-dd HH.mm.ss"
        let name = "Pi Conversation \(date.string(from: Date())) \(UUID().uuidString.prefix(6)).wav"
        url = directory.appendingPathComponent(name)
        let channels: AVAudioChannelCount = stereo ? 2 : 1
        let wave = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: Double(Self.rate),
                                 channels: channels, interleaved: true)!
        let output = try AVAudioFile(forWriting: url, settings: wave.settings)
        // Desktop permission may have paused file creation. Start the clock now.
        self.origin = origin ?? CMClock.hostTimeClock.time.seconds
        file = output
        format = output.processingFormat
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: url.path)
    }

    func append(_ sample: CMSampleBuffer, channel: Int, receivedAt: Double? = nil) throws {
        guard file != nil, channel >= 0, channel < Int(format.channelCount), sample.numSamples > 0 else { return }
        guard let description = sample.formatDescription,
              let stream = CMAudioFormatDescriptionGetStreamBasicDescription(description),
              let audioFormat = AVAudioFormat(streamDescription: stream),
              let input = AVAudioPCMBuffer(pcmFormat: audioFormat,
                                           frameCapacity: AVAudioFrameCount(sample.numSamples)) else {
            throw RecorderError("Unsupported audio input. Check your sound settings.")
        }
        input.frameLength = input.frameCapacity
        let status = CMSampleBufferCopyPCMDataIntoAudioBufferList(sample, at: 0, frameCount: Int32(input.frameLength),
                                                                 into: input.mutableAudioBufferList)
        guard status == noErr else { throw RecorderError("Couldn’t read audio (\(status)).") }
        let pts = sample.presentationTimeStamp.seconds
        // Some audio devices timestamp from their own clock. Preserve the
        // packet spacing while anchoring that clock to its first delivery.
        if offsets[channel] == nil, let receivedAt {
            let estimatedStart = receivedAt - Double(input.frameLength) / audioFormat.sampleRate
            offsets[channel] = abs(estimatedStart - pts) > 2 ? estimatedStart - pts : 0
        }
        try append(input, at: pts + (offsets[channel] ?? 0), channel: channel)
    }

    private func append(_ input: AVAudioPCMBuffer, at timestamp: Double, channel: Int) throws {
        let rate = Self.rate
        guard timestamp.isFinite, abs(timestamp - origin - Double(frames) / Double(rate)) < 30 else {
            throw RecorderError("Audio timing changed. Start another recording.")
        }
        if converters[channel]?.inputFormat != input.format {
            let mono = AVAudioFormat(standardFormatWithSampleRate: Double(rate), channels: 1)!
            converters[channel] = AVAudioConverter(from: input.format, to: mono)
            converters[channel]?.downmix = true
            converters[channel]?.primeMethod = .none
        }
        let capacity = (Double(input.frameLength) * Double(rate) / input.format.sampleRate).rounded(.up)
        guard let converter = converters[channel],
              let mono = AVAudioPCMBuffer(pcmFormat: converter.outputFormat, frameCapacity: AVAudioFrameCount(capacity))
        else { throw RecorderError("This audio format can’t be recorded.") }
        var sent = false
        var error: NSError?
        let status = converter.convert(to: mono, error: &error) { _, state in
            if sent { state.pointee = .noDataNow; return nil }
            sent = true
            state.pointee = .haveData
            return input
        }
        if let error { throw error }
        guard status != .error, let samples = mono.floatChannelData?[0] else {
            throw RecorderError("Couldn’t convert the incoming audio.")
        }
        let start = Int(((timestamp - origin) * Double(rate)).rounded())
        let length = Int(mono.frameLength)
        var index = max(0, written - start)
        while index < length {
            let offset = start + index
            let key = offset / rate
            let position = offset % rate
            let count = min(length - index, rate - position)
            let buffer = try block(key)
            buffer.floatChannelData![channel].advanced(by: position).update(from: samples + index, count: count)
            for i in index..<(index + count) { peaks[channel] = max(peaks[channel], abs(samples[i])) }
            index += count
            frames = max(frames, start + index)
        }
        if peaks[channel] > 0.003 { heard[channel] = true }
        while frames - written >= 2 * rate { try flush(rate) }
    }

    private func block(_ key: Int) throws -> AVAudioPCMBuffer {
        if let buffer = blocks[key] { return buffer }
        guard let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(Self.rate))
        else { throw RecorderError("Not enough memory to record audio.") }
        buffer.frameLength = buffer.frameCapacity
        for c in 0..<Int(format.channelCount) {
            buffer.floatChannelData![c].initialize(repeating: 0, count: Self.rate)
        }
        blocks[key] = buffer
        return buffer
    }

    private func flush(_ count: Int) throws {
        let key = written / Self.rate
        let buffer = try block(key)
        buffer.frameLength = AVAudioFrameCount(count)
        try file?.write(from: buffer)
        blocks[key] = nil
        written += count
    }

    func meters() -> [Float] {
        defer { peaks = [0, 0] }
        return peaks
    }

    func finish() throws {
        guard file != nil else { return }
        defer {
            if #available(macOS 15, *) { file?.close() }
            file = nil
        }
        while written < frames { try flush(min(Self.rate, frames - written)) }
        if frames == 0 {
            file = nil
            try FileManager.default.removeItem(at: url)
            throw RecorderError("No audio arrived. Check your input device and try again.")
        }
    }
}
