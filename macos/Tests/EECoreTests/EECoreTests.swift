import XCTest
@testable import EECore

final class DotEnvTests: XCTestCase {
    func testParsesQuotesCommentsAndExport() {
        let env = DotEnv.parse("""
        # comment
        export LLM_PROVIDER=openrouter
        OPENROUTER_API_KEY="sk-or-abc#notacomment"
        LMSTUDIO_MODEL=qwen # trailing comment
        EMPTY=
        SINGLE='a b'
        """)
        XCTAssertEqual(env["LLM_PROVIDER"], "openrouter")
        XCTAssertEqual(env["OPENROUTER_API_KEY"], "sk-or-abc#notacomment")
        XCTAssertEqual(env["LMSTUDIO_MODEL"], "qwen")
        XCTAssertEqual(env["EMPTY"], "")
        XCTAssertEqual(env["SINGLE"], "a b")
    }

    func testUpdateEditsInPlace() throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        let file = dir.appendingPathComponent(".env")
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        try "# keep me\nLLM_PROVIDER=openrouter\nexport OPENROUTER_MODEL=a/b # inline\nOPENROUTER_API_KEY=sk-x\n".write(to: file, atomically: true, encoding: .utf8)
        try DotEnv.update(file: file, changes: ["LLM_PROVIDER": "lmstudio", "OPENROUTER_MODEL": nil, "LMSTUDIO_MODEL": "qwen 7b"])
        XCTAssertEqual(try String(contentsOf: file, encoding: .utf8),
                       "# keep me\nLLM_PROVIDER=lmstudio\nOPENROUTER_API_KEY=sk-x\nLMSTUDIO_MODEL=\"qwen 7b\"\n")
        XCTAssertEqual(DotEnv.parse(try String(contentsOf: file, encoding: .utf8))["LMSTUDIO_MODEL"], "qwen 7b")
        let fresh = dir.appendingPathComponent("new/.env")
        try DotEnv.update(file: fresh, changes: ["A": "1"])
        XCTAssertEqual(try String(contentsOf: fresh, encoding: .utf8), "A=1\n")
    }
}

final class ConfigTests: XCTestCase {
    func testLMStudioDefaults() {
        let c = AppConfig.resolve(values: ["LLM_PROVIDER": "lmstudio"], envFile: nil)
        XCTAssertEqual(c.llm.provider, .lmstudio)
        XCTAssertEqual(c.llm.baseURL.absoluteString, "http://localhost:1234/v1")
        XCTAssertNil(c.llm.model)
        XCTAssertTrue(c.problems.isEmpty)
        XCTAssertEqual(c.python.packages, ["numpy", "sympy", "scipy", "matplotlib"])
    }

    func testOpenRouterInferredFromKey() {
        let c = AppConfig.resolve(values: ["OPENROUTER_API_KEY": "k", "OPENROUTER_MODEL": "x/y"], envFile: nil)
        XCTAssertEqual(c.llm.provider, .openrouter)
        XCTAssertEqual(c.llm.apiKey, "k")
        XCTAssertEqual(c.llm.model, "x/y")
        XCTAssertEqual(c.llm.baseURL.absoluteString, "https://openrouter.ai/api/v1")
    }

    func testOpenRouterWithoutKeyIsAProblem() {
        let c = AppConfig.resolve(values: ["LLM_PROVIDER": "openrouter"], envFile: nil)
        XCTAssertEqual(c.llm.model, AppConfig.defaultOpenRouterModel)
        XCTAssertFalse(c.problems.isEmpty)
    }

