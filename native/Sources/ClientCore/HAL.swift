import CoreAudio
import Foundation

public struct AudioError: Error, CustomStringConvertible {
    public let status: OSStatus, what: String
    public var description: String { "\(what) (\(status))" }
}

func check(_ status: OSStatus, _ what: String) throws {
    if status != noErr { throw AudioError(status: status, what: what) }
}

extension AudioObjectID {
    static let system = AudioObjectID(kAudioObjectSystemObject)

    static func address(_ s: AudioObjectPropertySelector, _ scope: AudioObjectPropertyScope = kAudioObjectPropertyScopeGlobal)
        -> AudioObjectPropertyAddress { .init(mSelector: s, mScope: scope, mElement: kAudioObjectPropertyElementMain) }

    func value<T>(_ s: AudioObjectPropertySelector, _ initial: T) -> T? {
        var a = Self.address(s), v = initial, n = UInt32(MemoryLayout<T>.size)
        return withUnsafeMutablePointer(to: &v) { AudioObjectGetPropertyData(self, &a, 0, nil, &n, $0) } == noErr ? v : nil
    }

    func string(_ s: AudioObjectPropertySelector) -> String? {
        var a = Self.address(s), n = UInt32(MemoryLayout<CFString?>.size)
        var v: Unmanaged<CFString>?
        guard withUnsafeMutablePointer(to: &v, { AudioObjectGetPropertyData(self, &a, 0, nil, &n, $0) }) == noErr else { return nil }
        return v?.takeRetainedValue() as String?
    }

    func list(_ s: AudioObjectPropertySelector, _ scope: AudioObjectPropertyScope = kAudioObjectPropertyScopeGlobal) -> [AudioObjectID] {
        var a = Self.address(s, scope), n: UInt32 = 0
        guard AudioObjectGetPropertyDataSize(self, &a, 0, nil, &n) == noErr, n > 0 else { return [] }
        var v = [AudioObjectID](repeating: 0, count: Int(n) / 4)
        guard AudioObjectGetPropertyData(self, &a, 0, nil, &n, &v) == noErr else { return [] }
        return v
    }
}

/// Calls back, debounced, when any of the watched properties change.
final class PropertyWatch {
    private var undo: [() -> Void] = []
    private var pending: DispatchWorkItem?

    init(_ items: [(AudioObjectID, AudioObjectPropertySelector)], debounce: TimeInterval, _ action: @escaping () -> Void) {
        for (object, selector) in items {
            var a = AudioObjectID.address(selector)
            let block: AudioObjectPropertyListenerBlock = { [weak self] _, _ in
                self?.pending?.cancel()
                let w = DispatchWorkItem(block: action)
                self?.pending = w
                DispatchQueue.main.asyncAfter(deadline: .now() + debounce, execute: w)
            }
            if AudioObjectAddPropertyListenerBlock(object, &a, .main, block) == noErr {
                undo.append { var a = a; AudioObjectRemovePropertyListenerBlock(object, &a, .main, block) }
            }
        }
    }
    func cancel() { pending?.cancel(); undo.forEach { $0() }; undo = [] }
    deinit { cancel() }
}

public struct OutputDevice: Identifiable, Equatable {
    public var id: String                    // UID: device numbers change on every reconnect
    public var name: String
    public var isSpeaker: Bool
    var object: AudioObjectID

    /// Output devices only. Input devices are never listed and never opened.
    public static func all() -> [OutputDevice] {
        AudioObjectID.system.list(kAudioHardwarePropertyDevices).compactMap(OutputDevice.init(object:))
    }

    public static var systemDefault: OutputDevice? {
        AudioObjectID.system.value(kAudioHardwarePropertyDefaultOutputDevice, AudioObjectID(0)).flatMap(OutputDevice.init(object:))
    }

    init?(object: AudioObjectID) {
        guard object != 0, !object.list(kAudioDevicePropertyStreams, kAudioObjectPropertyScopeOutput).isEmpty,
              let uid = object.string(kAudioDevicePropertyDeviceUID) else { return nil }
        let transport = object.value(kAudioDevicePropertyTransportType, UInt32(0)) ?? 0
        guard transport != kAudioDeviceTransportTypeAggregate || !uid.hasPrefix(ProcessTap.prefix) else { return nil }
        self.object = object
        id = uid
        name = object.string(kAudioObjectPropertyName) ?? uid
        let source = AudioObjectID.dataSource(object)
        // The built-in device reports 'hdpn' when wired headphones are plugged in.
        isSpeaker = (transport == kAudioDeviceTransportTypeBuiltIn && source != 0x6864_706E)
            || [kAudioDeviceTransportTypeHDMI, kAudioDeviceTransportTypeDisplayPort, kAudioDeviceTransportTypeAirPlay].contains(transport)
    }

    var sampleRate: Double { object.value(kAudioDevicePropertyNominalSampleRate, Float64(0)) ?? 0 }
    var isAlive: Bool { (object.value(kAudioDevicePropertyDeviceIsAlive, UInt32(0)) ?? 0) != 0 }
}

extension AudioObjectID {
    static func dataSource(_ o: AudioObjectID) -> UInt32 {
        var a = address(kAudioDevicePropertyDataSource, kAudioObjectPropertyScopeOutput), v: UInt32 = 0, n: UInt32 = 4
        return AudioObjectGetPropertyData(o, &a, 0, nil, &n, &v) == noErr ? v : 0
    }
}
