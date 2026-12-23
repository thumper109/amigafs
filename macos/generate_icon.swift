// SPDX-License-Identifier: GPL-3.0-or-later
//
// generate_icon.swift - Renders a classic Amiga Boing-Ball inspired .iconset
// using CoreGraphics (no third-party dependencies).

import Cocoa

func renderBoingBallIcon(size px: Int) -> Data? {
    guard let rep = NSBitmapImageRep(
        bitmapDataPlanes: nil,
        pixelsWide: px,
        pixelsHigh: px,
        bitsPerSample: 8,
        samplesPerPixel: 4,
        hasAlpha: true,
        isPlanar: false,
        colorSpaceName: .deviceRGB,
        bytesPerRow: 0,
        bitsPerPixel: 0
    ) else { return nil }

    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)
    guard let ctx = NSGraphicsContext.current?.cgContext else {
        NSGraphicsContext.restoreGraphicsState()
        return nil
    }

    let s = CGFloat(px)
    let bounds = CGRect(x: 0, y: 0, width: s, height: s)

    // macOS rounded-square app icon backdrop (deep Amiga Workbench blue gradient)
    let pad = s * 0.08
    let bgRect = bounds.insetBy(dx: pad, dy: pad)
    let corner = bgRect.width * 0.22
    let bgPath = CGPath(roundedRect: bgRect, cornerWidth: corner, cornerHeight: corner, transform: nil)

    ctx.saveGState()
    ctx.setShadow(offset: CGSize(width: 0, height: -s * 0.018), blur: s * 0.035, color: CGColor(gray: 0, alpha: 0.35))
    ctx.addPath(bgPath)
    ctx.setFillColor(CGColor(red: 0.06, green: 0.14, blue: 0.32, alpha: 1.0))
    ctx.fillPath()
    ctx.restoreGState()

    ctx.saveGState()
    ctx.addPath(bgPath)
    ctx.clip()

    let cs = CGColorSpaceCreateDeviceRGB()
    if let bgGrad = CGGradient(
        colorsSpace: cs,
        colors: [
            CGColor(red: 0.13, green: 0.29, blue: 0.58, alpha: 1.0),
            CGColor(red: 0.04, green: 0.10, blue: 0.24, alpha: 1.0),
        ] as CFArray,
        locations: [0.0, 1.0]
    ) {
        ctx.drawLinearGradient(
            bgGrad,
            start: CGPoint(x: s * 0.5, y: bgRect.maxY),
            end: CGPoint(x: s * 0.5, y: bgRect.minY),
            options: []
        )
    }

    // Subtle classic purple/magenta grid lines behind the Boing Ball
    ctx.setStrokeColor(CGColor(red: 0.55, green: 0.30, blue: 0.72, alpha: 0.28))
    ctx.setLineWidth(max(1.0, s * 0.006))
    let gridStep = bgRect.width / 8.0
    for i in 1..<8 {
        let x = bgRect.minX + CGFloat(i) * gridStep
        let y = bgRect.minY + CGFloat(i) * gridStep
        ctx.move(to: CGPoint(x: x, y: bgRect.minY))
        ctx.addLine(to: CGPoint(x: x, y: bgRect.maxY))
        ctx.move(to: CGPoint(x: bgRect.minX, y: y))
        ctx.addLine(to: CGPoint(x: bgRect.maxX, y: y))
    }
    ctx.strokePath()

    // Boing Ball sphere
    let radius = bgRect.width * 0.34
    let center = CGPoint(x: s * 0.5, y: s * 0.51)
    let ballRect = CGRect(x: center.x - radius, y: center.y - radius, width: radius * 2, height: radius * 2)

    // Drop shadow under ball
    ctx.saveGState()
    let shadowRect = CGRect(x: center.x - radius * 0.85, y: bgRect.minY + bgRect.height * 0.10, width: radius * 1.7, height: radius * 0.30)
    ctx.setFillColor(CGColor(gray: 0, alpha: 0.35))
    ctx.fillEllipse(in: shadowRect)
    ctx.restoreGState()

    // Checkered red/white sphere with spherical projection
    ctx.saveGState()
    ctx.addEllipse(in: ballRect)
    ctx.clip()

    // White base
    ctx.setFillColor(CGColor(red: 0.98, green: 0.98, blue: 0.98, alpha: 1.0))
    ctx.fill(ballRect)

    // Tilted latitude/longitude red-and-white checkered patches
    let tilt: CGFloat = -0.28 // ~ -16 deg
    let latSteps = 8
    let lonSteps = 8
    let red = CGColor(red: 0.90, green: 0.12, blue: 0.14, alpha: 1.0)
    ctx.setFillColor(red)

    for lat in 0..<latSteps {
        let phi0 = -CGFloat.pi / 2 + CGFloat(lat) * CGFloat.pi / CGFloat(latSteps)
        let phi1 = -CGFloat.pi / 2 + CGFloat(lat + 1) * CGFloat.pi / CGFloat(latSteps)
        for lon in 0..<lonSteps {
            if (lat + lon) % 2 != 0 { continue }
            let th0 = -CGFloat.pi / 2 + CGFloat(lon) * CGFloat.pi / CGFloat(lonSteps)
            let th1 = -CGFloat.pi / 2 + CGFloat(lon + 1) * CGFloat.pi / CGFloat(lonSteps)

            func project(_ phi: CGFloat, _ theta: CGFloat) -> CGPoint {
                let x0 = cos(phi) * sin(theta)
                let y0 = sin(phi)
                let xr = x0 * cos(tilt) - y0 * sin(tilt)
                let yr = x0 * sin(tilt) + y0 * cos(tilt)
                return CGPoint(x: center.x + xr * radius, y: center.y + yr * radius)
            }

            let path = CGMutablePath()
            let segs = 6
            for k in 0...segs {
                let t = CGFloat(k) / CGFloat(segs)
                let pt = project(phi0, th0 + (th1 - th0) * t)
                if k == 0 { path.move(to: pt) } else { path.addLine(to: pt) }
            }
            for k in 1...segs {
                let t = CGFloat(k) / CGFloat(segs)
                path.addLine(to: project(phi0 + (phi1 - phi0) * t, th1))
            }
            for k in 1...segs {
                let t = CGFloat(k) / CGFloat(segs)
                path.addLine(to: project(phi1, th1 - (th1 - th0) * t))
            }
            for k in 1...segs {
                let t = CGFloat(k) / CGFloat(segs)
                path.addLine(to: project(phi1 - (phi1 - phi0) * t, th0))
            }
            path.closeSubpath()
            ctx.addPath(path)
            ctx.fillPath()
        }
    }

    // 3D specular highlight + ambient edge shading
    if let shade = CGGradient(
        colorsSpace: cs,
        colors: [
            CGColor(red: 1.0, green: 1.0, blue: 1.0, alpha: 0.35),
            CGColor(red: 1.0, green: 1.0, blue: 1.0, alpha: 0.0),
            CGColor(red: 0.0, green: 0.0, blue: 0.0, alpha: 0.38),
        ] as CFArray,
        locations: [0.0, 0.48, 1.0]
    ) {
        let light = CGPoint(x: center.x - radius * 0.35, y: center.y + radius * 0.38)
        ctx.drawRadialGradient(
            shade,
            startCenter: light,
            startRadius: 0,
            endCenter: center,
            endRadius: radius * 1.05,
            options: [.drawsAfterEndLocation]
        )
    }

    ctx.restoreGState()

    // Subtle glossy rim around icon card
    ctx.addPath(bgPath)
    ctx.setStrokeColor(CGColor(red: 1, green: 1, blue: 1, alpha: 0.16))
    ctx.setLineWidth(max(1.0, s * 0.01))
    ctx.strokePath()

    ctx.restoreGState()
    NSGraphicsContext.restoreGraphicsState()

    return rep.representation(using: .png, properties: [:])
}

