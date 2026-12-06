import AppKit
import EECore
import SwiftUI
import UniformTypeIdentifiers
import WebKit

struct SelfTestOptions {
    var outDir: URL
    var keepOpen: Bool
    var prompt: String?
    var pdf: String?
}

@MainActor
final class AppModel: ObservableObject {
    @Published var boards: [BoardSummary] = []
    @Published var selection: String?
    @Published private(set) var currentId: String?
    @Published private(set) var currentTitle = "Equation Explainer"

    let store: BoardStore
    let runner: PythonRunner
    let projectRoot: String?
    let resources: URL
    let web: WebController
    let remote: RemoteServer
    private var probe: RemoteProbe?
    let selfTest: SelfTestOptions?
    private var chats: [String: Task<Void, Never>] = [:]
    private var deleted: Set<String> = []

    init() {
        let fm = FileManager.default
        // Project root (the repo, where .env lives): baked into Info.plist by the build script; falls back to the source tree for `swift run`.
        let sourceRoot = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
            .deletingLastPathComponent().deletingLastPathComponent()
        let plistRoot = Bundle.main.object(forInfoDictionaryKey: "EEProjectRoot") as? String
        projectRoot = plistRoot ?? sourceRoot.path

        if let r = Bundle.main.resourceURL, fm.fileExists(atPath: r.appendingPathComponent("web/index.html").path) {
            resources = r
        } else {
            resources = sourceRoot.appendingPathComponent("shared")
        }

        let support = AppPaths.supportDir
        let boardsDir: URL
        if let o = ProcessInfo.processInfo.environment["EE_BOARDS_DIR"], !o.isEmpty {
            boardsDir = URL(fileURLWithPath: (o as NSString).expandingTildeInPath, isDirectory: true)
        } else {
            boardsDir = support.appendingPathComponent("Boards", isDirectory: true)
        }
        store = BoardStore(dir: boardsDir)
        runner = PythonRunner(supportDir: support, kitDir: resources.appendingPathComponent("python"))
        let papers = store
        web = WebController(webRoot: resources.appendingPathComponent("web")) { papers.paperURL($0) }

        let args = CommandLine.arguments
        if let i = args.firstIndex(of: "--selftest"), i + 1 < args.count {
            let dir = URL(fileURLWithPath: (args[i + 1] as NSString).expandingTildeInPath, isDirectory: true)
            try? fm.createDirectory(at: dir, withIntermediateDirectories: true)
            let prompt = args.firstIndex(of: "--selftest-prompt").flatMap { $0 + 1 < args.count ? args[$0 + 1] : nil }
            let pdf = args.firstIndex(of: "--selftest-pdf").flatMap { $0 + 1 < args.count ? args[$0 + 1] : nil }
            selfTest = SelfTestOptions(outDir: dir, keepOpen: args.contains("--selftest-keep-open"), prompt: prompt, pdf: pdf)
        } else {
            selfTest = nil
        }

        // the phone link: off until turned on (a self test turns it on itself, and never remembers it)
        remote = RemoteServer(dataDir: support, webRoot: resources.appendingPathComponent("web"), persist: selfTest == nil)
        web.model = self
        remote.model = self
        boards = store.list()
        web.load()
    }

    var config: AppConfig { AppConfig.load(projectRoot: projectRoot) }

    // MARK: sidebar actions

    func open(_ id: String) {
        guard id != currentId else { return }
        do {
            let data = try store.load(id)
            web.call("EE.native.openBoard", ["json": String(decoding: data, as: UTF8.self)])
        } catch {
            NSLog("open board failed: %@", error.localizedDescription)
            refreshBoards()
        }
    }

    func newBoard() { web.call("EE.native.newBoard") }

    func refreshBoards() { boards = store.list() }

    func rename(_ id: String, to title: String) {
        let t = title.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !t.isEmpty, (try? store.rename(id, title: t)) != nil else { return }
        web.call("EE.native.renamed", ["id": id, "title": t])
        if id == currentId { currentTitle = t }
        refreshBoards()
    }

    func delete(_ id: String) {
        deleted.insert(id)
        try? store.delete(id)
        web.call("EE.native.deleted", ["id": id])
        if selection == id { selection = nil }
        refreshBoards()
    }

    func revealBoardsFolder() { NSWorkspace.shared.activateFileViewerSelecting([store.dir]) }

