#!/usr/bin/env python3
"""
CarWithin 1.0.8 补丁：修复「打开『读取并显示 BMS』后投屏几分钟断开」。

用法（在源码仓库根目录执行）：
    python3 patch_repo.py .

做了什么：
  1) 全部 7 处 CIContext 去掉 .useSoftwareRenderer（改用 GPU 渲染）；
  2) 用带缓冲复用 + 落位缓存的版本替换 App/InstrumentVideoCanvas.swift；
  3) 打印改动统计，便于在 CI 日志里确认补丁生效。
"""
import pathlib
import sys

ROOT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".")
APP = ROOT / "App"

CANVAS_SWIFT = r'''import CoreImage
import CoreVideo
import Foundation
import ImageIO

/// Shared canvas for Ninebot JPEG and Ninebot/ZEEHO H.264 outputs. Used only on the output queue.
///
/// PATCH(1.0.8)：修复「打开 BMS 卡片后投屏几分钟断开」。
/// 原实现强制软件渲染器（software renderer）：只要 BMS 卡片可见，
/// 每一帧都要在 CPU 上做全幅缩放 + 合成（AE4i Pro+ 为 2048×968@30fps ≈ 60M 像素/秒），
/// 远超 iPhone 12 mini 的 CPU 预算 → 发热降频 → 帧率跌到仪表超时 → 断开。
/// 改动：
///   1) 改用 GPU(Metal) CoreImage 渲染；
///   2) 输出像素缓冲按尺寸复用，不再每帧 CVPixelBufferCreate；
///   3) 卡片落位矩形按 (bounds, 卡片尺寸) 缓存。
final class InstrumentVideoCanvas {
    private var bmsOverlay: CIImage?
    private var bmsConfiguration = ANTBMSCardConfiguration()
    private lazy var compositor = CIContext(options: [.cacheIntermediates: false])
    private var cachedJPEG: Data?
    private var cachedBounds: CGRect?

    private var reusableBuffer: CVPixelBuffer?
    private var reusableWidth = 0
    private var reusableHeight = 0

    private var cachedOverlayFrame: CGRect?
    private var cachedOverlayExtent: CGSize = .zero
    private var cachedOverlayBounds: CGRect = .zero

    func setBMSOverlay(_ image: CGImage?, configuration: ANTBMSCardConfiguration) {
        bmsOverlay = image.map { CIImage(cgImage: $0) }
        bmsConfiguration = configuration
        cachedJPEG = nil
        cachedOverlayFrame = nil
    }

    func jpeg(_ image: CVPixelBuffer, in bounds: CGRect, refresh: Bool) -> Data? {
        if refresh || cachedJPEG == nil || cachedBounds != bounds {
            cachedJPEG = compositor.jpegRepresentation(of: fittedCanvas(image, in: bounds),
                colorSpace: CGColorSpaceCreateDeviceRGB(),
                options: [kCGImageDestinationLossyCompressionQuality as CIImageRepresentationOption: 0.8])
            cachedBounds = bounds
        }
        return cachedJPEG
    }

    private enum CanvasError: LocalizedError {
        case allocation(CVReturn)
        var errorDescription: String? {
            switch self { case .allocation(let status): "无法分配仪表缩放画面（\(status)）" }
        }
    }

    private func buffer(width: Int, height: Int) throws -> CVPixelBuffer {
        if let reusableBuffer, reusableWidth == width, reusableHeight == height { return reusableBuffer }
        var buffer: CVPixelBuffer?
        let status = CVPixelBufferCreate(kCFAllocatorDefault, width, height, kCVPixelFormatType_32BGRA,
                                         [kCVPixelBufferIOSurfacePropertiesKey: [:]] as CFDictionary, &buffer)
        guard status == kCVReturnSuccess, let buffer else { throw CanvasError.allocation(status) }
        reusableBuffer = buffer
        reusableWidth = width
        reusableHeight = height
        return buffer
    }

    func fittedImage(_ image: CVPixelBuffer, width: Int, height: Int) throws -> CVPixelBuffer {
        if bmsOverlay == nil, CVPixelBufferGetWidth(image) == width, CVPixelBufferGetHeight(image) == height { return image }
        let buffer = try buffer(width: width, height: height)
        let bounds = CGRect(x: 0, y: 0, width: width, height: height)
        compositor.render(fittedCanvas(image, in: bounds), to: buffer, bounds: bounds, colorSpace: CGColorSpaceCreateDeviceRGB())
        return buffer
    }

    func fittedCanvas(_ image: CVPixelBuffer, in bounds: CGRect) -> CIImage {
        let source = CIImage(cvPixelBuffer: image)
        let scale = min(bounds.width / source.extent.width, bounds.height / source.extent.height)
        let scaled = source.transformed(by: CGAffineTransform(scaleX: scale, y: scale))
        let positioned = scaled.transformed(by: CGAffineTransform(
            translationX: (bounds.width - scaled.extent.width) / 2,
            y: (bounds.height - scaled.extent.height) / 2))
        let canvas = positioned.composited(over: CIImage(color: .black)).cropped(to: bounds)
        guard let bmsOverlay else { return canvas }
        let frame: CGRect
        if let cachedOverlayFrame, cachedOverlayExtent == bmsOverlay.extent.size, cachedOverlayBounds == bounds {
            frame = cachedOverlayFrame
        } else {
            frame = bmsConfiguration.overlayFrame(in: bounds, imageSize: bmsOverlay.extent.size)
            cachedOverlayFrame = frame
            cachedOverlayExtent = bmsOverlay.extent.size
            cachedOverlayBounds = bounds
        }
        return BMSVideoCompositor.composite(bmsOverlay, over: canvas, frame: frame, in: bounds)
    }
}

/// Core Image uses bottom-left coordinates; the shared configuration returns a top-left frame.
enum BMSVideoCompositor {
    static func composite(_ overlay: CIImage?, configuration: ANTBMSCardConfiguration,
                          over canvas: CIImage, in bounds: CGRect) -> CIImage {
        guard let overlay else { return canvas }
        let frame = configuration.overlayFrame(in: bounds, imageSize: overlay.extent.size)
        return composite(overlay, over: canvas, frame: frame, in: bounds)
    }

    static func composite(_ overlay: CIImage, over canvas: CIImage, frame: CGRect, in bounds: CGRect) -> CIImage {
        guard frame.width > 0, frame.height > 0 else { return canvas }
        let normalized = overlay.transformed(by: CGAffineTransform(translationX: -overlay.extent.minX, y: -overlay.extent.minY))
        let scaled = normalized.transformed(by: CGAffineTransform(scaleX: frame.width / overlay.extent.width,
                                                                  y: frame.height / overlay.extent.height))
        let positioned = scaled.transformed(by: CGAffineTransform(translationX: frame.minX,
            y: bounds.maxY - (frame.maxY - bounds.minY)))
        return positioned.composited(over: canvas).cropped(to: bounds)
    }
}
'''