guard CommandLine.arguments.count == 2 else {
    fputs("Usage: generate_icon.swift <output.icns>\n", stderr)
    exit(1)
}

let outPath = URL(fileURLWithPath: CommandLine.arguments[1])

// Standard Apple ICNS PNG chunk types (supports Retina @1x and @2x from 16px to 1024px)
let specs: [(String, Int)] = [
    ("icp4", 16),
    ("ic11", 32),
    ("icp5", 32),
    ("ic12", 64),
    ("ic07", 128),
    ("ic13", 256),
    ("ic08", 256),
    ("ic14", 512),
    ("ic09", 512),
    ("ic10", 1024),
]

var body = Data()
var cache: [Int: Data] = [:]
for (ostype, px) in specs {
    let png: Data
    if let cached = cache[px] {
        png = cached
    } else {
        guard let rendered = renderBoingBallIcon(size: px) else {
            fputs("Failed to render \(px)x\(px)\n", stderr)
            exit(1)
        }
        cache[px] = rendered
        png = rendered
    }
    body.append(contentsOf: ostype.utf8)
    var chunkLen = UInt32(8 + png.count).bigEndian
    withUnsafeBytes(of: &chunkLen) { body.append(contentsOf: $0) }
    body.append(png)
}

var icns = Data()
icns.append(contentsOf: "icns".utf8)
var totalLen = UInt32(8 + body.count).bigEndian
withUnsafeBytes(of: &totalLen) { icns.append(contentsOf: $0) }
icns.append(body)

try FileManager.default.createDirectory(
    at: outPath.deletingLastPathComponent(),
    withIntermediateDirectories: true
)
try icns.write(to: outPath, options: .atomic)