    func reveal(_ id: String) {
        NSWorkspace.shared.activateFileViewerSelecting([store.dir.appendingPathComponent("\(id).json")])
    }

    /// The .env in use; when there is none yet, one created next to the project (or in Application Support) from the example.
    func envTarget() -> URL {
        let cfg = config
        if let f = cfg.envFile { return f }
        let target = projectRoot.map { URL(fileURLWithPath: $0).appendingPathComponent(".env") }
            ?? AppPaths.supportDir.appendingPathComponent(".env")
        let example = projectRoot.map { URL(fileURLWithPath: $0).appendingPathComponent(".env.example") }
        let text = example.flatMap { try? String(contentsOf: $0, encoding: .utf8) } ?? "LLM_PROVIDER=lmstudio\nLMSTUDIO_BASE_URL=http://localhost:1234/v1\n"
        try? text.write(to: target, atomically: true, encoding: .utf8)
        return target
    }

    func openEnv() { NSWorkspace.shared.open(envTarget()) }

    enum ZoomDir: String { case `in`, out, reset }
    func zoom(_ dir: ZoomDir, level: Double? = nil) {
        let z = web.webView.pageZoom
        var next: Double
        if let level { next = level } else {
            switch dir {
            case .in: next = z + 0.1
            case .out: next = z - 0.1
            case .reset: next = 1
            }
        }
        next = (min(3, max(0.5, next)) * 100).rounded() / 100
        web.webView.pageZoom = next
        web.call("EE.native.zoomChanged", ["zoom": next])
    }

    /// What the source picker shows: the active source and every source as .env configures it.
    func llmSources() -> [String: Any] {
        let (values, envFile) = AppConfig.envValues(projectRoot: projectRoot)
        let current = AppConfig.resolve(values: values, envFile: envFile).llm
        let get = { (k: String) -> String? in
            let v = values[k]?.trimmingCharacters(in: .whitespaces) ?? ""
            return v.isEmpty ? nil : v
        }
        let sources: [[String: Any]] = ["openrouter", "lmstudio", "custom"].map { provider in
            var v = values
            v["LLM_PROVIDER"] = provider
            let llm = AppConfig.resolve(values: v, envFile: envFile).llm
            let modelKey = ["openrouter": "OPENROUTER_MODEL", "lmstudio": "LMSTUDIO_MODEL"][provider] ?? "LLM_MODEL"
            return ["provider": provider, "name": llm.displayName, "baseURL": llm.baseURL.absoluteString,
                    "model": get(modelKey) ?? "", "defaultModel": llm.model ?? "",
                    "hasKey": llm.apiKey != nil, "configured": provider != "custom" || get("LLM_BASE_URL") != nil]
        }
        return ["current": ["provider": current.provider.rawValue, "model": current.model ?? ""],
                "envFile": envFile?.path ?? "", "sources": sources]
    }

    /// Ask the page to write every board it holds before we quit.
    func flushBeforeQuit() async {
        await web.callAndWait("await EE.native.flush()")
    }

    // MARK: bridge

    private func bridgeError(_ message: String) -> NSError {
        NSError(domain: "EE", code: 2, userInfo: [NSLocalizedDescriptionKey: message])
    }

