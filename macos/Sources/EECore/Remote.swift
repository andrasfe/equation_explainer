import CryptoKit
import Foundation

// The phone link: the pieces of the Mac's link server that do not need the network stack, so they can be tested.
// HTTP/1.1 request parsing and response framing, the "same local network only" rule, and pairing (one-time code → token).

// MARK: HTTP

public enum HTTPError: Error { case malformed, tooLarge }

public struct HTTPRequest {
    public var method: String
    public var path: String
    public var query: [String: String]
    /// Header names lowercased.
    public var headers: [String: String]
    public var body: Data

    public var keepAlive: Bool { headers["connection"]?.lowercased() != "close" }

    /// A cookie sent with the request.
    public func cookie(_ name: String) -> String? {
        for part in (headers["cookie"] ?? "").split(separator: ";") {
            let kv = part.split(separator: "=", maxSplits: 1).map { $0.trimmingCharacters(in: .whitespaces) }
            if kv.count == 2, kv[0] == name { return kv[1] }
        }
        return nil
    }

    /// The bearer token, or the `ee_t` cookie a paired browser carries.
    public var token: String? {
        if let a = headers["authorization"], a.lowercased().hasPrefix("bearer ") { return String(a.dropFirst(7)).trimmingCharacters(in: .whitespaces) }
        return cookie("ee_t")
    }

    /// Parse one request from the front of `buffer`: the request and how many bytes it took, or nil while incomplete.
    public static func parse(_ buffer: Data, maxHeader: Int = 32 << 10, maxBody: Int = 32 << 20) throws -> (HTTPRequest, Int)? {
        let sep = Data("\r\n\r\n".utf8)
        guard let end = buffer.range(of: sep) else {
            if buffer.count > maxHeader { throw HTTPError.tooLarge }
            return nil
        }
        guard let head = String(data: buffer[buffer.startIndex..<end.lowerBound], encoding: .utf8) else { throw HTTPError.malformed }
        var lines = head.components(separatedBy: "\r\n")
        let first = lines.removeFirst().split(separator: " ")
        guard first.count == 3, first[2].hasPrefix("HTTP/1.") else { throw HTTPError.malformed }
        var headers: [String: String] = [:]
        for line in lines where !line.isEmpty {
            guard let c = line.firstIndex(of: ":") else { throw HTTPError.malformed }
            headers[line[..<c].trimmingCharacters(in: .whitespaces).lowercased()] = line[line.index(after: c)...].trimmingCharacters(in: .whitespaces)
        }
        if headers["transfer-encoding"] != nil { throw HTTPError.malformed } // requests here are small: Content-Length only
        let length = Int(headers["content-length"] ?? "0") ?? -1
        guard length >= 0 else { throw HTTPError.malformed }
        guard length <= maxBody else { throw HTTPError.tooLarge }
        let bodyStart = end.upperBound
        guard buffer.distance(from: bodyStart, to: buffer.endIndex) >= length else { return nil }
        let bodyEnd = buffer.index(bodyStart, offsetBy: length)
        let target = String(first[1])
        var path = target, query: [String: String] = [:]
        if let q = target.firstIndex(of: "?") {
            path = String(target[..<q])
            for pair in target[target.index(after: q)...].split(separator: "&") {
                let kv = pair.split(separator: "=", maxSplits: 1).map { String($0).removingPercentEncoding ?? String($0) }
                query[kv[0]] = kv.count > 1 ? kv[1] : ""
            }
        }
        let req = HTTPRequest(method: String(first[0]), path: path.removingPercentEncoding ?? path, query: query, headers: headers,
                              body: Data(buffer[bodyStart..<bodyEnd]))
        return (req, buffer.distance(from: buffer.startIndex, to: bodyEnd))
    }
}

public enum HTTPResponse {
    static let reasons = [200: "OK", 204: "No Content", 302: "Found", 400: "Bad Request", 401: "Unauthorized", 403: "Forbidden",
                          404: "Not Found", 405: "Method Not Allowed", 409: "Conflict", 413: "Payload Too Large", 429: "Too Many Requests",
                          500: "Internal Server Error", 503: "Service Unavailable"]

    public static func head(_ status: Int, _ headers: [(String, String)]) -> Data {
        var s = "HTTP/1.1 \(status) \(reasons[status] ?? "Status")\r\n"
        for (k, v) in headers { s += "\(k): \(v)\r\n" }
        return Data((s + "\r\n").utf8)
    }

