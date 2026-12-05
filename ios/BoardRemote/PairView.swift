import SwiftUI

/// First run (or after the Mac forgot this phone): pair by scanning the Mac's QR code, or by picking it and typing its code.
struct PairView: View {
    @ObservedObject var link: Link
    var dismissible = false
    @Environment(\.dismiss) private var dismiss
    @State private var chosen: String?
    @State private var code = ""
    @State private var busy = false

    private let chalk = Color(red: 0.95, green: 0.94, blue: 0.90)
    private let yellow = Color(red: 0.96, green: 0.88, blue: 0.54)
    private let slate = Color(red: 0.145, green: 0.192, blue: 0.161)

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 18) {
                HStack {
                    Text("Blackboard").font(.custom("Chalkduster", size: 30)).foregroundStyle(yellow)
                    Spacer()
                    if dismissible { Button("Cancel") { dismiss() } }
                }
                Text("This phone shows the board open on your Mac, and you can read, write and ask on it from anywhere on the same Wi-Fi.")
                    .foregroundStyle(chalk.opacity(0.8))

                step("1", "On the Mac, open Board ▸ Phone Link… and turn it on.")
                step("2", "Point this phone's Camera at the QR code there and tap the link that appears.")

                Divider().overlay(chalk.opacity(0.2))
                Text("Or pick the Mac and type its code").font(.headline).foregroundStyle(chalk)
                if link.macs.isEmpty {
                    HStack(spacing: 8) {
                        ProgressView().tint(chalk)
                        Text("Looking for Macs with the phone link on…").foregroundStyle(chalk.opacity(0.6)).font(.callout)
                    }
                } else {
                    ForEach(link.macs, id: \.self) { m in
                        Button { chosen = m } label: {
                            HStack {
                                Image(systemName: chosen == m ? "largecircle.fill.circle" : "circle")
                                Image(systemName: "desktopcomputer")
                                Text(m)
                                Spacer()
                            }
                            .foregroundStyle(chosen == m ? yellow : chalk)
                            .padding(.vertical, 6)
                        }
                    }
                }
                HStack {
                    TextField("6-digit code", text: $code)
                        .keyboardType(.numberPad).textContentType(.oneTimeCode)
                        .font(.system(size: 22, design: .monospaced))
                        .padding(10).background(Color.black.opacity(0.2)).clipShape(RoundedRectangle(cornerRadius: 10))
                    Button {
                        guard let m = chosen else { return }
                        busy = true
                        Task { await link.pair(service: m, code: code); busy = false }
                    } label: {
                        if busy { ProgressView() } else { Text("Pair").bold() }
                    }
                    .buttonStyle(.borderedProminent).tint(yellow).foregroundStyle(slate)
                    .disabled(chosen == nil || code.count != 6 || busy)
                }
                if let p = link.problem {
                    Label(p, systemImage: "exclamationmark.triangle").foregroundStyle(Color(red: 0.95, green: 0.65, blue: 0.71)).font(.callout)
                }
                Text("Only a phone on the same local network can reach the Mac, over an encrypted link, and only after pairing. Typing the code trusts the Mac you picked; the QR code also checks its certificate.")
                    .font(.footnote).foregroundStyle(chalk.opacity(0.5))
            }
            .padding(24)
        }
        .background(slate.ignoresSafeArea())
        .onAppear { link.browse(); if link.macs.count == 1 { chosen = link.macs[0] } }
        .onChange(of: link.macs) { _, m in if chosen == nil, m.count == 1 { chosen = m[0] } }
        .onDisappear { link.stopBrowsing() }
    }

    private func step(_ n: String, _ text: String) -> some View {
        HStack(alignment: .top, spacing: 12) {
            Text(n).font(.custom("Chalkduster", size: 20)).foregroundStyle(yellow).frame(width: 24)
            Text(text).foregroundStyle(chalk)
        }
    }
}
