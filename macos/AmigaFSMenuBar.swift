// SPDX-License-Identifier: GPL-3.0-or-later
//
// AmigaFSMenuBar.swift - Native macOS menu bar launcher & multi-mount manager
// for amigafs (client/mount_amiga.py).

import Cocoa
import Darwin

// MARK: - Data Model

struct AmigaProfile: Codable, Equatable, Identifiable {
    var id: String
    var name: String
    var host: String
    var port: Int
    var cacheTTL: Double
    var backend: String // "auto", "macfuse", "macfuse-fskit", "fuse-t"

    var displayName: String {
        let trimmed = name.trimmingCharacters(in: .whitespacesAndNewlines)
        return trimmed.isEmpty ? host : trimmed
    }

    var volname: String {
        let trimmed = name.trimmingCharacters(in: .whitespacesAndNewlines)
        if !trimmed.isEmpty {
            return trimmed
        }
        return "Amiga (\(host))"
    }

    var slug: String {
        let base = displayName
        let allowed = CharacterSet.alphanumerics.union(CharacterSet(charactersIn: "-_."))
        let cleaned = base.unicodeScalars.map { allowed.contains($0) ? Character($0) : "-" }
        let collapsed = String(cleaned)
            .replacingOccurrences(of: "--+", with: "-", options: .regularExpression)
            .trimmingCharacters(in: CharacterSet(charactersIn: "-."))
        let safe = collapsed.isEmpty ? "amiga" : collapsed
        return port == 4100 ? safe : "\(safe)-\(port)"
    }

    var mountPoint: String {
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        return "\(home)/Amiga/\(slug)"
    }

    var logFile: String {
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        return "\(home)/Library/Logs/amigafs/\(slug).log"
    }
}

final class ActiveMount {
    let profileID: String
    let mountPoint: String
    let process: Process
    let logFile: String

    init(profileID: String, mountPoint: String, process: Process, logFile: String) {
        self.profileID = profileID
        self.mountPoint = mountPoint
        self.process = process
        self.logFile = logFile
    }
}

// MARK: - Helpers

enum PathHelper {
    static let appSupportDir: URL = {
        let base = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Application Support/amigafs", isDirectory: true)
        try? FileManager.default.createDirectory(at: base, withIntermediateDirectories: true)
        return base
    }()

    static let profilesURL: URL = appSupportDir.appendingPathComponent("profiles.json")

    static let logsDir: URL = {
        let base = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Logs/amigafs", isDirectory: true)
        try? FileManager.default.createDirectory(at: base, withIntermediateDirectories: true)
        return base
    }()

    static let mountsRoot: String = {
        FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Amiga", isDirectory: true).path
    }()

    static func infoString(_ key: String) -> String? {
        Bundle.main.object(forInfoDictionaryKey: key) as? String
    }

    static func findMountScript() -> String? {
        let fm = FileManager.default
        var candidates: [String] = []
        if let repo = infoString("AmigaFSRepoPath"), !repo.isEmpty {
            candidates.append("\(repo)/client/mount_amiga.py")
        }
        if let res = Bundle.main.resourcePath {
            candidates.append("\(res)/client/mount_amiga.py")
        }
        let bundleDir = URL(fileURLWithPath: Bundle.main.bundlePath).deletingLastPathComponent().path
        candidates.append("\(bundleDir)/../client/mount_amiga.py")
        candidates.append("\(bundleDir)/client/mount_amiga.py")

        for path in candidates {
            let std = URL(fileURLWithPath: path).standardized.path
            if fm.isReadableFile(atPath: std) {
                return std
            }
        }
        return nil
    }

    static func findPython() -> String? {
        let fm = FileManager.default
        var candidates: [String] = []
        if let configured = infoString("AmigaFSPythonPath"), !configured.isEmpty {
            candidates.append(configured)
        }
        if let repo = infoString("AmigaFSRepoPath"), !repo.isEmpty {
            candidates.append("\(repo)/.venv/bin/python3")
        }
        let bundleDir = URL(fileURLWithPath: Bundle.main.bundlePath).deletingLastPathComponent().path
        candidates.append("\(bundleDir)/../.venv/bin/python3")
        candidates.append("/opt/homebrew/bin/python3")
        candidates.append("/usr/local/bin/python3")
        candidates.append("/usr/bin/python3")

        for path in candidates {
            let std = URL(fileURLWithPath: path).standardized.path
            if fm.isExecutableFile(atPath: std) {
                return std
            }
        }
        return nil
    }

