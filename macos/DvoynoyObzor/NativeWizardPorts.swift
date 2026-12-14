import Foundation
import IOKit
import IOKit.serial
import IOKit.usb

struct NativeWizardPort: Identifiable, Equatable, Sendable {
    let path: String
    let likelyTinySA: Bool
    var id: String { path }
}

/// USB descriptors are hints. Only the core opens a port and verifies the actual model.
enum NativeWizardPorts {
    static func available() -> [NativeWizardPort] {
        candidates(SerialPort.availablePaths(), usbProducts: usbProducts())
    }

    static func suggested(_ ports: [NativeWizardPort]) -> String? {
        let matches = ports.filter(\.likelyTinySA)
        return matches.count == 1 ? matches.first?.path : nil
    }

    static func candidates(_ paths: [String], usbProducts: [String: String]) -> [NativeWizardPort] {
        Set(paths).sorted().compactMap { path in
            guard path.hasPrefix("/dev/cu.") else { return nil }
            let name = path.dropFirst("/dev/cu.".count).lowercased()
            guard !name.isEmpty, !name.contains("/"), !name.contains("bluetooth"), !name.contains("debug") else {
                return nil
            }
            // Preserve common USB callouts for manual selection if registry metadata is unavailable.
            let product = usbProducts[path]?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
            guard product != nil || name.hasPrefix("usbmodem") || name.hasPrefix("usbserial")
                || name.hasPrefix("wchusbserial") || name.hasPrefix("slab_usbtouart") else { return nil }
            let likely = product == "tinysa4" || product == "tinysa" || product == "tinysa ultra" || product == "tinysa ultra+"
            return NativeWizardPort(path: path, likelyTinySA: likely)
        }
    }

    private static func usbProducts() -> [String: String] {
        var iterator: io_iterator_t = 0
        guard let matching = IOServiceMatching(kIOSerialBSDServiceValue),
              IOServiceGetMatchingServices(kIOMainPortDefault, matching, &iterator) == KERN_SUCCESS else { return [:] }
        defer { IOObjectRelease(iterator) }
        var products: [String: String] = [:]
        while true {
            let entry = IOIteratorNext(iterator)
            guard entry != 0 else { break }
            defer { IOObjectRelease(entry) }
            guard let path = IORegistryEntryCreateCFProperty(entry, kIOCalloutDeviceKey as CFString, nil, 0)?
                .takeRetainedValue() as? String else { continue }
            func property(_ key: String) -> CFTypeRef? {
                IORegistryEntrySearchCFProperty(entry, kIOServicePlane, key as CFString, nil,
                    IOOptionBits(kIORegistryIterateRecursively | kIORegistryIterateParents))
            }
            guard property(kUSBVendorID) != nil, property(kUSBProductID) != nil else { continue }
            products[path] = property(kUSBProductString) as? String ?? ""
        }
        return products
    }
}
