import CoreImage
import CoreImage.CIFilterBuiltins
import EECore
import SwiftUI

/// Board ▸ Phone Link…: turn the link on, pair a phone by scanning the QR code with its camera, see and forget phones.
struct PhoneLinkView: View {
    @ObservedObject var remote: RemoteServer
    @State private var now = Date()
    private let tick = Timer.publish(every: 30, on: .main, in: .common).autoconnect()

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Toggle(isOn: $remote.enabled) {
                VStack(alignment: .leading, spacing: 2) {
                    Text("Let my phone use this board").font(.headline)
                    Text("Only phones on this Mac's Wi-Fi or local network can connect, over an encrypted link, and only once paired.")
                        .font(.caption).foregroundStyle(.secondary)
                }
            }
            .toggleStyle(.switch)

            if let p = remote.problem {
                Label(p, systemImage: "exclamationmark.triangle").foregroundStyle(.orange).font(.callout)
            }

            if remote.enabled, remote.running, let url = remote.pairingURL {
                HStack(alignment: .top, spacing: 20) {
                    QRView(text: url).frame(width: 190, height: 190)
                    VStack(alignment: .leading, spacing: 10) {
                        Text("Pair a phone").font(.headline)
                        Text("1. Install the Blackboard app on the phone (see ios/README.md).")
                        Text("2. Point the phone's Camera at this code and tap the link.")
                        Text("Or, in the app, pick this Mac and type the code:").foregroundStyle(.secondary)
                        HStack {
                            Text(remote.code).font(.system(size: 26, weight: .semibold, design: .monospaced)).textSelection(.enabled)
                            Button("New Code") { remote.newCode() }.controlSize(.small)
                        }
                        Text("The code works once and lasts 10 minutes.").font(.caption).foregroundStyle(.secondary)
                    }
                    .font(.callout)
                    .fixedSize(horizontal: false, vertical: true) // wrap, never cut the steps short
                }
                VStack(alignment: .leading, spacing: 4) {
                    Text("\(remote.computerName) · \(remote.localHostName) · port \(remote.port.map(String.init) ?? "–")")
                    if !remote.addresses.isEmpty { Text("In Safari instead: https://\(remote.addresses[0]):\(remote.port.map(String.init) ?? "")/m (accept the certificate warning once)") }
                    Text("Certificate \(remote.fingerprint.prefix(16))…").font(.caption.monospaced())
                }
                .font(.caption).foregroundStyle(.secondary).textSelection(.enabled)
                Text(remote.clients == 0 ? "No phone connected" : remote.clients == 1 ? "1 phone connected" : "\(remote.clients) phones connected")
                    .font(.callout).foregroundStyle(remote.clients > 0 ? .green : .secondary)
            } else if remote.enabled {
                ProgressView("Starting…").controlSize(.small)
            }

            Divider()
            Text("Paired phones").font(.headline)
            if remote.devices.isEmpty {
                Text("None yet.").foregroundStyle(.secondary).font(.callout)
            } else {
                ForEach(remote.devices) { d in
                    HStack {
                        Image(systemName: "iphone")
                        VStack(alignment: .leading) {
                            Text(d.name)
                            Text(seen(d)).font(.caption).foregroundStyle(.secondary)
                        }
                        Spacer()
                        Button("Forget") { remote.forget(d.id) }.controlSize(.small)
                    }
                }
            }
        }
        .padding(20)
        .frame(width: 560)
        .onAppear { remote.refreshCode() }
        .onReceive(tick) { now = $0; remote.refreshCode() }
    }

    private func seen(_ d: RemoteAccess.Device) -> String {
        let f = RelativeDateTimeFormatter()
        let paired = "paired " + f.localizedString(for: d.pairedAt, relativeTo: now)
        return d.lastSeen.map { paired + " · seen " + f.localizedString(for: $0, relativeTo: now) } ?? paired
    }
}

struct QRView: View {
    let text: String
    var body: some View {
        if let img = Self.image(text) {
            Image(nsImage: img).interpolation(.none).resizable().scaledToFit()
                .padding(8).background(Color.white).clipShape(RoundedRectangle(cornerRadius: 8))
        } else {
            Text(text).font(.caption2.monospaced())
        }
    }

    static func image(_ text: String) -> NSImage? {
        let f = CIFilter.qrCodeGenerator()
        f.message = Data(text.utf8)
        f.correctionLevel = "M"
        guard let out = f.outputImage?.transformed(by: CGAffineTransform(scaleX: 8, y: 8)),
              let cg = CIContext().createCGImage(out, from: out.extent) else { return nil }
        return NSImage(cgImage: cg, size: NSSize(width: out.extent.width, height: out.extent.height))
    }
}