    func testLevelSetDefaultsToOpenRouterSolPro() {
        let missing = AppConfig.resolve(values: ["LLM_PROVIDER": "lmstudio"], envFile: nil)
        XCTAssertEqual(missing.levelSet.provider, .openrouter)
        XCTAssertEqual(missing.levelSet.model, "openai/gpt-5.6-sol-pro")
        XCTAssertEqual(missing.levelSet.baseURL.absoluteString, "https://openrouter.ai/api/v1")
        XCTAssertNil(missing.levelSet.temperature)
        XCTAssertEqual(missing.levelSet.extraBodyJSON, #"{"response_format":{"type":"json_object"}}"#)
        XCTAssertEqual(missing.levelSetProblems.count, 1)        // no key
        XCTAssertTrue(missing.problems.isEmpty)                   // main chat (LM Studio) is fine

        let ok = AppConfig.resolve(values: ["LLM_PROVIDER": "lmstudio", "OPENROUTER_API_KEY": "k", "LEVELSET_MODEL": "x/y"], envFile: nil)
        XCTAssertTrue(ok.levelSetProblems.isEmpty)
        XCTAssertEqual(ok.levelSet.apiKey, "k")
        XCTAssertEqual(ok.levelSet.model, "x/y")
        XCTAssertEqual(ok.llm.provider, .lmstudio)

        let local = AppConfig.resolve(values: ["LEVELSET_PROVIDER": "lmstudio", "LMSTUDIO_MODEL": "gemma"], envFile: nil)
        XCTAssertEqual(local.levelSet.provider, .lmstudio)
        XCTAssertEqual(local.levelSet.model, "gemma")
        XCTAssertTrue(local.levelSetProblems.isEmpty)
    }

    func testModelChoicesListEveryConfiguredModel() {
        let c = AppConfig.resolve(values: ["LLM_PROVIDER": "lmstudio", "LMSTUDIO_MODEL": "gemma", "OPENROUTER_API_KEY": "k",
                                           "OPENROUTER_MODEL": "openai/gpt", "OPENROUTER_MODELS": "a/b, openai/gpt c/d",
                                           "OPENROUTER_ALT_MODEL": "z/alt", "OPENROUTER_FAST_MODEL": "a/b"], envFile: nil)
        XCTAssertEqual(c.choices.map(\.id), ["lmstudio|gemma", "openrouter|openai/gpt", "openrouter|z/alt", "openrouter|a/b", "openrouter|c/d"])
        XCTAssertEqual(c.choices[0].settings, c.llm)                    // LLM_PROVIDER's model is the default
        XCTAssertEqual(c.choice("openrouter|a/b").settings.model, "a/b")
        XCTAssertEqual(c.choice("openrouter|a/b").settings.apiKey, "k")
        XCTAssertEqual(c.choice("openrouter|a/b").settings.maxTokens, 8192)
        XCTAssertEqual(c.choice("gone|x").id, "lmstudio|gemma")          // unknown pick falls back to the default

        // no OpenRouter key: only LM Studio, whose blank model means the loaded one
        let local = AppConfig.resolve(values: ["LLM_PROVIDER": "lmstudio"], envFile: nil)
        XCTAssertEqual(local.choices.map(\.id), ["lmstudio|"])
        // OpenRouter default; LM Studio is offered once .env mentions it
        let both = AppConfig.resolve(values: ["OPENROUTER_API_KEY": "k", "LMSTUDIO_BASE_URL": "http://box:1234/v1"], envFile: nil)
        XCTAssertEqual(both.choices.map(\.id), ["openrouter|anthropic/claude-fable-5.1", "lmstudio|"])
        XCTAssertEqual(both.choice("lmstudio|").settings.baseURL.absoluteString, "http://box:1234/v1")
    }

    func testConfidentialBoardsOnlyEverGetLMStudio() {
        let c = AppConfig.resolve(values: ["LLM_PROVIDER": "openrouter", "OPENROUTER_API_KEY": "k", "LMSTUDIO_MODEL": "gemma",
                                           "LMSTUDIO_MODELS": "qwen"], envFile: nil)
        XCTAssertEqual(c.localChoice("lmstudio|qwen").id, "lmstudio|qwen")                          // an LM Studio pick is kept
        XCTAssertEqual(c.localChoice("openrouter|anthropic/claude-fable-5.1").id, "lmstudio|gemma") // anything else: the first LM Studio one
        XCTAssertEqual(c.localChoice("").id, "lmstudio|gemma")                                      // even when the default is OpenRouter
        XCTAssertNil(AppConfig.confidentialProblem(c.localChoice("").settings))
        XCTAssertTrue(AppConfig.confidentialProblem(c.choice("").settings)?.contains("confidential") ?? false)
        // .env names no LM Studio model at all: LM Studio's defaults (localhost, the loaded model), never OpenRouter
        let bare = AppConfig.resolve(values: ["OPENROUTER_API_KEY": "k"], envFile: nil)
        XCTAssertEqual(bare.choices.map(\.id), ["openrouter|anthropic/claude-fable-5.1"])                // the menu is unchanged
        let s = bare.localChoice("openrouter|anthropic/claude-fable-5.1").settings
        XCTAssertEqual(s.provider, .lmstudio)
        XCTAssertEqual(s.baseURL.absoluteString, "http://localhost:1234/v1")
        XCTAssertNil(s.model)
        XCTAssertNil(s.apiKey)
    }

    func testTrailingSlashAndBadExtraBody() {
        let c = AppConfig.resolve(values: ["LMSTUDIO_BASE_URL": "http://box:1234/v1/", "LLM_EXTRA_BODY": "nope"], envFile: nil)
        XCTAssertEqual(c.llm.baseURL.absoluteString, "http://box:1234/v1")
        XCTAssertNil(c.llm.extraBodyJSON)
        XCTAssertEqual(c.problems.count, 1)
    }
}

final class SSETests: XCTestCase {
    func testClassify() {
        XCTAssertEqual(SSE.classify(": OPENROUTER PROCESSING"), .ignore)
        XCTAssertEqual(SSE.classify(""), .ignore)
        XCTAssertEqual(SSE.classify("data: [DONE]"), .done)
        XCTAssertEqual(SSE.classify("data: {\"a\":1}"), .data("{\"a\":1}"))
    }

