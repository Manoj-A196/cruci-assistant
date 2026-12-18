import Foundation
import AVFoundation

/// Keep the microphone's fractional sampling position across hardware buffers.
private final class Downsampler {
    var phase = 0.0
    var total: Float = 0
    var count = 0
    var pcm = [Int16]()
    func process(_ buffer: AVAudioPCMBuffer, send: (Data) -> Void) {
        guard let samples = buffer.floatChannelData?[0] else { return }
        for i in 0..<Int(buffer.frameLength) {
            total += samples[i]
            count += 1
            phase += 16000
            if phase >= buffer.format.sampleRate {
                let value = min(1, max(-1, total / Float(count)))
                pcm.append(Int16(value * 32767).littleEndian)
                phase -= buffer.format.sampleRate
                total = 0
                count = 0
            }
            if pcm.count == 640 {
                send(pcm.withUnsafeBytes { Data($0) })
                pcm.removeAll(keepingCapacity:true)
            }
        }
    }
}

final class Voice {
    private var engine: AVAudioEngine?
    private let player = AVAudioPlayerNode()
    private let format = AVAudioFormat(standardFormatWithSampleRate:24000, channels:1)!
    private var queued: [Data] = []
    var muted = false
    var transmit: ((Data) -> Void)?

    static func configure() throws {
        let session = AVAudioSession.sharedInstance()
        try session.setCategory(.playAndRecord, mode:.voiceChat, options:[.allowBluetooth,.defaultToSpeaker])
        try session.setPreferredIOBufferDuration(0.02)
    }

    func activate() throws {
        guard engine == nil else { return }
        let audio = AVAudioEngine()
        let input = audio.inputNode
        try input.setVoiceProcessingEnabled(true)
        let mic = input.outputFormat(forBus:0)
        guard mic.sampleRate >= 16000, mic.channelCount > 0 else {
            throw Cloud.Failure("Microphone unavailable. Check your audio route.")
        }
        audio.attach(player)
        audio.connect(player, to:audio.mainMixerNode, format:format)
        let converter = Downsampler()
        input.installTap(onBus:0, bufferSize:1024, format:mic) { [weak self] buffer, _ in
            converter.process(buffer) { data in
                DispatchQueue.main.async { [weak self] in
                    guard let self, self.engine != nil, !self.muted else { return }
                    self.transmit?(data)
                }
            }
        }
        engine = audio
        try audio.start()
        player.play()
        let backlog = queued
        queued.removeAll()
        for chunk in backlog { play(chunk) }
    }

    func play(_ data: Data) {
        guard data.count > 1, data.count % 2 == 0 else { return }
        guard engine != nil else {
            if queued.count < 120 { queued.append(data) }
            return
        }
        let n = data.count / 2
        guard let buffer = AVAudioPCMBuffer(pcmFormat:format, frameCapacity:AVAudioFrameCount(n)),
              let ch = buffer.floatChannelData?[0] else { return }
        buffer.frameLength = AVAudioFrameCount(n)
        data.withUnsafeBytes { (raw: UnsafeRawBufferPointer) in
            for i in 0..<n {
                let v = raw.loadUnaligned(fromByteOffset:i*2, as:Int16.self)
                ch[i] = Float(Int16(littleEndian:v)) / 32768
            }
        }
        player.scheduleBuffer(buffer)
    }

    func interrupt() {
        queued.removeAll()
        if engine != nil { player.stop(); player.play() }
    }

    func stop() {
        queued.removeAll()
        guard let engine else { return }
        engine.inputNode.removeTap(onBus:0)
        player.stop()
        engine.stop()
        engine.detach(player)
        self.engine = nil
    }
}
