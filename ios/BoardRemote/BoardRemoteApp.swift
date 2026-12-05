import SwiftUI

@main
struct BoardRemoteApp: App {
    @StateObject private var link = Link()
    @Environment(\.scenePhase) private var phase

    var body: some Scene {
        WindowGroup {
            Root(link: link)
                .preferredColorScheme(.dark)
                // the QR code on the Mac is an eeboard://pair link: the Camera hands it to this app
                .onOpenURL { url in Task { await link.pair(url: url) } }
                #if DEBUG
                // development: `simctl launch … -EEPairURL eeboard://pair?…` pairs without the Camera, and
                // `-EEPairService '<Mac name>' -EEPairCode 123456` pairs as picking the Mac and typing its code does
                .task {
                    let d = UserDefaults.standard
                    if link.pairing == nil, let s = d.string(forKey: "EEPairURL"), let u = URL(string: s) { await link.pair(url: u) }
                    if link.pairing == nil, let n = d.string(forKey: "EEPairService"), let c = d.string(forKey: "EEPairCode") {
                        await link.pair(service: n, code: c)
                        let docs = FileManager.default.urls(for: .documentDirectory, in: .userDomainMask)[0]
                        try? Data((link.pairing != nil ? "paired" : "failed: \(link.problem ?? "")").utf8).write(to: docs.appendingPathComponent("pair-result.txt"))
                    }
                }
                #endif
        }
        .onChange(of: phase) { _, p in link.setForeground(p == .active) }
    }
}

struct Root: View {
    @ObservedObject var link: Link
    @State private var showPairing = false

    var body: some View {
        ZStack(alignment: .topTrailing) {
            if link.pairing == nil {
                PairView(link: link)
            } else {
                BoardView(link: link).ignoresSafeArea()
                Menu {
                    Button("Pair with Another Mac") { showPairing = true }
                    Button("Forget \(link.pairing?.name ?? "the Mac")", role: .destructive) { link.unpair() }
                } label: {
                    Image(systemName: "ellipsis.circle").font(.system(size: 15)).foregroundStyle(.secondary).padding(6)
                }
                .padding(.top, 4).padding(.trailing, 6) // in the room the page leaves right of its link dot
            }
        }
        .sheet(isPresented: $showPairing) { PairView(link: link, dismissible: true) }
        .onChange(of: link.pairing) { _, _ in showPairing = false }
    }
}
