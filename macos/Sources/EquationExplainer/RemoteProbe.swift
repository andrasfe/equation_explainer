import CryptoKit
import Foundation

/// The self test's stand-in for a phone: pairs over loopback, pinning the link's certificate as the iOS app does,
/// keeps the event stream open and collects what arrives, and sends commands.
@MainActor
final class RemoteProbe: NSObject, URLSessionDataDelegate {
    private let base: URL
    private let fingerprint: String
    private var session: URLSession!
    private var token = ""
    private var buffer = ""
    private(set) var events: [[String: Any]] = []
    private var stream: URLSessionDataTask?
    private(set) var pinnedOK = false

    init(port: UInt16, fingerprint: String) {
        base = URL(string: "https://127.0.0.1:\(port)")!
        self.fingerprint = fingerprint
        super.init()
        session = URLSession(configuration: .ephemeral, delegate: self, delegateQueue: .main)
    }

    nonisolated func urlSession(_ session: URLSession, didReceive challenge: URLAuthenticationChallenge) async
        -> (URLSession.AuthChallengeDisposition, URLCredential?) {
        guard challenge.protectionSpace.authenticationMethod == NSURLAuthenticationMethodServerTrust,
              let trust = challenge.protectionSpace.serverTrust,
              let cert = (SecTrustCopyCertificateChain(trust) as? [SecCertificate])?.first else { return (.cancelAuthenticationChallenge, nil) }
        let fp = SHA256.hash(data: SecCertificateCopyData(cert) as Data).map { String(format: "%02x", $0) }.joined()
        let ok = await MainActor.run { () -> Bool in
            let ok = fp == self.fingerprint
            if ok { self.pinnedOK = true }
            return ok
        }
        return ok ? (.useCredential, URLCredential(trust: trust)) : (.cancelAuthenticationChallenge, nil)
    }

    func request(_ method: String, _ path: String, _ body: [String: Any]? = nil, auth: Bool = true) async throws -> (Int, [String: Any]) {
        var r = URLRequest(url: base.appendingPathComponent(path))
        r.httpMethod = method
        if auth, !token.isEmpty { r.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization") }
        if let body {
            r.httpBody = try JSONSerialization.data(withJSONObject: body)
            r.setValue("application/json", forHTTPHeaderField: "Content-Type")
        }
        let (data, resp) = try await session.data(for: r)
        let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] ?? [:]
        return ((resp as? HTTPURLResponse)?.statusCode ?? 0, obj)
    }

    func pair(code: String) async throws -> [String: Any] {
        let (unauth, _) = try await request("POST", "v1/cmd", ["name": "snapshot"], auth: false)
        let (wrong, _) = try await request("POST", "v1/pair", ["code": code == "000000" ? "111111" : "000000", "device": "self test"])
        let (status, obj) = try await request("POST", "v1/pair", ["code": code, "device": "self test"])
        token = obj["token"] as? String ?? ""
        return ["unauthorized": unauth, "wrongCode": wrong, "paired": status, "hasToken": !token.isEmpty, "pinned": pinnedOK]
    }

    func open() {
        var r = URLRequest(url: base.appendingPathComponent("v1/events"))
        r.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        r.timeoutInterval = 600
        stream = session.dataTask(with: r)
        stream?.resume()
    }

    nonisolated func urlSession(_ session: URLSession, dataTask: URLSessionDataTask, didReceive data: Data) {
        MainActor.assumeIsolated {
            buffer += String(decoding: data, as: UTF8.self)
            while let end = buffer.range(of: "\n\n") {
                let block = String(buffer[..<end.lowerBound])
                buffer.removeSubrange(..<end.upperBound)
                let json = block.split(separator: "\n").filter { $0.hasPrefix("data: ") }.map { $0.dropFirst(6) }.joined(separator: "\n")
                if let obj = (try? JSONSerialization.jsonObject(with: Data(json.utf8))) as? [String: Any] { events.append(obj) }
            }
        }
    }

    func take() -> [[String: Any]] { defer { events.removeAll() }; return events }

    func close() {
        stream?.cancel()
        session.invalidateAndCancel()
    }
}
