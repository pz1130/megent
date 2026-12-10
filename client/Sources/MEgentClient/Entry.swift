import Foundation

/// @main 不放在 SwiftUI 的 App 上：--strings、--probe 在窗口系统起来之前就做完退出（没有图形界面的终端里也不出错）。
@main
enum Entry {
    @MainActor static func main() {
        let args = CommandLine.arguments
        if args.contains("--strings") {
            Probe.printStrings()
            exit(0)
        }
        if args.contains("--probe") {
            Task { exit(await Probe.run()) }
            dispatchMain()
        }
        MEgentApp.main()
    }
}