    public static func make(_ status: Int, type: String, body: Data, keepAlive: Bool, extra: [(String, String)] = []) -> Data {
        var h: [(String, String)] = [("Content-Type", type), ("Content-Length", "\(body.count)"), ("Cache-Control", "no-store"),
                                     ("Connection", keepAlive ? "keep-alive" : "close"), ("X-Content-Type-Options", "nosniff")]
        h += extra
        return head(status, h) + body
    }

    public static func json(_ obj: Any, status: Int = 200, keepAlive: Bool, extra: [(String, String)] = []) -> Data {
        let body = (try? JSONSerialization.data(withJSONObject: obj, options: [.fragmentsAllowed])) ?? Data("{}".utf8)
        return make(status, type: "application/json; charset=utf-8", body: body, keepAlive: keepAlive, extra: extra)
    }

    /// One piece of a chunked body (the event stream).
    public static func chunk(_ data: Data) -> Data {
        Data(String(data.count, radix: 16).utf8) + Data("\r\n".utf8) + data + Data("\r\n".utf8)
    }

    /// A server-sent event, as a chunk.
    public static func event(_ json: String) -> Data {
        chunk(Data(("data: " + json.replacingOccurrences(of: "\n", with: "\ndata: ") + "\n\n").utf8))
    }
}

// MARK: same local network only

/// Who may connect: devices on the same local network as the Mac's own Wi-Fi or Ethernet (and the Mac itself).
/// Anything else (the internet through a forwarded port, a VPN or tunnel interface, AirDrop's peer links) is refused.
public enum LANPolicy {
    public struct Interface: Equatable {
        public let name: String
        public let address: [UInt8]
        public let mask: [UInt8]
        public init(name: String, address: [UInt8], mask: [UInt8]) { self.name = name; self.address = address; self.mask = mask }
    }

    /// Wi-Fi and Ethernet interfaces are en*; loopback is lo*. utun/ipsec/ppp (VPNs), awdl/llw (peer-to-peer) and bridges are not.
    public static func isLocalInterface(_ name: String) -> Bool { name.hasPrefix("en") || name.hasPrefix("lo") }

    /// The Mac's addresses on its local interfaces, with their netmasks.
    public static func interfaces() -> [Interface] {
        var out: [Interface] = []
        var list: UnsafeMutablePointer<ifaddrs>?
        guard getifaddrs(&list) == 0, let first = list else { return out }
        defer { freeifaddrs(list) }
        for p in sequence(first: first, next: { $0.pointee.ifa_next }) {
            let i = p.pointee
            guard let sa = i.ifa_addr, let nm = i.ifa_netmask, (i.ifa_flags & UInt32(IFF_UP)) != 0 else { continue }
            let name = String(cString: i.ifa_name)
            guard isLocalInterface(name) else { continue }
            if let a = bytes(sa), let m = bytes(nm), a.count == m.count { out.append(Interface(name: name, address: a, mask: m)) }
        }
        return out
    }

    static func bytes(_ sa: UnsafeMutablePointer<sockaddr>) -> [UInt8]? {
        switch Int32(sa.pointee.sa_family) {
        case AF_INET:
            return sa.withMemoryRebound(to: sockaddr_in.self, capacity: 1) { p in withUnsafeBytes(of: p.pointee.sin_addr) { Array($0) } }
        case AF_INET6:
            return sa.withMemoryRebound(to: sockaddr_in6.self, capacity: 1) { p in withUnsafeBytes(of: p.pointee.sin6_addr) { Array($0) } }
        default: return nil
        }
    }

    /// May a peer at this address connect? `scope` is the interface of an IPv6 link-local address (fe80::…%en0).
    public static func allows(address raw: [UInt8], scope: String? = nil, interfaces: [Interface]) -> Bool {
        var a = raw
        if a.count == 16, a[0..<10].allSatisfy({ $0 == 0 }), a[10] == 0xff, a[11] == 0xff { a = Array(a[12...]) } // ::ffff:v4
        if a.count == 4, a[0] == 127 { return true }
        if a.count == 16, a == [UInt8](repeating: 0, count: 15) + [1] { return true }
        if a.count == 16, a[0] == 0xfe, a[1] & 0xc0 == 0x80 { return scope.map(isLocalInterface) ?? false } // link-local: on that link
        for i in interfaces where i.address.count == a.count && !i.name.hasPrefix("lo") {
            if zip(zip(a, i.address), i.mask).allSatisfy({ ($0.0 & $1) == ($0.1 & $1) }) { return true }
        }
        return false
    }

