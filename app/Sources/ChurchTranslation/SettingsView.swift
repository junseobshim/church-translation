import SwiftUI

/// Settings scene (Cmd+,): API keys (Keychain) and Custom Terms (local,
/// non-secret) as separate tabs — the terms table wants more room than the
/// key form.
struct SettingsView: View {
    var body: some View {
        TabView {
            GeneralSettingsView()
                .tabItem { Label("General", systemImage: "gearshape") }
            APIKeysSettingsView()
                .tabItem { Label("API Keys", systemImage: "key") }
            CustomTermsSettingsView()
                .tabItem { Label("Custom Terms", systemImage: "textformat") }
        }
    }
}

private struct GeneralSettingsView: View {
    @AppStorage(AppearanceMode.key) private var appearanceModeRaw = AppearanceMode.dark.rawValue
    @AppStorage(FontScaleStore.key) private var fontScale = 1.0

    var body: some View {
        Form {
            Picker("Appearance", selection: $appearanceModeRaw) {
                ForEach(AppearanceMode.allCases, id: \.rawValue) { mode in
                    Text(mode.label).tag(mode.rawValue)
                }
            }
            .pickerStyle(.segmented)
            .font(.scaled(13, scale: fontScale))
        }
        .padding(20)
        .frame(maxHeight: .infinity, alignment: .top)
    }
}

/// API keys move from .env to Keychain (docs/native-macos-app-migration.md
/// §2.3/§2.4).
private struct APIKeysSettingsView: View {
    @State private var sonioxKey: String = KeychainStore.get("SONIOX_API_KEY") ?? ""
    @State private var anthropicKey: String = KeychainStore.get("ANTHROPIC_API_KEY") ?? ""
    @State private var uploadLink: String = KeychainStore.get("SERMON_UPLOAD_URL") ?? ""
    @State private var saved = false
    @State private var importMessage: String?
    @AppStorage(FontScaleStore.key) private var fontScale = 1.0

    var body: some View {
        Form {
            SecureField("Soniox API Key", text: $sonioxKey)
                .font(.scaled(13, scale: fontScale))
                .accessibilityIdentifier("sonioxKey")
            SecureField("Anthropic API Key", text: $anthropicKey)
                .font(.scaled(13, scale: fontScale))
                .accessibilityIdentifier("anthropicKey")
            // Secret too: anyone with the link can upload.
            SecureField("Sermon Upload Link", text: $uploadLink)
                .font(.scaled(13, scale: fontScale))
                .accessibilityIdentifier("uploadLink")

            HStack {
                Button("Save") {
                    KeychainStore.set(sonioxKey, for: "SONIOX_API_KEY")
                    KeychainStore.set(anthropicKey, for: "ANTHROPIC_API_KEY")
                    KeychainStore.set(uploadLink, for: "SERMON_UPLOAD_URL")
                    saved = true
                    DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) { saved = false }
                }
                .font(.scaled(13, scale: fontScale))
                if saved {
                    Text("Saved").font(.scaled(13, scale: fontScale)).foregroundStyle(.secondary)
                }
            }

            Text("Leave blank to keep using .env (repo checkout dev mode only).")
                .font(.scaled(11, scale: fontScale))
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)

            if EnvImporter.legacyEnvExists {
                Divider()
                Button("Import from .env") {
                    let values = EnvImporter.parse(path: EnvImporter.legacyEnvPath)
                    var imported = 0
                    if let v = values["SONIOX_API_KEY"], !v.isEmpty { sonioxKey = v; imported += 1 }
                    if let v = values["ANTHROPIC_API_KEY"], !v.isEmpty { anthropicKey = v; imported += 1 }
                    if let v = values["SERMON_UPLOAD_URL"], !v.isEmpty { uploadLink = v; imported += 1 }
                    importMessage = imported > 0
                        ? "Filled \(imported) field(s) from .env — click Save above to store in Keychain."
                        : "No API keys or sermon upload link found in .env."
                }
                .font(.scaled(13, scale: fontScale))
                if let importMessage {
                    Text(importMessage)
                        .font(.scaled(11, scale: fontScale))
                        .foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
        }
        .padding(20)
        .frame(maxHeight: .infinity, alignment: .top)
    }
}

/// Table of extra proper-noun translation hints (main.py's CUSTOM_TERMS) —
/// add/remove rows freely, any subset of the three languages per row. Saved
/// to UserDefaults on every change; no separate Save step, unlike API keys.
private struct CustomTermsSettingsView: View {
    @State private var terms: [CustomTerm] = CustomTermsStore.load()
    @AppStorage(FontScaleStore.key) private var fontScale = 1.0

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text("Extra names or terms that shouldn't be translated literally — ministries, staff, buildings. Leave a language blank to translate it naturally there.")
                .font(.scaled(11, scale: fontScale))
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)

            // Fixed (not scaled) column width: this is a deliberate uniform
            // table, not prose — TextField truncates/scrolls internally
            // rather than wrapping, so it doesn't break the way a fixed-width
            // Text label did. Headers get no frame at all, just the same
            // width via .frame below them, close enough for a table that
            // doesn't need pixel-perfect header/cell alignment.
            HStack {
                Text("Korean").frame(width: 120, alignment: .leading)
                Text("English").frame(width: 120, alignment: .leading)
                Text("Spanish").frame(width: 120, alignment: .leading)
            }
            .font(.scaled(11, weight: .bold, scale: fontScale))

            ScrollView {
                VStack(spacing: 4) {
                    ForEach($terms) { $term in
                        HStack {
                            TextField("", text: $term.ko).font(.scaled(13, scale: fontScale)).frame(width: 120)
                            TextField("", text: $term.en).font(.scaled(13, scale: fontScale)).frame(width: 120)
                            TextField("", text: $term.es).font(.scaled(13, scale: fontScale)).frame(width: 120)
                            Button(action: { remove(term) }) {
                                Image(systemName: "trash")
                            }
                            .buttonStyle(.plain)
                        }
                        // Reserves room for macOS's overlay scrollbar so it
                        // doesn't sit on top of the trash button — without
                        // this you have to wait for the indicator to fade
                        // before you can click it.
                        .padding(.trailing, 16)
                    }
                }
            }
            .scrollIndicators(.visible)

            Button("Add Term") {
                terms.append(CustomTerm())
            }
            .font(.scaled(13, scale: fontScale))
        }
        .padding(20)
        .onChange(of: terms) { _, newValue in
            CustomTermsStore.save(newValue)
        }
    }

    private func remove(_ term: CustomTerm) {
        terms.removeAll { $0.id == term.id }
    }
}
