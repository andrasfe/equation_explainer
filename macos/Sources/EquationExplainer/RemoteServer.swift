import AppKit
import CryptoKit
import EECore
import Foundation
import Network
import Security

/// The Mac's TLS identity for the phone link: a self-signed certificate made with the system's openssl and kept
/// owner-only next to the boards' app data. Phones pin its SHA-256 fingerprint when they pair (it is in the QR code).
/// iOS refuses a server certificate outright, even after "visit this website", unless it names the server in
/// subjectAltName, is marked for TLS servers and lasts at most 825 days, so it has all three and is remade a month
/// before it runs out (phones then pair again).
enum RemoteIdentity {
    struct Loaded { let identity: SecIdentity; let fingerprint: String }

    static func load(dir: URL, names: [String], ips: [String]) throws -> Loaded {
        let fm = FileManager.default
        try fm.createDirectory(at: dir, withIntermediateDirectories: true)
        try? fm.setAttributes([.posixPermissions: 0o700], ofItemAtPath: dir.path)
        for old in ["identity.p12", "identity.pass"] { try? fm.removeItem(at: dir.appendingPathComponent(old)) } // pre-iOS-rules
        let p12 = dir.appendingPathComponent("tls.p12"), pass = dir.appendingPathComponent("tls.pass")
        let pem = dir.appendingPathComponent("tls.pem")
        let fresh = fm.fileExists(atPath: pem.path) && (try? run(["x509", "-checkend", "2592000", "-noout", "-in", pem.path])) != nil
        if !fresh || !fm.fileExists(atPath: p12.path) || !fm.fileExists(atPath: pass.path) {
            try make(p12: p12, pass: pass, pem: pem, names: names, ips: ips)
        }
        let passphrase = try String(contentsOf: pass, encoding: .utf8).trimmingCharacters(in: .whitespacesAndNewlines)
        var options: [String: Any] = [kSecImportExportPassphrase as String: passphrase]
        if #available(macOS 15.0, *) { options[kSecImportToMemoryOnly as String] = true }
        var items: CFArray?
        let status = SecPKCS12Import(try Data(contentsOf: p12) as CFData, options as CFDictionary, &items)
        guard status == errSecSuccess, let first = (items as? [[String: Any]])?.first,
              let idRef = first[kSecImportItemIdentity as String] else {
            throw NSError(domain: "EE", code: 20, userInfo: [NSLocalizedDescriptionKey: "Could not load the phone link certificate (\(status))."])
        }
        let identity = idRef as! SecIdentity // swiftlint:disable:this force_cast
        var cert: SecCertificate?
        SecIdentityCopyCertificate(identity, &cert)
        guard let cert else { throw NSError(domain: "EE", code: 21, userInfo: [NSLocalizedDescriptionKey: "The phone link certificate is unreadable."]) }
        let der = SecCertificateCopyData(cert) as Data
        return Loaded(identity: identity, fingerprint: SHA256.hash(data: der).map { String(format: "%02x", $0) }.joined())
    }

    private static func make(p12: URL, pass: URL, pem: URL, names: [String], ips: [String]) throws {
        let key = p12.deletingLastPathComponent().appendingPathComponent("key.pem")
        defer { try? FileManager.default.removeItem(at: key) }
        let passphrase = (0..<24).map { _ in String(format: "%02x", UInt8.random(in: .min ... .max)) }.joined()
        let alt = (["localhost"] + names).map { "DNS:" + $0 } + (["127.0.0.1"] + ips).map { "IP:" + $0 }
        try run(["req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key.path, "-out", pem.path, "-days", "825",
                 "-subj", "/CN=Equation Explainer phone link",
                 "-addext", "subjectAltName=" + alt.joined(separator: ","),
                 "-addext", "extendedKeyUsage=serverAuth",
                 "-addext", "keyUsage=critical,digitalSignature,keyEncipherment",
                 "-addext", "basicConstraints=critical,CA:FALSE"])
        try run(["pkcs12", "-export", "-inkey", key.path, "-in", pem.path, "-out", p12.path, "-passout", "pass:" + passphrase,
                 "-name", "Equation Explainer phone link"])
        try BoardStore.writePrivate(Data(passphrase.utf8), to: pass)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: p12.path)
    }

    private static func run(_ args: [String]) throws {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/usr/bin/openssl")
        p.arguments = args
        p.standardOutput = FileHandle.nullDevice
        let err = Pipe()
        p.standardError = err
        try p.run()
        p.waitUntilExit()
        guard p.terminationStatus == 0 else {
            let msg = String(decoding: err.fileHandleForReading.readDataToEndOfFile(), as: UTF8.self)
            throw NSError(domain: "EE", code: 22, userInfo: [NSLocalizedDescriptionKey: "openssl \(args[0]) failed: \(msg.prefix(300))"])
        }
    }
}

