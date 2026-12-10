import AppKit
import ApplicationServices
import MEgentComputerCore

let arguments = CommandLine.arguments
let tokens = TokenGate()
let monitor = HumanMonitor()
let driver = Driver(tokens: tokens, monitor: monitor)
nonisolated(unsafe) var permissionWatch: DispatchSourceTimer?
/// Runs `MEgentComputer --screen-access` and reads its answer ("1" = allowed).
func freshScreenAccess() -> Bool {
    guard let path = Bundle.main.executablePath else { return false }
    let child = Process()
    child.executableURL = URL(fileURLWithPath: path)
    child.arguments = ["--screen-access"]
    let out = Pipe()
    child.standardOutput = out
    child.standardError = FileHandle.nullDevice
    do { try child.run() } catch { return false }
    child.waitUntilExit()
    let text = String(decoding: out.fileHandleForReading.readDataToEndOfFile(), as: UTF8.self)
    return text.trimmingCharacters(in: .whitespacesAndNewlines) == "1"
}

if arguments.contains("--screen-access") {
    print(CGPreflightScreenCaptureAccess() ? "1" : "0")
    exit(0)
} else if arguments.contains("--diagnose") {
    let data = try JSONSerialization.data(withJSONObject: driver.ping(), options: [.sortedKeys])
    print(String(decoding: data, as: UTF8.self))
} else if let index = arguments.firstIndex(of: "--socket"), arguments.count > index + 1 {
    monitor.start()
    // Some permissions only take effect in a fresh process (the input event tap is created at
    // start, screen capture access is cached). When one is granted after start, exit so launchd
    // (KeepAlive) starts a fresh helper that has it.
    let startPerms = (AXIsProcessTrusted(), CGPreflightScreenCaptureAccess(), CGPreflightListenEventAccess())
    if !(startPerms.0 && startPerms.1 && startPerms.2) {
        let watch = DispatchSource.makeTimerSource(queue: .global(qos: .utility))
        watch.schedule(deadline: .now() + 2, repeating: 3)
        watch.setEventHandler {
            // This process keeps seeing Screen Recording as missing until it restarts, so a fresh
            // copy of the helper is asked instead.
            let screen = startPerms.1 || freshScreenAccess()
            let now = (AXIsProcessTrusted(), screen, CGPreflightListenEventAccess())
            if (now.0 && !startPerms.0) || (now.1 && !startPerms.1) || (now.2 && !startPerms.2) {
                FileHandle.standardError.write(Data("MEgentComputer: permission granted, restarting\n".utf8))
                exit(0)
            }
        }
        watch.resume()
        permissionWatch = watch
    }
    let server = Server(path: arguments[index + 1], tokens: tokens)
    DispatchQueue.global().async {
        do { try server.run(driver: driver) }
        catch {
            FileHandle.standardError.write(Data("MEgentComputer: \(error)\n".utf8))
            exit(1)
        }
    }
    // A background helper needs the main dispatch run loop, not an NSApplication
    // registration. The latter aborts before doctor can explain a missing Aqua
    // session (e.g. a headless Mac without its display adapter).
    var context = CFRunLoopSourceContext()
    context.perform = { _ in }
    let keepAlive = CFRunLoopSourceCreate(kCFAllocatorDefault, 0, &context)!
    CFRunLoopAddSource(CFRunLoopGetMain(), keepAlive, .commonModes)
    CFRunLoopRun()
} else {
    FileHandle.standardError.write(Data("usage: MEgentComputer --socket PATH | --diagnose\n".utf8))
    exit(2)
}
