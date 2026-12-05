// Ephemeral AX probe window for edr-ga exploration rounds.
//
// Creates one titled window that exposes accessibility children with explicit
// ids, then stays alive until SIGTERM. Test data only: window geometry comes
// from CLI flags and the title is caller-supplied.
//
// Build: swiftc -O explore_probe_window.swift -o explore_probe_window
// Run:   ./explore_probe_window --title EDR-GA-PROBE-AA --x 760 --y 360 --w 520 --h 300

import AppKit

let args = CommandLine.arguments
func value(_ name: String) -> String? {
    guard let i = args.firstIndex(of: name), i + 1 < args.count else { return nil }
    return args[i + 1]
}

let title = value("--title") ?? "EDR-GA-PROBE"
let x = Double(value("--x") ?? "760") ?? 760
let y = Double(value("--y") ?? "360") ?? 360
let w = Double(value("--w") ?? "520") ?? 520
let h = Double(value("--h") ?? "300") ?? 300

final class ProbeView: NSView {
    override var isFlipped: Bool { true }
    var label: NSTextField?
}

final class AppDelegate: NSObject, NSApplicationDelegate {
    var window: NSWindow?

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.accessory)
        let frame = NSRect(x: x, y: y, width: w, height: h)
        let win = NSWindow(
            contentRect: frame,
            styleMask: [.titled, .closable, .miniaturizable],
            backing: .buffered,
            defer: false
        )
        win.title = title
        win.isReleasedWhenClosed = false

        let view = ProbeView(frame: NSRect(x: 0, y: 0, width: w, height: h))
        let label = NSTextField(labelWithString: "probe-\(title)-row")
        label.frame = NSRect(x: 16, y: 16, width: w - 32, height: 24)
        label.setAccessibilityLabel(title)
        label.setAccessibilityIdentifier("probe-label")
        label.setAccessibilityRole(.staticText)
        view.addSubview(label)
        view.label = label

        let button = NSButton(title: "Probe Action", target: nil, action: nil)
        button.frame = NSRect(x: 16, y: 56, width: 160, height: 32)
        button.setAccessibilityIdentifier("probe-button")
        view.addSubview(button)

        win.contentView = view
        win.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        self.window = win
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        return true
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.run()