    func handle(_ cmd: String, _ body: [String: Any]) async throws -> Any? {
        let str = { (k: String) in body[k] as? String ?? "" }
        switch cmd {
        case "ready":
            var reply: [String: Any] = ["native": true, "platform": "macos"]
            if selfTest == nil, let last = UserDefaults.standard.string(forKey: "lastBoardId"),
               let data = try? store.load(last) {
                reply["board"] = String(decoding: data, as: UTF8.self)
            }
            if let st = selfTest {
                DispatchQueue.main.asyncAfter(deadline: .now() + 1.0) { [weak self] in
                    var opts: [String: Any] = [:]
                    if let p = st.prompt { opts["prompt"] = p }
                    if let p = st.pdf { opts["pdf"] = p }
                    self?.web.call("EE.selfTest", opts)
                }
            }
            return reply

        case "config":
            let cfg = config
            // the model picked in the top bar (body "llm"), or LLM_PROVIDER's; a confidential board (body "local") only ever LM Studio
            let local = body["local"] as? Bool ?? false
            let choice = local ? cfg.localChoice(str("llm")) : cfg.choice(str("llm"))
            let llm = choice.settings
            var problems = choice.id == cfg.choices[0].id ? cfg.problems : choice.problems
            if local, let p = AppConfig.confidentialProblem(llm) { problems.append(p) }
            var model = llm.model ?? "auto"
            if llm.provider != .openrouter || llm.apiKey != nil {
                do { model = try await LLMClient(settings: llm).resolveModel() } catch { problems.append(error.localizedDescription) }
            }
            let choices: [[String: Any]] = cfg.choices.map {
                ["id": $0.id, "provider": $0.settings.displayName, "model": $0.settings.model ?? "", "problems": $0.problems]
            }
            let python = cfg.python.interpreter ?? runner.supportDir.appendingPathComponent("pyenv/bin/python").path
            let levelSet: [String: Any] = ["provider": cfg.levelSet.displayName, "model": cfg.levelSet.model ?? "auto",
                                           "problems": cfg.levelSetProblems]
            return ["provider": llm.displayName, "model": model, "baseURL": llm.baseURL.absoluteString,
                    "llm": choice.id, "choices": choices, "local": local,
                    "envFile": cfg.envFile?.path ?? "", "problems": problems, "python": python,
                    "packages": cfg.python.packages.joined(separator: " "), "levelset": levelSet]

        case "chat":
            let id = str("id")
            let raw = body["messages"] as? [[String: Any]] ?? []
            let messages = raw.map { ["role": $0["role"] as? String ?? "user", "content": $0["content"] as? String ?? ""] }
            startChat(id: id, messages: messages, purpose: str("purpose"), llm: str("llm"), local: body["local"] as? Bool ?? false,
                      noThink: body["noThink"] as? Bool ?? false)
            return ["ok": true]

        case "allBoards":
            return ["boards": store.allJSON()]

        case "loadProfile":
            return ["json": (try? String(contentsOf: store.profileURL, encoding: .utf8)) ?? ""]

        case "saveProfile":
            try BoardStore.writePrivate(Data(str("json").utf8), to: store.profileURL)
            return ["ok": true]

        case "loadNotes":
            return ["json": (try? String(contentsOf: store.notesURL, encoding: .utf8)) ?? ""]

        case "saveNotes":
            try BoardStore.writePrivate(Data(str("json").utf8), to: store.notesURL)
            return ["ok": true]

        case "cancel":
            let id = str("id")
            chats.removeValue(forKey: id)?.cancel()
            await runner.cancel(id: id)
            return ["ok": true]

        case "python":
            let settings = config.python
            let web = self.web
            let result = try await runner.run(id: str("id"), code: str("code"), settings: settings) { text in
                Task { @MainActor in web.call("EE.native.pyStatus", ["text": text]) }
            }
            return result.dictionary

        case "saveBoard":
            let id = str("id")
            guard !deleted.contains(id) else { return ["ok": false, "skipped": "deleted"] }
            if let summary = try store.save(id, data: Data(str("json").utf8)) { upsert(summary) }
            return ["ok": true]

        case "current":
            let id = str("id"), title = str("title")
            currentId = id
            currentTitle = title.isEmpty ? "New board" : title
            if let i = boards.firstIndex(where: { $0.id == id }), !title.isEmpty { boards[i].title = title }
            selection = boards.contains(where: { $0.id == id }) ? id : nil
            if selfTest == nil { UserDefaults.standard.set(id, forKey: "lastBoardId") }
            return ["ok": true]

        case "zoom":
            zoom(ZoomDir(rawValue: str("dir")) ?? .reset, level: body["level"] as? Double)
            return ["zoom": web.webView.pageZoom]

        case "remoteSend":  // the board's state or a patch, for the paired phones watching
            remote.broadcast(str("json"))
            return ["ok": true]

        case "remoteStatus":
            return ["clients": remote.clients, "running": remote.running]

        case "llmSources":  // the picker under the status button: every source .env knows about
            return llmSources()

        case "listModels":
            guard let provider = AppConfig.parseProvider(str("provider")) else { throw bridgeError("Unknown provider") }
            var values = AppConfig.envValues(projectRoot: projectRoot).values
            values["LLM_PROVIDER"] = provider.rawValue
            return ["models": try await LLMClient(settings: AppConfig.resolve(values: values, envFile: nil).llm).listModels()]

        case "setLLM":  // switch source/model for explanations: written to .env, which is re-read per request
            guard let provider = AppConfig.parseProvider(str("provider")) else { throw bridgeError("Unknown provider") }
            let key = ["openrouter": "OPENROUTER_MODEL", "lmstudio": "LMSTUDIO_MODEL"][provider.rawValue] ?? "LLM_MODEL"
            let model = str("model").trimmingCharacters(in: .whitespaces)
            try DotEnv.update(file: envTarget(), changes: ["LLM_PROVIDER": provider.rawValue, key: model.isEmpty ? nil : model])
            return llmSources()

        case "copy":
            NSPasteboard.general.clearContents()
            NSPasteboard.general.setString(str("text"), forType: .string)
            return ["ok": true]

        case "openEnv":
            openEnv()
            return ["ok": true]

        case "log":
            NSLog("[board] %@", str("message"))
            return ["ok": true]

        case "importPdf":
            // bytes dropped on the board, a path (self test), or else the open panel
            if let b64 = body["data"] as? String, let data = Data(base64Encoded: b64) {
                return try store.importPaper(data: data, name: str("name").isEmpty ? "paper.pdf" : str("name"))
            }
            if !str("path").isEmpty {
                let url = URL(fileURLWithPath: (str("path") as NSString).expandingTildeInPath)
                guard url.pathExtension.lowercased() == "pdf" else { throw NSError(domain: "EE", code: 3, userInfo: [NSLocalizedDescriptionKey: "Not a PDF: \(url.lastPathComponent)"]) }
                return try store.importPaper(from: url)
            }
            guard let url = await pickPDF() else { return ["cancelled": true] }
            return try store.importPaper(from: url)

        case "selftest":
            return try await handleSelfTest(body)

        default:
            throw bridgeError("Unknown command \(cmd)")
        }
    }