    func testDecodeContentAndReasoning() throws {
        let d = try SSE.decode(#"{"model":"m","choices":[{"delta":{"content":"Hi","reasoning_content":"hmm"},"finish_reason":null}]}"#)
        XCTAssertEqual(d?.content, "Hi")
        XCTAssertEqual(d?.reasoning, "hmm")
        XCTAssertEqual(d?.model, "m")
        let r = try SSE.decode(#"{"choices":[{"delta":{"reasoning":"or-style"},"finish_reason":"stop"}]}"#)
        XCTAssertEqual(r?.reasoning, "or-style")
        XCTAssertEqual(r?.finishReason, "stop")
    }

    func testDecodeErrorThrows() {
        XCTAssertThrowsError(try SSE.decode(#"{"error":{"message":"rate limited"}}"#))
    }

    func testErrorMessage() {
        XCTAssertEqual(SSE.errorMessage(from: Data(#"{"error":{"message":"bad key"}}"#.utf8)), "bad key")
        XCTAssertEqual(SSE.errorMessage(from: Data(#"{"error":"no model"}"#.utf8)), "no model")
    }

    func testRequestBodyMergesExtra() throws {
        let s = LLMSettings(provider: .openrouter, baseURL: URL(string: "https://openrouter.ai/api/v1")!, apiKey: "k",
                            model: "m", temperature: 0.2, maxTokens: 100, extraBodyJSON: #"{"reasoning":{"effort":"low"}}"#)
        let req = try LLMClient(settings: s).makeRequest(model: "m", messages: [["role": "user", "content": "hi"]])
        XCTAssertEqual(req.url?.absoluteString, "https://openrouter.ai/api/v1/chat/completions")
        XCTAssertEqual(req.value(forHTTPHeaderField: "Authorization"), "Bearer k")
        XCTAssertEqual(req.value(forHTTPHeaderField: "X-Title"), "Equation Explainer")
        let body = try JSONSerialization.jsonObject(with: req.httpBody!) as! [String: Any]
        XCTAssertEqual(body["stream"] as? Bool, true)
        XCTAssertEqual(body["max_tokens"] as? Int, 100)
        XCTAssertNotNil(body["reasoning"])
    }

    func testNoThinkAsksForTheAnswerWithoutReasoning() throws {
        let msgs = [["role": "user", "content": "hi"]]
        let local = LLMSettings(provider: .lmstudio, baseURL: URL(string: "http://localhost:1234/v1")!, apiKey: nil,
                                model: "q", temperature: nil, maxTokens: 8192, extraBodyJSON: #"{"reasoning_effort":"high"}"#)
        func body(_ r: URLRequest) throws -> [String: Any] { try JSONSerialization.jsonObject(with: r.httpBody!) as! [String: Any] }
        XCTAssertEqual(try body(LLMClient(settings: local).makeRequest(model: "q", messages: msgs))["reasoning_effort"] as? String, "high")
        XCTAssertEqual(try body(LLMClient(settings: local).makeRequest(model: "q", messages: msgs, noThink: true))["reasoning_effort"] as? String, "none")
        let remote = LLMSettings(provider: .openrouter, baseURL: URL(string: "https://openrouter.ai/api/v1")!, apiKey: "k",
                                 model: "m", temperature: nil, maxTokens: nil, extraBodyJSON: nil)
        let b = try body(LLMClient(settings: remote).makeRequest(model: "m", messages: msgs, noThink: true))
        XCTAssertEqual((b["reasoning"] as? [String: Any])?["effort"] as? String, "none")
        XCTAssertNil(b["reasoning_effort"])
    }
}

final class BoardStoreTests: XCTestCase {
    func testSaveListRenameDelete() throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("ee-test-\(UUID().uuidString)")
        defer { try? FileManager.default.removeItem(at: dir) }
        let store = BoardStore(dir: dir)
        let json = #"{"id":"b1","title":"Grover","createdAt":1000,"updatedAt":2000,"threads":{"root":{},"t1":{},"t2":{}}}"#
        let s = try store.save("b1", data: Data(json.utf8))
        XCTAssertEqual(s?.title, "Grover")
        XCTAssertEqual(s?.branchCount, 2)
        XCTAssertEqual(s?.confidential, false)
        XCTAssertEqual(BoardStore.summary(from: Data(#"{"id":"b9","confidential":true}"#.utf8))?.confidential, true)
        XCTAssertEqual(store.list().map(\.id), ["b1"])
        let renamed = try store.rename("b1", title: "QFT")
        XCTAssertEqual(BoardStore.summary(from: renamed)?.title, "QFT")
        XCTAssertThrowsError(try store.save("../evil", data: Data()))
        XCTAssertEqual(store.allJSON().count, 1)
        XCTAssertEqual(store.profileURL.lastPathComponent, "learner.json")
        XCTAssertEqual(store.profileURL.deletingLastPathComponent().path, dir.deletingLastPathComponent().path)
    }

    func testPapersAreStoredOnceByContentAndStayInTheirFolder() throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("ee-test-\(UUID().uuidString)")
        defer { try? FileManager.default.removeItem(at: dir) }
        let store = BoardStore(dir: dir)
        let pdf = Data("%PDF-1.4\n1 0 obj << >> endobj\n%%EOF\n".utf8)
        let a = try store.importPaper(data: pdf, name: "paper.pdf")
        let b = try store.importPaper(data: pdf, name: "copy.pdf")
        let file = try XCTUnwrap(a["file"] as? String)
        XCTAssertEqual(file, "p_59ad1790831d5ba1.pdf")                       // sha-256 prefix, as in the Linux app and the dev harness
        XCTAssertEqual(b["file"] as? String, file)                           // the same bytes are stored once
        XCTAssertEqual(b["name"] as? String, "copy.pdf")
        XCTAssertEqual(try Data(contentsOf: try XCTUnwrap(store.paperURL(file))), pdf)
        XCTAssertEqual(store.papersDir.deletingLastPathComponent().path, dir.path)
        XCTAssertEqual(store.list().count, 0)                                // papers are not boards
        XCTAssertNil(store.paperURL("../learner.json"))
        XCTAssertNil(store.paperURL("p_../../x.pdf"))
        XCTAssertThrowsError(try store.importPaper(data: Data("hello".utf8), name: "notes.txt"))
    }

    func testPrivateNotesLiveNextToBoardsOwnerOnly() throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("ee-test-\(UUID().uuidString)")
        defer { try? FileManager.default.removeItem(at: root) }
        let store = BoardStore(dir: root.appendingPathComponent("Boards"))
        XCTAssertEqual(store.notesURL.path, root.appendingPathComponent("learner-notes.json").path)
        try BoardStore.writePrivate(Data(#"{"version":1,"notes":[]}"#.utf8), to: store.notesURL)
        try BoardStore.writePrivate(Data(#"{"version":1,"notes":[{"id":"n1"}]}"#.utf8), to: store.notesURL)
        let attrs = try FileManager.default.attributesOfItem(atPath: store.notesURL.path)
        XCTAssertEqual((attrs[.posixPermissions] as? NSNumber)?.intValue, 0o600)
        XCTAssertTrue(try String(contentsOf: store.notesURL, encoding: .utf8).contains("n1"))
        XCTAssertFalse(store.list().contains { $0.id == "learner-notes" }, "notes must not show up as a board")
    }
}

final class PythonRunnerTests: XCTestCase {
    func testRunsCellWithExplicitInterpreter() async throws {
        guard let py = ["/opt/homebrew/bin/python3", "/usr/bin/python3"].first(where: { FileManager.default.isExecutableFile(atPath: $0) }) else {
            throw XCTSkip("no python3")
        }
        let tmp = FileManager.default.temporaryDirectory.appendingPathComponent("ee-py-\(UUID().uuidString)")
        defer { try? FileManager.default.removeItem(at: tmp) }
        let kit = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
            .deletingLastPathComponent().appendingPathComponent("shared/python")
        let runner = PythonRunner(supportDir: tmp, kitDir: kit)
        let settings = PythonSettings(interpreter: py, packages: [], timeout: 20)
        let ok = try await runner.run(id: "a", code: "print('$$x^2$$')\n", settings: settings) { _ in }
        XCTAssertEqual(ok.exitCode, 0)
        XCTAssertEqual(ok.stdout, "$$x^2$$\n")
        let bad = try await runner.run(id: "b", code: "x = 1\nraise ValueError('nope')\n", settings: settings) { _ in }
        XCTAssertEqual(bad.exitCode, 1)
        XCTAssertTrue(bad.stderr.contains("ValueError: nope"))
        XCTAssertTrue(bad.stderr.contains("raise ValueError"))
        XCTAssertFalse(bad.stderr.contains("runner.py"))
        let slow = try await runner.run(id: "c", code: "import time\ntime.sleep(30)\n",
                                        settings: PythonSettings(interpreter: py, packages: [], timeout: 1)) { _ in }
        XCTAssertTrue(slow.timedOut)
    }
}
