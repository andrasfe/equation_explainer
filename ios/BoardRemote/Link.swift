import CryptoKit
import Foundation
import Network
import Security
import UIKit

/// The Mac this phone is paired with: where to find it and the certificate it must present.
struct Pairing: Codable, Equatable {
    var host: String        // name.local: found on the Wi-Fi whatever the Mac's IP is
    var ips: [String]       // its addresses when it was paired, tried next
    var port: Int
    var fingerprint: String // SHA-256 of the Mac's certificate: nothing else is trusted
    var name: String
}

/// The token is the phone's key to the Mac: kept in the Keychain, on this device only.
enum Keychain {
    static let service = "dev.equationexplainer.remote"
    static func set(_ value: String?, for key: String) {
        let base: [String: Any] = [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: service, kSecAttrAccount as String: key]
        SecItemDelete(base as CFDictionary)
        guard let value else { return }
        var add = base
        add[kSecValueData as String] = Data(value.utf8)
        add[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        SecItemAdd(add as CFDictionary, nil)
    }
    static func get(_ key: String) -> String? {
        let q: [String: Any] = [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: service, kSecAttrAccount as String: key,
                                kSecReturnData as String: true, kSecMatchLimit as String: kSecMatchLimitOne]
        var out: CFTypeRef?
        guard SecItemCopyMatching(q as CFDictionary, &out) == errSecSuccess, let d = out as? Data else { return nil }
        return String(data: d, encoding: .utf8)
    }
}

struct LinkError: LocalizedError {
    let message: String
    var status = 0
    var errorDescription: String? { message }
}

/// Talks to the Mac's phone link over HTTPS, trusting only the certificate pinned at pairing.
/// Keeps the event stream open (reconnecting with backoff) and hands each event to the page.
@MainActor
final class Link: NSObject, ObservableObject {
    enum State: String { case unpaired, connecting, connected, offline }

    @Published private(set) var pairing: Pairing?
    @Published private(set) var state: State = .unpaired
    @Published var problem: String?
    @Published private(set) var macs: [String] = [] // Macs with the link on, seen on this Wi-Fi (for pairing by code)

    /// Each event from the Mac (JSON), and every change of state, for the page.
    var onEvent: ((String) -> Void)?
    var onState: ((State, String) -> Void)?

    private var token: String?
    private var session: URLSession!
    private var stream: URLSessionDataTask?
    private var buffer = Data()
    private var backoff: Double = 0.5
    private var retry: Task<Void, Never>?
    private var base: URL?            // the address that worked last
    private var trustOnFirstUse = false
    private var seenFingerprint: String?
    private var browser: NWBrowser?
    private var foreground = true

    override init() {
        super.init()
        let cfg = URLSessionConfiguration.ephemeral
        cfg.timeoutIntervalForRequest = 15
        cfg.waitsForConnectivity = false
        session = URLSession(configuration: cfg, delegate: self, delegateQueue: .main)
        if let d = UserDefaults.standard.data(forKey: "pairing"), let p = try? JSONDecoder().decode(Pairing.self, from: d) {
            pairing = p
            token = Keychain.get("token")
        }
        if pairing == nil || token == nil { pairing = nil; state = .unpaired }
    }

    // MARK: pairing

    /// eeboard://pair?host=…&ip=…&port=…&fp=…&code=…&name=… (the QR code on the Mac, opened by the Camera)
    func pair(url: URL) async {
        guard url.scheme == "eeboard", url.host == "pair",
              let q = URLComponents(url: url, resolvingAgainstBaseURL: false)?.queryItems else { return }
        let v = { (k: String) in q.first { $0.name == k }?.value ?? "" }
        guard let port = Int(v("port")), !v("fp").isEmpty, !v("code").isEmpty else { problem = "That is not a pairing code from the Mac."; return }
        let p = Pairing(host: v("host"), ips: v("ip").split(separator: ",").map(String.init), port: port,
                        fingerprint: v("fp").lowercased(), name: v("name").isEmpty ? "Mac" : v("name"))
        await pair(p, code: v("code"))
    }