SOFTWARE_PATTERNS = [
    "CIContext(options: [.useSoftwareRenderer: true, .cacheIntermediates: false])",
    "CIContext(options: [.cacheIntermediates: false, .useSoftwareRenderer: true])",
]
GPU_REPLACEMENT = "CIContext(options: [.cacheIntermediates: false])"

# ---- 补丁二：投屏启动（含 1.0.9 的「检测到仪表自动启动」）时主动确认 BMS 连接 ----
ENSURE_CONNECTED_METHOD = '''    /// 投屏启动时补一刀：读取已开启但还没连上就立刻发起连接，不等 tick 的退避节奏。
    func ensureConnected() {
        guard enabled else { return }
        automaticReconnect = true
        guard let central else {
            self.central = CBCentralManager(delegate: self, queue: .main)
            return
        }
        guard central.state == .poweredOn else {
            update("等待蓝牙可用", phase: .bluetoothUnavailable)
            return
        }
        guard peripheral == nil, !central.isScanning else { return }
        scanTimeout?.cancel(); scanTimeout = nil
        connectRememberedOrScan()
    }
'''

START_ANCHOR = "        self.timer=timer;RunLoop.main.add(timer,forMode:.common)\n    }\n"

SET_RECEIVING_ANCHOR = (
    "        receiving = active\n"
    "        if active { beginBMSSessionIfNeeded() } else { finishBMSSession() }\n"
)

