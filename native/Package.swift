// swift-tools-version: 6.0
import PackageDescription

let swift5: [SwiftSetting] = [.swiftLanguageMode(.v5)]

let package = Package(
    name: "LiveDub",
    platforms: [.macOS(.v15)],
    targets: [
        .target(name: "Wire", swiftSettings: swift5),
        .target(name: "RelayCore", dependencies: ["Wire"], swiftSettings: swift5),
        .executableTarget(name: "Relay", dependencies: ["RelayCore"], swiftSettings: swift5),
        .target(name: "ClientCore", dependencies: ["Wire"], swiftSettings: swift5),
        .executableTarget(name: "LiveDub", dependencies: ["ClientCore"], swiftSettings: swift5),
        .executableTarget(name: "TaiwanVoice", swiftSettings: swift5),
        .executableTarget(name: "yttprobe", dependencies: ["ClientCore"], swiftSettings: swift5),
        .testTarget(name: "OverlayTests", dependencies: ["LiveDub", "ClientCore"], swiftSettings: swift5),
        .testTarget(name: "RelayCoreTests", dependencies: ["RelayCore"], swiftSettings: swift5),
        .testTarget(name: "ClientCoreTests", dependencies: ["ClientCore"], swiftSettings: swift5),
    ]
)