    /// True if `path` is currently a mounted filesystem root (different st_dev than its parent).
    static func isMounted(_ path: String) -> Bool {
        var stPath = stat()
        var stParent = stat()
        guard lstat(path, &stPath) == 0 else { return false }
        let parent = URL(fileURLWithPath: path).deletingLastPathComponent().path
        guard lstat(parent, &stParent) == 0 else { return false }
        return stPath.st_dev != stParent.st_dev
    }

    static func tailLog(_ path: String, maxLines: Int = 12) -> String {
        guard let text = try? String(contentsOfFile: path, encoding: .utf8) else {
            return ""
        }
        let lines = text.split(separator: "\n", omittingEmptySubsequences: true)
        return lines.suffix(maxLines).joined(separator: "\n")
    }
}

// MARK: - Menu Bar Icon

func makeMenuBarIcon(mountedCount: Int) -> NSImage {
    let size = NSSize(width: 18, height: 18)
    let image = NSImage(size: size, flipped: false) { rect in
        // Draw a crisp monochrome template Boing-Ball / checkered sphere
        let inset = rect.insetBy(dx: 1.5, dy: 1.5)
        let circle = NSBezierPath(ovalIn: inset)

        NSGraphicsContext.saveGraphicsState()
        circle.addClip()

        // Checkered 4x4 grid tilted slightly like the classic Amiga Boing Ball
        let center = NSPoint(x: inset.midX, y: inset.midY)
        let xform = NSAffineTransform()
        xform.translateX(by: center.x, yBy: center.y)
        xform.rotate(byDegrees: -15)
        xform.translateX(by: -center.x, yBy: -center.y)
        xform.concat()

        NSColor.black.setFill()
        let step = inset.width / 4.0
        for row in -1...4 {
            for col in -1...4 {
                if (row + col) % 2 == 0 {
                    let cell = NSRect(
                        x: inset.minX + CGFloat(col) * step,
                        y: inset.minY + CGFloat(row) * step,
                        width: step,
                        height: step
                    )
                    cell.fill()
                }
            }
        }
        NSGraphicsContext.restoreGraphicsState()

        NSColor.black.setStroke()
        circle.lineWidth = 1.4
        circle.stroke()
        return true
    }
    image.isTemplate = true
    return image
}

func makeStatusDot(connected: Bool) -> NSImage {
    let size = NSSize(width: 10, height: 10)
    let img = NSImage(size: size, flipped: false) { rect in
        let dot = NSBezierPath(ovalIn: rect.insetBy(dx: 1.5, dy: 1.5))
        if connected {
            NSColor.systemGreen.setFill()
            dot.fill()
        } else {
            NSColor.tertiaryLabelColor.setStroke()
            dot.lineWidth = 1.2
            dot.stroke()
        }
        return true
    }
    img.isTemplate = false
    return img
}

// MARK: - App Delegate

final class AppDelegate: NSObject, NSApplicationDelegate, NSMenuDelegate {
    private var statusItem: NSStatusItem!
    private var profiles: [AmigaProfile] = []
    private var activeMounts: [String: ActiveMount] = [:] // profile.id -> ActiveMount
    private var connectingIDs: Set<String> = []
    private var isQuitting = false