# ---- 补丁三：加速 1.0.9 的「检测到仪表自动投屏」触发 ----
AUTOSTART_FIXES = [
    (
        "ReceiverViewController.swift",
        "    private func ensureInstrumentAutoStartTimer() {\n"
        "        guard instrumentAutoStartSwitch.isOn, UIApplication.shared.applicationState == .active else {\n"
        "            instrumentAutoStartTimer?.invalidate(); instrumentAutoStartTimer = nil\n"
        "            return\n"
        "        }\n"
        "        guard instrumentAutoStartTimer == nil else { return }\n"
        "        instrumentAutoStartTimer = Timer.scheduledTimer(withTimeInterval: 3, repeats: true) { [weak self] _ in\n"
        "            self?.probeInstrumentAutoStart()\n"
        "        }\n"
        "    }\n",
        "    private func ensureInstrumentAutoStartTimer() {\n"
        "        guard instrumentAutoStartSwitch.isOn, UIApplication.shared.applicationState == .active else {\n"
        "            instrumentAutoStartTimer?.invalidate(); instrumentAutoStartTimer = nil\n"
        "            return\n"
        "        }\n"
        "        if instrumentAutoStartTimer == nil {\n"
        "            // 1 秒轮询；用 .common 模式，避免滚动/交互时计时器停表。\n"
        "            let timer = Timer(timeInterval: 1, repeats: true) { [weak self] _ in\n"
        "                self?.probeInstrumentAutoStart()\n"
        "            }\n"
        "            RunLoop.main.add(timer, forMode: .common)\n"
        "            instrumentAutoStartTimer = timer\n"
        "        }\n"
        "        // 计时器刚建立、切换模式或回到前台时立刻探测一次，不等第一个 tick。\n"
        "        probeInstrumentAutoStart()\n"
        "    }\n",
        "// 1 秒轮询；用 .common 模式",
    ),
    (
        "ReceiverViewController.swift",
        "        DispatchQueue.global(qos: .utility).async { [weak self] in\n"
        "            let verified = endpoint.targets.contains {\n"
        "                if let mode = endpoint.ninebot {\n"
        "                    return NinebotOutput.verifyInstrument(localIP: endpoint.local, targetIP: $0, mode: mode)\n"
        "                }\n"
        "                let hello = endpoint.shouqu ? (try? ShouquProtocol.hello) : nil\n"
        "                return PxcAutoStartProbe.verify(localIP: endpoint.local, targetIP: $0,\n"
        "                                                phoneType: endpoint.phoneType, hello: hello)\n"
        "            }\n",
        "        DispatchQueue.global(qos: .userInitiated).async { [weak self] in\n"
        "            let verified = ReceiverViewController.verifyAnyInstrument(local: endpoint.local, targets: endpoint.targets,\n"
        "                                                                    phoneType: endpoint.phoneType, ninebot: endpoint.ninebot,\n"
        "                                                                    shouqu: endpoint.shouqu)\n",
        "verifyAnyInstrument(local:",
    ),
    (
        "ReceiverViewController.swift",
        "    @objc private func modeChanged() {\n        ensureInstrumentAutoStartTimer()",
        "    /// 多个候选地址并行探测，命中即返回；比逐个串行探测快一倍以上。\n"
        "    private static func verifyAnyInstrument(local: String, targets: [String], phoneType: PxcAutoStartProbe.PhoneType,\n"
        "                                            ninebot: NinebotOutput.Mode?, shouqu: Bool) -> Bool {\n"
        "        let lock = NSLock()\n"
        "        var hit = false\n"
        "        let group = DispatchGroup()\n"
        "        for target in targets {\n"
        "            group.enter()\n"
        "            DispatchQueue.global(qos: .userInitiated).async {\n"
        "                let ok: Bool\n"
        "                if let mode = ninebot {\n"
        "                    ok = NinebotOutput.verifyInstrument(localIP: local, targetIP: target, mode: mode)\n"
        "                } else {\n"
        "                    let hello = shouqu ? (try? ShouquProtocol.hello) : nil\n"
        "                    ok = PxcAutoStartProbe.verify(localIP: local, targetIP: target,\n"
        "                                                  phoneType: phoneType, hello: hello)\n"
        "                }\n"
        "                if ok { lock.lock(); hit = true; lock.unlock() }\n"
        "                group.leave()\n"
        "            }\n"
        "        }\n"
        "        group.wait()\n"
        "        return hit\n"
        "    }\n"
        "    @objc private func modeChanged() {\n        ensureInstrumentAutoStartTimer()",
        "private static func verifyAnyInstrument",
    ),
    (
        "ReceiverViewController.swift",
        "        wifiPathMonitor.pathUpdateHandler = { [weak self] _ in\n"
        "            DispatchQueue.main.async { self?.refreshNetworkAddresses() }\n"
        "        }\n",
        "        wifiPathMonitor.pathUpdateHandler = { [weak self] path in\n"
        "            DispatchQueue.main.async {\n"
        "                guard let self else { return }\n"
        "                self.refreshNetworkAddresses()\n"
        "                // 刚加入仪表 Wi-Fi（路径变为可用）就立刻探测，不必等下一个轮询。\n"
        "                if path.status == .satisfied, self.instrumentAutoStartSwitch.isOn,\n"
        "                   !self.running, !self.waitingForNetwork {\n"
        "                    self.probeInstrumentAutoStart()\n"
        "                }\n"
        "            }\n"
        "        }\n",
        "path.status == .satisfied, self.instrumentAutoStartSwitch.isOn",
    ),
    # Xcode 26 的 Swift 类型检查器对下面这个复合表达式会超时（上游 1.0.9 自身的问题），
    # 按编译器建议拆成显式子表达式。
    (
        "NinebotVehicleKeyStore.swift",
        "        guard let data = result as? Data,\n"
        "              let record = try? JSONDecoder().decode(Record.self, from: data),\n"
        "              [record.confirmedKey, record.pendingKey].allSatisfy({ $0 == nil || $0!.count == 32 || $0!.count == 16 })\n"
        "        else { throw Failure.invalidRecord }\n",
        "        guard let data = result as? Data,\n"
        "              let record = try? JSONDecoder().decode(Record.self, from: data)\n"
        "        else { throw Failure.invalidRecord }\n"
        "        // PATCH：原表达式在 Xcode 26 的 Swift 类型检查器下会超时，拆成显式子表达式。\n"
        "        let keys: [Data?] = [record.confirmedKey, record.pendingKey]\n"
        "        for key in keys {\n"
        "            if let key, key.count != 32, key.count != 16 { throw Failure.invalidRecord }\n"
        "        }\n",
        "// PATCH：原表达式在 Xcode 26",
    ),
]

