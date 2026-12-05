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

    /// 当前是否要合成 BMS 卡片（输出层据此降载）。
    var hasBMSOverlay: Bool { bmsOverlay != nil }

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

# ---- 补丁五：链路失败后自动重连（前后台）+ BMS 射频争用抑制 ----
LINK_FIXES = [
    # 停止时区分「手动停止」与「链路失败后的停止」
    (
        "ReceiverViewController.swift",
        "    private func stop(keepVehicleNavigation: Bool = false, preservingBackgroundAudio: Bool = false) {\n"
        "        if !keepVehicleNavigation { stopVehicleProjection() }\n"
        "        instrumentAutoStartGeneration = UUID()\n"
        "        instrumentAutoStartSuppressed = instrumentAutoStartEndpoint()?.key\n",
        "    private func stop(keepVehicleNavigation: Bool = false, preservingBackgroundAudio: Bool = false,\n"
        "                      suppressAutoStart: Bool = true) {\n"
        "        if !keepVehicleNavigation { stopVehicleProjection() }\n"
        "        instrumentAutoStartGeneration = UUID()\n"
        "        // 只有手动停止才抑制自动启动；链路失败导致的停止要放开抑制，交给重连循环。\n"
        "        instrumentAutoStartSuppressed = suppressAutoStart ? instrumentAutoStartEndpoint()?.key : nil\n",
        "suppressAutoStart: Bool = true",
    ),
    # 失败重连状态位
    (
        "ReceiverViewController.swift",
        "    private var instrumentAutoStartSuppressed: String?\n",
        "    private var instrumentAutoStartSuppressed: String?\n"
        "    private var instrumentLinkFailureScheduled = false\n",
        "instrumentLinkFailureScheduled = false",
    ),
    # 后台判定 + 失败处理
    (
        "ReceiverViewController.swift",
        "    @objc private func instrumentAutoStartChanged(_ sender: UISwitch) {",
        "    /// 前台可探测；后台时只要保活音频在跑（进程仍活着）也探测，实现后台自动重连。\n"
        "    private var isAutoStartContextActive: Bool {\n"
        "        UIApplication.shared.applicationState == .active || keepAlive.isRunning\n"
        "    }\n"
        "    /// 仪表/接收链路失败或断开：结束本次投屏并立刻交给自动重连循环。\n"
        "    private func handleInstrumentLinkFailure(_ message: String) {\n"
        "        guard running, instrumentAutoStartSwitch.isOn, !restartingAutomatically, !instrumentLinkFailureScheduled else { return }\n"
        "        let markers = [CWL(\"连接失败\"), CWL(\"会话已关闭\"), CWL(\"TCP失败\"), CWL(\"输出失败\"),\n"
        "                       CWL(\"仪表没有画面\"), CWL(\"连接超时\"), CWL(\"发送失败\")]\n"
        "        guard markers.contains(where: { message.contains($0) }) else { return }\n"
        "        instrumentLinkFailureScheduled = true\n"
        "        NSLog(\"[CarWithin] 仪表链路中断，准备自动重连：%@\", message)\n"
        "        DispatchQueue.main.asyncAfter(deadline: .now() + 2) { [weak self] in\n"
        "            guard let self else { return }\n"
        "            self.instrumentLinkFailureScheduled = false\n"
        "            guard self.running else { return }\n"
        "            // 关键：保留后台保活音频。否则 App 进入后台会被挂起，\n"
        "            // 重连定时器根本不会再触发，表现为「断了就再也不连」。\n"
        "            self.stop(preservingBackgroundAudio: true, suppressAutoStart: false)\n"
        "            self.ensureInstrumentAutoStartTimer()\n"
        "        }\n"
        "    }\n"
        "    @objc private func instrumentAutoStartChanged(_ sender: UISwitch) {",
        "private var isAutoStartContextActive: Bool",
    ),
    # 所有日志统一出口挂钩：任何后端（极核/九号/台铃/摩托…）的失败都能触发重连
    (
        "ReceiverViewController.swift",
        "        LocalDiagnosticLog.append(\"\\(timestamp)  \\(message)\")\n"
        "        NSLog(\"[CarWithin] %@\", message)\n"
        "    }\n",
        "        LocalDiagnosticLog.append(\"\\(timestamp)  \\(message)\")\n"
        "        NSLog(\"[CarWithin] %@\", message)\n"
        "        handleInstrumentLinkFailure(message)\n"
        "    }\n",
        "        handleInstrumentLinkFailure(message)\n",
    ),
    # 计时器建立：后台也算有效上下文；布防时与实验开关同等有效
    (
        "ReceiverViewController.swift",
        "        guard instrumentAutoStartSwitch.isOn, UIApplication.shared.applicationState == .active else {\n",
        "        guard instrumentAutoStartSwitch.isOn || autoReconnectArmed, isAutoStartContextActive else {\n",
        "instrumentAutoStartSwitch.isOn || autoReconnectArmed, isAutoStartContextActive else",
    ),
    # 探测主条件首行：布防时与实验开关同等有效
    (
        "ReceiverViewController.swift",
        "        guard instrumentAutoStartSwitch.isOn, !instrumentAutoStartProbing, !running, !waitingForNetwork,\n",
        "        guard instrumentAutoStartSwitch.isOn || autoReconnectArmed, !instrumentAutoStartProbing, !running, !waitingForNetwork,\n",
        "instrumentAutoStartSwitch.isOn || autoReconnectArmed, !instrumentAutoStartProbing",
    ),
    # 探测成功后的启动条件首行
    (
        "ReceiverViewController.swift",
        "                      self.instrumentAutoStartSwitch.isOn, !self.running, !self.waitingForNetwork,\n",
        "                      self.instrumentAutoStartSwitch.isOn || self.autoReconnectArmed, !self.running, !self.waitingForNetwork,\n",
        "self.instrumentAutoStartSwitch.isOn || self.autoReconnectArmed, !self.running",
    ),
    # 探测前置条件：布防时不受「当前界面/弹窗」限制
    (
        "ReceiverViewController.swift",
        "              UIApplication.shared.applicationState == .active, presentedViewController == nil,\n",
        "              isAutoStartContextActive, presentedViewController == nil || autoReconnectArmed,\n",
        "isAutoStartContextActive, presentedViewController == nil || autoReconnectArmed,",
    ),
    # 探测成功后的启动前置条件
    (
        "ReceiverViewController.swift",
        "                      UIApplication.shared.applicationState == .active, self.presentedViewController == nil,\n",
        "                      self.isAutoStartContextActive, self.presentedViewController == nil || self.autoReconnectArmed,\n",
        "self.presentedViewController == nil || self.autoReconnectArmed",
    ),
    # 进入后台时不要掐掉轮询（否则后台永远无法重连）
    (
        "ReceiverViewController.swift",
        "    @objc private func backgrounded() {\n"
        "        instrumentAutoStartGeneration = UUID()\n"
        "        instrumentAutoStartTimer?.invalidate(); instrumentAutoStartTimer = nil\n",
        "    @objc private func backgrounded() {\n"
        "        instrumentAutoStartGeneration = UUID()\n"
        "        // 自动启动开着（或处于布防）且保活音频在跑时保留轮询：后台也要能重连仪表。\n"
        "        if !((instrumentAutoStartSwitch.isOn || autoReconnectArmed) && keepAlive.isRunning) {\n"
        "            instrumentAutoStartTimer?.invalidate(); instrumentAutoStartTimer = nil\n"
        "        }\n",
        "(instrumentAutoStartSwitch.isOn || autoReconnectArmed) && keepAlive.isRunning",
    ),
    # BLE：关掉重复广播上报，减少与 2.4GHz 仪表 Wi-Fi 的射频争用
    (
        "ANTBMSClient.swift",
        "        central.scanForPeripherals(withServices:UIApplication.shared.applicationState == .active || selectedFamily == .xiaoha ? nil:services,\n"
        "            options:[CBCentralManagerScanOptionAllowDuplicatesKey:true])\n",
        "        // 原来 AllowDuplicates=true 会让每台设备的每条广播都回调；2.4GHz 射频与仪表 Wi-Fi\n"
        "        // 抢道时会造成投屏周期性卡顿甚至仪表端 TCP 断开。改为只在上报一次。\n"
        "        central.scanForPeripherals(withServices:UIApplication.shared.applicationState == .active || selectedFamily == .xiaoha ? nil:services,\n"
        "            options:[CBCentralManagerScanOptionAllowDuplicatesKey:false])\n",
        "CBCentralManagerScanOptionAllowDuplicatesKey:false",
    ),
    # 连上后立刻停止扫描
    (
        "ANTBMSClient.swift",
        "    func centralManager(_ central:CBCentralManager,didConnect item:CBPeripheral) {\n"
        "        guard enabled,item === peripheral else{return}\n"
        "        connectedAt=ProcessInfo.processInfo.systemUptime\n",
        "    func centralManager(_ central:CBCentralManager,didConnect item:CBPeripheral) {\n"
        "        guard enabled,item === peripheral else{return}\n"
        "        central.stopScan();scanTimeout?.cancel();scanTimeout=nil\n"
        "        connectedAt=ProcessInfo.processInfo.systemUptime\n",
        "central.stopScan();scanTimeout?.cancel();scanTimeout=nil",
    ),
    # ---- 自动重连机制：改为「布防」驱动，不依赖实验开关、不限制界面 ----
    # 1) 新增布防状态
    (
        "ReceiverViewController.swift",
        "    private var instrumentLinkFailureScheduled = false\n",
        "    private var instrumentLinkFailureScheduled = false\n"
        "    /// 布防：只要用户没有手动点过「停止」，一旦连上过仪表，任何断开都自动重连。\n"
        "    private var autoReconnectArmed = false\n",
        "private var autoReconnectArmed = false",
    ),
    # 2) 点「停止」即解除布防；开始投屏即布防
    (
        "ReceiverViewController.swift",
        "    @objc private func toggleReceiver() {\n"
        "        if running || waitingForNetwork { stop(); return }\n",
        "    @objc private func toggleReceiver() {\n"
        "        if running || waitingForNetwork {\n"
        "            // 用户手动点了「停止」：解除自动重连，直到下次手动启动。\n"
        "            autoReconnectArmed = false\n"
        "            stop()\n"
        "            return\n"
        "        }\n"
        "        // 开始投屏即进入布防：此后任何断开（前台/后台/任意界面）都自动重连。\n"
        "        autoReconnectArmed = true\n",
        "autoReconnectArmed = true",
    ),
    # 3) 失败检测不再要求实验开关
    (
        "ReceiverViewController.swift",
        "        guard running, instrumentAutoStartSwitch.isOn, !restartingAutomatically, !instrumentLinkFailureScheduled else { return }\n",
        "        guard running, instrumentAutoStartSwitch.isOn || autoReconnectArmed,\n"
        "              !restartingAutomatically, !instrumentLinkFailureScheduled else { return }\n",
        "instrumentAutoStartSwitch.isOn || autoReconnectArmed,\n",
    ),
    # 8) 布防状态下忽略「已抑制」标记（其它路径调用 stop() 会写入抑制）
    (
        "ReceiverViewController.swift",
        "              let endpoint = instrumentAutoStartEndpoint(), endpoint.key != instrumentAutoStartSuppressed else { return }\n",
        "              let endpoint = instrumentAutoStartEndpoint(),\n"
        "              autoReconnectArmed || endpoint.key != instrumentAutoStartSuppressed else { return }\n",
        "autoReconnectArmed || endpoint.key != instrumentAutoStartSuppressed",
    ),
    # ---- BMS：新增「叠加到投屏画面」开关（可整体关闭叠加，用于对照实验与降载）----
    (
        "ANTBMSController.swift",
        "    private let bmsEnabledSwitch = UISwitch()\n",
        "    private let bmsEnabledSwitch = UISwitch()\n"
        "    /// 是否把 BMS 卡片叠加到投屏画面；关闭后只在本机显示，不触发兼容转码。\n"
        "    private let bmsOverlaySwitch = UISwitch()\n",
        "private let bmsOverlaySwitch",
    ),
    (
        "ANTBMSController.swift",
        "        bmsEnabledSwitch.addTarget(self, action: #selector(bmsSettingsChanged), for: .valueChanged)\n",
        "        bmsEnabledSwitch.addTarget(self, action: #selector(bmsSettingsChanged), for: .valueChanged)\n"
        "        // 默认开启；关闭后不再把卡片叠进视频流，从而避开「解码+合成+重编码」这条路径。\n"
        "        if UserDefaults.standard.object(forKey: \"bmsOverlayEnabled\") == nil {\n"
        "            UserDefaults.standard.set(true, forKey: \"bmsOverlayEnabled\")\n"
        "        }\n"
        "        bmsOverlaySwitch.isOn = UserDefaults.standard.bool(forKey: \"bmsOverlayEnabled\")\n"
        "        bmsOverlaySwitch.addTarget(self, action: #selector(bmsOverlayChanged), for: .valueChanged)\n",
        "bmsOverlaySwitch.addTarget",
    ),
    (
        "ANTBMSController.swift",
        "    @objc private func bmsCardSizeChanged() {\n",
        "    @objc private func bmsOverlayChanged() {\n"
        "        UserDefaults.standard.set(bmsOverlaySwitch.isOn, forKey: \"bmsOverlayEnabled\")\n"
        "        refreshBMS()\n"
        "        reloadVisibleSettings()\n"
        "    }\n"
        "    @objc private func bmsCardSizeChanged() {\n",
        "@objc private func bmsOverlayChanged()",
    ),
    (
        "ANTBMSController.swift",
        "        bmsOverlay.update(enabled: bmsEnabledSwitch.isOn, reading: reading, status: bmsClient.status,\n",
        "        bmsOverlay.update(enabled: bmsEnabledSwitch.isOn && bmsOverlaySwitch.isOn, reading: reading, status: bmsClient.status,\n",
        "enabled: bmsEnabledSwitch.isOn && bmsOverlaySwitch.isOn",
    ),
    (
        "ANTBMSController.swift",
        "                .control(\"读取并显示 BMS\", self.bmsEnabledSwitch),\n",
        "                .control(\"读取并显示 BMS\", self.bmsEnabledSwitch),\n"
        "                .control(\"叠加到投屏画面\", self.bmsOverlaySwitch),\n",
        "\"叠加到投屏画面\"",
    ),
    # 仪表是「拉一帧、等一帧」模型：放宽拉帧等待，避免仪表短暂停顿就被判断开
    (
        "TailingConnection.swift",
        "            request = try TailingProtocol.readAuxiliary { try socket.readExactly($0, timeout: 5) }\n",
        "            // 仪表暂停重绘、缓冲或无线抖动时可能几秒不来拉帧；原来是 5 秒就判失败并\n"
        "            // 拆掉整个投屏。放宽到 20 秒，只把真正的断链判为失败。\n"
        "            request = try TailingProtocol.readAuxiliary { try socket.readExactly($0, timeout: 20) }\n",
        "readExactly($0, timeout: 20)",
    ),
    # 拉帧变慢时留痕，便于判断是否被编码/无线拖慢
    (
        "TailingConnection.swift",
        "        let pullWait = ProcessInfo.processInfo.systemUptime - pullStarted\n",
        "        let pullWait = ProcessInfo.processInfo.systemUptime - pullStarted\n"
        "        if pullWait > 2.5 {\n"
        "            log(String(format: \"仪表拉帧间隔 %.1f 秒（超时上限 20 秒）\", pullWait))\n"
        "        }\n",
        "仪表拉帧间隔",
    ),
    # ---- 转码路径：拉模型下保证每个请求都立刻有回应（防止仪表积压请求后判超时）----
    (
        "ZeehoOutput.swift",
        "                            let remaining = nextFrame - ProcessInfo.processInfo.systemUptime\n"
        "                            if remaining > 0 { Thread.sleep(forTimeInterval: min(remaining, 0.04)); continue }\n"
        "                            try connection.waitForH264Request()\n",
        "                            // 拉模型：仪表拉一帧，就立刻编码并发送「最新」帧；\n"
        "                            // 不做帧率节流、也不重发旧帧（重发会让画面停在旧帧，表现为模糊/跳变/错乱）。\n"
        "                            try connection.waitForH264Request()\n",
        "拉模型：仪表拉一帧，就立刻编码并发送",
    ),
    # ---- 布防状态持久化：App 重启后仍能继续自动重连 ----
    (
        "ReceiverViewController.swift",
        "    private var autoReconnectArmed = false\n",
        "    private var autoReconnectArmed = false {\n"
        "        didSet { UserDefaults.standard.set(autoReconnectArmed, forKey: \"autoReconnectArmed\") }\n"
        "    }\n"
        "    /// 上一次「乐观启动」的时间：仪表不回探测应答时用来限频。\n"
        "    private var lastOptimisticStartAt = 0.0\n",
        "private var lastOptimisticStartAt = 0.0",
    ),
    (
        "ReceiverViewController.swift",
        "        let automaticStartEnabled = UserDefaults.standard.bool(forKey: \"experimentalInstrumentAutoStart\")\n"
        "        for control in [instrumentAutoStartSwitch, connectionAutoStartSwitch] {\n"
        "            control.isOn = automaticStartEnabled\n"
        "            control.addTarget(self, action: #selector(instrumentAutoStartChanged(_:)), for: .valueChanged)\n"
        "        }\n",
        "        let automaticStartEnabled = UserDefaults.standard.bool(forKey: \"experimentalInstrumentAutoStart\")\n"
        "        for control in [instrumentAutoStartSwitch, connectionAutoStartSwitch] {\n"
        "            control.isOn = automaticStartEnabled\n"
        "            control.addTarget(self, action: #selector(instrumentAutoStartChanged(_:)), for: .valueChanged)\n"
        "        }\n"
        "        // 恢复布防：App 重启后继续自动重连（手动停止会把它清掉）。\n"
        "        autoReconnectArmed = UserDefaults.standard.bool(forKey: \"autoReconnectArmed\")\n"
        "        if autoReconnectArmed { ensureInstrumentAutoStartTimer() }\n",
        "autoReconnectArmed = UserDefaults.standard.bool(forKey:",
    ),
    # 探测失败时按限频做「乐观启动」（仪表挂着旧会话、不回探测应答时的兜底）
    (
        "ReceiverViewController.swift",
        "                self.instrumentAutoStartProbing = false\n"
        "                guard verified, generation == self.instrumentAutoStartGeneration,\n",
        "                self.instrumentAutoStartProbing = false\n"
        "                // 仪表可能还挂着上一个会话、不回探测应答；布防时每 20 秒做一次乐观启动，\n"
        "                // 直接走正常启动流程试连，失败会由自动重连循环接管。\n"
        "                if !verified, self.autoReconnectArmed, !self.running, !self.waitingForNetwork,\n"
        "                   self.modeControl.selectedSegmentIndex == 1,\n"
        "                   ProcessInfo.processInfo.systemUptime - self.lastOptimisticStartAt > 20 {\n"
        "                    self.lastOptimisticStartAt = ProcessInfo.processInfo.systemUptime\n"
        "                    self.log(\"自动重连：仪表未回探测应答，尝试直接启动\")\n"
        "                    self.toggleReceiver()\n"
        "                    return\n"
        "                }\n"
        "                guard verified, generation == self.instrumentAutoStartGeneration,\n",
        "仪表未回探测应答，尝试直接启动",
    ),
    # ---- 关键：AE4 MAX2+ 等走的是 Zeeho62Legacy（「原版协商」），拉模型修复必须也打在这里 ----
    (
        "Zeeho62Legacy.swift",
        "                        var first = true\n"
        "                        var nextFrame = ProcessInfo.processInfo.systemUptime\n"
        "                        while active {\n"
        "                            try connection.checkHealth()\n"
        "                            let ready = queue.sync { latest != nil }\n"
        "                            if !ready { Thread.sleep(forTimeInterval: 0.05); continue }\n"
        "                            let remaining = nextFrame - ProcessInfo.processInfo.systemUptime\n"
        "                            if remaining > 0 { Thread.sleep(forTimeInterval: min(remaining, 0.04)); continue }\n"
        "                            try connection.waitForH264Request()\n"
        "                            nextFrame = ProcessInfo.processInfo.systemUptime + 1.0 / Double(ZeehoOutput.fps)\n",
        "                        var first = true\n"
        "                        var nextFrame = ProcessInfo.processInfo.systemUptime\n"
        "                        var lastNoFrameLog = 0.0\n"
        "                        while active {\n"
        "                            try connection.checkHealth()\n"
        "                            let ready = queue.sync { latest != nil }\n"
        "                            if !ready {\n"
        "                                // 长时间没有可编码画面时说明为什么：仪表会因此收不到帧而断开。\n"
        "                                let now = ProcessInfo.processInfo.systemUptime\n"
        "                                if now - lastNoFrameLog >= 5 {\n"
        "                                    lastNoFrameLog = now\n"
        "                                    onLog(\"极核等待画面：解码器尚未产出图像（未收到可解码的 IDR/参数集）\")\n"
        "                                }\n"
        "                                Thread.sleep(forTimeInterval: 0.05); continue\n"
        "                            }\n"
        "                            // 拉模型：仪表拉一帧，就立刻编码并发送「最新」帧；\n"
        "                            // 不做帧率节流、也不重发旧帧（重发会让画面停在旧帧，表现为模糊/跳变/错乱）。\n"
        "                            try connection.waitForH264Request()\n"
        "                            nextFrame = ProcessInfo.processInfo.systemUptime + 1.0 / Double(ZeehoOutput.fps)\n",
        "拉模型",
    ),
    (
        "Zeeho62Legacy.swift",
        "                            onLog(\"极核输出失败：\\(error.localizedDescription)\")\n",
        "                            let frames = sentPicture ? \"本会话已有画面送出\" : \"本会话未发出任何画面（仪表未请求）\"\n"
        "                            onLog(\"极核输出失败：\\(error.localizedDescription)（\\(frames)）\")\n",
        "本会话未发出任何画面（仪表未请求）",
    ),
    # ---- 冷启动竞态：setup 阶段 App 仍 inactive，自动重连定时器可能建不起来 ----
    (
        "ReceiverViewController.swift",
        "    @objc private func becameActive() {\n        refreshNetworkAddresses()\n",
        "    @objc private func becameActive() {\n"
        "        // 冷启动时 setup 阶段 App 还是 inactive，轮询定时器可能没建起来；激活后补一次。\n"
        "        ensureInstrumentAutoStartTimer()\n"
        "        refreshNetworkAddresses()\n",
        "冷启动时 setup 阶段 App 还是 inactive",
    ),
    # ---- 锁屏/后台编码器不可用：-12903(kVTVideoDecoderNotAvailableNowErr)/-12908 → 降级软件编码 ----
    (
        "NinebotH264Encoder.swift",
        "    init(width: Int, height: Int, fps: Int, bitrate: Int, prioritizeQuality: Bool = false,\n"
        "         profileLevel: CFString = kVTProfileLevel_H264_Baseline_AutoLevel,\n"
        "         output: @escaping (Result<H264EncodedFrame, Error>) -> Void) throws {\n",
        "    init(width: Int, height: Int, fps: Int, bitrate: Int, prioritizeQuality: Bool = false,\n"
        "         profileLevel: CFString = kVTProfileLevel_H264_Baseline_AutoLevel,\n"
        "         softwareOnly: Bool = false,\n"
        "         output: @escaping (Result<H264EncodedFrame, Error>) -> Void) throws {\n",
        "softwareOnly: Bool = false,",
    ),
    (
        "NinebotH264Encoder.swift",
        "        let (status, created) = create(nil)\n",
        "        // 锁屏/后台时硬件编码器会返回 NotAvailableNow（-12903/-12908），\n"
        "        // 现象是「没有帧 → 仪表等不到 → 关闭视频通道」。显式要求软件编码可让后台持续出帧。\n"
        "        var specification: CFDictionary?\n"
        "        if softwareOnly, #available(iOS 17.0, macOS 10.9, *) {\n"
        "            specification = [\"EnableHardwareAcceleratedVideoEncoder\" as CFString: false] as CFDictionary\n"
        "        }\n"
        "        let (status, created) = create(specification)\n",
        "EnableHardwareAcceleratedVideoEncoder",
    ),
    (
        "Zeeho62Legacy.swift",
        "            private var encoder: H264Encoder?\n",
        "            private var encoder: H264Encoder?\n"
        "            /// 硬件编码器在锁屏/后台不可用（-12903/-12908）后，改用软件编码继续出帧。\n"
        "            private var softwareEncoding = false\n",
        "private var softwareEncoding = false",
    ),
    (
        "Zeeho62Legacy.swift",
        "                                                  fps: ZeehoOutput.fps, bitrate: 2_500_000) { [weak self] result in\n",
        "                                                  fps: ZeehoOutput.fps, bitrate: 2_500_000,\n"
        "                                                  softwareOnly: softwareEncoding) { [weak self] result in\n",
        "softwareOnly: softwareEncoding) {",
    ),
    (
        "Zeeho62Legacy.swift",
        "                    lock.withLock { encoded = nil }\n"
        "                    logCodecFailure(\"编码\", error)\n",
        "                    lock.withLock { encoded = nil }\n"
        "                    // -12903 = kVTVideoDecoderNotAvailableNowErr，-12908 = kVTVideoEncoderNotAvailableNowErr：\n"
        "                    // 都表示「现在不可用、稍后可恢复」，锁屏/后台会触发；换软件编码继续出帧。\n"
        "                    if case H264EncoderError.encode(let status) = error, status == -12903 || status == -12908 {\n"
        "                        softwareEncoding = true\n"
        "                    }\n"
        "                    logCodecFailure(\"编码\", error)\n",
        "-12908 = kVTVideoEncoderNotAvailableNowErr",
    ),
    (
        "ZeehoOutput.swift",
        "        private var encoder: H264Encoder?\n",
        "        private var encoder: H264Encoder?\n"
        "        /// 硬件编码器在锁屏/后台不可用后改用软件编码。\n"
        "        private var softwareEncoding = false\n",
        "private var softwareEncoding = false",
    ),
    (
        "ZeehoOutput.swift",
        "                                              profileLevel: profileLevel) { [weak self] result in\n",
        "                                              profileLevel: profileLevel,\n"
        "                                              softwareOnly: softwareEncoding) { [weak self] result in\n",
        "softwareOnly: softwareEncoding) {",
    ),
    (
        "ZeehoOutput.swift",
        "                encoder?.invalidate()\n"
        "                encoder = nil\n"
        "                lastKeyframe = -.infinity\n"
        "                lock.withLock { encoded = nil }\n"
        "                logCodecFailure(CWL(\"编码\"), error)\n",
        "                encoder?.invalidate()\n"
        "                encoder = nil\n"
        "                lastKeyframe = -.infinity\n"
        "                lock.withLock { encoded = nil }\n"
        "                if case H264EncoderError.encode(let status) = error, status == -12903 || status == -12908 {\n"
        "                    softwareEncoding = true\n"
        "                }\n"
        "                logCodecFailure(CWL(\"编码\"), error)\n",
        "if case H264EncoderError.encode(let status) = error, status == -12903 || status == -12908 {",
    ),
    # 编码器模式自述：日志里明确说明当前是硬件还是软件编码，不必靠猜
    (
        "Zeeho62Legacy.swift",
        "            /// 硬件编码器在锁屏/后台不可用（-12903/-12908）后，改用软件编码继续出帧。\n"
        "            private var softwareEncoding = false\n",
        "            /// 硬件编码器在锁屏/后台不可用（-12903/-12908）后，改用软件编码继续出帧。\n"
        "            private var softwareEncoding = false\n"
        "            private var loggedEncoderMode: Bool?\n",
        "loggedEncoderMode: Bool?",
    ),
    (
        "Zeeho62Legacy.swift",
        "                            self.lock.withLock { self.encoded = result }\n"
        "                        }\n"
        "                        lastKeyframe = -.infinity\n",
        "                            self.lock.withLock { self.encoded = result }\n"
        "                        }\n"
        "                        lastKeyframe = -.infinity\n"
        "                        if loggedEncoderMode != softwareEncoding {\n"
        "                            loggedEncoderMode = softwareEncoding\n"
        "                            onLog(softwareEncoding ? \"极核编码器：软件编码\" : \"极核编码器：硬件编码\")\n"
        "                        }\n",
        "极核编码器：软件编码",
    ),
    (
        "Zeeho62Legacy.swift",
        "                    if case H264EncoderError.encode(let status) = error, status == -12903 || status == -12908 {\n"
        "                        softwareEncoding = true\n"
        "                    }\n",
        "                    if case H264EncoderError.encode(let status) = error, status == -12903 || status == -12908 {\n"
        "                        if !softwareEncoding {\n"
        "                            softwareEncoding = true\n"
        "                            onLog(\"极核编码器不可用（\\(status)），切换软件编码\")\n"
        "                        }\n"
        "                    }\n",
        "极核编码器不可用（",
    ),
    (
        "ZeehoOutput.swift",
        "        /// 硬件编码器在锁屏/后台不可用后改用软件编码。\n"
        "        private var softwareEncoding = false\n",
        "        /// 硬件编码器在锁屏/后台不可用后改用软件编码。\n"
        "        private var softwareEncoding = false\n"
        "        private var loggedEncoderMode: Bool?\n",
        "loggedEncoderMode: Bool?",
    ),
    (
        "ZeehoOutput.swift",
        "                        self.lock.withLock { self.encoded = result }\n"
        "                    }\n"
        "                    lastKeyframe = -.infinity\n",
        "                        self.lock.withLock { self.encoded = result }\n"
        "                    }\n"
        "                    lastKeyframe = -.infinity\n"
        "                    if loggedEncoderMode != softwareEncoding {\n"
        "                        loggedEncoderMode = softwareEncoding\n"
        "                        onLog(softwareEncoding ? \"极核编码器：软件编码\" : \"极核编码器：硬件编码\")\n"
        "                    }\n",
        "极核编码器：硬件编码",
    ),
    (
        "ZeehoOutput.swift",
        "                if case H264EncoderError.encode(let status) = error, status == -12903 || status == -12908 {\n"
        "                    softwareEncoding = true\n"
        "                }\n",
        "                if case H264EncoderError.encode(let status) = error, status == -12903 || status == -12908 {\n"
        "                    if !softwareEncoding {\n"
        "                        softwareEncoding = true\n"
        "                        onLog(CWL(\"极核编码器不可用（{1}），切换软件编码\", [String(status)]))\n"
        "                    }\n"
        "                }\n",
        "极核编码器不可用（{1}）",
    ),
    # 断开原因取证：失败时标注「本会话到底有没有发出画面」
    (
        "ZeehoOutput.swift",
        "                } catch {\n"
        "                    if active {\n"
        "                        onLog(CWL(\"极核输出失败：{1}\", [String(describing: error.localizedDescription)]))\n",
        "                } catch {\n"
        "                    if active {\n"
        "                        let frames = sentPicture ? CWL(\"本会话已有画面送出\") : CWL(\"本会话未发出任何画面（仪表未请求）\")\n"
        "                        onLog(CWL(\"极核输出失败：{1}（{2}）\", [String(describing: error.localizedDescription), frames]))\n",
        "本会话未发出任何画面（仪表未请求）",
    ),
    # ---- BMS 卡片：CPU 直接合成 + 复用输出缓冲，修复 per-process-limit 内存杀进程 ----
    # 实测 JetsamEvent：TDSCarKit reason=per-process-limit，rpages≈134335（≈2.1GB）。
    # 6.2 寸旧栈每帧新建 CVPixelBuffer（1024×480 BGRA ≈ 2MB）并过 CIContext，IOSurface 持续堆积。
    (
        "Zeeho62Legacy.swift",
        '            func setBMSOverlay(_ image: CGImage?, configuration: ANTBMSCardConfiguration) {\n                bmsOverlay = image.map { CIImage(cgImage: $0) }\n                bmsConfiguration = configuration\n            }\n',
        '            func setBMSOverlay(_ image: CGImage?, configuration: ANTBMSCardConfiguration) {\n                bmsOverlay = image.map { CIImage(cgImage: $0) }\n                bmsCardImage = image\n                bmsConfiguration = configuration\n            }\n',
        "bmsCardImage = image",
    ),
    (
        "Zeeho62Legacy.swift",
        '            private func fittedImage(_ image: CVPixelBuffer) throws -> CVPixelBuffer {\n                let width = connection.outputDimensions.width, height = connection.outputDimensions.height\n                if bmsOverlay == nil, CVPixelBufferGetWidth(image) == width, CVPixelBufferGetHeight(image) == height { return image }\n                var buffer: CVPixelBuffer?\n                let status = CVPixelBufferCreate(kCFAllocatorDefault, width, height, kCVPixelFormatType_32BGRA,\n                                                 [kCVPixelBufferIOSurfacePropertiesKey: [:]] as CFDictionary, &buffer)\n                guard status == kCVReturnSuccess, let buffer else { throw ConfigurationError("无法分配极核缩放画面（\\(status)）") }\n                let source = CIImage(cvPixelBuffer: image)\n                let scale = min(CGFloat(width) / source.extent.width, CGFloat(height) / source.extent.height)\n                let scaled = source.transformed(by: CGAffineTransform(scaleX: scale, y: scale))\n                let positioned = scaled.transformed(by: CGAffineTransform(\n                    translationX: (CGFloat(width) - scaled.extent.width) / 2,\n                    y: (CGFloat(height) - scaled.extent.height) / 2))\n                let bounds = CGRect(x: 0, y: 0, width: width, height: height)\n                compositor.render(BMSVideoCompositor.composite(bmsOverlay, configuration: bmsConfiguration,\n                              over: positioned.composited(over: CIImage(color: .black)).cropped(to: bounds), in: bounds),\n                                  to: buffer, bounds: bounds, colorSpace: CGColorSpaceCreateDeviceRGB())\n                return buffer\n            }\n',
        '            // PATCH：BMS 卡片改为 CPU 直接合成，并复用输出缓冲。\n            // 6.2 寸旧栈原来每帧新建 CVPixelBuffer（1024×480 BGRA ≈ 2MB）并经过\n            // CIContext/Metal 渲染。开启 BMS 卡片后这些 IOSurface 会持续堆积：\n            // 实测 JetsamEvent 里 TDSCarKit 以 per-process-limit 被杀，\n            // rpages ≈ 134335（≈2.1GB），表现就是「开 BMS 一两分钟后投屏断开」。\n            // 新路径只复用一块输出缓冲，用 CPU 复制一帧再画卡片，不产生新的 IOSurface。\n            private var bmsCardImage: CGImage?\n            private var reusableFrame: CVPixelBuffer?\n            private var reusableFrameWidth = 0\n            private var reusableFrameHeight = 0\n            private var reusableFrameAllocations = 0\n\n            private func fittedImage(_ image: CVPixelBuffer) throws -> CVPixelBuffer {\n                let width = connection.outputDimensions.width, height = connection.outputDimensions.height\n                if bmsOverlay == nil, CVPixelBufferGetWidth(image) == width, CVPixelBufferGetHeight(image) == height { return image }\n                if let card = bmsCardImage, let composed = compositeCPU(image, card: card, width: width, height: height) {\n                    return composed\n                }\n                // 兜底：尺寸不一致或画面不是 BGRA 时仍走 CoreImage（复用同一块输出缓冲）。\n                let buffer = try reusableFrameBuffer(width: width, height: height)\n                let source = CIImage(cvPixelBuffer: image)\n                let scale = min(CGFloat(width) / source.extent.width, CGFloat(height) / source.extent.height)\n                let scaled = source.transformed(by: CGAffineTransform(scaleX: scale, y: scale))\n                let positioned = scaled.transformed(by: CGAffineTransform(\n                    translationX: (CGFloat(width) - scaled.extent.width) / 2,\n                    y: (CGFloat(height) - scaled.extent.height) / 2))\n                let bounds = CGRect(x: 0, y: 0, width: width, height: height)\n                compositor.render(BMSVideoCompositor.composite(bmsOverlay, configuration: bmsConfiguration,\n                              over: positioned.composited(over: CIImage(color: .black)).cropped(to: bounds), in: bounds),\n                                  to: buffer, bounds: bounds, colorSpace: CGColorSpaceCreateDeviceRGB())\n                return buffer\n            }\n\n            /// 复制解码帧到复用缓冲，再用 CoreGraphics 画上电池卡片；不分配新的 IOSurface。\n            private func compositeCPU(_ image: CVPixelBuffer, card: CGImage, width: Int, height: Int) -> CVPixelBuffer? {\n                guard CVPixelBufferGetPixelFormatType(image) == kCVPixelFormatType_32BGRA,\n                      CVPixelBufferGetWidth(image) == width, CVPixelBufferGetHeight(image) == height,\n                      let buffer = try? reusableFrameBuffer(width: width, height: height),\n                      CVPixelBufferLockBaseAddress(image, .readOnly) == kCVReturnSuccess else { return nil }\n                defer { CVPixelBufferUnlockBaseAddress(image, .readOnly) }\n                guard CVPixelBufferLockBaseAddress(buffer, []) == kCVReturnSuccess else { return nil }\n                defer { CVPixelBufferUnlockBaseAddress(buffer, []) }\n                guard let source = CVPixelBufferGetBaseAddress(image),\n                      let destination = CVPixelBufferGetBaseAddress(buffer) else { return nil }\n                let sourceRow = CVPixelBufferGetBytesPerRow(image)\n                let destinationRow = CVPixelBufferGetBytesPerRow(buffer)\n                let rowBytes = min(sourceRow, destinationRow, width * 4)\n                for row in 0..<height {\n                    destination.advanced(by: row * destinationRow)\n                        .copyMemory(from: source.advanced(by: row * sourceRow), byteCount: rowBytes)\n                }\n                let bounds = CGRect(x: 0, y: 0, width: width, height: height)\n                let frame = bmsConfiguration.overlayFrame(in: bounds,\n                    imageSize: CGSize(width: card.width, height: card.height))\n                guard frame.width > 0, frame.height > 0 else { return buffer }\n                // overlayFrame 用左上角坐标；CGBitmapContext 用左下角，这里换算 y。\n                guard let context = CGContext(data: destination, width: width, height: height, bitsPerComponent: 8,\n                                              bytesPerRow: destinationRow, space: CGColorSpaceCreateDeviceRGB(),\n                                              bitmapInfo: CGImageAlphaInfo.noneSkipFirst.rawValue | CGBitmapInfo.byteOrder32Little.rawValue) else {\n                    return nil\n                }\n                context.draw(card, in: CGRect(x: frame.minX, y: CGFloat(height) - frame.maxY,\n                                              width: frame.width, height: frame.height))\n                return buffer\n            }\n\n            private func reusableFrameBuffer(width: Int, height: Int) throws -> CVPixelBuffer {\n                if let reusableFrame, reusableFrameWidth == width, reusableFrameHeight == height { return reusableFrame }\n                var buffer: CVPixelBuffer?\n                let status = CVPixelBufferCreate(kCFAllocatorDefault, width, height, kCVPixelFormatType_32BGRA,\n                                                 [kCVPixelBufferIOSurfacePropertiesKey: [:]] as CFDictionary, &buffer)\n                guard status == kCVReturnSuccess, let buffer else { throw ConfigurationError("无法分配极核缩放画面（\\(status)）") }\n                reusableFrame = buffer\n                reusableFrameWidth = width\n                reusableFrameHeight = height\n                reusableFrameAllocations += 1\n                onLog("极核输出缓冲：复用 \\(width)×\\(height) BGRA（本会话分配 \\(reusableFrameAllocations) 次）")\n                return buffer\n            }\n',
        "极核输出缓冲：复用",
    ),
    (
        "Zeeho62Legacy.swift",
        '            func close() {\n                lock.withLock { acceptingFrames = false }\n                connection.close()\n                decoder?.invalidate()\n                decoder = nil\n                encoder?.invalidate()\n                encoder = nil\n                latest = nil\n            }\n',
        '            func close() {\n                lock.withLock { acceptingFrames = false }\n                connection.close()\n                decoder?.invalidate()\n                decoder = nil\n                encoder?.invalidate()\n                encoder = nil\n                latest = nil\n                // PATCH：会话结束后立即释放复用缓冲，避免常驻占用。\n                reusableFrame = nil\n                reusableFrameWidth = 0\n                reusableFrameHeight = 0\n            }\n',
        "会话结束后立即释放复用缓冲",
    ),
    # ---- 投屏卡顿/延迟：去掉「每次拉帧都重复编码同一帧」，并恢复硬件编码 ----
    # 旧补丁删掉了 25FPS 节流后，仪表每拉一次就编码一次；拉帧比 CarPlay 出帧快时
    # 大量重复编码同一画面，CPU 被占满 -> 卡顿/导航延迟。改为只有新解码帧才编码，
    # 静止画面用强制关键帧兜底（不重发 P 帧，避免参考帧漂移）。
    (
        "Zeeho62Legacy.swift",
        'import CoreImage\nimport Foundation\nimport VideoToolbox\n',
        'import CoreImage\nimport Foundation\nimport UIKit\nimport VideoToolbox\n',
        'import UIKit',
    ),
    (
        "Zeeho62Legacy.swift",
        '            private var latest: CVPixelBuffer?\n',
        '            private var latest: CVPixelBuffer?\n            /// 解码帧代际：只有出现新画面才重新编码，避免仪表拉帧比 CarPlay 出帧快时反复编码同一帧。\n            private var latestGeneration: UInt64 = 0\n            private var lastSentGeneration: UInt64 = 0\n            private var lastStatsAt = 0.0\n            private var sentFrameCount = 0\n            private var encodedFrameCount = 0\n            private var statsPullCount = 0\n            private var statsPullWait = 0.0\n            private var statsFrameWait = 0.0\n            private var statsEncode = 0.0\n            /// 上一次尝试从软件编码切回硬件编码的时间。\n            private var lastHardwareProbeAt = 0.0\n',
        'latestGeneration',
    ),
    (
        "Zeeho62Legacy.swift",
        '                    if let image { latest = image; fresh = true }\n',
        '                    if let image { latest = image; fresh = true; latestGeneration &+= 1 }\n',
        'latestGeneration &+= 1',
    ),
    (
        "Zeeho62Legacy.swift",
        '                        var first = true\n                        var nextFrame = ProcessInfo.processInfo.systemUptime\n                        var lastNoFrameLog = 0.0\n                        while active {\n                            try connection.checkHealth()\n                            let ready = queue.sync { latest != nil }\n                            if !ready {\n                                // 长时间没有可编码画面时说明为什么：仪表会因此收不到帧而断开。\n                                let now = ProcessInfo.processInfo.systemUptime\n                                if now - lastNoFrameLog >= 5 {\n                                    lastNoFrameLog = now\n                                    onLog("极核等待画面：解码器尚未产出图像（未收到可解码的 IDR/参数集）")\n                                }\n                                Thread.sleep(forTimeInterval: 0.05); continue\n                            }\n                            // 拉模型：仪表拉一帧，就立刻编码并发送「最新」帧；\n                            // 不做帧率节流、也不重发旧帧（重发会让画面停在旧帧，表现为模糊/跳变/错乱）。\n                            try connection.waitForH264Request()\n                            nextFrame = ProcessInfo.processInfo.systemUptime + 1.0 / Double(ZeehoOutput.fps)\n                            guard active else { break }\n                            let result = queue.sync { () -> H264EncodedFrame? in\n                                guard active, let image = latest else { return nil }\n                                return encode(image, at: ProcessInfo.processInfo.systemUptime, forceKeyframe: first)\n                            }\n                            guard let result else {\n                                // Preserve the pending pull request until an encodable frame is available.\n                                var recovered: H264EncodedFrame?\n                                for _ in 0..<20 where active && recovered == nil {\n                                    Thread.sleep(forTimeInterval: 0.05)\n                                    recovered = queue.sync {\n                                        guard let image = latest else { return nil }\n                                        return encode(image, at: ProcessInfo.processInfo.systemUptime, forceKeyframe: true)\n                                    }\n                                }\n                                guard let recovered else { throw TailingError.timeout("等待 H.264 编码画面") }\n                                try connection.sendH264(recovered.data)\n                                first = false\n                                report("正在投屏 · \\(connection.outputDimensions.width)×\\(connection.outputDimensions.height) · H.264")\n                                continue\n                            }\n                            try connection.sendH264(result.data)\n                            first = false\n                            report("正在投屏 · \\(connection.outputDimensions.width)×\\(connection.outputDimensions.height) · H.264")\n                        }\n',
        '                        var first = true\n                        var lastNoFrameLog = 0.0\n                        while active {\n                            try connection.checkHealth()\n                            let ready = queue.sync { latest != nil }\n                            if !ready {\n                                // 长时间没有可编码画面时说明为什么：仪表会因此收不到帧而断开。\n                                let now = ProcessInfo.processInfo.systemUptime\n                                if now - lastNoFrameLog >= 5 {\n                                    lastNoFrameLog = now\n                                    onLog("极核等待画面：解码器尚未产出图像（未收到可解码的 IDR/参数集）")\n                                }\n                                Thread.sleep(forTimeInterval: 0.05); continue\n                            }\n                            let pullStarted = ProcessInfo.processInfo.systemUptime\n                            try connection.waitForH264Request()\n                            statsPullCount += 1\n                            statsPullWait += ProcessInfo.processInfo.systemUptime - pullStarted\n                            guard active else { break }\n                            // 拉模型：仪表拉一帧、等一帧；拉到请求后，等到「新解码帧」再编码发送。\n                            // 之前是无条件编码「最新」帧；仪表拉得比 CarPlay 出帧快时，会把同一帧\n                            // 反复编码，CPU 被重复编码占满，表现为画面卡顿、导航更新延迟。\n                            // 画面静止（没有新帧）时最多等 150ms，再强制关键帧发一次，\n                            // 不能重发 P 帧——重复解码同一 P 帧会让参考帧漂移，画面会逐渐错位。\n                            var generation = queue.sync { latestGeneration }\n                            var waited = 0.0\n                            while active, generation == lastSentGeneration, waited < 0.15 {\n                                Thread.sleep(forTimeInterval: 0.005)\n                                waited += 0.005\n                                generation = queue.sync { latestGeneration }\n                            }\n                            let isNewFrame = generation != lastSentGeneration\n                            statsFrameWait += waited\n                            let encodeStarted = ProcessInfo.processInfo.systemUptime\n                            let encoded = queue.sync { () -> (frame: H264EncodedFrame, generation: UInt64)? in\n                                guard active, let image = latest else { return nil }\n                                let current = latestGeneration\n                                guard let frame = encode(image, at: ProcessInfo.processInfo.systemUptime,\n                                                         forceKeyframe: first || !isNewFrame) else { return nil }\n                                return (frame, current)\n                            }\n                            if let encoded {\n                                lastSentGeneration = encoded.generation\n                                sentPicture = true\n                                statsEncode += ProcessInfo.processInfo.systemUptime - encodeStarted\n                                encodedFrameCount += 1\n                                try connection.sendH264(encoded.frame.data)\n                                sentFrameCount += 1\n                                first = false\n                                report("正在投屏 · \\(connection.outputDimensions.width)×\\(connection.outputDimensions.height) · H.264")\n                                logSendStatsIfNeeded()\n                                continue\n                            }\n                            // 编码暂不可用（例如锁屏切换的瞬间）：短暂重试，仍失败才拆链路。\n                            var recovered: (frame: H264EncodedFrame, generation: UInt64)?\n                            for _ in 0..<10 where active && recovered == nil {\n                                Thread.sleep(forTimeInterval: 0.05)\n                                recovered = queue.sync { () -> (frame: H264EncodedFrame, generation: UInt64)? in\n                                    guard let image = latest else { return nil }\n                                    let current = latestGeneration\n                                    guard let frame = encode(image, at: ProcessInfo.processInfo.systemUptime, forceKeyframe: true) else { return nil }\n                                    return (frame, current)\n                                }\n                            }\n                            guard let recovered else { throw TailingError.timeout("等待 H.264 编码画面") }\n                            lastSentGeneration = recovered.generation\n                            sentPicture = true\n                            statsEncode += ProcessInfo.processInfo.systemUptime - encodeStarted\n                            encodedFrameCount += 1\n                            try connection.sendH264(recovered.frame.data)\n                            sentFrameCount += 1\n                            first = false\n                            report("正在投屏 · \\(connection.outputDimensions.width)×\\(connection.outputDimensions.height) · H.264")\n                            logSendStatsIfNeeded()\n                        }\n',
        'logSendStatsIfNeeded()',
    ),
    (
        "Zeeho62Legacy.swift",
        '            private func encode(_ image: CVPixelBuffer, at now: Double, forceKeyframe: Bool) -> H264EncodedFrame? {\n                do {\n                    if encoder == nil {\n',
        '            private func encode(_ image: CVPixelBuffer, at now: Double, forceKeyframe: Bool) -> H264EncodedFrame? {\n                do {\n                    // 回到前台后尝试恢复硬件编码：软件编码在 1024×480 下 CPU 占用明显更高，\n                    // 是锁屏后画面卡顿、导航更新延迟的主要来源。每 10 秒最多尝试一次。\n                    if softwareEncoding, now - lastHardwareProbeAt >= 10,\n                       UIApplication.shared.applicationState == .active {\n                        lastHardwareProbeAt = now\n                        softwareEncoding = false\n                        encoder?.invalidate()\n                        encoder = nil\n                        lastKeyframe = -.infinity\n                        onLog("极核编码器：尝试恢复硬件编码")\n                    }\n                    if encoder == nil {\n',
        '极核编码器：尝试恢复硬件编码',
    ),
    (
        "Zeeho62Legacy.swift",
        '            private func logCodecFailure(_ stage: String, _ error: Error) {\n',
        '            /// 每 10 秒输出一次发送/编码统计，便于判断卡顿来自拉帧、编码还是重复工作。\n            private func logSendStatsIfNeeded() {\n                let now = ProcessInfo.processInfo.systemUptime\n                guard now - lastStatsAt >= 10 else { return }\n                if lastStatsAt == 0 {\n                    lastStatsAt = now\n                    sentFrameCount = 0\n                    encodedFrameCount = 0\n                    statsEncode = 0\n                    statsPullWait = 0\n                    statsFrameWait = 0\n                    statsPullCount = 0\n                    return\n                }\n                let elapsed = max(0.001, now - lastStatsAt)\n                let sentRate = Double(sentFrameCount) / elapsed\n                let newRate = Double(encodedFrameCount) / elapsed\n                let encodeMs = encodedFrameCount > 0 ? statsEncode / Double(encodedFrameCount) * 1000 : 0\n                let frameMs = statsPullCount > 0 ? statsFrameWait / Double(statsPullCount) * 1000 : 0\n                let pullMs = statsPullCount > 0 ? statsPullWait / Double(statsPullCount) * 1000 : 0\n                let mode = softwareEncoding ? "软件编码" : "硬件编码"\n                onLog(String(format: "极核发送 %.1f FPS（新帧 %.1f FPS，编码 %.1fms，等新帧 %.1fms，拉帧等待 %.1fms，%@）",\n                             sentRate, newRate, encodeMs, frameMs, pullMs, mode as NSString))\n                lastStatsAt = now\n                sentFrameCount = 0\n                encodedFrameCount = 0\n                statsEncode = 0\n                statsPullWait = 0\n                statsFrameWait = 0\n                statsPullCount = 0\n            }\n            private func logCodecFailure(_ stage: String, _ error: Error) {\n',
        'private func logSendStatsIfNeeded',
    ),
    (
        "Zeeho62Legacy.swift",
        '                request = try TailingProtocol.readAuxiliary { try socket.readExactly($0, timeout: 5) }\n',
        '                // 仪表短暂停顿不应拆掉整条投屏；与独立 TailingConnection 一致放宽到 20 秒。\n                request = try TailingProtocol.readAuxiliary { try socket.readExactly($0, timeout: 20) }\n',
        'timeout: 20',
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
    for filename, old, new, marker in AUTOSTART_FIXES + LINK_FIXES:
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
    print(f"[4/5] 源码文本补丁（自动投屏 + 类型检查 + 重连/BMS）：应用 {applied} 处，跳过 {skipped} 处")

    remaining = sum(path.read_text(encoding="utf-8").count(".useSoftwareRenderer") for path in APP.glob("*.swift"))
    print(f"校验：剩余 .useSoftwareRenderer 出现次数 = {remaining}（应为 0）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
