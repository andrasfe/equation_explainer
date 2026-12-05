import SwiftUI
import UIKit
import WebKit

/// The board page (shared/web/mobile.html, bundled in the app) in a web view. Its files come from the bundle through
/// ee-app://board/…; a paper's PDF (ee-app://board/papers/<file>) comes from the Mac over the link.
struct BoardView: UIViewRepresentable {
    let link: Link

    func makeCoordinator() -> Coordinator { Coordinator(link: link) }

    func makeUIView(context: Context) -> WKWebView {
        let c = context.coordinator
        let config = WKWebViewConfiguration()
        config.setURLSchemeHandler(c, forURLScheme: "ee-app")
        config.userContentController.addScriptMessageHandler(c, contentWorld: .page, name: "ee")
        config.dataDetectorTypes = []
        let web = WKWebView(frame: .zero, configuration: config)
        web.isOpaque = false
        web.backgroundColor = UIColor(red: 0.145, green: 0.192, blue: 0.161, alpha: 1)
        web.scrollView.backgroundColor = web.backgroundColor
        web.scrollView.contentInsetAdjustmentBehavior = .never // the page keeps clear of the notch and home bar itself
        web.scrollView.bounces = false
        web.navigationDelegate = c
        #if DEBUG
        web.isInspectable = true
        #endif
        c.web = web
        link.onEvent = { [weak c] json in c?.js("EE.phone.event(d)", ["d": json]) }
        link.onState = { [weak c] state, name in c?.js("EE.phone.status(s)", ["s": ["state": state.rawValue, "name": name]]) }
        web.load(URLRequest(url: URL(string: "ee-app://board/mobile.html")!))
        return web
    }

    func updateUIView(_ uiView: WKWebView, context: Context) {}

    @MainActor
    final class Coordinator: NSObject, WKURLSchemeHandler, WKScriptMessageHandlerWithReply, WKNavigationDelegate {
        let link: Link
        weak var web: WKWebView?
        private let root = Bundle.main.resourceURL!.appendingPathComponent("web").standardizedFileURL
        private var tasks = Set<ObjectIdentifier>()
        static let mime: [String: String] = [
            "html": "text/html; charset=utf-8", "js": "text/javascript; charset=utf-8", "mjs": "text/javascript; charset=utf-8",
            "css": "text/css; charset=utf-8", "png": "image/png", "svg": "image/svg+xml", "woff2": "font/woff2", "woff": "font/woff",
            "ttf": "font/ttf", "json": "application/json", "pdf": "application/pdf", "bcmap": "application/octet-stream",
        ]

        init(link: Link) { self.link = link }

        func js(_ body: String, _ args: [String: Any]) {
            web?.callAsyncJavaScript(body, arguments: args, in: nil, in: .page) { _ in }
        }

        // MARK: files

        func webView(_ webView: WKWebView, start task: WKURLSchemeTask) {
            guard let url = task.request.url else { return task.didFailWithError(URLError(.badURL)) }
            let id = ObjectIdentifier(task)
            tasks.insert(id)
            var path = url.path
            if path.isEmpty || path == "/" { path = "/mobile.html" }
            if path.hasPrefix("/papers/") {
                let file = String(path.dropFirst("/papers/".count))
                Task {
                    do {
                        let data = try await link.paper(file)
                        guard tasks.contains(id) else { return }
                        respond(task, url, data, "application/pdf")
                    } catch {
                        guard tasks.contains(id) else { return }
                        tasks.remove(id)
                        task.didFailWithError(error)
                    }
                }
                return
            }
            let file = root.appendingPathComponent(String(path.dropFirst())).standardizedFileURL
            guard file.path.hasPrefix(root.path + "/"), let data = try? Data(contentsOf: file) else {
                tasks.remove(id)
                return task.didFailWithError(URLError(.fileDoesNotExist))
            }
            respond(task, url, data, Self.mime[file.pathExtension.lowercased()] ?? "application/octet-stream")
        }

        private func respond(_ task: WKURLSchemeTask, _ url: URL, _ data: Data, _ type: String) {
            tasks.remove(ObjectIdentifier(task))
            task.didReceive(HTTPURLResponse(url: url, statusCode: 200, httpVersion: "HTTP/1.1",
                                            headerFields: ["Content-Type": type, "Content-Length": "\(data.count)", "Cache-Control": "no-store"])!)
            task.didReceive(data)
            task.didFinish()
        }

        func webView(_ webView: WKWebView, stop task: WKURLSchemeTask) { tasks.remove(ObjectIdentifier(task)) }

        // MARK: page → Mac

        func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) async -> (Any?, String?) {
            guard let body = message.body as? [String: Any], let cmd = body["cmd"] as? String else { return (nil, "Malformed message") }
            switch cmd {
            case "ready":
                link.onState?(link.state, link.pairing?.name ?? "")
                link.connect() // the whole state arrives first on the stream
                #if DEBUG
                if UserDefaults.standard.bool(forKey: "EEPhoneCheck") { runCheck() }
                #endif
                return (["ok": true], nil)
            case "call":
                do { return (try await link.call(body["name"] as? String ?? "", body["args"] as? [String: Any] ?? [:]), nil) }
                catch { return (nil, error.localizedDescription) }
            default:
                return (nil, "Unknown command \(cmd)")
            }
        }

        #if DEBUG
        /// `simctl launch … -EEPhoneCheck 1`: a round trip through the link, written to Documents/phone-check.json.
        private func runCheck() {
            Task {
                try? await Task.sleep(nanoseconds: 500_000_000)
                let r = try? await web?.callAsyncJavaScript("return JSON.stringify(await EE.phone.check())", arguments: [:], in: nil, contentWorld: .page)
                let docs = FileManager.default.urls(for: .documentDirectory, in: .userDomainMask)[0]
                try? ((r as? String) ?? "{\"error\":\"no result\"}").write(to: docs.appendingPathComponent("phone-check.json"), atomically: true, encoding: .utf8)
            }
        }
        #endif

        // MARK: links open in Safari; the page stays

        func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction) async -> WKNavigationActionPolicy {
            guard let url = action.request.url else { return .cancel }
            if url.scheme == "ee-app" || url.scheme == "about" { return .allow }
            if ["http", "https", "mailto"].contains(url.scheme ?? "") { await UIApplication.shared.open(url) }
            return .cancel
        }

        func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
            webView.load(URLRequest(url: URL(string: "ee-app://board/mobile.html")!))
        }
    }
}
