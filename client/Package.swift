// swift-tools-version:6.0
import PackageDescription
let package = Package(
  name: "MEgentClient",
  defaultLocalization: "zh-Hans",
  platforms: [.macOS(.v14)],
  products: [.executable(name: "MEgentClient", targets: ["MEgentClient"]),
             .executable(name: "MEgentComputer", targets: ["MEgentComputer"])],
  targets: [
    .target(name: "MEgentCore", path: "Sources/MEgentCore"),
    .target(name: "OCUInput", path: "Sources/OCUInput"),
    .target(name: "MEgentComputerCore", dependencies: ["OCUInput"], path: "Sources/MEgentComputerCore"),
    .executableTarget(name: "MEgentComputer", dependencies: ["MEgentComputerCore", "OCUInput"], path: "Sources/MEgentComputer"),
    .testTarget(name: "MEgentComputerCoreTests", dependencies: ["MEgentComputerCore"], path: "Tests/MEgentComputerCoreTests"),
    .testTarget(name: "OCUInputTests", dependencies: ["OCUInput", "MEgentComputerCore"], path: "Tests/OCUInputTests"),
    .executableTarget(name: "MEgentClient", dependencies: ["MEgentCore"],
                      path: "Sources/MEgentClient", resources: [.process("Resources")]),
    .testTarget(name: "MEgentCoreTests", dependencies: ["MEgentCore"], path: "Tests/MEgentCoreTests", exclude: ["Fixtures"]),
  ])
