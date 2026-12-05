import XCTest
@testable import EECore

final class RemoteTests: XCTestCase {
    func testParsesRequestsOneAtATimeAndWaitsForTheBody() throws {
        let raw = Data("POST /v1/cmd?x=1&y=a%20b HTTP/1.1\r\nHost: m\r\nAuthorization: Bearer abc\r\nContent-Length: 5\r\n\r\nhelloGET /v1/hello HTTP/1.1\r\nConnection: close\r\n\r\n".utf8)
        XCTAssertNil(try HTTPRequest.parse(raw.prefix(40)), "an incomplete head is not a request yet")
        let cut = raw.range(of: Data("hello".utf8))!.lowerBound + 2
        XCTAssertNil(try HTTPRequest.parse(raw[..<cut]), "nor is a request whose body has not all arrived")
        let (a, n) = try XCTUnwrap(try HTTPRequest.parse(raw))
        XCTAssertEqual(a.method, "POST")
        XCTAssertEqual(a.path, "/v1/cmd")
        XCTAssertEqual(a.query, ["x": "1", "y": "a b"])
        XCTAssertEqual(String(decoding: a.body, as: UTF8.self), "hello")
        XCTAssertEqual(a.token, "abc")
        XCTAssertTrue(a.keepAlive)
        let (b, _) = try XCTUnwrap(try HTTPRequest.parse(raw.dropFirst(n)))
        XCTAssertEqual(b.path, "/v1/hello")
        XCTAssertFalse(b.keepAlive)
        XCTAssertNil(b.token)
        let cookie = try XCTUnwrap(try HTTPRequest.parse(Data("GET /papers/p.pdf HTTP/1.1\r\nCookie: a=1; ee_t=tok\r\n\r\n".utf8))).0
        XCTAssertEqual(cookie.token, "tok", "a paired browser sends its token as a cookie")
        XCTAssertThrowsError(try HTTPRequest.parse(Data("garbage\r\n\r\n".utf8)))
        XCTAssertThrowsError(try HTTPRequest.parse(Data("POST / HTTP/1.1\r\nContent-Length: 99999999999\r\n\r\n".utf8)))
    }

    func testFramesChunksAndEvents() {
        XCTAssertEqual(String(decoding: HTTPResponse.chunk(Data("hello world, 16b".utf8)), as: UTF8.self), "10\r\nhello world, 16b\r\n")
        XCTAssertEqual(String(decoding: HTTPResponse.event("{\"a\":1}"), as: UTF8.self), "f\r\ndata: {\"a\":1}\n\n\r\n")
        let r = String(decoding: HTTPResponse.json(["ok": true], keepAlive: false), as: UTF8.self)
        XCTAssertTrue(r.hasPrefix("HTTP/1.1 200 OK\r\n") && r.contains("Connection: close") && r.hasSuffix("\r\n\r\n{\"ok\":true}"))
    }

    func testOnlyTheSameLocalNetworkMayConnect() {
        let ifs = [LANPolicy.Interface(name: "en0", address: [192, 168, 1, 20], mask: [255, 255, 255, 0]),
                   LANPolicy.Interface(name: "en0", address: [0xfd, 0, 0, 0, 0, 0, 0, 1] + [UInt8](repeating: 0, count: 7) + [9],
                                       mask: [UInt8](repeating: 0xff, count: 8) + [UInt8](repeating: 0, count: 8)),
                   LANPolicy.Interface(name: "lo0", address: [127, 0, 0, 1], mask: [255, 0, 0, 0])]
        XCTAssertTrue(LANPolicy.allows("192.168.1.57", interfaces: ifs), "a phone on the same Wi-Fi")
        XCTAssertTrue(LANPolicy.allows("127.0.0.1", interfaces: ifs), "the Mac itself")
        XCTAssertTrue(LANPolicy.allows("::ffff:192.168.1.57", interfaces: ifs))
        XCTAssertTrue(LANPolicy.allows("fd00:0:0:1::42", interfaces: ifs), "an IPv6 address in the Wi-Fi's prefix")
        XCTAssertTrue(LANPolicy.allows("fe80::1c2:3%en0", interfaces: ifs), "link-local on the Wi-Fi")
        XCTAssertFalse(LANPolicy.allows("fe80::1c2:3%utun3", interfaces: ifs), "link-local on a VPN tunnel")
        XCTAssertFalse(LANPolicy.allows("192.168.2.57", interfaces: ifs), "another network")
        XCTAssertFalse(LANPolicy.allows("100.101.102.103", interfaces: ifs), "a tailnet / VPN peer")
        XCTAssertFalse(LANPolicy.allows("8.8.8.8", interfaces: ifs), "the internet")
        XCTAssertFalse(LANPolicy.allows("2001:db8::1", interfaces: ifs))
        XCTAssertFalse(LANPolicy.allows("not-an-ip", interfaces: ifs))
        XCTAssertTrue(LANPolicy.isLocalInterface("en1") && !LANPolicy.isLocalInterface("utun0") && !LANPolicy.isLocalInterface("awdl0"))
    }

    func testPairingTradesAOneTimeCodeForAToken() throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: dir) }
        let file = dir.appendingPathComponent("remote-devices.json")
        let access = RemoteAccess(file: file)
        let t0 = Date()
        let code = access.newCode(now: t0)
        XCTAssertEqual(code.count, 6)
        XCTAssertNil(access.pair(code: "x", device: "iPhone", now: t0))
        let token = try XCTUnwrap(access.pair(code: code, device: "iPhone", now: t0))
        XCTAssertNil(access.pair(code: code, device: "Another", now: t0), "a code pairs one phone only")
        XCTAssertEqual(access.device(token: token, now: t0)?.name, "iPhone")
        XCTAssertNil(access.device(token: "nope", now: t0))
        XCTAssertNil(access.device(token: nil, now: t0))
        // only the hash is on disk, owner-only
        let disk = try String(contentsOf: file, encoding: .utf8)
        XCTAssertFalse(disk.contains(token))
        XCTAssertTrue(disk.contains(RemoteAccess.hash(token)))
        let perms = try FileManager.default.attributesOfItem(atPath: file.path)[.posixPermissions] as? Int
        XCTAssertEqual(perms, 0o600)
        XCTAssertEqual(RemoteAccess(file: file).device(token: token, now: t0)?.name, "iPhone", "pairings survive a restart")
        // expiry and guessing
        let c2 = access.newCode(now: t0)
        XCTAssertNil(access.pair(code: c2, device: "late", now: t0.addingTimeInterval(RemoteAccess.codeLifetime + 1)))
        let c3 = access.newCode(now: t0)
        for _ in 0..<RemoteAccess.maxFailures { _ = access.pair(code: c3 == "000000" ? "111111" : "000000", device: "g", now: t0) }
        XCTAssertNil(access.pair(code: c3, device: "g", now: t0), "too many wrong guesses burn the code")
        XCTAssertNotEqual(access.currentCode(now: t0), "", "a new code is issued after that")
        access.forget(access.devices[0].id)
        XCTAssertNil(access.device(token: token, now: t0), "a forgotten phone is locked out")
    }
}