/// The phone link: an HTTPS server on the local network that mirrors the board to paired phones and takes their input.
/// Off until turned on (Board ▸ Phone Link…). Only devices on the same local network as the Mac's Wi-Fi/Ethernet get a
/// connection at all; everything but the hello and the pairing needs a paired phone's token.
///   GET  /v1/hello                → who this is (no secrets)
///   POST /v1/pair {code, device}  → {token}; also sets the ee_t cookie for a browser
///   GET  /v1/events               → server-sent events: the board's state, then patches as it changes
///   POST /v1/cmd {name, args}     → run a phone command on the Mac (the page does the work: model calls stay here)
///   GET  /papers/<file>           → a paper's PDF
///   GET  /m, /js/…, /css/…        → the phone page itself, for a browser
@MainActor
final class RemoteServer: ObservableObject {
    static let service = "_eeboard._tcp"
    static let preferredPort: UInt16 = 51791

    @Published private(set) var running = false
    @Published private(set) var port: UInt16?
    @Published private(set) var clients = 0
    @Published private(set) var problem: String?
    @Published private(set) var code = ""
    @Published private(set) var devices: [RemoteAccess.Device] = []
    @Published var enabled: Bool {
        didSet {
            guard enabled != oldValue else { return }
            if persist { UserDefaults.standard.set(enabled, forKey: "remoteEnabled") }
            enabled ? start() : stop()
        }
    }
    private(set) var fingerprint = ""

    weak var model: AppModel?
    let access: RemoteAccess
    private let dataDir: URL
    private let webRoot: URL
    private let persist: Bool
    private var listener: NWListener?
    private var conns: [ObjectIdentifier: RemoteConnection] = [:]
    private var streams: [ObjectIdentifier: RemoteConnection] = [:]
    private var heartbeat: Timer?
    private var anyPort = false

    init(dataDir: URL, webRoot: URL, persist: Bool) {
        self.dataDir = dataDir
        self.webRoot = webRoot.standardizedFileURL
        access = RemoteAccess(file: dataDir.appendingPathComponent("remote/devices.json"))
        // EE_REMOTE=1 (development): on for this run, never remembered, the pairing code printed to stderr
        let dev = ProcessInfo.processInfo.environment["EE_REMOTE"] == "1"
        self.persist = persist && !dev
        enabled = dev || (persist && UserDefaults.standard.bool(forKey: "remoteEnabled"))
        devices = access.devices
        if enabled { DispatchQueue.main.async { [weak self] in self?.start() } }
    }

    // MARK: what the Phone Link window shows

    var computerName: String { Host.current().localizedName ?? "Mac" }
    /// The Mac's Bonjour host name (name.local), which a phone resolves on the local network whatever the IP is.
    var localHostName: String {
        var n = ProcessInfo.processInfo.hostName
        if !n.hasSuffix(".local") { n = (n.split(separator: ".").first.map(String.init) ?? n) + ".local" }
        return n
    }
    /// The Mac's IPv4 addresses on Wi-Fi/Ethernet.
    var addresses: [String] {
        LANPolicy.interfaces().filter { $0.address.count == 4 && !$0.name.hasPrefix("lo") }.map { $0.address.map(String.init).joined(separator: ".") }
    }

    /// The link the phone's camera opens: the app pairs with this Mac, pinning its certificate.
    var pairingURL: String? {
        guard let port, running else { return nil }
        var c = URLComponents()
        c.scheme = "eeboard"
        c.host = "pair"
        c.queryItems = [URLQueryItem(name: "host", value: localHostName), URLQueryItem(name: "ip", value: addresses.joined(separator: ",")),
                        URLQueryItem(name: "port", value: String(port)), URLQueryItem(name: "fp", value: fingerprint),
                        URLQueryItem(name: "code", value: code), URLQueryItem(name: "name", value: computerName)]
        return c.url?.absoluteString
    }