    /// Pair by typing the code, with a Mac found on the Wi-Fi: its certificate is trusted on first use.
    func pair(service name: String, code: String) async {
        problem = nil
        guard let found = await ServiceResolver.resolve(name: name, type: "_eeboard._tcp.") else {
            problem = "Could not find \(name) on this network."; return
        }
        var p = Pairing(host: found.host, ips: found.ips, port: found.port, fingerprint: "", name: name)
        trustOnFirstUse = true
        defer { trustOnFirstUse = false }
        var reached: URL?
        var lastError: Error?
        for u in candidates(p) {
            seenFingerprint = nil
            do {
                _ = try await request("GET", "v1/hello", base: u, auth: false, timeout: 6)
                reached = u
                break
            } catch { lastError = error }
        }
        guard let reached, let fp = seenFingerprint else {
            problem = "Could not reach \(name): \(lastError?.localizedDescription ?? "no answer")"
            return
        }
        // the address that answered goes first next time
        if let h = reached.host, h != p.host, !p.ips.contains(h) { p.ips.insert(h, at: 0) }
        p.fingerprint = fp
        await pair(p, code: code)
    }

    private func pair(_ p: Pairing, code: String) async {
        problem = nil
        state = .connecting
        let previous = pairing
        pairing = p
        for b in candidates(p) {
            do {
                let r = try await request("POST", "v1/pair", ["code": code, "device": UIDevice.current.name], base: b, auth: false)
                guard let t = r["token"] as? String else { throw LinkError(message: "The Mac sent no token.") }
                token = t
                base = b
                Keychain.set(t, for: "token")
                UserDefaults.standard.set(try? JSONEncoder().encode(p), forKey: "pairing")
                backoff = 0.5
                connect()
                return
            } catch let e as LinkError where e.status == 403 {
                problem = e.message
                break
            } catch {
                problem = "Could not reach \(p.name): \(error.localizedDescription)"
            }
        }
        pairing = previous
        state = previous == nil ? .unpaired : .offline
        if previous != nil { connect() }
    }

    func unpair() {
        stream?.cancel()
        retry?.cancel()
        pairing = nil
        token = nil
        base = nil
        Keychain.set(nil, for: "token")
        UserDefaults.standard.removeObject(forKey: "pairing")
        setState(.unpaired)
    }

    private func candidates(_ p: Pairing) -> [URL] {
        var hosts = [String]()
        if let b = base?.host { hosts.append(b) }
        hosts += [p.host] + p.ips
        var seen = Set<String>()
        return hosts.filter { !$0.isEmpty && seen.insert($0).inserted }.compactMap { Self.url(host: $0, port: p.port) }
    }

    /// https://host:port, with an IPv6 address bracketed and its scope (fe80::1%en0) kept, percent-encoded.
    static func url(host: String, port: Int) -> URL? {
        var h = host
        if h.contains(":") && !h.hasPrefix("[") {
            h = "[" + h.replacingOccurrences(of: "%25", with: "%").replacingOccurrences(of: "%", with: "%25") + "]"
        }
        return URL(string: "https://\(h):\(port)")
    }

    // MARK: Bonjour: Macs with the link on

    func browse() {
        guard browser == nil else { return }
        let b = NWBrowser(for: .bonjour(type: "_eeboard._tcp", domain: nil), using: .tcp)
        b.browseResultsChangedHandler = { [weak self] results, _ in
            let names = results.compactMap { r -> String? in if case let .service(name, _, _, _) = r.endpoint { return name } else { return nil } }
            Task { @MainActor in self?.macs = Array(Set(names)).sorted() }
        }
        b.start(queue: .main)
        browser = b
    }

    func stopBrowsing() { browser?.cancel(); browser = nil }

    // MARK: the event stream

    func setForeground(_ fg: Bool) {
        foreground = fg
        if fg { backoff = 0.5; connect() } else { stream?.cancel(); stream = nil; retry?.cancel() }
    }

    func connect() {
        guard foreground, let p = pairing, token != nil else { setState(pairing == nil ? .unpaired : .offline); return }
        retry?.cancel()
        stream?.cancel()
        setState(state == .connected ? .connected : .connecting)
        let urls = candidates(p)
        Task {
            // the first address that answers (the Mac's name, else the addresses it had)
            for u in urls {
                if (try? await request("GET", "v1/hello", base: u, auth: false, timeout: 4)) != nil {
                    base = u
                    openStream(u)
                    return
                }
            }
            scheduleRetry()
        }
    }

