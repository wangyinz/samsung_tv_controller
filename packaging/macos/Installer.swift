import AppKit

final class Installer: NSObject, NSApplicationDelegate, NSWindowDelegate {
    private let window = NSWindow(
        contentRect: NSRect(x: 0, y: 0, width: 660, height: 430),
        styleMask: [.titled, .closable, .miniaturizable, .resizable],
        backing: .buffered, defer: false
    )
    private let details = NSTextView()
    private let summary = NSTextField(wrappingLabelWithString:
        "Connect your Mac to the Samsung TV by HDMI. Setup installs the controller and adds its icon to the menu bar.")
    private let progress = NSProgressIndicator()
    private let install = NSButton(title: "Install", target: nil, action: nil)
    private let finish = NSButton(title: "Close", target: nil, action: nil)
    private var process: Process?
    private var output = Data()

    func applicationDidFinishLaunching(_ notification: Notification) {
        window.title = "Samsung TV Picture Controller Setup"
        window.delegate = self
        window.minSize = NSSize(width: 550, height: 380)
        let content = window.contentView!
        let title = NSTextField(labelWithString: "Samsung TV Picture Controller")
        title.font = .systemFont(ofSize: 23, weight: .semibold)
        summary.font = .systemFont(ofSize: 14)
        details.isEditable = false
        details.font = .monospacedSystemFont(ofSize: 11, weight: .regular)
        details.textContainerInset = NSSize(width: 8, height: 8)
        details.string = "Setup progress will appear here."
        let scroll = NSScrollView()
        scroll.borderType = .bezelBorder
        scroll.hasVerticalScroller = true
        scroll.documentView = details
        details.autoresizingMask = [.width]
        details.minSize = NSSize(width: 0, height: 0)
        details.maxSize = NSSize(width: CGFloat.greatestFiniteMagnitude, height: CGFloat.greatestFiniteMagnitude)
        details.isVerticallyResizable = true
        details.textContainer?.widthTracksTextView = true
        progress.style = .spinning
        progress.controlSize = .small
        progress.isDisplayedWhenStopped = false
        install.target = self
        install.action = #selector(run)
        install.keyEquivalent = "\r"
        finish.target = self
        finish.action = #selector(close)
        let buttons = NSStackView(views: [progress, finish, install])
        buttons.spacing = 12
        let stack = NSStackView(views: [title, summary, scroll, buttons])
        stack.orientation = .vertical
        stack.alignment = .leading
        stack.spacing = 16
        stack.translatesAutoresizingMaskIntoConstraints = false
        content.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.leadingAnchor.constraint(equalTo: content.leadingAnchor, constant: 24),
            stack.trailingAnchor.constraint(equalTo: content.trailingAnchor, constant: -24),
            stack.topAnchor.constraint(equalTo: content.topAnchor, constant: 22),
            stack.bottomAnchor.constraint(equalTo: content.bottomAnchor, constant: -20),
            scroll.widthAnchor.constraint(equalTo: stack.widthAnchor),
            scroll.heightAnchor.constraint(greaterThanOrEqualToConstant: 190),
            summary.widthAnchor.constraint(equalTo: stack.widthAnchor),
            buttons.trailingAnchor.constraint(equalTo: stack.trailingAnchor),
        ])
        window.center()
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    @objc private func run() {
        guard process == nil, let resources = Bundle.main.resourceURL else { return }
        let child = Process()
        let pipe = Pipe()
        child.executableURL = URL(fileURLWithPath: "/bin/bash")
        child.arguments = [resources.appendingPathComponent(
            "QN990F_macOS_Controller/Install-QN990FController.sh").path, "--gui"]
        child.standardInput = FileHandle.nullDevice
        child.standardOutput = pipe
        child.standardError = pipe
        let readHandle = pipe.fileHandleForReading
        readHandle.readabilityHandler = { [weak self] handle in
            let data = handle.availableData
            if data.isEmpty { handle.readabilityHandler = nil }
            DispatchQueue.main.async { self?.append(data) }
        }
        child.terminationHandler = { [weak self] task in
            DispatchQueue.main.async {
                guard let self = self else { return }
                self.complete(task.terminationStatus)
            }
        }

        process = child
        output.removeAll()
        details.string = ""
        install.isEnabled = false
        finish.isEnabled = false
        progress.startAnimation(nil)
        summary.stringValue = "Installing for the current macOS account. Setup may ask you to select the TV or sign in."
        do {
            try child.run()
        } catch {
            readHandle.readabilityHandler = nil
            append(Data(error.localizedDescription.utf8))
            complete(1)
        }
    }

    private func append(_ data: Data) {
        output.append(data)
        // Bound the details shown while keeping the newest diagnostics.
        if output.count > 256_000 { output.removeFirst(output.count - 256_000) }
        details.string = String(decoding: output, as: UTF8.self)
        details.scrollToEndOfDocument(nil)
    }

    private func complete(_ status: Int32) {
        process = nil
        progress.stopAnimation(nil)
        finish.isEnabled = true
        install.isEnabled = status != 0
        summary.stringValue = status == 0
            ? "Installation finished. Use the TV menu-bar icon to open Settings."
            : (status == 3 ? "Setup was canceled." : "Setup could not finish. Review the details before retrying.")
        NSApp.activate(ignoringOtherApps: true)
    }

    @objc private func close() { window.performClose(nil) }
    func windowShouldClose(_ sender: NSWindow) -> Bool { process == nil }
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }
    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        process == nil ? .terminateNow : .terminateCancel
    }
}

let app = NSApplication.shared
let installer = Installer()
app.setActivationPolicy(.regular)
app.delegate = installer
app.run()