SET_RECEIVING_NEW = '''        receiving = active
        if active {
            // 投屏启动（含「检测到仪表后自动启动」）时，BMS 开关若已开启就主动确保连接，
            // 不再依赖用户手动进设置页拨开关。
            if bmsEnabledSwitch.isOn {
                bmsClient.start()
                bmsClient.ensureConnected()
                onLog?(CWL("BMS：投屏已启动，正在确认 BMS 连接"))
            } else {
                onLog?(CWL("BMS：投屏已启动，但「读取并显示 BMS」未开启，跳过连接"))
            }
            beginBMSSessionIfNeeded()
        } else {
            finishBMSSession()
        }
'''


def main() -> int:
    if not APP.is_dir():
        print(f"错误：{APP} 不存在，请在源码仓库根目录执行")
        return 1

    replaced = 0
    touched = []
    for path in sorted(APP.glob("*.swift")):
        text = path.read_text(encoding="utf-8")
        changed = False
        for pattern in SOFTWARE_PATTERNS:
            if pattern in text:
                replaced += text.count(pattern)
                text = text.replace(pattern, GPU_REPLACEMENT)
                changed = True
        if changed:
            path.write_text(text, encoding="utf-8")
            touched.append(path.name)
    print(f"[1/5] GPU 渲染替换：{replaced} 处，涉及 {', '.join(touched) or '无'}")

    canvas = APP / "InstrumentVideoCanvas.swift"
    if not canvas.exists():
        print(f"错误：找不到 {canvas}")
        return 1
    canvas.write_text(CANVAS_SWIFT, encoding="utf-8")
    print("[2/5] 已替换 App/InstrumentVideoCanvas.swift（缓冲复用 + 落位缓存）")

    # ---- 补丁二：投屏启动时自动确认 BMS 连接 ----
    client = APP / "ANTBMSClient.swift"
    controller = APP / "ANTBMSController.swift"
    if not client.exists() or not controller.exists():
        print("错误：找不到 ANTBMSClient.swift / ANTBMSController.swift")
        return 1

    client_text = client.read_text(encoding="utf-8")
    if "func ensureConnected()" in client_text:
        print("[3/5] BMS 补丁：ANTBMSClient.swift 已包含 ensureConnected()，跳过")
    elif START_ANCHOR in client_text:
        client_text = client_text.replace(START_ANCHOR, START_ANCHOR + ENSURE_CONNECTED_METHOD, 1)
        client.write_text(client_text, encoding="utf-8")
        print("[3/5] BMS 补丁：已在 ANTBMSClient.swift 插入 ensureConnected()")
    else:
        print("错误：ANTBMSClient.swift 未匹配到 start() 锚点（上游可能已改动）")
        return 1

    controller_text = controller.read_text(encoding="utf-8")
    if "bmsClient.ensureConnected()" in controller_text:
        print("[3/5] BMS 补丁：ANTBMSController.swift 已包含自动连接逻辑，跳过")
    elif SET_RECEIVING_ANCHOR in controller_text:
        controller_text = controller_text.replace(SET_RECEIVING_ANCHOR, SET_RECEIVING_NEW, 1)
        controller.write_text(controller_text, encoding="utf-8")
        print("[3/5] BMS 补丁：setReceiving 已改为投屏启动时主动连接 BMS")
    else:
        print("错误：ANTBMSController.swift 未匹配到 setReceiving 锚点（上游可能已改动）")
        return 1

    # ---- 补丁三/四：源码文本修复（自动投屏加速 + Xcode 26 类型检查超时）----
    texts: dict[str, str] = {}
    applied = skipped = 0
    for filename, old, new, marker in AUTOSTART_FIXES:
        path = APP / filename
        if not path.exists():
            print(f"错误：找不到 {filename}")
            return 1
        if filename not in texts:
            texts[filename] = path.read_text(encoding="utf-8")
        text = texts[filename]
        if marker in text:
            skipped += 1
            continue
        if old not in text:
            print(f"错误：{filename} 未匹配到补丁锚点（上游可能已改动）")
            return 1
        texts[filename] = text.replace(old, new, 1)
        applied += 1
    for filename, text in texts.items():
        (APP / filename).write_text(text, encoding="utf-8")
    print(f"[4/5] 源码文本补丁（自动投屏加速 + 类型检查拆分）：应用 {applied} 处，跳过 {skipped} 处")

    remaining = sum(path.read_text(encoding="utf-8").count(".useSoftwareRenderer") for path in APP.glob("*.swift"))
    print(f"校验：剩余 .useSoftwareRenderer 出现次数 = {remaining}（应为 0）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
