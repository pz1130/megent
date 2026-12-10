import Foundation
import Network

public enum ConnectionError: Error, Sendable, Equatable {
    case closed
    case connectFailed(String)
}

public enum ConnectionEvent: Sendable, Equatable {
    case connected, disconnected
}

/// 只在一个地方放行一次：NWConnection 的状态回调可能来好几次，continuation 只能 resume 一次。
private final class Once: @unchecked Sendable {
    private let lock = NSLock()
    private var done = false
    func run(_ body: () -> Void) {
        lock.lock(); defer { lock.unlock() }
        if done { return }
        done = true
        body()
    }
}

/// 到控制服务 client.sock 的连接（附录 E：JSON-RPC 2.0，一行一个对象）。
/// 来回传的只有 JSONValue、RPCNotification 这些 Sendable 类型。
public actor ControlConnection {
    public static let reconnectInterval: UInt64 = 2_000_000_000     // 断了每 2 秒重连一次
    public static let maxSocketPathBytes = 103

    public nonisolated let notifications: AsyncStream<RPCNotification>
    public nonisolated let connectionEvents: AsyncStream<ConnectionEvent>
    private nonisolated let notificationsIn: AsyncStream<RPCNotification>.Continuation
    private nonisolated let eventsIn: AsyncStream<ConnectionEvent>.Continuation

    private let socketPath: String
    private let sendOverride: (@Sendable (Data) async throws -> Void)?
    private var connection: NWConnection?
    private var framer = LineFramer()
    private var nextId = 1
    private var pending: [Int: CheckedContinuation<JSONValue, Error>] = [:]
    private let queue = DispatchQueue(label: "megent.client.connection")

    public init(socketPath: String = MEgentPaths.clientSocket,
                sendOverride: (@Sendable (Data) async throws -> Void)? = nil) {
        self.socketPath = socketPath
        self.sendOverride = sendOverride
        (notifications, notificationsIn) = AsyncStream.makeStream(of: RPCNotification.self)
        (connectionEvents, eventsIn) = AsyncStream.makeStream(of: ConnectionEvent.self)
    }

    public var isConnected: Bool { connection != nil }

    // ---- 连接 ----

    /// 连一次；连上就开始读，并放一个 .connected。
    public func connect() async throws {
        if connection != nil { return }
        // sun_path 只有 104 字节（含结尾的 0），和控制服务的 MAX_SOCKET_PATH_BYTES 一样；
        // NWConnection 拿到更长的路径不报错，而是让整个进程崩掉
        guard socketPath.utf8.count <= Self.maxSocketPathBytes else {
            throw ConnectionError.connectFailed("socket path longer than \(Self.maxSocketPathBytes) bytes")
        }
        let c = NWConnection(to: .unix(path: socketPath), using: .tcp)
        let once = Once()
        do {
          try await withCheckedThrowingContinuation { (cont: CheckedContinuation<Void, Error>) in
            c.stateUpdateHandler = { state in
                switch state {
                case .ready:
                    once.run { cont.resume() }
                case .failed(let e), .waiting(let e):
                    once.run { cont.resume(throwing: ConnectionError.connectFailed("\(e)")) }
                case .cancelled:
                    once.run { cont.resume(throwing: ConnectionError.closed) }
                default:
                    break
                }
            }
            c.start(queue: queue)
          }
        } catch {
            // 连不上的这一个要取消掉：不取消的话它一直占着资源，还会自己接着重试（maintain() 每 2 秒就留下一个）
            c.stateUpdateHandler = nil
            c.cancel()
            throw error
        }
        c.stateUpdateHandler = nil
        connection = c
        framer = LineFramer()
        didConnect()
        Task { await self.readLoop(c) }
    }

    /// 一直保持连着：没连上就每 2 秒试一次。界面起来时在后台跑它。
    public func maintain() async {
        while !Task.isCancelled {
            if connection == nil {
                try? await connect()
            }
            try? await Task.sleep(nanoseconds: Self.reconnectInterval)
        }
    }

    public func didConnect() { eventsIn.yield(.connected) }
    public func didDisconnect() { eventsIn.yield(.disconnected) }

    private func readLoop(_ c: NWConnection) async {
        while true {
            let (data, done) = await receive(c)
            if let data, !data.isEmpty {
                do {
                    for line in try framer.append(data) {
                        try? handle(line: line)          // 坏掉的一行跳过，不断开
                    }
                } catch {
                    break                                // 一行超长：断开重连
                }
            }
            if done { break }
        }
        lost(c)
    }

    private func receive(_ c: NWConnection) async -> (Data?, Bool) {
        await withCheckedContinuation { cont in
            c.receive(minimumIncompleteLength: 1, maximumLength: 65_536) { data, _, isComplete, error in
                cont.resume(returning: (data, isComplete || error != nil))
            }
        }
    }

    private func lost(_ c: NWConnection) {
        c.cancel()
        guard connection === c else { return }
        connection = nil
        let waiting = pending
        pending = [:]
        for (_, cont) in waiting { cont.resume(throwing: ConnectionError.closed) }
        didDisconnect()
    }

    // ---- 调用 ----

    public func call(_ method: String, _ params: [String: JSONValue] = [:]) async throws -> JSONValue {
        let id = nextId
        nextId += 1
        let line = try RPCMessage.encodeRequest(id: id, method: method, params: params)
        // 取消（例如 --probe 到点）时不再等回复：服务端收下请求却一直不回，也能停下
        return try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { cont in
                if Task.isCancelled { cont.resume(throwing: CancellationError()); return }
                pending[id] = cont
                Task { await self.send(id: id, line: line) }
            }
        } onCancel: {
            Task { await self.cancelCall(id) }
        }
    }

    private func cancelCall(_ id: Int) {
        pending.removeValue(forKey: id)?.resume(throwing: CancellationError())
    }

    private func send(id: Int, line: Data) async {
        do {
            if let sendOverride {
                try await sendOverride(line)
            } else {
                guard let c = connection else { throw ConnectionError.closed }
                try await withCheckedThrowingContinuation { (cont: CheckedContinuation<Void, Error>) in
                    c.send(content: line, completion: .contentProcessed { error in
                        if let error { cont.resume(throwing: error) } else { cont.resume() }
                    })
                }
            }
        } catch {
            pending.removeValue(forKey: id)?.resume(throwing: error)
        }
    }

    /// 读循环每读到一行就调它：响应交给等着的调用，通知放进 notifications。
    public func handle(line: Data) throws {
        switch try RPCMessage.decode(line) {
        case let .response(id, result, error):
            guard let cont = pending.removeValue(forKey: id) else { return }
            if let error { cont.resume(throwing: error) } else { cont.resume(returning: result ?? .null) }
        case let .notification(n):
            notificationsIn.yield(n)
        }
    }
}
