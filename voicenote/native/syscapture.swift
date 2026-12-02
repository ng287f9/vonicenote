// vn-syscapture：用 ScreenCaptureKit 录电脑播放的声音（Teams、微信、浏览器……），写成 16 kHz 单声道 16 位小端 PCM。
// 用法：vn-syscapture <输出文件>
//   - 每收到一块音频就写进文件（别的程序可以边写边读）；定期 fsync。
//   - 收到 SIGINT / SIGTERM：停止录音，关文件，退出码 0。
//   - 出错（没有权限、没有显示器、录音被系统停止）：原因写到 stderr，退出码非 0：
//       2 = 参数或文件问题，3 = 录音启动失败 / 被系统停止，4 = 没有屏幕录制权限
// 需要给运行 VoiceNote 的程序（通常是「终端」）开“系统设置 → 隐私与安全性 → 屏幕与系统录音”。
// 编译：swiftc -O -swift-version 5 -o vn-syscapture syscapture.swift
import AVFoundation
import CoreMedia
import Dispatch
import Foundation
import ScreenCaptureKit

func fail(_ message: String, code: Int32) -> Never {
    FileHandle.standardError.write(("vn-syscapture: " + message + "\n").data(using: .utf8)!)
    exit(code)
}

final class Sink: NSObject, SCStreamOutput, SCStreamDelegate {
    let fd: Int32
    let queue = DispatchQueue(label: "vn.syscapture.write")
    var lastSync = Date()

    init(fd: Int32) { self.fd = fd }

    func stream(_ stream: SCStream, didOutputSampleBuffer sb: CMSampleBuffer, of type: SCStreamOutputType) {
        guard type == .audio, sb.isValid, let block = CMSampleBufferGetDataBuffer(sb) else { return }
        let length = CMBlockBufferGetDataLength(block)
        guard length > 0 else { return }
        // 不假设缓冲区是连续的：用 CopyDataBytes 把全部内容拷到自己的数组里（连续与否都对）
        var raw = [UInt8](repeating: 0, count: length)
        guard CMBlockBufferCopyDataBytes(block, atOffset: 0, dataLength: length, destination: &raw) == kCMBlockBufferNoErr
        else { return }
        var isFloat = true
        if let fmt = CMSampleBufferGetFormatDescription(sb),
           let asbd = CMAudioFormatDescriptionGetStreamBasicDescription(fmt)?.pointee {
            isFloat = (asbd.mFormatFlags & kAudioFormatFlagIsFloat) != 0
        }
        var out = Data()
        if isFloat {
            let count = length / MemoryLayout<Float>.size
            out.reserveCapacity(count * 2)
            raw.withUnsafeBytes { buf in
                let floats = buf.bindMemory(to: Float.self)
                for i in 0..<count {
                    let v = max(-1.0, min(1.0, floats[i])) * 32767.0
                    var s = Int16(v.rounded())
                    withUnsafeBytes(of: &s) { out.append(contentsOf: $0) }   // 小端（Apple Silicon 和 Intel 都是）
                }
            }
        } else {
            out = Data(raw)
        }
        queue.async {
            out.withUnsafeBytes { buf in
                var off = 0
                while off < buf.count {
                    let n = write(self.fd, buf.baseAddress! + off, buf.count - off)
                    if n < 0 && errno == EINTR { continue }
                    // 写不进去（磁盘满等）：不能悄悄丢掉这一块，否则后面的声音全部错位。直接报错退出，调用方会看到并保存已有的部分
                    if n <= 0 { fail("写文件失败：\(String(cString: strerror(errno)))", code: 2) }
                    off += n
                }
            }
            if Date().timeIntervalSince(self.lastSync) > 5 { fsync(self.fd); self.lastSync = Date() }
        }
    }

    func stream(_ stream: SCStream, didStopWithError error: Error) {
        finish()   // 先把已经收到的写完、落盘，再报错退出
        fail("录音被系统停止：\(error.localizedDescription)", code: 3)
    }

    func finish() { queue.sync { fsync(fd); close(fd) } }
}

let args = CommandLine.arguments
guard args.count == 2 else { fail("用法：vn-syscapture <输出文件>", code: 2) }
let fd = open(args[1], O_WRONLY | O_CREAT | O_APPEND, 0o600)   // 只追加，从不截断已有的内容
guard fd >= 0 else { fail("打不开输出文件 \(args[1])：\(String(cString: strerror(errno)))", code: 2) }

let sink = Sink(fd: fd)
var stream: SCStream?
var stopping = false

func stopAndExit() {
    if stopping { return }
    stopping = true
    guard let s = stream else { sink.finish(); exit(0) }
    s.stopCapture { _ in
        sink.finish()
        exit(0)
    }
}

var signalSources: [DispatchSourceSignal] = []   // 要一直拿着，否则信号源会被释放
for sig in [SIGINT, SIGTERM] {
    signal(sig, SIG_IGN)
    let src = DispatchSource.makeSignalSource(signal: sig, queue: .main)
    src.setEventHandler { stopAndExit() }
    src.resume()
    signalSources.append(src)
}


Task {
    do {
        // 显示器休眠（锁屏、屏保、很久没碰键盘）时，系统会报告“没有显示器”。刚唤醒时也可能要等一会儿：重试几次再放弃
        var display: SCDisplay?
        for attempt in 0..<20 {
            let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
            display = content.displays.first
            if display != nil { break }
            if attempt == 0 { FileHandle.standardError.write("vn-syscapture: 暂时没有显示器（可能在休眠），等待…\n".data(using: .utf8)!) }
            try await Task.sleep(nanoseconds: 500_000_000)
        }
        guard let display = display else {
            fail("找不到显示器：显示器可能在休眠或锁屏，系统声音录不了。请唤醒屏幕后再试（录音期间 VoiceNote 会阻止显示器休眠）", code: 3)
        }
        let filter = SCContentFilter(display: display, excludingApplications: [], exceptingWindows: [])
        let cfg = SCStreamConfiguration()
        cfg.capturesAudio = true
        cfg.sampleRate = 16000
        cfg.channelCount = 1
        cfg.excludesCurrentProcessAudio = true
        cfg.width = 2
        cfg.height = 2
        cfg.minimumFrameInterval = CMTime(value: 1, timescale: 1)   // 画面不要，尽量省资源
        let s = SCStream(filter: filter, configuration: cfg, delegate: sink)
        try s.addStreamOutput(sink, type: .audio, sampleHandlerQueue: DispatchQueue(label: "vn.syscapture.audio"))
        try await s.startCapture()
        stream = s
    } catch {
        let ns = error as NSError
        if ns.domain == "com.apple.ScreenCaptureKit.SCStreamErrorDomain" && ns.code == -3801 {
            fail("没有“屏幕与系统录音”权限：系统设置 → 隐私与安全性 → 屏幕与系统录音，打开运行 VoiceNote 的程序（通常是“终端”）", code: 4)
        }
        fail("录音启动失败：\(error.localizedDescription)（\(ns.domain) \(ns.code)）", code: 3)
    }
}

dispatchMain()
