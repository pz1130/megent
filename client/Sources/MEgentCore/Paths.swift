import Foundation

public enum MEgentPaths {
    /// 环境变量 MEGENT_HOME 优先，否则 ~/Library/Application Support/MEgent（和控制服务的 Paths.from_env 一样）
    public static var home: String {
        if let env = ProcessInfo.processInfo.environment["MEGENT_HOME"], !env.isEmpty { return env }
        return NSHomeDirectory() + "/Library/Application Support/MEgent"
    }
    public static var clientSocket: String { home + "/run/client.sock" }
}