    func refreshCode() { code = access.currentCode() }
    func newCode() { code = access.newCode() }
    func forget(_ id: String) {
        access.forget(id)
        devices = access.devices
        for c in streams.values where c.deviceId == id { c.close() } // locked out at once
    }

    // MARK: lifecycle

    func start() {
        guard listener == nil else { return }
        problem = nil
        do {
            let id = try RemoteIdentity.load(dir: dataDir.appendingPathComponent("remote", isDirectory: true),
                                             names: [localHostName], ips: addresses)
            fingerprint = id.fingerprint
            let tls = NWProtocolTLS.Options()
            sec_protocol_options_set_local_identity(tls.securityProtocolOptions, sec_identity_create(id.identity)!)
            sec_protocol_options_set_min_tls_protocol_version(tls.securityProtocolOptions, .TLSv12)
            let tcp = NWProtocolTCP.Options()
            tcp.enableKeepalive = true
            tcp.keepaliveIdle = 20
            let params = NWParameters(tls: tls, tcp: tcp)
            params.includePeerToPeer = false
            params.allowLocalEndpointReuse = true
            let l: NWListener
            if !anyPort, let p = NWEndpoint.Port(rawValue: Self.preferredPort), let fixed = try? NWListener(using: params, on: p) { l = fixed } else { l = try NWListener(using: params) }
            l.service = NWListener.Service(name: computerName, type: Self.service)
            l.newConnectionHandler = { [weak self] c in MainActor.assumeIsolated { self?.accept(c) } }
            l.stateUpdateHandler = { [weak self] st in MainActor.assumeIsolated { self?.listenerState(st) } }
            l.start(queue: .main)
            listener = l
            refreshCode()
        } catch {
            problem = error.localizedDescription
            NSLog("phone link failed to start: %@", error.localizedDescription)
        }
    }

    func stop() {
        listener?.cancel()
        listener = nil
        for c in conns.values { c.close() }
        conns.removeAll()
        streams.removeAll()
        heartbeat?.invalidate()
        heartbeat = nil
        running = false
        port = nil
        clientsChanged()
    }

    private func listenerState(_ st: NWListener.State) {
        switch st {
        case .ready:
            running = true
            port = listener?.port?.rawValue
            if ProcessInfo.processInfo.environment["EE_REMOTE"] == "1" {
                FileHandle.standardError.write(Data("[remote] listening on \(port ?? 0), code \(code), fingerprint \(fingerprint)\n".utf8))
            }
            if heartbeat == nil {
                heartbeat = Timer.scheduledTimer(withTimeInterval: 15, repeats: true) { [weak self] _ in
                    MainActor.assumeIsolated { self?.ping() }
                }
            }
        case .failed(let e):
            if case .posix(.EADDRINUSE) = e, !anyPort { // the usual port is taken (another copy of the app): any port will do
                anyPort = true
                listener?.cancel()
                listener = nil
                start()
                return
            }
            problem = "The phone link stopped: \(e.localizedDescription)"
            listener?.cancel()
            listener = nil
            running = false
            port = nil
        case .cancelled:
            running = false
        default: break
        }
    }

    private func accept(_ c: NWConnection) {
        // same local network only: refuse before a single byte (or the TLS handshake) is exchanged
        guard case let .hostPort(host, _) = c.endpoint, Self.allowed(host) else {
            NSLog("phone link: refused %@ (not on this local network)", "\(c.endpoint)")
            c.cancel()
            return
        }
        let rc = RemoteConnection(c, server: self)
        conns[ObjectIdentifier(rc)] = rc
        rc.start()
    }

    static func allowed(_ host: NWEndpoint.Host) -> Bool {
        let ifs = LANPolicy.interfaces()
        switch host {
        case .ipv4(let a): return LANPolicy.allows(address: Array(a.rawValue), interfaces: ifs)
        case .ipv6(let a): return LANPolicy.allows(address: Array(a.rawValue), scope: a.interface?.name, interfaces: ifs)
        default: return false
        }
    }

