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
    print(f"[1/2] GPU 渲染替换：{replaced} 处，涉及 {', '.join(touched) or '无'}")

    canvas = APP / "InstrumentVideoCanvas.swift"
    if not canvas.exists():
        print(f"错误：找不到 {canvas}")
        return 1
    canvas.write_text(CANVAS_SWIFT, encoding="utf-8")
    print("[2/2] 已替换 App/InstrumentVideoCanvas.swift（缓冲复用 + 落位缓存）")

    remaining = sum(path.read_text(encoding="utf-8").count(".useSoftwareRenderer") for path in APP.glob("*.swift"))
    print(f"校验：剩余 .useSoftwareRenderer 出现次数 = {remaining}（应为 0）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