    private func openStream(_ u: URL) {
        var r = URLRequest(url: u.appendingPathComponent("v1/events"))
        r.setValue("Bearer \(token ?? "")", forHTTPHeaderField: "Authorization")
        r.timeoutInterval = 60 // the Mac pings every 15 s
        buffer.removeAll()
        let t = session.dataTask(with: r)
        stream = t
        t.resume()
    }

    private func scheduleRetry() {
        setState(.offline)
        let wait = backoff
        backoff = min(8, backoff * 2)
        retry = Task { [weak self] in
            try? await Task.sleep(nanoseconds: UInt64(wait * 1e9))
            if !Task.isCancelled { self?.connect() }
        }
    }

    private func setState(_ s: State) {
        state = s
        onState?(s, pairing?.name ?? "")
    }

    // MARK: commands

    /// A command for the Mac (the page's EE.remote.handle, or the board list): its JSON reply.
    func call(_ name: String, _ args: [String: Any]) async throws -> [String: Any] {
        guard let p = pairing, token != nil else { throw LinkError(message: "Not paired with a Mac.") }
        guard let b = base ?? candidates(p).first else { throw LinkError(message: "The Mac is out of reach.") }
        return try await request("POST", "v1/cmd", ["name": name, "args": args], base: b)
    }

    /// A paper's PDF, for the page's viewer.
    func paper(_ file: String) async throws -> Data {
        guard let b = base else { throw LinkError(message: "The Mac is out of reach.") }
        var r = URLRequest(url: b.appendingPathComponent("papers").appendingPathComponent(file))
        r.setValue("Bearer \(token ?? "")", forHTTPHeaderField: "Authorization")
        r.timeoutInterval = 60
        let (data, resp) = try await session.data(for: r)
        guard (resp as? HTTPURLResponse)?.statusCode == 200 else { throw LinkError(message: "The Mac could not send the paper.") }
        return data
    }

    private func request(_ method: String, _ path: String, _ body: [String: Any]? = nil, base: URL, auth: Bool = true,
                         timeout: TimeInterval = 15) async throws -> [String: Any] {
        var r = URLRequest(url: base.appendingPathComponent(path))
        r.httpMethod = method
        r.timeoutInterval = timeout
        if auth, let token { r.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization") }
        if let body {
            r.httpBody = try JSONSerialization.data(withJSONObject: body)
            r.setValue("application/json", forHTTPHeaderField: "Content-Type")
        }
        let (data, resp) = try await session.data(for: r)
        let status = (resp as? HTTPURLResponse)?.statusCode ?? 0
        let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] ?? [:]
        if status == 401, auth { lockedOut() }
        guard (200..<300).contains(status) else { throw LinkError(message: obj["error"] as? String ?? "The Mac said \(status).", status: status) }
        return obj
    }

    private func lockedOut() {
        problem = "\(pairing?.name ?? "The Mac") no longer knows this phone. Pair it again."
        unpair()
    }
}

extension Link: URLSessionDataDelegate {
    /// Trust exactly the Mac's certificate (its fingerprint came in the QR code), never a CA or anything else.
    nonisolated func urlSession(_ session: URLSession, didReceive challenge: URLAuthenticationChallenge) async
        -> (URLSession.AuthChallengeDisposition, URLCredential?) {
        await check(challenge)
    }

    nonisolated func urlSession(_ session: URLSession, task: URLSessionTask, didReceive challenge: URLAuthenticationChallenge) async
        -> (URLSession.AuthChallengeDisposition, URLCredential?) {
        await check(challenge)
    }

    private nonisolated func check(_ challenge: URLAuthenticationChallenge) async -> (URLSession.AuthChallengeDisposition, URLCredential?) {
        guard challenge.protectionSpace.authenticationMethod == NSURLAuthenticationMethodServerTrust,
              let trust = challenge.protectionSpace.serverTrust,
              let cert = (SecTrustCopyCertificateChain(trust) as? [SecCertificate])?.first else { return (.cancelAuthenticationChallenge, nil) }
        let fp = SHA256.hash(data: SecCertificateCopyData(cert) as Data).map { String(format: "%02x", $0) }.joined()
        let ok = await MainActor.run { () -> Bool in
            if self.trustOnFirstUse { self.seenFingerprint = fp; return true }
            return fp == self.pairing?.fingerprint
        }
        return ok ? (.useCredential, URLCredential(trust: trust)) : (.cancelAuthenticationChallenge, nil)
    }

