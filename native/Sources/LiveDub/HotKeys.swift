import Carbon.HIToolbox

/// System-wide shortcuts through RegisterEventHotKey: no Accessibility permission, and no other
/// keystroke is ever seen by the app.
final class HotKeys {
    private var refs: [EventHotKeyRef?] = [], handler: EventHandlerRef?
    private var actions: [UInt32: () -> Void] = [:]
    static let styles: [(name: String, modifiers: Int)] = [("⌥⌘", optionKey | cmdKey), ("⌃⌥⌘", controlKey | optionKey | cmdKey), ("⌃⌥", controlKey | optionKey)]

    init() {
        var spec = EventTypeSpec(eventClass: OSType(kEventClassKeyboard), eventKind: UInt32(kEventHotKeyPressed))
        InstallEventHandler(GetApplicationEventTarget(), { _, event, context in
            var id = EventHotKeyID()
            GetEventParameter(event, EventParamName(kEventParamDirectObject), EventParamType(typeEventHotKeyID), nil,
                              MemoryLayout<EventHotKeyID>.size, nil, &id)
            Unmanaged<HotKeys>.fromOpaque(context!).takeUnretainedValue().actions[id.id]?()
            return noErr
        }, 1, &spec, Unmanaged.passUnretained(self).toOpaque(), &handler)
    }

    /// False when another app already owns one of the combinations.
    @discardableResult
    func register(style: Int, toggle: @escaping () -> Void, mode: @escaping () -> Void) -> Bool {
        refs.forEach { if let r = $0 { UnregisterEventHotKey(r) } }
        refs = []
        actions = [1: toggle, 2: mode]
        let m = UInt32(Self.styles[min(style, Self.styles.count - 1)].modifiers)
        return [(kVK_ANSI_T, 1), (kVK_ANSI_S, 2)].map { key, id in
            var r: EventHotKeyRef?
            let s = RegisterEventHotKey(UInt32(key), m, EventHotKeyID(signature: 0x5954_4C54, id: UInt32(id)), GetApplicationEventTarget(), 0, &r)
            refs.append(r)
            return s == noErr
        }.allSatisfy { $0 }
    }
}
