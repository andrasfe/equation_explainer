import AppKit
import EECore
import SwiftUI

final class AppDelegate: NSObject, NSApplicationDelegate {
    var model: AppModel?

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.regular)
        NSApp.activate(ignoringOtherApps: true)
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        guard let model else { return .terminateNow }
        // Give the page a moment to write half-streamed answers, but never hang the quit:
        // the timer lives on the run loop (not the main queue), so it fires even if
        // terminate: was called from inside a main-queue block.
        var replied = false
        let finish = {
            guard !replied else { return }
            replied = true
            sender.reply(toApplicationShouldTerminate: true)
        }
        let timer = Timer(timeInterval: 1.5, repeats: false) { _ in finish() }
        RunLoop.main.add(timer, forMode: .common)
        RunLoop.main.add(timer, forMode: .modalPanel)
        Task { @MainActor in
            await model.flushBeforeQuit()
            timer.invalidate()
            finish()
        }
        return .terminateLater
    }
}

@main
struct EquationExplainerApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) private var delegate
    @StateObject private var model = AppModel()

    var body: some Scene {
        Window("Equation Explainer", id: "main") {
            ContentView()
                .environmentObject(model)
                .frame(minWidth: 960, minHeight: 620)
                .preferredColorScheme(.dark)
                .onAppear { delegate.model = model }
        }
        .defaultSize(width: 1480, height: 940)
        .commands { BoardCommands(model: model) }

        Window("Phone Link", id: "phone-link") {
            PhoneLinkView(remote: model.remote).preferredColorScheme(.dark)
        }
        .windowResizability(.contentSize)
    }
}

struct BoardCommands: Commands {
    let model: AppModel
    @Environment(\.openWindow) private var openWindow

    var body: some Commands {
        CommandGroup(replacing: .newItem) {
            Button("New Board") { model.newBoard() }.keyboardShortcut("n")
            Button("Open PDF Paper…") { model.web.command("openPdf") }.keyboardShortcut("o")
        }
        CommandMenu("Board") {
            Button("Close Side Question") { model.web.command("closeLast") }
                .keyboardShortcut("[", modifiers: .command)
            Button("Back to the Original") { model.web.command("closeAll") }
                .keyboardShortcut(.delete, modifiers: [.command, .shift])
            Button("Board Map") { model.web.command("toggleMap") }
                .keyboardShortcut("m", modifiers: [.command, .shift])
            Button("Board Summary") { model.web.command("summary") }
                .keyboardShortcut("s", modifiers: [.command, .shift])
            Button("Lessons Learned") { model.web.command("lessons") }
                .keyboardShortcut("k", modifiers: [.command, .shift])
            Button("Recap") { model.web.command("recap") }
                .keyboardShortcut("r", modifiers: [.command, .shift])
            Divider()
            Button("Read the Paper Passage by Passage") { model.web.command("reader") }
                .keyboardShortcut("p", modifiers: [.command, .shift])
            Button("Next Passage") { model.web.command("readerNext") }
                .keyboardShortcut("]", modifiers: [.command, .option])
            Button("Previous Passage") { model.web.command("readerPrev") }
                .keyboardShortcut("[", modifiers: [.command, .option])
            Divider()
            Button("Insert Matrix…") { model.web.command("insertMatrix") }
                .keyboardShortcut("m", modifiers: [.command, .option])
            Button("Write on the Board") { model.web.command("focus") }
                .keyboardShortcut("l", modifiers: .command)
            Divider()
            Button("Level-Set Now") { model.web.command("levelset") }
                .keyboardShortcut("l", modifiers: [.command, .shift])
            Button("Where I Stand & My Notes") { model.web.command("profile") }
                .keyboardShortcut("l", modifiers: [.command, .option])
            Divider()
            Button("Confidential Board (LM Studio Only)") { model.web.command("confidential") }
                .keyboardShortcut("p", modifiers: [.command, .option])
            Button("Phone Link…") { openWindow(id: "phone-link") }
                .keyboardShortcut("i", modifiers: [.command, .option])
            Button("Model & Runtime…") { model.web.command("config") }
            Button("Open .env") { model.openEnv() }
            Button("Reveal Boards Folder") { model.revealBoardsFolder() }
        }
        CommandGroup(after: .toolbar) {
            // the pane you are in (the paper, the original or a side question) has its own text size
            Button("Larger Text in This Pane") { model.web.command("paneIn") }.keyboardShortcut("=", modifiers: .command)
            Button("Smaller Text in This Pane") { model.web.command("paneOut") }.keyboardShortcut("-", modifiers: .command)
            Button("Default Size for This Pane") { model.web.command("paneReset") }.keyboardShortcut("0", modifiers: .command)
            Divider()
            Button("Zoom Window In") { model.zoom(.in) }.keyboardShortcut("=", modifiers: [.command, .option])
            Button("Zoom Window Out") { model.zoom(.out) }.keyboardShortcut("-", modifiers: [.command, .option])
            Button("Window at Actual Size") { model.zoom(.reset) }.keyboardShortcut("0", modifiers: [.command, .option])
            Divider()
        }
    }
}
