import AppKit
import ApplicationServices
import CoreServices
import IOKit.pwr_mgt
import MEgentComputerCore

let syntheticEventTag: Int64 = 0x4D45474E

func displayScale() -> Double {
    let display = CGMainDisplayID(), width = CGDisplayBounds(CGMainDisplayID()).width
    return width > 0 ? max(1, Double(CGDisplayPixelsWide(display)) / width) : 1
}

func activeDisplayBounds() -> [CGRect] {
    var count: UInt32 = 0
    guard CGGetActiveDisplayList(0, nil, &count) == .success, count > 0 else { return [] }
    var ids = [CGDirectDisplayID](repeating: 0, count: Int(count))
    guard CGGetActiveDisplayList(count, &ids, &count) == .success else { return [] }
    return ids.prefix(Int(count)).map { CGDisplayBounds($0) }
}

final class HumanMonitor: @unchecked Sendable {
    let clock = HumanClock()
    private let lock = NSLock()
    private var tap: CFMachPort?
    var ready: Bool { lock.lock(); defer { lock.unlock() }; return tap.map { CGEvent.tapIsEnabled(tap: $0) } ?? false }
    func start() {
        clock.noteHuman() // no optimistic idle interval while the event tap starts
        Thread.detachNewThread { [self] in
            let types: [CGEventType] = [.keyDown, .keyUp, .flagsChanged, .mouseMoved, .leftMouseDown, .leftMouseUp,
                .rightMouseDown, .rightMouseUp, .otherMouseDown, .otherMouseUp, .leftMouseDragged, .rightMouseDragged, .scrollWheel]
            let mask = types.reduce(CGEventMask(0)) { $0 | (CGEventMask(1) << $1.rawValue) }
            let ref = Unmanaged.passUnretained(self).toOpaque()
            guard let eventTap = CGEvent.tapCreate(tap: .cghidEventTap, place: .headInsertEventTap,
                options: .listenOnly, eventsOfInterest: mask, callback: { _, type, event, context in
                    let monitor = Unmanaged<HumanMonitor>.fromOpaque(context!).takeUnretainedValue()
                    if type == .tapDisabledByTimeout || type == .tapDisabledByUserInput {
                        monitor.clock.noteHuman()
                        monitor.lock.lock()
                        if let tap = monitor.tap { CGEvent.tapEnable(tap: tap, enable: true) }
                        monitor.lock.unlock()
                    } else if event.getIntegerValueField(.eventSourceUserData) != syntheticEventTag {
                        monitor.clock.noteHuman()
                    }
                    return Unmanaged.passUnretained(event)
                }, userInfo: ref) else { return }
            lock.lock(); tap = eventTap; lock.unlock()
            let source = CFMachPortCreateRunLoopSource(kCFAllocatorDefault, eventTap, 0)
            CFRunLoopAddSource(CFRunLoopGetCurrent(), source, .commonModes)
            CGEvent.tapEnable(tap: eventTap, enable: true)
            CFRunLoopRun()
        }
    }
}

@MainActor final class Power {
    private var assertion: IOPMAssertionID = 0
    func hold(_ on: Bool) throws {
        if on && assertion == 0 {
            let result = IOPMAssertionCreateWithName(kIOPMAssertionTypePreventUserIdleDisplaySleep as CFString,
                IOPMAssertionLevel(kIOPMAssertionLevelOn), "MEgent computer task" as CFString, &assertion)
            if result != kIOReturnSuccess { throw HelperFailure("failed", "cannot keep display awake") }
        } else if !on && assertion != 0 {
            IOPMAssertionRelease(assertion); assertion = 0
        }
    }
}

final class DownloadWatch {
    private var stream: FSEventStreamRef?
    private var dirs: [String] = []
    private var seen: [String: UInt64] = [:]
    private let queue = DispatchQueue(label: "com.megent.computer.files")
    var send: ([String: Any]) -> Void = { _ in }
    func start(_ paths: [String]) throws {
        stop()
        guard paths.count <= 8, paths.allSatisfy({ $0.hasPrefix("/") }) else { throw HelperFailure("failed", "invalid watch directories") }
        dirs = paths
        guard !paths.isEmpty else { return }
        var context = FSEventStreamContext(version: 0, info: Unmanaged.passUnretained(self).toOpaque(), retain: nil, release: nil, copyDescription: nil)
        stream = FSEventStreamCreate(kCFAllocatorDefault, { _, info, _, _, _, _ in
            Unmanaged<DownloadWatch>.fromOpaque(info!).takeUnretainedValue().scan()
        }, &context, paths as CFArray, FSEventStreamEventId(kFSEventStreamEventIdSinceNow), 0.1,
        FSEventStreamCreateFlags(kFSEventStreamCreateFlagFileEvents | kFSEventStreamCreateFlagWatchRoot))
        guard let stream else { throw HelperFailure("failed", "cannot create FSEvents stream") }
        FSEventStreamSetDispatchQueue(stream, queue)
        guard FSEventStreamStart(stream) else { stop(); throw HelperFailure("failed", "cannot start FSEvents stream") }
        queue.sync { scan() }
    }
    func stop() {
        if let stream {
            FSEventStreamStop(stream); FSEventStreamInvalidate(stream)
            queue.sync {}
            FSEventStreamRelease(stream)
        }
        stream = nil; dirs = []; seen = [:]
    }
    private func scan() {
        var current: [String: UInt64] = [:]
        for dir in dirs {
            for name in (try? FileManager.default.contentsOfDirectory(atPath: dir)) ?? [] {
                let path = (dir as NSString).appendingPathComponent(name)
                var statbuf = stat()
                guard lstat(path, &statbuf) == 0 else { continue }
                let inode = UInt64(statbuf.st_ino)
                current[path] = inode
                if seen[path] != inode { send(["event": "file", "dir": dir, "name": name, "inode": inode]) }
            }
        }
        seen = current
    }
    deinit { stop() }
}
