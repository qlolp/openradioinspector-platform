// swift-tools-version: 6.0
import PackageDescription

// ShellCore is Foundation-only, so its policy and supervision tests also run on Linux.
var targets: [Target] = [
    .target(name: "ShellCore"),
    .testTarget(name: "ShellCoreTests", dependencies: ["ShellCore"]),
]
var products: [Product] = []

#if os(macOS)
targets += [
    .target(name: "ShellUI", dependencies: ["ShellCore"]),
    .executableTarget(name: "OpenRadioInspector", dependencies: ["ShellCore", "ShellUI"]),
    .testTarget(name: "ShellUITests", dependencies: ["ShellCore", "ShellUI"]),
]
products.append(.executable(name: "OpenRadioInspector", targets: ["OpenRadioInspector"]))
#endif

let package = Package(
    name: "OpenRadioInspectorShell",
    platforms: [.macOS(.v13)],
    products: products,
    targets: targets,
    swiftLanguageModes: [.v5]
)
