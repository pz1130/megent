import Darwin
import Foundation
import MEgentComputerCore

// JSONSerialization produces an immutable tree; ownership transfers once to
// the main-actor dispatcher and is never mutated by the socket reader.
private struct WireRequest: @unchecked Sendable { let fields: [String: Any]; let generation: UInt64 }

final class Session: @unchecked Sendable {
    let fd: Int32
    private let lock = NSLock()
    private var active = true
    var isActive: Bool { lock.lock(); defer { lock.unlock() }; return active }
    init(_ fd: Int32) { self.fd = fd }
    func send(_ object: [String: Any]) {
        guard let data = try? JSONSerialization.data(withJSONObject: object) else { return }
        lock.lock(); defer { lock.unlock() }
        guard active else { return }
        var wire = data; wire.append(10)
        wire.withUnsafeBytes { raw in
            var offset = 0
            while offset < raw.count {
                let n = Darwin.write(fd, raw.baseAddress!.advanced(by: offset), raw.count - offset)
                if n < 0 && errno == EINTR { continue }
                if n <= 0 { active = false; shutdown(fd, SHUT_RDWR); break }
                offset += n
            }
        }
    }
    func invalidate() {
        lock.lock(); defer { lock.unlock() }; active = false
        shutdown(fd, SHUT_RDWR)
    }
}

