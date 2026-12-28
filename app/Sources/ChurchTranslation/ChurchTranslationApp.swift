import SwiftUI

@main
struct ChurchTranslationApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) private var appDelegate
    @AppStorage(FontScaleStore.key) private var fontScale = 1.0
    @AppStorage(AppearanceMode.key) private var appearanceModeRaw = AppearanceMode.dark.rawValue

    // Applied independently to each Scene below (SwiftUI has no single
    // app-wide "preferred color scheme" entry point) — all three read the
    // same @AppStorage key, so changing it in Settings' General tab updates
    // the main window, the menu-bar extra, and Settings itself together.
    private var appearance: ColorScheme? {
        (AppearanceMode(rawValue: appearanceModeRaw) ?? .system).colorScheme
    }

    var body: some Scene {
        WindowGroup(id: "main") {
            ContentView()
                .environment(SessionController.shared)
                .preferredColorScheme(appearance)
        }
        // .automatic (not .contentSize): the control panel now reflows its
        // rows to the window's width/height (see ContentView's settingsRow),
        // so the window is meant to be freely resizable rather than always
        // snapping to one exact content size. defaultSize only seeds the
        // very first launch's size — afterward AppKit restores whatever
        // size/position the operator last left it at. Tall enough to show the
        // sermon upload and its result without scrolling (tested by the
        // sermon_upload scenario in tests/app).
        .windowResizability(.automatic)
        .defaultSize(width: 640, height: 700)
        .commands {
            CommandGroup(after: .toolbar) {
                Button("Increase Text Size") {
                    fontScale = min(fontScale + FontScaleStore.step, FontScaleStore.maxScale)
                }
                .keyboardShortcut("+", modifiers: [.command, .shift])

                Button("Decrease Text Size") {
                    fontScale = max(fontScale - FontScaleStore.step, FontScaleStore.minScale)
                }
                .keyboardShortcut("-", modifiers: [.command, .shift])

                Button("Reset Text Size") {
                    fontScale = 1.0
                }
                .keyboardShortcut("0", modifiers: [.command, .shift])
            }
        }

        MenuBarExtra {
            MenuBarContentView()
                .environment(SessionController.shared)
                .preferredColorScheme(appearance)
        } label: {
            MenuBarLabelView()
                .environment(SessionController.shared)
        }
        .menuBarExtraStyle(.window)

        Settings {
            SettingsView()
                .preferredColorScheme(appearance)
        }
        .windowResizability(.contentSize)
    }
}