    func closed(_ rc: RemoteConnection) {
        conns[ObjectIdentifier(rc)] = nil
        if streams.removeValue(forKey: ObjectIdentifier(rc)) != nil { clientsChanged() }
    }

    private func clientsChanged() {
        clients = streams.count
        model?.web.call("EE.native.remote", ["clients": clients])
    }

    private func ping() {
        for c in streams.values { c.send(HTTPResponse.chunk(Data(": ping\n\n".utf8))) }
    }

    /// The page's state or a patch, to every phone watching.
    func broadcast(_ json: String) {
        guard !streams.isEmpty else { return }
        let data = HTTPResponse.event(json)
        for c in streams.values { c.send(data) }
    }

    // MARK: routes

    func route(_ req: HTTPRequest, _ rc: RemoteConnection) async {
        let keep = req.keepAlive
        let reply = { (data: Data) in rc.send(data, close: !keep) }
        let fail = { (status: Int, msg: String) in reply(HTTPResponse.json(["error": msg], status: status, keepAlive: keep)) }

        switch (req.method, req.path) {
        case ("GET", "/v1/hello"):
            return reply(HTTPResponse.json(["app": "equation-explainer", "name": computerName, "version": 1], keepAlive: keep))
        case ("POST", "/v1/pair"):
            let body = (try? JSONSerialization.jsonObject(with: req.body)) as? [String: Any] ?? [:]
            guard let token = access.pair(code: body["code"] as? String ?? "", device: body["device"] as? String ?? "Phone") else {
                return fail(403, "That code is wrong or has expired. Open Board ▸ Phone Link… on the Mac for the current one.")
            }
            devices = access.devices
            code = access.currentCode() // the used code is gone: show the next
            return reply(HTTPResponse.json(["token": token, "name": computerName], keepAlive: keep,
                                           extra: [("Set-Cookie", "ee_t=\(token); Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age=31536000")]))
        case ("GET", "/"):
            return reply(HTTPResponse.make(302, type: "text/plain", body: Data(), keepAlive: keep, extra: [("Location", "/m")]))
        case ("GET", "/m"), ("GET", "/mobile.html"):
            return serveStatic("mobile.html", reply: reply, fail: fail, keep: keep)
        case ("GET", let p) where ["/js/", "/css/", "/vendor/", "/fonts/", "/img/"].contains(where: { p.hasPrefix($0) }):
            return serveStatic(String(p.dropFirst()), reply: reply, fail: fail, keep: keep)
        default: break
        }

        // everything else: a paired phone only
        guard let device = access.device(token: req.token) else { return fail(401, "Not paired with this Mac.") }
        rc.deviceId = device.id
        guard let model else { return fail(503, "The app is shutting down.") }

        switch (req.method, req.path) {
        case ("GET", "/v1/events"):
            rc.streaming = true
            rc.send(HTTPResponse.head(200, [("Content-Type", "text/event-stream"), ("Cache-Control", "no-store"),
                                            ("Transfer-Encoding", "chunked"), ("Connection", "keep-alive"), ("X-Accel-Buffering", "no")]))
            let hello = (try? JSONSerialization.data(withJSONObject: ["type": "hello", "name": computerName])).map { String(decoding: $0, as: UTF8.self) } ?? "{}"
            rc.send(HTTPResponse.event(hello))
            streams[ObjectIdentifier(rc)] = rc // patches from now on…
            clientsChanged()
            if let state = await snapshot() { rc.send(HTTPResponse.event(state)) } // …after the whole state (a patch before it is simply newer or ignored)
        case ("POST", "/v1/cmd"):
            guard let cmd = (try? JSONSerialization.jsonObject(with: req.body)) as? [String: Any], let name = cmd["name"] as? String else {
                return fail(400, "Malformed command.")
            }
            do {
                let result = try await command(name, cmd["args"] as? [String: Any] ?? [:], model: model)
                reply(HTTPResponse.json(result ?? ["ok": true], keepAlive: keep))
            } catch {
                fail(409, error.localizedDescription)
            }
        case ("GET", let p) where p.hasPrefix("/papers/"):
            guard let f = model.store.paperURL(String(p.dropFirst("/papers/".count))), let data = try? Data(contentsOf: f) else {
                return fail(404, "No such paper.")
            }
            reply(HTTPResponse.make(200, type: "application/pdf", body: data, keepAlive: keep))
        default:
            fail(404, "Not found.")
        }
    }