    /// The open panel for a PDF, as a sheet on the board window.
    private func pickPDF() async -> URL? {
        let panel = NSOpenPanel()
        panel.allowedContentTypes = [.pdf]
        panel.allowsMultipleSelection = false
        panel.canChooseDirectories = false
        panel.message = "Choose a paper to read on the board"
        panel.prompt = "Open"
        let response: NSApplication.ModalResponse
        if let window = web.webView.window {
            response = await panel.beginSheetModal(for: window)
        } else {
            response = panel.runModal()
        }
        return response == .OK ? panel.url : nil
    }

    private func upsert(_ s: BoardSummary) {
        if let i = boards.firstIndex(where: { $0.id == s.id }) { boards[i] = s } else { boards.append(s) }
        boards.sort { $0.updatedAt > $1.updatedAt }
        if s.id == currentId {
            currentTitle = s.title
            if selection != s.id { selection = s.id }
        }
    }

    /// `local`: the request comes from a confidential board, so it may only go to LM Studio.
    /// `noThink`: ask for the answer without reasoning (the page's second try after a reply that was only scratch work).
    private func startChat(id: String, messages: [[String: String]], purpose: String, llm: String, local: Bool, noThink: Bool = false) {
        let cfg = config
        // the level-set has its own model; everything else (explanations, summaries, diagrams) uses the one picked in the top bar
        let settings: LLMSettings
        var problems: [String]
        switch purpose {
        case "levelset": (settings, problems) = (cfg.levelSet, cfg.levelSetProblems)
        default:
            settings = (local ? cfg.localChoice(llm) : cfg.choice(llm)).settings
            problems = settings.provider == .openrouter && settings.apiKey == nil
                ? ["OPENROUTER_API_KEY is missing. Add it to \(cfg.envFile?.path ?? ".env") or set LLM_PROVIDER=lmstudio."] : []
        }
        // the last word on a confidential board: nothing but LM Studio, whatever the page asked for
        if local, let p = AppConfig.confidentialProblem(settings) { problems.insert(p, at: 0) }
        if let problem = problems.first {
            web.failChat(id: id, message: problem)
            return
        }
        let client = LLMClient(settings: settings)
        let web = self.web
        chats[id] = Task { [weak self] in
            var model: String?
            var finish: String?
            do {
                for try await d in client.stream(messages: messages, noThink: noThink) {
                    if Task.isCancelled { break }
                    if let m = d.model { model = m }
                    if let f = d.finishReason { finish = f }
                    if !d.content.isEmpty || !d.reasoning.isEmpty {
                        web.enqueueChunk(id: id, content: d.content, reasoning: d.reasoning)
                    }
                }
                if !Task.isCancelled { web.finishChat(id: id, model: model, finish: finish) }
            } catch {
                if !Task.isCancelled { web.failChat(id: id, message: Self.describe(error, settings)) }
            }
            self?.chats[id] = nil
        }
    }

