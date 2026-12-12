import AVFoundation

enum RecorderTests {
    static func packet(_ input: AVAudioPCMBuffer, time: Double) throws -> CMSampleBuffer {
        var sample: CMSampleBuffer?
        let status = CMAudioSampleBufferCreateWithPacketDescriptions(
            allocator: kCFAllocatorDefault, dataBuffer: nil, dataReady: false, makeDataReadyCallback: nil,
            refcon: nil, formatDescription: input.format.formatDescription, sampleCount: Int(input.frameLength),
            presentationTimeStamp: CMTime(seconds: time, preferredTimescale: 48000),
            packetDescriptions: nil, sampleBufferOut: &sample)
        check(status == noErr)
        let buffer = sample!
        check(CMSampleBufferSetDataBufferFromAudioBufferList(buffer, blockBufferAllocator: nil,
            blockBufferMemoryAllocator: nil, flags: 0, bufferList: input.audioBufferList) == noErr)
        check(CMSampleBufferSetDataReady(buffer) == noErr)
        return buffer
    }

    static func run() throws {
        let folder = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: false)
        defer { try? FileManager.default.removeItem(at: folder) }
        let sink = try ConversationFile(directory: folder, stereo: true, origin: 50)
        let mic = AVAudioPCMBuffer(pcmFormat: AVAudioFormat(standardFormatWithSampleRate: 44100, channels: 1)!,
                                   frameCapacity: 4410)!
        mic.frameLength = mic.frameCapacity
        mic.floatChannelData![0].initialize(repeating: 0.25, count: 4410)
        let mac = AVAudioPCMBuffer(pcmFormat: AVAudioFormat(standardFormatWithSampleRate: 48000, channels: 2)!,
                                   frameCapacity: 4800)!
        mac.frameLength = mac.frameCapacity
        for channel in 0..<2 { mac.floatChannelData![channel].initialize(repeating: -0.5, count: 4800) }
        try sink.append(packet(mac, time: 50.9), channel: 1)
        try sink.append(packet(mic, time: 50.85), channel: 0)
        try sink.append(packet(mic, time: 52.5), channel: 0)
        check(sink.heard == [true, true])
        try sink.finish()
        try sink.finish()
        let attrs = try FileManager.default.attributesOfItem(atPath: sink.url.path)
        check(attrs[.posixPermissions] as? Int == 0o600)
        let file = try AVAudioFile(forReading: sink.url)
        check(file.processingFormat.channelCount == 2)
        check(file.processingFormat.sampleRate == 24000)
        check(abs(Int(file.length) - 62400) < 100, "file frames \(file.length) expected \(sink.frames)")
        let data = AVAudioPCMBuffer(pcmFormat: file.processingFormat, frameCapacity: AVAudioFrameCount(file.length))!
        try file.read(into: data)
        let channels = data.floatChannelData!
        check(channels[0][21000] > 0.2 && channels[1][21000] == 0, "mic alone")
        check(channels[0][22000] > 0.2 && channels[1][22000] < -0.4, "overlap")
        check(channels[0][23500] == 0 && channels[1][23500] < -0.4, "Mac alone")
        check(channels[0][45000] == 0 && channels[1][45000] == 0, "pause preserved")
        check(channels[0][61500] > 0.2, "last packet")
        let room = try ConversationFile(directory: folder, stereo: false, origin: 100)
        try room.append(packet(mic, time: 0), channel: 0, receivedAt: 100.1)
        try room.finish()
        let roomFile = try AVAudioFile(forReading: room.url)
        check(roomFile.processingFormat.channelCount == 1)
        check(abs(Int(roomFile.length) - 2400) < 100)
        check(room.url != sink.url)
        let empty = try ConversationFile(directory: folder, stereo: false, origin: 0)
        do { try empty.finish(); check(false, "empty file was saved") }
        catch is RecorderError { check(!FileManager.default.fileExists(atPath: empty.url.path)) }
        print("Recorder WAV checks passed")
    }
}
