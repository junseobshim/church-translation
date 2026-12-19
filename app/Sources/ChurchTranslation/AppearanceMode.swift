import SwiftUI

/// Appearance preference, set from SettingsView's General tab and applied to
/// every Scene (main window, menu bar extra, Settings itself) in
/// ChurchTranslationApp via .preferredColorScheme. Stored as a raw String
/// (not a ColorScheme?) because @AppStorage can't persist an Optional enum
/// directly, and "system" needs its own case anyway — nil just means "no
/// override," which "system" maps to below.
enum AppearanceMode: String, CaseIterable {
    case system
    case light
    case dark

    static let key = "appearanceMode"

    var label: String {
        switch self {
        case .system: "System"
        case .light: "Light"
        case .dark: "Dark"
        }
    }

    var colorScheme: ColorScheme? {
        switch self {
        case .system: nil
        case .light: .light
        case .dark: .dark
        }
    }
}