    nonisolated func urlSession(_ session: URLSession, dataTask: URLSessionDataTask, didReceive response: URLResponse) async
        -> URLSession.ResponseDisposition {
        let status = (response as? HTTPURLResponse)?.statusCode ?? 0
        await MainActor.run {
            guard dataTask === self.stream else { return }
            if status == 200 { self.backoff = 0.5; self.setState(.connected) } else if status == 401 { self.lockedOut() }
        }
        return status == 200 ? .allow : .cancel
    }

    nonisolated func urlSession(_ session: URLSession, dataTask: URLSessionDataTask, didReceive data: Data) {
        MainActor.assumeIsolated {
            guard dataTask === stream else { return }
            buffer.append(data)
            let sep = Data("\n\n".utf8)
            while let r = buffer.range(of: sep) {
                let block = String(decoding: buffer[buffer.startIndex..<r.lowerBound], as: UTF8.self)
                buffer.removeSubrange(buffer.startIndex..<r.upperBound)
                let json = block.split(separator: "\n", omittingEmptySubsequences: false).filter { $0.hasPrefix("data: ") }.map { $0.dropFirst(6) }.joined(separator: "\n")
                if !json.isEmpty { onEvent?(json) }
            }
        }
    }

    nonisolated func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        MainActor.assumeIsolated {
            guard task === stream else { return }
            stream = nil
            if foreground, pairing != nil { scheduleRetry() }
        }
    }
}

/// Looks a Mac up by its Bonjour name: its host name (name.local) and IPv4 addresses, without connecting to it.
@MainActor
final class ServiceResolver: NSObject, NetServiceDelegate {
    struct Found { let host: String; let ips: [String]; let port: Int }
    private let service: NetService
    private var done: ((Found?) -> Void)?
    private var keep: ServiceResolver?

    private init(name: String, type: String) {
        service = NetService(domain: "local.", type: type, name: name)
        super.init()
        service.delegate = self
    }

    static func resolve(name: String, type: String, timeout: TimeInterval = 6) async -> Found? {
        await withCheckedContinuation { cont in
            let r = ServiceResolver(name: name, type: type)
            r.keep = r
            r.done = { cont.resume(returning: $0) }
            r.service.schedule(in: .main, forMode: .common)
            r.service.resolve(withTimeout: timeout)
            DispatchQueue.main.asyncAfter(deadline: .now() + timeout + 0.5) { r.finish() }
        }
    }

    private func finish() {
        guard let done else { return }
        self.done = nil
        service.stop()
        let host = service.hostName.map { $0.hasSuffix(".") ? String($0.dropLast()) : $0 } ?? ""
        var seen = Set<String>()
        let ips = (service.addresses ?? []).compactMap(Self.ipv4).filter { seen.insert($0).inserted }
        done((host.isEmpty && ips.isEmpty) || service.port <= 0 ? nil : Found(host: host, ips: ips, port: service.port))
        keep = nil
    }

    private static func ipv4(_ d: Data) -> String? {
        d.withUnsafeBytes { raw -> String? in
            guard let sa = raw.baseAddress?.assumingMemoryBound(to: sockaddr.self), sa.pointee.sa_family == sa_family_t(AF_INET) else { return nil }
            var h = [CChar](repeating: 0, count: Int(NI_MAXHOST))
            guard getnameinfo(sa, socklen_t(d.count), &h, socklen_t(h.count), nil, 0, NI_NUMERICHOST) == 0 else { return nil }
            return String(cString: h)
        }
    }

    nonisolated func netServiceDidResolveAddress(_ sender: NetService) {
        // more addresses may follow the first: give them a moment
        MainActor.assumeIsolated { DispatchQueue.main.asyncAfter(deadline: .now() + 0.4) { self.finish() } }
    }

    nonisolated func netService(_ sender: NetService, didNotResolve errorDict: [String: NSNumber]) {
        MainActor.assumeIsolated { finish() }
    }
}
