import Foundation

public struct IPv4: Hashable, CustomStringConvertible {
    public let raw: UInt32
    public init(raw: UInt32) { self.raw = raw }
    public init?(_ s: String) {
        var a = in_addr()
        guard inet_pton(AF_INET, s, &a) == 1 else { return nil }
        raw = UInt32(bigEndian: a.s_addr)
    }
    public var description: String { "\(raw >> 24).\(raw >> 16 & 255).\(raw >> 8 & 255).\(raw & 255)" }
}

public struct CIDR: Hashable {
    public let base: UInt32, mask: UInt32
    public init(base: UInt32, mask: UInt32) { self.base = base & mask; self.mask = mask }
    public init?(_ s: String) {
        let p = s.split(separator: "/")
        guard p.count == 2, let ip = IPv4(String(p[0])), let n = Int(p[1]), (1...32).contains(n) else { return nil }
        self.init(base: ip.raw, mask: ~UInt32(0) << (32 - UInt32(n)))
    }
    public func contains(_ ip: IPv4) -> Bool { ip.raw & mask == base }
}

public struct Interface: Hashable {
    public let name: String, index: UInt32, address: IPv4, subnet: CIDR
    public init(name: String, index: UInt32, address: IPv4, subnet: CIDR) {
        self.name = name; self.index = index; self.address = address; self.subnet = subnet
    }

    public static func current() -> [Interface] {
        var head: UnsafeMutablePointer<ifaddrs>?
        guard getifaddrs(&head) == 0 else { return [] }
        defer { freeifaddrs(head) }
        return sequence(first: head, next: { $0?.pointee.ifa_next }).compactMap { p in
            guard let i = p?.pointee, let addr = i.ifa_addr, addr.pointee.sa_family == UInt8(AF_INET),
                  let mask = i.ifa_netmask, i.ifa_flags & UInt32(IFF_UP) != 0 else { return nil }
            func ip(_ s: UnsafeMutablePointer<sockaddr>) -> UInt32 {
                s.withMemoryRebound(to: sockaddr_in.self, capacity: 1) { UInt32(bigEndian: $0.pointee.sin_addr.s_addr) }
            }
            let name = String(cString: i.ifa_name)
            return Interface(name: name, index: if_nametoindex(name), address: IPv4(raw: ip(addr)),
                             subnet: CIDR(base: ip(addr), mask: ip(mask)))
        }
    }

    var isVirtualBridge: Bool { ["bridge", "vmenet", "vmnet", "vnic"].contains { name.hasPrefix($0) } }
}

public enum Route: String { case lan, tailscale, loopback }

/// Who may connect. The rule order matters: the VM bridge is inside RFC 1918.
public struct PeerPolicy {
    public static let cgnat = CIDR("100.64.0.0/10")!
    static let loopback = CIDR("127.0.0.0/8")!
    static let privateRanges = ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"].map { CIDR($0)! }

    public var lan: [CIDR]
    public var tailnetPeers: Set<IPv4>
    public init(lan: [CIDR], tailnetPeers: Set<IPv4>) { self.lan = lan; self.tailnetPeers = tailnetPeers }

    /// Interfaces that carry an approved home subnet; also where Bonjour is announced.
    public func homeInterfaces(_ all: [Interface]) -> [Interface] {
        all.filter { i in i.name.hasPrefix("en") && lan.contains { $0.contains(i.address) } }
    }

    public func route(peer: IPv4, local: IPv4?, interfaces: [Interface]) -> Route? {
        if interfaces.contains(where: { $0.isVirtualBridge && $0.subnet.contains(peer) }) { return nil }
        if Self.loopback.contains(peer) { return local.map(Self.loopback.contains) ?? true ? .loopback : nil }
        if Self.privateRanges.contains(where: { $0.contains(peer) }) {
            let home = homeInterfaces(interfaces)
            guard lan.contains(where: { $0.contains(peer) }), home.contains(where: { $0.subnet.contains(peer) }),
                  local == nil || home.contains(where: { $0.address == local }) else { return nil }
            return .lan
        }
        if Self.cgnat.contains(peer) {
            let tunnels = interfaces.filter { $0.name.hasPrefix("utun") && Self.cgnat.contains($0.address) }
            guard !tunnels.isEmpty, local == nil || tunnels.contains(where: { $0.address == local }) else { return nil }
            return tailnetPeers.contains(peer) || tunnels.contains { $0.address == peer } ? .tailscale : nil
        }
        return nil
    }
}