final class Server: @unchecked Sendable {
    let tokens: TokenGate
    private let path: String
    private var lockFD: Int32 = -1
    private let clientsLock = NSLock()
    private var owner: Session?
    private var clientCount = 0
    init(path: String, tokens: TokenGate) { self.path = path; self.tokens = tokens }
    func run(driver: Driver) throws {
        let parent = URL(fileURLWithPath: path).deletingLastPathComponent().path
        var st = stat()
        guard lstat(parent, &st) == 0, st.st_mode & S_IFMT == S_IFDIR,
              st.st_uid == getuid(), st.st_mode & 0o077 == 0 else {
            throw HelperFailure("failed", "socket parent must be an owned, private directory (0700)")
        }
        lockFD = Darwin.open(path + ".lock", O_CREAT | O_RDWR | O_NOFOLLOW, 0o600)
        guard lockFD >= 0, flock(lockFD, LOCK_EX | LOCK_NB) == 0 else { throw HelperFailure("failed", "another computer helper is running") }
        var addr = sockaddr_un(); addr.sun_family = sa_family_t(AF_UNIX)
        let bytes = Array(path.utf8CString)
        guard bytes.count <= MemoryLayout.size(ofValue: addr.sun_path) else { throw HelperFailure("failed", "socket path too long") }
        withUnsafeMutableBytes(of: &addr.sun_path) { $0.copyBytes(from: bytes.map { UInt8(bitPattern: $0) }) }
        addr.sun_len = UInt8(MemoryLayout<sockaddr_un>.size)
        if lstat(path, &st) == 0 {
            guard st.st_mode & S_IFMT == S_IFSOCK, st.st_uid == getuid() else { throw HelperFailure("failed", "refusing to replace non-socket") }
            unlink(path)
        }
        let listener = socket(AF_UNIX, SOCK_STREAM, 0)
        guard listener >= 0 else { throw HelperFailure("failed", "socket creation failed") }
        defer { close(listener); unlink(path); close(lockFD) }
        let oldMask = umask(0o077)
        let bound = withUnsafePointer(to: &addr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { Darwin.bind(listener, $0, socklen_t(MemoryLayout<sockaddr_un>.size)) }
        }
        umask(oldMask)
        guard bound == 0, chmod(path, 0o600) == 0, listen(listener, 1) == 0 else { throw HelperFailure("failed", "socket bind/listen failed") }
        while true {
            let fd = accept(listener, nil, nil)
            if fd < 0 { if errno == EINTR { continue }; throw HelperFailure("failed", "accept failed") }
            var uid: uid_t = 0, gid: gid_t = 0
            guard getpeereid(fd, &uid, &gid) == 0, uid == getuid() else { close(fd); continue }
            var noPipe: Int32 = 1
            setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &noPipe, socklen_t(MemoryLayout.size(ofValue: noPipe)))
            var writeTimeout = timeval(tv_sec: 10, tv_usec: 0)
            setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &writeTimeout, socklen_t(MemoryLayout.size(ofValue: writeTimeout)))
            clientsLock.lock()
            if clientCount >= 8 { clientsLock.unlock(); close(fd); continue }
            clientCount += 1
            clientsLock.unlock()
            DispatchQueue.global().async { [self] in serve(Session(fd), driver: driver) }
        }
    }
    private func serve(_ session: Session, driver: Driver) {
        let done = DispatchSemaphore(value: 0)
        let (requests, continuation) = AsyncStream<WireRequest>.makeStream(bufferingPolicy: .bufferingOldest(64))
        Task { @MainActor in
            for await request in requests {
                let req = request.fields
                guard session.isActive else { break }
                let id = req["id"] ?? NSNull()
                do {
                    let fields = try await driver.handle(req, generation: request.generation,
                                                         sendEvent: { session.send($0) })
                    session.send(fields.merging(["id": id, "ok": true]) { _, value in value })
                } catch let error as HelperFailure {
                    session.send(["id": id, "ok": false, "error": error.code, "detail": error.detail])
                } catch {
                    session.send(["id": id, "ok": false, "error": "failed", "detail": String(describing: error)])
                }
            }
            // A read-only doctor connection must not revoke another connection's lease.
            if isOwner(session) {
                driver.disconnected()
                releaseOwner(session)
            }
            done.signal()
        }
        read(session, continuation)
        clientsLock.lock()
        if owner === session { tokens.revoke() } // priority cancellation, before main-actor cleanup
        clientsLock.unlock()
        session.invalidate(); continuation.finish()
        done.wait()
        close(session.fd)
        clientsLock.lock(); clientCount -= 1; clientsLock.unlock()
    }
    private func claimOwner(_ session: Session) -> Bool {
        clientsLock.lock(); defer { clientsLock.unlock() }
        if owner == nil { owner = session }
        return owner === session
    }
    private func isOwner(_ session: Session) -> Bool {
        clientsLock.lock(); defer { clientsLock.unlock() }; return owner === session
    }
    private func releaseOwner(_ session: Session) {
        clientsLock.lock(); defer { clientsLock.unlock() }
        guard owner === session else { return }
        owner = nil
    }
    private func read(_ session: Session, _ continuation: AsyncStream<WireRequest>.Continuation) {
        var buffer = Data(), bytes = [UInt8](repeating: 0, count: 8192)
        while session.isActive {
            let n = Darwin.read(session.fd, &bytes, bytes.count)
            if n < 0 && errno == EINTR { continue }
            guard n > 0 else { break }
            buffer.append(contentsOf: bytes.prefix(n))
            guard buffer.count <= 1_048_576 else { break }
            while let newline = buffer.firstIndex(of: 10) {
                let line = buffer[..<newline]; buffer.removeSubrange(...newline)
                guard let req = try? JSONSerialization.jsonObject(with: line) as? [String: Any], let op = req["op"] as? String else {
                    session.send(["id": NSNull(), "ok": false, "error": "failed", "detail": "malformed request"]); continue
                }
                let mutates = screenOps.contains(op) || ["set_token", "revoke", "watch", "hold_awake", "clear_pasteboard"].contains(op)
                if mutates && !claimOwner(session) {
                    session.send(["id": req["id"] ?? NSNull(), "ok": false, "error": "down", "detail": "helper is owned by another control connection"])
                    continue
                }
                if op == "set_token" || op == "revoke" {
                    // Priority lane: never wait behind a long text/drag operation.
                    if op == "set_token" {
                        guard let token = req["token"] as? String, !token.isEmpty, token.utf8.count <= 256 else {
                            session.send(["id": req["id"] ?? NSNull(), "ok": false, "error": "failed", "detail": "invalid token"]); continue
                        }
                        tokens.set(token)
                    } else { tokens.revoke() }
                    session.send(["id": req["id"] ?? NSNull(), "ok": true])
                } else {
                    if case .dropped = continuation.yield(WireRequest(fields: req, generation: tokens.generation)) {
                        tokens.revoke()
                        session.send(["id": req["id"] ?? NSNull(), "ok": false, "error": "failed", "detail": "request queue full"])
                    }
                }
            }
        }
    }
}