    /// The same, for an address written out ("192.168.1.7", "fe80::1%en0").
    public static func allows(_ host: String, interfaces: [Interface]) -> Bool {
        let parts = host.split(separator: "%", maxSplits: 1).map(String.init)
        var v4 = in_addr(), v6 = in6_addr()
        if inet_pton(AF_INET, parts[0], &v4) == 1 { return allows(address: withUnsafeBytes(of: v4) { Array($0) }, interfaces: interfaces) }
        if inet_pton(AF_INET6, parts[0], &v6) == 1 {
            return allows(address: withUnsafeBytes(of: v6) { Array($0) }, scope: parts.count > 1 ? parts[1] : nil, interfaces: interfaces)
        }
        return false
    }
}

// MARK: pairing

/// Paired phones and the one-time code that pairs a new one. Only token hashes are kept on disk (owner-only).
public final class RemoteAccess {
    public struct Device: Codable, Equatable, Identifiable {
        public var id: String
        public var name: String
        public var tokenHash: String
        public var pairedAt: Date
        public var lastSeen: Date?
    }

    public let file: URL
    public private(set) var devices: [Device] = []
    public private(set) var code: String?
    private var codeExpires = Date.distantPast
    private var failures = 0
    public static let codeLifetime: TimeInterval = 10 * 60
    public static let maxFailures = 5

    public init(file: URL) {
        self.file = file
        if let data = try? Data(contentsOf: file) {
            let dec = JSONDecoder()
            dec.dateDecodingStrategy = .iso8601
            devices = (try? dec.decode([Device].self, from: data)) ?? []
        }
    }

    public static func hash(_ token: String) -> String {
        SHA256.hash(data: Data(token.utf8)).map { String(format: "%02x", $0) }.joined()
    }

    static func random(_ n: Int) -> [UInt8] { (0..<n).map { _ in UInt8.random(in: .min ... .max) } } // SystemRandomNumberGenerator: CSPRNG

    /// A fresh 6-digit code, valid for 10 minutes or until it pairs a phone (or is guessed wrong 5 times).
    @discardableResult
    public func newCode(now: Date = Date()) -> String {
        let c = String(format: "%06d", Int.random(in: 0..<1_000_000))
        code = c
        codeExpires = now.addingTimeInterval(Self.codeLifetime)
        failures = 0
        return c
    }

    /// The current code, renewed when it has expired or been used.
    public func currentCode(now: Date = Date()) -> String {
        if let c = code, now < codeExpires { return c }
        return newCode(now: now)
    }

    /// Trade the code for a token (returned once, never stored); nil when the code is wrong or spent.
    public func pair(code given: String, device name: String, now: Date = Date()) -> String? {
        guard let c = code, now < codeExpires else { return nil }
        guard Self.hash(given.trimmingCharacters(in: .whitespaces)) == Self.hash(c) else {
            failures += 1
            if failures >= Self.maxFailures { code = nil } // a guessing phone burns the code
            return nil
        }
        code = nil
        let token = Self.random(32).map { String(format: "%02x", $0) }.joined()
        let clean = String(name.trimmingCharacters(in: .whitespacesAndNewlines).prefix(60))
        devices.append(Device(id: UUID().uuidString, name: clean.isEmpty ? "Phone" : clean, tokenHash: Self.hash(token), pairedAt: now))
        save()
        return token
    }

    /// The paired device a token belongs to (and note that it was seen).
    public func device(token: String?, now: Date = Date()) -> Device? {
        guard let token, !token.isEmpty else { return nil }
        let h = Self.hash(token)
        guard let i = devices.firstIndex(where: { $0.tokenHash == h }) else { return nil }
        if (devices[i].lastSeen.map { now.timeIntervalSince($0) > 60 }) ?? true { devices[i].lastSeen = now; save() }
        return devices[i]
    }

    public func forget(_ id: String) { devices.removeAll { $0.id == id }; save() }
    public func forgetAll() { devices = []; save() }

    private func save() {
        let enc = JSONEncoder()
        enc.dateEncodingStrategy = .iso8601
        enc.outputFormatting = [.prettyPrinted, .sortedKeys]
        guard let data = try? enc.encode(devices) else { return }
        try? FileManager.default.createDirectory(at: file.deletingLastPathComponent(), withIntermediateDirectories: true)
        try? BoardStore.writePrivate(data, to: file)
    }
}