    private func serveStatic(_ rel: String, reply: (Data) -> Void, fail: (Int, String) -> Void, keep: Bool) {
        let file = webRoot.appendingPathComponent(rel).standardizedFileURL
        guard file.path.hasPrefix(webRoot.path + "/"), let data = try? Data(contentsOf: file) else { return fail(404, "Not found.") }
        let type = LocalSchemeHandler.mime[file.pathExtension.lowercased()] ?? "application/octet-stream"
        reply(HTTPResponse.make(200, type: type, body: data, keepAlive: keep))
    }

    private func snapshot() async -> String? {
        let r = try? await model?.web.webView.callAsyncJavaScript("return EE.remote ? EE.remote.snapshot() : null", arguments: [:], in: nil, contentWorld: .page)
        return r as? String
    }

    /// A phone command: the board list and switching boards are the Mac's; the rest is the page's (EE.remote.handle).
    private func command(_ name: String, _ args: [String: Any], model: AppModel) async throws -> [String: Any]? {
        switch name {
        case "boards":
            return ["boards": model.boards.map { ["id": $0.id, "title": $0.title, "updatedAt": $0.updatedAt.timeIntervalSince1970 * 1000, "confidential": $0.confidential] },
                    "current": model.currentId ?? ""]
        case "openBoard":
            let id = args["id"] as? String ?? ""
            guard model.boards.contains(where: { $0.id == id }) else { throw NSError(domain: "EE", code: 23, userInfo: [NSLocalizedDescriptionKey: "No such board."]) }
            model.open(id)
            for _ in 0..<40 where model.currentId != id { try await Task.sleep(nanoseconds: 50_000_000) }
            return ["ok": model.currentId == id]
        case "newBoard":
            model.newBoard()
            return ["ok": true]
        default:
            let r = try await model.web.webView.callAsyncJavaScript("return await EE.remote.handle(c)", arguments: ["c": ["name": name, "args": args]],
                                                                   in: nil, contentWorld: .page)
            return r as? [String: Any]
        }
    }
}

/// One TCP/TLS connection: reads HTTP/1.1 requests one at a time (keep-alive), or stays open as an event stream.
@MainActor
final class RemoteConnection {
    private let conn: NWConnection
    private weak var server: RemoteServer?
    private var buffer = Data()
    private var busy = false
    private var done = false
    var streaming = false
    var deviceId: String?

    init(_ conn: NWConnection, server: RemoteServer) {
        self.conn = conn
        self.server = server
    }

    func start() {
        conn.stateUpdateHandler = { [weak self] st in
            MainActor.assumeIsolated {
                switch st {
                case .failed, .cancelled: self?.close()
                default: break
                }
            }
        }
        conn.start(queue: .main)
        receive()
    }

    private func receive() {
        conn.receive(minimumIncompleteLength: 1, maximumLength: 1 << 16) { [weak self] data, _, complete, error in
            MainActor.assumeIsolated {
                guard let self, !self.done else { return }
                if let data, !data.isEmpty { self.buffer.append(data) }
                if complete || error != nil { self.close(); return }
                self.pump()
                self.receive()
            }
        }
    }

    private func pump() {
        guard !busy, !done, !streaming, let server else { return }
        do {
            guard let (req, n) = try HTTPRequest.parse(buffer) else { return }
            buffer.removeSubrange(buffer.startIndex..<buffer.index(buffer.startIndex, offsetBy: n))
            busy = true
            Task { @MainActor in
                await server.route(req, self)
                self.busy = false
                self.pump()
            }
        } catch {
            send(HTTPResponse.json(["error": "Bad request."], status: 400, keepAlive: false), close: true)
        }
    }

    func send(_ data: Data, close: Bool = false) {
        guard !done else { return }
        conn.send(content: data, completion: .contentProcessed { [weak self] _ in
            if close { MainActor.assumeIsolated { self?.close() } }
        })
    }

    func close() {
        guard !done else { return }
        done = true
        conn.cancel()
        server?.closed(self)
    }
}