    func applicationDidFinishLaunching(_ notification: Notification) {
        loadProfiles()

        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        updateStatusButton()

        let menu = NSMenu()
        menu.delegate = self
        statusItem.menu = menu

        // If launched directly (e.g. double-clicking AmigaFS.app) with nothing mounted yet,
        // pop open the Connect dialog right away for quick one-step mounting.
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.15) { [weak self] in
            guard let self = self else { return }
            if self.mountedProfiles().isEmpty {
                self.showConnectDialog(editing: nil)
            }
        }
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        showConnectDialog(editing: nil)
        return true
    }

    func applicationWillTerminate(_ notification: Notification) {
        isQuitting = true
        unmountAllSync()
    }

    // MARK: - Persistence

    private func loadProfiles() {
        guard let data = try? Data(contentsOf: PathHelper.profilesURL),
              let decoded = try? JSONDecoder().decode([AmigaProfile].self, from: data) else {
            profiles = []
            return
        }
        profiles = decoded
    }

    private func saveProfiles() {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
        if let data = try? encoder.encode(profiles) {
            try? data.write(to: PathHelper.profilesURL, options: .atomic)
        }
    }

    // MARK: - Status & Menu Building

    private func isProfileMounted(_ profile: AmigaProfile) -> Bool {
        if PathHelper.isMounted(profile.mountPoint) {
            return true
        }
        if let active = activeMounts[profile.id], !active.process.isRunning {
            activeMounts.removeValue(forKey: profile.id)
        }
        return false
    }

    private func mountedProfiles() -> [AmigaProfile] {
        profiles.filter { isProfileMounted($0) }
    }

    private func updateStatusButton() {
        guard let button = statusItem?.button else { return }
        let count = mountedProfiles().count
        button.image = makeMenuBarIcon(mountedCount: count)
        button.imagePosition = count > 0 || !connectingIDs.isEmpty ? .imageLeft : .imageOnly
        if !connectingIDs.isEmpty {
            button.title = " …"
        } else if count > 0 {
            button.title = " \(count)"
        } else {
            button.title = ""
        }
        button.toolTip = count > 0
            ? "AmigaFS — \(count) Amiga\(count == 1 ? "" : "s") mounted"
            : "AmigaFS — Click to connect to an Amiga"
    }

    func menuWillOpen(_ menu: NSMenu) {
        rebuildMenu(menu)
        updateStatusButton()
    }

    private func rebuildMenu(_ menu: NSMenu) {
        menu.removeAllItems()

        let header = NSMenuItem(title: "AmigaFS", action: nil, keyEquivalent: "")
        header.isEnabled = false
        menu.addItem(header)
        menu.addItem(.separator())

        if profiles.isEmpty {
            let emptyItem = NSMenuItem(title: "No Saved Amigas", action: nil, keyEquivalent: "")
            emptyItem.isEnabled = false
            menu.addItem(emptyItem)
        } else {
            for profile in profiles {
                let mounted = isProfileMounted(profile)
                let connecting = connectingIDs.contains(profile.id)

                var title = profile.displayName
                if profile.displayName != profile.host {
                    title += " (\(profile.host))"
                }
                if connecting {
                    title += " — Connecting…"
                }

                let item = NSMenuItem(
                    title: title,
                    action: mounted ? #selector(openProfileInFinder(_:)) : #selector(mountProfileAction(_:)),
                    keyEquivalent: ""
                )
                item.target = self
                item.representedObject = profile.id
                item.image = makeStatusDot(connected: mounted)
                item.isEnabled = !connecting

                let sub = NSMenu()
                if mounted {
                    let openItem = NSMenuItem(title: "Open in Finder", action: #selector(openProfileInFinder(_:)), keyEquivalent: "")
                    openItem.target = self
                    openItem.representedObject = profile.id
                    sub.addItem(openItem)

                    let flushItem = NSMenuItem(title: "Flush Cache", action: #selector(flushProfileCache(_:)), keyEquivalent: "")
                    flushItem.target = self
                    flushItem.representedObject = profile.id
                    sub.addItem(flushItem)

                    let unmountItem = NSMenuItem(title: "Unmount", action: #selector(unmountProfileAction(_:)), keyEquivalent: "")
                    unmountItem.target = self
                    unmountItem.representedObject = profile.id
                    sub.addItem(unmountItem)
                } else {
                    let mountItem = NSMenuItem(title: "Mount & Open in Finder", action: #selector(mountProfileAction(_:)), keyEquivalent: "")
                    mountItem.target = self
                    mountItem.representedObject = profile.id
                    mountItem.isEnabled = !connecting
                    sub.addItem(mountItem)
                }

                sub.addItem(.separator())

                let editItem = NSMenuItem(title: "Edit…", action: #selector(editProfileAction(_:)), keyEquivalent: "")
                editItem.target = self
                editItem.representedObject = profile.id
                editItem.isEnabled = !mounted && !connecting
                sub.addItem(editItem)

                if FileManager.default.fileExists(atPath: profile.logFile) {
                    let logItem = NSMenuItem(title: "View Log", action: #selector(viewProfileLog(_:)), keyEquivalent: "")
                    logItem.target = self
                    logItem.representedObject = profile.id
                    sub.addItem(logItem)
                }

                let removeItem = NSMenuItem(title: "Remove", action: #selector(removeProfileAction(_:)), keyEquivalent: "")
                removeItem.target = self
                removeItem.representedObject = profile.id
                removeItem.isEnabled = !mounted && !connecting
                sub.addItem(removeItem)

                item.submenu = sub
                menu.addItem(item)
            }
        }

        menu.addItem(.separator())

        let connectItem = NSMenuItem(title: "Connect to Amiga…", action: #selector(connectNewAction(_:)), keyEquivalent: "n")
        connectItem.target = self
        menu.addItem(connectItem)

        let mounted = mountedProfiles()
        if !mounted.isEmpty {
            let flushAllItem = NSMenuItem(title: "Flush All Caches", action: #selector(flushAllCachesAction(_:)), keyEquivalent: "r")
            flushAllItem.target = self
            menu.addItem(flushAllItem)

            let unmountAllItem = NSMenuItem(title: "Unmount All", action: #selector(unmountAllAction(_:)), keyEquivalent: "e")
            unmountAllItem.target = self
            menu.addItem(unmountAllItem)
        }

        let mountsDirItem = NSMenuItem(title: "Open ~/Amiga Folder", action: #selector(openMountsFolderAction(_:)), keyEquivalent: "")
        mountsDirItem.target = self
        menu.addItem(mountsDirItem)

        menu.addItem(.separator())

        let quitItem = NSMenuItem(title: "Quit AmigaFS", action: #selector(quitAction(_:)), keyEquivalent: "q")
        quitItem.target = self
        menu.addItem(quitItem)
    }

    // MARK: - Actions

    private func profileFor(_ sender: NSMenuItem) -> AmigaProfile? {
        guard let id = sender.representedObject as? String else { return nil }
        return profiles.first(where: { $0.id == id })
    }

    @objc private func connectNewAction(_ sender: Any?) {
        showConnectDialog(editing: nil)
    }

    @objc private func mountProfileAction(_ sender: NSMenuItem) {
        guard let profile = profileFor(sender) else { return }
        mountProfile(profile)
    }

    @objc private func openProfileInFinder(_ sender: NSMenuItem) {
        guard let profile = profileFor(sender) else { return }
        openInFinder(profile.mountPoint)
    }

    @objc private func flushProfileCache(_ sender: NSMenuItem) {
        guard let profile = profileFor(sender) else { return }
        flushCache(for: profile)
    }

    @objc private func unmountProfileAction(_ sender: NSMenuItem) {
        guard let profile = profileFor(sender) else { return }
        unmountProfile(profile)
    }

    @objc private func editProfileAction(_ sender: NSMenuItem) {
        guard let profile = profileFor(sender) else { return }
        showConnectDialog(editing: profile)
    }

    @objc private func viewProfileLog(_ sender: NSMenuItem) {
        guard let profile = profileFor(sender) else { return }
        NSWorkspace.shared.open(URL(fileURLWithPath: profile.logFile))
    }

    @objc private func removeProfileAction(_ sender: NSMenuItem) {
        guard let profile = profileFor(sender) else { return }
        profiles.removeAll { $0.id == profile.id }
        saveProfiles()
        updateStatusButton()
    }

    @objc private func flushAllCachesAction(_ sender: Any?) {
        for profile in mountedProfiles() {
            flushCache(for: profile)
        }
    }

    @objc private func unmountAllAction(_ sender: Any?) {
        for profile in mountedProfiles() {
            unmountProfile(profile)
        }
    }

    @objc private func openMountsFolderAction(_ sender: Any?) {
        try? FileManager.default.createDirectory(
            atPath: PathHelper.mountsRoot,
            withIntermediateDirectories: true
        )
        openInFinder(PathHelper.mountsRoot)
    }

    @objc private func quitAction(_ sender: Any?) {
        NSApp.terminate(nil)
    }

    // MARK: - Connect / Edit Dialog

    private func showConnectDialog(editing: AmigaProfile?) {
        NSApp.activate(ignoringOtherApps: true)

        let alert = NSAlert()
        alert.messageText = editing == nil ? "Connect to Amiga" : "Edit Amiga Connection"
        alert.informativeText = "Enter the Amiga's IP address or hostname (running amigafsd). You can mount multiple Amigas simultaneously."
        alert.addButton(withTitle: editing == nil ? "Mount" : "Save")
        alert.addButton(withTitle: "Cancel")

        let container = NSView(frame: NSRect(x: 0, y: 0, width: 340, height: 186))

        func makeLabel(_ text: String, y: CGFloat) -> NSTextField {
            let lbl = NSTextField(labelWithString: text)
            lbl.frame = NSRect(x: 0, y: y, width: 92, height: 22)
            lbl.alignment = .right
            return lbl
        }

        let hostField = NSTextField(frame: NSRect(x: 100, y: 158, width: 240, height: 24))
        hostField.placeholderString = "e.g. 192.168.1.50 or a1200.local"
        hostField.stringValue = editing?.host ?? profiles.first?.host ?? ""

        let nameField = NSTextField(frame: NSRect(x: 100, y: 126, width: 240, height: 24))
        nameField.placeholderString = "Optional (e.g. Amiga 1200)"
        nameField.stringValue = editing?.name ?? ""

        let portField = NSTextField(frame: NSRect(x: 100, y: 94, width: 90, height: 24))
        portField.stringValue = "\(editing?.port ?? 4100)"

        let ttlField = NSTextField(frame: NSRect(x: 270, y: 94, width: 70, height: 24))
        ttlField.stringValue = String(format: "%.0f", editing?.cacheTTL ?? 30.0)

        let ttlLabel = NSTextField(labelWithString: "Cache (s):")
        ttlLabel.frame = NSRect(x: 198, y: 94, width: 66, height: 22)
        ttlLabel.alignment = .right

        let backendPopup = NSPopUpButton(frame: NSRect(x: 100, y: 60, width: 240, height: 26))
        let backendItems: [(String, String)] = [
            ("Auto (Recommended)", "auto"),
            ("macFUSE (Kernel)", "macfuse"),
            ("macFUSE 5+ (FSKit)", "macfuse-fskit"),
            ("FUSE-T", "fuse-t"),
        ]
        for (label, _) in backendItems {
            backendPopup.addItem(withTitle: label)
        }
        let currentBackend = editing?.backend ?? "auto"
        if let idx = backendItems.firstIndex(where: { $0.1 == currentBackend }) {
            backendPopup.selectItem(at: idx)
        }

        let saveCheckbox = NSButton(checkboxWithTitle: "Save Amiga in menu bar list", target: nil, action: nil)
        saveCheckbox.frame = NSRect(x: 100, y: 24, width: 240, height: 22)
        saveCheckbox.state = .on
        saveCheckbox.isHidden = editing != nil

        container.addSubview(makeLabel("Host / IP:", y: 158))
        container.addSubview(hostField)
        container.addSubview(makeLabel("Label:", y: 126))
        container.addSubview(nameField)
        container.addSubview(makeLabel("Port:", y: 94))
        container.addSubview(portField)
        container.addSubview(ttlLabel)
        container.addSubview(ttlField)
        container.addSubview(makeLabel("Backend:", y: 62))
        container.addSubview(backendPopup)
        container.addSubview(saveCheckbox)

        alert.accessoryView = container
        alert.window.initialFirstResponder = hostField

        let response = alert.runModal()
        guard response == .alertFirstButtonReturn else { return }

        var rawHost = hostField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        var port = Int(portField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)) ?? 4100

        // Convenience: accept "192.168.1.50:4100" typed directly in Host field
        if let colon = rawHost.lastIndex(of: ":"),
           !rawHost.contains("]"),
           let parsedPort = Int(rawHost[rawHost.index(after: colon)...]) {
            port = parsedPort
            rawHost = String(rawHost[..<colon])
        }

        guard !rawHost.isEmpty else {
            showError(title: "Missing Hostname", message: "Please enter the Amiga's IP address or hostname.")
            return
        }

        let name = nameField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        let ttl = max(0.0, Double(ttlField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)) ?? 30.0)
        let backend = backendItems[max(0, backendPopup.indexOfSelectedItem)].1

        if let existing = editing {
            if let idx = profiles.firstIndex(where: { $0.id == existing.id }) {
                profiles[idx] = AmigaProfile(
                    id: existing.id,
                    name: name,
                    host: rawHost,
                    port: port,
                    cacheTTL: ttl,
                    backend: backend
                )
                saveProfiles()
            }
            return
        }

        // Reuse existing saved profile if same host+port+name, else create new
        let profile: AmigaProfile
        if let match = profiles.first(where: { $0.host.lowercased() == rawHost.lowercased() && $0.port == port && ($0.name == name || name.isEmpty) }) {
            profile = match
        } else {
            profile = AmigaProfile(
                id: UUID().uuidString,
                name: name,
                host: rawHost,
                port: port,
                cacheTTL: ttl,
                backend: backend
            )
            if saveCheckbox.state == .on {
                profiles.append(profile)
                saveProfiles()
            }
        }

        mountProfile(profile)
    }

    // MARK: - Mount / Unmount / Cache Control

    private func mountProfile(_ profile: AmigaProfile) {
        if isProfileMounted(profile) {
            openInFinder(profile.mountPoint)
            return
        }
        guard !connectingIDs.contains(profile.id) else { return }

        guard let pythonPath = PathHelper.findPython() else {
            showError(
                title: "Python Not Found",
                message: "Could not locate python3 with fusepy installed. Run:\npython3 -m venv .venv && .venv/bin/pip install -r client/requirements.txt"
            )
            return
        }
        guard let scriptPath = PathHelper.findMountScript() else {
            showError(
                title: "mount_amiga.py Not Found",
                message: "Could not locate client/mount_amiga.py. Rebuild AmigaFS.app via macos/build_app.sh."
            )
            return
        }

        let mountPoint = profile.mountPoint
        let fm = FileManager.default
        do {
            try fm.createDirectory(atPath: mountPoint, withIntermediateDirectories: true)
            try fm.createDirectory(at: PathHelper.logsDir, withIntermediateDirectories: true)
        } catch {
            showError(title: "Cannot Create Mountpoint", message: "\(mountPoint): \(error.localizedDescription)")
            return
        }

        let logPath = profile.logFile
        fm.createFile(atPath: logPath, contents: nil)
        guard let logHandle = FileHandle(forWritingAtPath: logPath) else {
            showError(title: "Cannot Open Log File", message: logPath)
            return
        }

        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: pythonPath)
        proc.arguments = [
            scriptPath,
            profile.host,
            mountPoint,
            "--port", "\(profile.port)",
            "--cache-ttl", "\(profile.cacheTTL)",
            "--volname", profile.volname,
            "--fuse-backend", profile.backend,
        ]
        proc.standardOutput = logHandle
        proc.standardError = logHandle

        var env = ProcessInfo.processInfo.environment
        env["PYTHONUNBUFFERED"] = "1"
        proc.environment = env

        connectingIDs.insert(profile.id)
        updateStatusButton()

        let active = ActiveMount(profileID: profile.id, mountPoint: mountPoint, process: proc, logFile: logPath)
        activeMounts[profile.id] = active

        proc.terminationHandler = { [weak self] terminated in
            try? logHandle.close()
            DispatchQueue.main.async {
                guard let self = self else { return }
                let wasConnecting = self.connectingIDs.remove(profile.id) != nil
                if self.activeMounts[profile.id]?.process === terminated {
                    self.activeMounts.removeValue(forKey: profile.id)
                }
                self.cleanupEmptyMountDir(mountPoint)
                self.updateStatusButton()
                if wasConnecting && !self.isQuitting && terminated.terminationStatus != 0 {
                    let details = PathHelper.tailLog(logPath)
                    self.showError(
                        title: "Failed to Mount \(profile.displayName)",
                        message: details.isEmpty
                            ? "mount_amiga.py exited with code \(terminated.terminationStatus)."
                            : details
                    )
                }
            }
        }

        do {
            try proc.run()
        } catch {
            try? logHandle.close()
            connectingIDs.remove(profile.id)
            activeMounts.removeValue(forKey: profile.id)
            updateStatusButton()
            showError(title: "Launch Failed", message: error.localizedDescription)
            return
        }

        // Poll in background until the FUSE filesystem mounts (up to 12 seconds).
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let deadline = Date().addingTimeInterval(12.0)
            var mounted = false
            while Date() < deadline {
                if !proc.isRunning {
                    break
                }
                if PathHelper.isMounted(mountPoint) {
                    mounted = true
                    break
                }
                Thread.sleep(forTimeInterval: 0.1)
            }

            DispatchQueue.main.async {
                guard let self = self else { return }
                let stillConnecting = self.connectingIDs.remove(profile.id) != nil
                self.updateStatusButton()
                if mounted {
                    self.openInFinder(mountPoint)
                } else if stillConnecting && proc.isRunning {
                    // Timed out while process is still hung; terminate and show log.
                    proc.terminate()
                    let details = PathHelper.tailLog(logPath)
                    self.showError(
                        title: "Mount Timed Out (\(profile.displayName))",
                        message: details.isEmpty
                            ? "Timed out waiting for \(profile.host):\(profile.port) to mount."
                            : details
                    )
                }
            }
        }
    }

    private func unmountProfile(_ profile: AmigaProfile) {
        let mp = profile.mountPoint
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let ok = self?.runUnmountCommand(mp) ?? false
            DispatchQueue.main.async {
                guard let self = self else { return }
                if !ok, let active = self.activeMounts[profile.id], active.process.isRunning {
                    active.process.terminate()
                }
                self.cleanupEmptyMountDir(mp)
                self.updateStatusButton()
            }
        }
    }

    private func unmountAllSync() {
        let targets = Set(activeMounts.values.map { $0.mountPoint })
        for mp in targets {
            _ = runUnmountCommand(mp)
        }
        for active in activeMounts.values where active.process.isRunning {
            active.process.terminate()
        }
        let deadline = Date().addingTimeInterval(2.0)
        while Date() < deadline && activeMounts.values.contains(where: { $0.process.isRunning }) {
            Thread.sleep(forTimeInterval: 0.05)
        }
        for mp in targets {
            cleanupEmptyMountDir(mp)
        }
    }

    @discardableResult
    private func runUnmountCommand(_ mountPoint: String) -> Bool {
        if !PathHelper.isMounted(mountPoint) {
            return true
        }
        let umount = Process()
        umount.executableURL = URL(fileURLWithPath: "/sbin/umount")
        umount.arguments = [mountPoint]
        try? umount.run()
        umount.waitUntilExit()
        if umount.terminationStatus == 0 {
            return true
        }
        let diskutil = Process()
        diskutil.executableURL = URL(fileURLWithPath: "/usr/sbin/diskutil")
        diskutil.arguments = ["unmount", mountPoint]
        try? diskutil.run()
        diskutil.waitUntilExit()
        return diskutil.terminationStatus == 0
    }

    private func flushCache(for profile: AmigaProfile) {
        if let active = activeMounts[profile.id], active.process.isRunning {
            kill(active.process.processIdentifier, SIGUSR1)
        }
    }

    private func cleanupEmptyMountDir(_ mountPoint: String) {
        guard !PathHelper.isMounted(mountPoint) else { return }
        if let items = try? FileManager.default.contentsOfDirectory(atPath: mountPoint), items.isEmpty {
            try? FileManager.default.removeItem(atPath: mountPoint)
        }
    }

    private func openInFinder(_ path: String) {
        NSWorkspace.shared.open(URL(fileURLWithPath: path, isDirectory: true))
    }

    private func showError(title: String, message: String) {
        NSApp.activate(ignoringOtherApps: true)
        let alert = NSAlert()
        alert.alertStyle = .warning
        alert.messageText = title
        alert.informativeText = message
        alert.addButton(withTitle: "OK")
        alert.runModal()
    }
}

// MARK: - Main Entrypoint

let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let delegate = AppDelegate()
app.delegate = delegate
app.run()
