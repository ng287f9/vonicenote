// 探测：用 ScreenCaptureKit 录系统声音 N 秒，写成 16 kHz 单声道 float32 原始数据。只读，不改任何东西。
import Foundation
import ScreenCaptureKit
import CoreMedia
import AVFoundation

final class Sink: NSObject, SCStreamOutput, SCStreamDelegate {
    let fh: FileHandle
    var frames = 0
    init(path: String) { FileManager.default.createFile(atPath: path, contents: nil); fh = FileHandle(forWritingAtPath: path)! }
    func stream(_ s: SCStream, didOutputSampleBuffer sb: CMSampleBuffer, of type: SCStreamOutputType) {
        guard type == .audio, let block = CMSampleBufferGetDataBuffer(sb) else { return }
        var len = 0; var ptr: UnsafeMutablePointer<Int8>?
        CMBlockBufferGetDataPointer(block, atOffset: 0, lengthAtOffsetOut: nil, totalLengthOut: &len, dataPointerOut: &ptr)
        if let p = ptr { fh.write(Data(bytes: p, count: len)); frames += CMSampleBufferGetNumSamples(sb) }
    }
    func stream(_ s: SCStream, didStopWithError e: Error) { FileHandle.standardError.write("停止：\(e)\n".data(using: .utf8)!) }
}

let secs = Double(CommandLine.arguments.count > 2 ? CommandLine.arguments[2] : "5") ?? 5
let out = CommandLine.arguments.count > 1 ? CommandLine.arguments[1] : "/tmp/sys.f32"
let sem = DispatchSemaphore(value: 0)
Task {
    do {
        let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
        guard let display = content.displays.first else { print("没有显示器"); exit(2) }
        let filter = SCContentFilter(display: display, excludingApplications: [], exceptingWindows: [])
        let cfg = SCStreamConfiguration()
        cfg.capturesAudio = true
        cfg.sampleRate = 16000
        cfg.channelCount = 1
        cfg.excludesCurrentProcessAudio = true
        cfg.width = 2; cfg.height = 2
        cfg.minimumFrameInterval = CMTime(value: 1, timescale: 1)
        let sink = Sink(path: out)
        let stream = SCStream(filter: filter, configuration: cfg, delegate: sink)
        try stream.addStreamOutput(sink, type: .audio, sampleHandlerQueue: DispatchQueue(label: "a"))
        try await stream.startCapture()
        print("开始录系统声音 \(secs) 秒…")
        try await Task.sleep(nanoseconds: UInt64(secs * 1e9))
        try await stream.stopCapture()
        print("完成：\(sink.frames) 帧（\(Double(sink.frames) / 16000) 秒）")
    } catch { print("失败：\(error)") ; exit(1) }
    sem.signal()
}
sem.wait()
