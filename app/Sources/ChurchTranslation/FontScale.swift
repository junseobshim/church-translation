import SwiftUI

/// App-wide text scale, adjustable via Cmd+Shift+=/Cmd+Shift+- (see
/// ChurchTranslationApp's .commands). Exists because macOS's system controls
/// (Picker/Button/Form row labels) mostly ignore SwiftUI's dynamicTypeSize —
/// scaling explicit point sizes on our own Text views is what actually works.
enum FontScaleStore {
    static let key = "fontScale"
    static let minScale = 0.7
    static let maxScale = 2.2
    static let step = 0.1
}

extension Font {
    static func scaled(_ base: CGFloat, weight: Font.Weight = .regular,
                       design: Font.Design = .default, scale: Double) -> Font {
        .system(size: base * scale, weight: weight, design: design)
    }
}
