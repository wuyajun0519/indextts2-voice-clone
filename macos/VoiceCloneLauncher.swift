import Cocoa
import WebKit

@main
final class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate, WKNavigationDelegate {
    private var window: NSWindow!
    private var webView: WKWebView!
    private var runtimeDir: URL?
    private var serverProcess: Process?
    private let ports = Array(8787...8797)

    private var dataRoot: URL {
        if let override = ProcessInfo.processInfo.environment["INDEXTTS2_VOICE_DATA_DIR"], !override.isEmpty {
            return URL(fileURLWithPath: NSString(string: override).expandingTildeInPath, isDirectory: true)
        }
        let support = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first!
        return support.appendingPathComponent("IndexTTS2 Voice Clone", isDirectory: true)
    }

    private var voiceDataDir: URL {
        dataRoot.appendingPathComponent("voice-clone", isDirectory: true)
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.regular)
        buildMenu()
        createWindow()
        loadVoiceClone()
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        showWindow(nil)
        return true
    }

    func windowShouldClose(_ sender: NSWindow) -> Bool {
        sender.orderOut(nil)
        return false
    }

    @objc private func showWindow(_ sender: Any?) {
        if window == nil {
            createWindow()
        }
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    @objc private func reloadPage(_ sender: Any?) {
        webView.reload()
    }

    @objc private func openInBrowser(_ sender: Any?) {
        guard let url = webView.url else { return }
        NSWorkspace.shared.open(url)
    }

    @objc private func openLog(_ sender: Any?) {
        guard runtimeDir != nil else {
            showAlert(title: "还没找到运行目录", message: "请先确认人声克隆服务已经成功启动。")
            return
        }
        let logURL = voiceDataDir.appendingPathComponent("mac_app.log")
        NSWorkspace.shared.open(logURL)
    }

    @objc private func openOutputFolder(_ sender: Any?) {
        guard runtimeDir != nil else {
            showAlert(title: "还没找到运行目录", message: "请先确认人声克隆服务已经成功启动。")
            return
        }
        NSWorkspace.shared.open(voiceDataDir.appendingPathComponent("mac_runs", isDirectory: true))
    }

    @objc private func restartService(_ sender: Any?) {
        let alert = NSAlert()
        alert.alertStyle = .warning
        alert.messageText = "确认重启本地服务？"
        alert.informativeText = "重启会停止 8787-8797 端口上的本地人声克隆服务，并中断正在生成的任务。"
        alert.addButton(withTitle: "取消")
        alert.addButton(withTitle: "重启")
        guard alert.runModal() == .alertSecondButtonReturn else { return }

        DispatchQueue.global(qos: .userInitiated).async {
            self.killVoiceClonePorts()
            Thread.sleep(forTimeInterval: 0.8)
            DispatchQueue.main.async {
                self.webView.loadHTMLString(self.loadingHTML("正在重启本地服务..."), baseURL: nil)
            }
            self.startServiceThenLoad()
        }
    }

    private func buildMenu() {
        let mainMenu = NSMenu()

        let appItem = NSMenuItem()
        let appMenu = NSMenu()
        appMenu.addItem(NSMenuItem(title: "显示人声克隆", action: #selector(showWindow(_:)), keyEquivalent: "0"))
        appMenu.addItem(.separator())
        appMenu.addItem(NSMenuItem(title: "退出人声克隆", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q"))
        appItem.submenu = appMenu
        mainMenu.addItem(appItem)

        let voiceItem = NSMenuItem()
        let voiceMenu = NSMenu(title: "人声克隆")
        voiceMenu.addItem(NSMenuItem(title: "刷新页面", action: #selector(reloadPage(_:)), keyEquivalent: "r"))
        voiceMenu.addItem(NSMenuItem(title: "在浏览器打开", action: #selector(openInBrowser(_:)), keyEquivalent: "b"))
        voiceMenu.addItem(.separator())
        voiceMenu.addItem(NSMenuItem(title: "打开日志", action: #selector(openLog(_:)), keyEquivalent: "l"))
        voiceMenu.addItem(NSMenuItem(title: "打开项目目录", action: #selector(openOutputFolder(_:)), keyEquivalent: "o"))
        voiceMenu.addItem(.separator())
        voiceMenu.addItem(NSMenuItem(title: "重启本地服务...", action: #selector(restartService(_:)), keyEquivalent: ""))
        voiceItem.submenu = voiceMenu
        mainMenu.addItem(voiceItem)

        NSApp.mainMenu = mainMenu
    }

    private func createWindow() {
        let config = WKWebViewConfiguration()
        config.preferences.javaScriptCanOpenWindowsAutomatically = true

        webView = WKWebView(frame: .zero, configuration: config)
        webView.navigationDelegate = self

        window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 1220, height: 820),
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered,
            defer: false
        )
        window.title = "IndexTTS2 人声克隆"
        window.minSize = NSSize(width: 980, height: 680)
        window.contentView = webView
        window.delegate = self
        window.center()
        window.makeKeyAndOrderFront(nil)
    }

    private func loadVoiceClone() {
        webView.loadHTMLString(loadingHTML("正在连接本地人声克隆服务..."), baseURL: nil)
        DispatchQueue.global(qos: .userInitiated).async {
            if let baseURL = self.findRunningURL() {
                self.load(baseURL)
                return
            }
            self.startServiceThenLoad()
        }
    }

    private func startServiceThenLoad() {
        do {
            let dir = try locateRuntimeDir()
            runtimeDir = dir
            try startService(in: dir)

            for _ in 0..<80 {
                if let baseURL = findRunningURL() {
                    load(baseURL)
                    return
                }
                Thread.sleep(forTimeInterval: 0.25)
            }

            let logTail = readLogTail(from: dir)
            DispatchQueue.main.async {
                self.showStartupError("人声克隆启动超时。", detail: logTail)
            }
        } catch {
            DispatchQueue.main.async {
                self.showStartupError("人声克隆启动失败。", detail: error.localizedDescription)
            }
        }
    }

    private func load(_ baseURL: URL) {
        DispatchQueue.main.async {
            self.window.title = "IndexTTS2 人声克隆 - \(baseURL.host ?? "127.0.0.1"):\(baseURL.port ?? 8787)"
            self.webView.load(URLRequest(url: baseURL))
            self.showWindow(nil)
        }
    }

    private func locateRuntimeDir() throws -> URL {
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        var candidates: [String] = []
        if let configured = ProcessInfo.processInfo.environment["INDEXTTS2_VOICE_CLONE_DIR"], !configured.isEmpty {
            candidates.append(configured)
        }
        if let resources = Bundle.main.resourceURL {
            candidates.append(resources.appendingPathComponent("runtime").path)
        }
        candidates.append(contentsOf: [
            "\(home)/indextts2-voice-clone",
            "\(home)/Desktop/indextts2-voice-clone",
            "\(home)/Applications/indextts2-voice-clone"
        ])
        for path in candidates {
            let appPath = "\(path)/mac_web_app.py"
            if FileManager.default.fileExists(atPath: appPath) {
                return URL(fileURLWithPath: path)
            }
        }
        throw NSError(
            domain: "IndexTTS2VoiceClone",
            code: 1,
            userInfo: [NSLocalizedDescriptionKey: "找不到 mac_web_app.py。请使用完整 Release App，或设置 INDEXTTS2_VOICE_CLONE_DIR。"]
        )
    }

    private func startService(in dir: URL) throws {
        let appPy = dir.appendingPathComponent("mac_web_app.py")
        try FileManager.default.createDirectory(at: voiceDataDir, withIntermediateDirectories: true)
        let logURL = voiceDataDir.appendingPathComponent("mac_app.log")
        FileManager.default.createFile(atPath: logURL.path, contents: nil)
        let logHandle = try FileHandle(forWritingTo: logURL)
        logHandle.truncateFile(atOffset: 0)

        let process = Process()
        process.executableURL = try locatePython()
        process.arguments = ["-u", appPy.path]
        process.currentDirectoryURL = dir
        var env = ProcessInfo.processInfo.environment
        env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
        env["INDEXTTS2_VOICE_DATA_DIR"] = dataRoot.path
        process.environment = env
        process.standardOutput = logHandle
        process.standardError = logHandle
        try process.run()
        serverProcess = process
    }

    private func locatePython() throws -> URL {
        var candidates: [String] = []
        if let configured = ProcessInfo.processInfo.environment["INDEXTTS2_PYTHON"], !configured.isEmpty {
            candidates.append(configured)
        }
        candidates.append(contentsOf: [
            "/usr/bin/python3",
            "/opt/homebrew/bin/python3",
            "/usr/local/bin/python3"
        ])
        for path in candidates where FileManager.default.isExecutableFile(atPath: path) {
            return URL(fileURLWithPath: path)
        }
        throw NSError(
            domain: "IndexTTS2VoiceClone",
            code: 2,
            userInfo: [NSLocalizedDescriptionKey: "没有找到 Python 3。请先安装 Python 3.9 或更高版本，或设置 INDEXTTS2_PYTHON。"]
        )
    }

    private func findRunningURL() -> URL? {
        for port in ports {
            if curlOK("http://127.0.0.1:\(port)/api/config") {
                return URL(string: "http://127.0.0.1:\(port)")
            }
        }
        return nil
    }

    private func curlOK(_ url: String) -> Bool {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/curl")
        process.arguments = ["-fsS", "--max-time", "0.8", url]
        process.standardOutput = Pipe()
        process.standardError = Pipe()
        do {
            try process.run()
            process.waitUntilExit()
            return process.terminationStatus == 0
        } catch {
            return false
        }
    }

    private func killVoiceClonePorts() {
        serverProcess?.terminate()
        serverProcess = nil
        for port in ports {
            let process = Process()
            process.executableURL = URL(fileURLWithPath: "/bin/zsh")
            process.arguments = ["-lc", "pid=$(/usr/sbin/lsof -tiTCP:\(port) -sTCP:LISTEN 2>/dev/null); [ -n \"$pid\" ] && /bin/kill $pid 2>/dev/null || true"]
            try? process.run()
            process.waitUntilExit()
        }
    }

    private func readLogTail(from dir: URL) -> String {
        let logURL = voiceDataDir.appendingPathComponent("mac_app.log")
        guard let data = try? Data(contentsOf: logURL),
              let text = String(data: data, encoding: .utf8) else {
            return "日志为空或不可读取：\(logURL.path)"
        }
        return text.split(separator: "\n").suffix(20).joined(separator: "\n")
    }

    private func loadingHTML(_ message: String) -> String {
        """
        <!doctype html>
        <html><head><meta charset="utf-8">
        <style>
        body{margin:0;height:100vh;display:grid;place-items:center;background:#f5f6f4;color:#202522;font-family:-apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif}
        .box{font-size:18px;letter-spacing:0}
        </style></head><body><div class="box">\(message)</div></body></html>
        """
    }

    private func showStartupError(_ message: String, detail: String) {
        webView.loadHTMLString(loadingHTML("启动失败，请查看弹窗提示。"), baseURL: nil)
        showAlert(title: message, message: detail.isEmpty ? "没有更多错误信息。" : detail)
    }

    private func showAlert(title: String, message: String) {
        let alert = NSAlert()
        alert.alertStyle = .warning
        alert.messageText = title
        alert.informativeText = message
        alert.addButton(withTitle: "好")
        alert.runModal()
    }

    func webView(_ webView: WKWebView, decidePolicyFor navigationAction: WKNavigationAction, decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let url = navigationAction.request.url else {
            decisionHandler(.allow)
            return
        }
        if url.scheme == "about" || url.scheme == "data" || url.scheme == "file" || url.host == "127.0.0.1" || url.host == "localhost" {
            decisionHandler(.allow)
            return
        }
        NSWorkspace.shared.open(url)
        decisionHandler(.cancel)
    }
}