    private static func describe(_ error: Error, _ settings: LLMSettings) -> String {
        if let u = error as? URLError, [.cannotConnectToHost, .cannotFindHost, .networkConnectionLost, .timedOut].contains(u.code) {
            let hint = settings.provider == .lmstudio ? " Is LM Studio running with its server started?" : ""
            return "Could not reach \(settings.baseURL.absoluteString).\(hint) (\(u.localizedDescription))"
        }
        return error.localizedDescription
    }

    // MARK: self test

    private func remoteProbe(_ action: String, _ body: [String: Any]) async throws -> [String: Any] {
        switch action {
        case "start":
            remote.enabled = true
            for _ in 0..<100 where remote.port == nil { try await Task.sleep(nanoseconds: 50_000_000) }
            guard let port = remote.port else { throw bridgeError(remote.problem ?? "The phone link did not start.") }
            let p = RemoteProbe(port: port, fingerprint: remote.fingerprint)
            probe = p
            var r = try await p.pair(code: remote.code)
            p.open()
            r["port"] = Int(port)
            r["pairingURL"] = remote.pairingURL ?? ""
            // the Phone Link window as it looks now (QR code and all), for the record
            let renderer = ImageRenderer(content: PhoneLinkView(remote: remote).background(Color(white: 0.12)).environment(\.colorScheme, .dark))
            renderer.scale = 2
            if let img = renderer.nsImage, let tiff = img.tiffRepresentation, let rep = NSBitmapImageRep(data: tiff),
               let png = rep.representation(using: .png, properties: [:]), let dir = selfTest?.outDir {
                try? png.write(to: dir.appendingPathComponent("16b-phone-link-window.png"))
            }
            return r
        case "cmd":
            guard let p = probe else { throw bridgeError("Not started.") }
            let (status, obj) = try await p.request("POST", "v1/cmd", ["name": body["name"] as? String ?? "", "args": body["args"] as? [String: Any] ?? [:]])
            return ["status": status, "result": obj]
        case "events":
            return ["events": probe?.take() ?? [], "clients": remote.clients]
        case "stop":
            probe?.close()
            probe = nil
            for d in remote.access.devices where d.name == "self test" { remote.forget(d.id) } // only the probe's own pairing
            remote.enabled = false
            return ["ok": true]
        default:
            throw bridgeError("Unknown probe action \(action)")
        }
    }

    private func handleSelfTest(_ body: [String: Any]) async throws -> Any? {
        let event = body["event"] as? String ?? ""
        let dir = selfTest?.outDir ?? FileManager.default.temporaryDirectory.appendingPathComponent("ee-selftest")
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        switch event {
        case "log":
            let line = "\(ISO8601DateFormatter().string(from: Date())) \(body["message"] as? String ?? "")\n"
            let log = dir.appendingPathComponent("log.txt")
            if let h = try? FileHandle(forWritingTo: log) {
                h.seekToEndOfFile(); h.write(Data(line.utf8)); try? h.close()
            } else {
                try? line.write(to: log, atomically: true, encoding: .utf8)
            }
            FileHandle.standardError.write(Data(("[selftest] " + line).utf8))
            return ["ok": true]
        case "snapshot":
            let name = (body["name"] as? String ?? "snap").filter { $0.isLetter || $0.isNumber || $0 == "-" || $0 == "_" }
            try await Task.sleep(nanoseconds: 250_000_000)
            let png = try await web.snapshotPNG()
            try png.write(to: dir.appendingPathComponent("\(name).png"))
            return ["ok": true]
        case "reload":
            let data = try store.load(body["id"] as? String ?? "")
            return ["board": String(decoding: data, as: UTF8.self)]
        case "remoteProbe":  // act as a paired phone over loopback
            return try await remoteProbe(body["action"] as? String ?? "", body)
        case "finish":
            try (body["report"] as? String ?? "{}").write(to: dir.appendingPathComponent("report.json"), atomically: true, encoding: .utf8)
            if selfTest?.keepOpen == false {
                NSApp.perform(#selector(NSApplication.terminate(_:)), with: nil, afterDelay: 1)
            }
            return ["ok": true]
        default:
            return ["ok": true]
        }
    }
}
