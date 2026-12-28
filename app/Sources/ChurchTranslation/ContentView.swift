import SwiftUI
import UniformTypeIdentifiers

struct ContentView: View {
    @Environment(SessionController.self) private var session
    @State private var languages = LanguageSelection()
    @State private var devices: [SessionController.AudioDevice] = []
    @State private var selectedDeviceIndex: Int?
    @State private var isLoadingDevices = false
    @State private var outlineFileName: String?
    @State private var outlineTempPath: String?
    @State private var outlineError: String?
    @State private var showOutlineImporter = false
    @State private var tunnels: [SessionController.TunnelOption] = []
    @State private var selectedTunnel: String? // nil = off (local captions only)
    @State private var isLoadingTunnels = false

    private static let langNames = ["ko": "Korean", "en": "English", "es": "Spanish"]
    private static let captionURL = "http://localhost:8080"
    // Cmd+Shift+=/Cmd+Shift+- (see ChurchTranslationApp's .commands) adjust
    // this; Text below reads it via Font.scaled(_:scale:) instead of relying
    // on dynamicTypeSize, which macOS's system controls mostly ignore.
    @AppStorage(FontScaleStore.key) private var fontScale = 1.0

    var body: some View {
        TabView {
            controlPanel
                .tabItem { Label("Control", systemImage: "slider.horizontal.3") }
            logPanel
                .tabItem { Label("Log", systemImage: "terminal") }
        }
        .navigationTitle("Church Translation Control Panel")
        .task {
            await loadDevices()
            await loadTunnels()
        }
    }

    // Plain stacks in a ScrollView, deliberately not a List: List is backed by
    // NSTableView, and a segmented Picker inside its rows can hang the app for
    // good. Updating the control makes AppKit look up its accessibility
    // position among the table's cells, which re-enters the SwiftUI update
    // already in progress (seen on macOS 27.2, seconds after Start).
    private var controlPanel: some View {
        VStack(spacing: 0) {
            ScrollView {
                VStack(alignment: .leading, spacing: 24) {
                    settingsSection("Session") {
                        settingsRow("Source") { sourcePicker }
                        Divider()
                        settingsRow("Targets") { targetPicker }
                        Divider()
                        settingsRow("Device") { devicePicker }
                    }
                    settingsSection("Sermon Outline") {
                        settingsRow("Outline") { outlinePicker }
                    }
                    settingsSection("Sharing") {
                        settingsRow("Tunnel") { tunnelPicker }
                    }
                    settingsSection("After the Service") { sermonUploadView }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(16)
            }
            .background(Color(nsColor: .controlBackgroundColor))

            Divider()

            VStack(alignment: .leading, spacing: 12) {
                HStack(spacing: 12) {
                    Button(isRunning ? "Stop" : "Start") {
                        if isRunning {
                            session.stop()
                        } else {
                            let device = selectedDeviceIndex.map(String.init) ?? ""
                            session.start(source: languages.source, target: languages.targetsCSV,
                                         device: device, outlinePath: outlineTempPath, tunnel: selectedTunnel)
                        }
                    }
                    .font(.scaled(13, weight: .semibold, scale: fontScale))
                    .buttonStyle(.borderedProminent)
                    .tint(isRunning ? .red : .accentColor)
                    .controlSize(.large)
                    .disabled(languages.targets.isEmpty)
                    .accessibilityIdentifier("startStop")

                    statusLine
                        .accessibilityIdentifier("status")
                }

                if isRunning {
                    linksView
                }
            }
            .padding(16)
        }
        .frame(minWidth: 480, minHeight: 360)
    }

    private func settingsSection(_ title: String, @ViewBuilder rows: () -> some View) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            headlineLabel(title)
            rows()
        }
    }

    private func headlineLabel(_ text: String) -> some View {
        Text(text)
            .font(.scaled(17, weight: .bold, scale: fontScale))
            .foregroundStyle(.primary)
            .padding(.bottom, 2)
    }

    // The reflow the resize behavior needed: at normal window widths the
    // label sits beside its control on one line; once the window gets too
    // narrow for that, ViewThatFits drops to the label stacked above the
    // control instead of letting either one wrap its text mid-word. The
    // HStack uses .center (not .firstTextBaseline) so the label and control
    // line up on the row's vertical center — matters when the control (e.g.
    // a .large Picker) is taller than the label's own text line.
    @ViewBuilder
    private func settingsRow(_ label: String, @ViewBuilder content: () -> some View) -> some View {
        ViewThatFits(in: .horizontal) {
            HStack(alignment: .center, spacing: 12) {
                rowLabel(label + ":")
                content()
            }
            VStack(alignment: .leading, spacing: 6) {
                rowLabel(label + ":")
                content()
            }
        }
        .fixedSize(horizontal: false, vertical: true)
    }

    private var logPanel: some View {
        ScrollView {
            Text(session.log)
                .font(.scaled(13, design: .monospaced, scale: fontScale))
                .frame(maxWidth: .infinity, alignment: .leading)
                .textSelection(.enabled)
                .padding(8)
                .accessibilityIdentifier("log")
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .scrollIndicators(.visible)
    }

    private func loadDevices() async {
        isLoadingDevices = true
        let found = await session.listAudioDevices()
        devices = found
        if let selectedDeviceIndex, !found.contains(where: { $0.index == selectedDeviceIndex }) {
            self.selectedDeviceIndex = nil // previously-selected device unplugged
        }
        isLoadingDevices = false
    }

    private func loadTunnels() async {
        isLoadingTunnels = true
        let found = await session.listTunnels()
        tunnels = found
        // Default to Off (local only) — the operator opts into a tunnel
        // explicitly rather than it being picked automatically. If a
        // previously-selected tunnel disappears (list refreshed, no longer
        // runnable here), fall back to Off too, not to some other tunnel.
        if let selectedTunnel, !found.contains(where: { $0.name == selectedTunnel }) {
            self.selectedTunnel = nil
        }
        isLoadingTunnels = false
    }

    // No fixed/scaled width: each label just sizes to its own text. Labels
    // of different lengths ("Source:" vs "Targets:") won't right-align into
    // a perfect column — that's a deliberate tradeoff. Every attempt to force
    // that alignment (Grid, matched fixed widths) fought the layout system
    // and broke at some combination of label length and text scale.
    private func rowLabel(_ text: String) -> some View {
        Text(text).font(.scaled(13, scale: fontScale))
    }

    // Device/Tunnel are NSPopUpButton-backed (Picker's .menu style, the
    // default on macOS): the bezel's height comes from .controlSize, not
    // from the label font, and does not grow past it. Scaling their label
    // text by the full fontScale (up to 2.2x) overflows that fixed bezel —
    // the segmented Source picker doesn't have this problem because its
    // bezel does flex with content, but popup buttons don't. Capped here so
    // these two rows stay legible instead of spilling out of their control
    // at high text-size settings.
    private var popUpFontScale: Double { min(fontScale, 1.3) }

    private var devicePicker: some View {
        HStack {
            Picker("", selection: $selectedDeviceIndex) {
                Text("System Default").font(.scaled(13, scale: popUpFontScale)).tag(Int?.none)
                ForEach(devices) { device in
                    Text(device.name).font(.scaled(13, scale: popUpFontScale)).tag(Int?.some(device.index))
                }
            }
            .labelsHidden()
            .controlSize(.large)
            // Capped rather than filling the window edge-to-edge — a popup
            // button this wide reads as a text field, not a control, and no
            // device name needs that much room.
            .frame(maxWidth: 360)
            .disabled(isRunning || isLoadingDevices)
            .accessibilityIdentifier("device")

            Button(action: { Task { await loadDevices() } }) {
                Image(systemName: "arrow.clockwise")
            }
            .buttonStyle(.borderless)
            .disabled(isRunning || isLoadingDevices)
        }
    }

    private var sourcePicker: some View {
        HStack {
            Picker("", selection: Binding(
                get: { languages.source },
                set: { languages.selectSource($0) }
            )) {
                ForEach(LanguageSelection.sources, id: \.self) { lang in
                    Text(lang == "multi" ? "Multi (ko+en+es)" : (Self.langNames[lang] ?? lang))
                        .font(.scaled(13, scale: fontScale))
                        .tag(lang)
                }
            }
            .labelsHidden()
            .pickerStyle(.segmented)
            // A segmented control that stretches edge-to-edge reads as a
            // progress/status bar, not a set of four choices — HIG examples
            // size segmented controls to their content.
            .fixedSize()
            .disabled(isRunning)
            .accessibilityIdentifier("source")
        }
    }

    // Checkboxes, not button-style toggles: HIG recommends checkboxes for
    // "select any combination" (the three targets are independent), and
    // reserves the solid-fill button look for mutually-exclusive choices —
    // which is also what sourcePicker's segmented control already is, so the
    // two rows no longer look like variations of the same control.
    private var targetPicker: some View {
        HStack(spacing: 16) {
            ForEach(LanguageSelection.allTargets, id: \.self) { lang in
                Toggle(isOn: Binding(
                    get: { languages.targets.contains(lang) },
                    set: { _ in languages.toggleTarget(lang) }
                )) {
                    Text(Self.langNames[lang] ?? lang).font(.scaled(13, scale: fontScale))
                }
                .toggleStyle(.checkbox)
                .disabled(isRunning || languages.isTargetLocked || !languages.targetAllowed(lang))
                .accessibilityIdentifier("target-\(lang)")
            }
        }
    }

    private var isRunning: Bool {
        if case .running = session.state { return true }
        return false
    }

    // A status dot + label reads at a glance (idle/running/failed) the way
    // menu-bar and System Settings status rows do, rather than relying on
    // text color alone to carry the meaning.
    private func statusDot(_ color: Color) -> some View {
        Circle().fill(color).frame(width: 8, height: 8)
    }

    @ViewBuilder
    private var statusLine: some View {
        switch session.state {
        case .idle:
            Label {
                Text("Idle").font(.scaled(13, scale: fontScale)).foregroundStyle(.secondary)
            } icon: {
                statusDot(.secondary)
            }
        case .running(let pid):
            if let startedAt = session.startedAt {
                TimelineView(.periodic(from: startedAt, by: 1)) { context in
                    Label {
                        Text("Running (pid \(pid)) — \(elapsed(since: startedAt, to: context.date))")
                            .font(.scaled(13, scale: fontScale))
                    } icon: {
                        statusDot(.green)
                    }
                }
            } else {
                Label {
                    Text("Running (pid \(pid))").font(.scaled(13, scale: fontScale))
                } icon: {
                    statusDot(.green)
                }
            }
        case .failed(let message):
            Label {
                Text(message)
                    .font(.scaled(13, scale: fontScale))
                    .foregroundStyle(.red)
                    .frame(maxWidth: 500, alignment: .leading)
                    .fixedSize(horizontal: false, vertical: true)
                    .textSelection(.enabled)
            } icon: {
                statusDot(.red)
            }
        }
    }

    private func elapsed(since start: Date, to now: Date) -> String {
        let seconds = max(0, Int(now.timeIntervalSince(start)))
        return String(format: "%02d:%02d", seconds / 60, seconds % 60)
    }

    private var linksView: some View {
        HStack(alignment: .top, spacing: 20) {
            linkBlock(url: Self.captionURL)
            if let name = selectedTunnel, let url = tunnels.first(where: { $0.name == name })?.url {
                linkBlock(url: url)
            }
        }
    }

    private func linkBlock(url: String) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(url)
                .font(.scaled(13, design: .monospaced, scale: fontScale))
            Button("Copy Link") {
                let pasteboard = NSPasteboard.general
                pasteboard.clearContents()
                pasteboard.setString(url, forType: .string)
            }
            .font(.scaled(13, scale: fontScale))
        }
    }

    private var tunnelPicker: some View {
        HStack {
            Picker("", selection: $selectedTunnel) {
                Text("Off (local only)").font(.scaled(13, scale: popUpFontScale)).tag(String?.none)
                ForEach(tunnels) { t in
                    Text(t.name).font(.scaled(13, scale: popUpFontScale)).tag(String?.some(t.name))
                }
            }
            .labelsHidden()
            .controlSize(.large)
            .frame(maxWidth: 360)
            .disabled(isRunning || isLoadingTunnels)
            .accessibilityIdentifier("tunnel")

            Button(action: { Task { await loadTunnels() } }) {
                Image(systemName: "arrow.clockwise")
            }
            .buttonStyle(.borderless)
            .disabled(isRunning || isLoadingTunnels)

            if tunnels.isEmpty, !isLoadingTunnels {
                Text("No runnable tunnels found on this Mac")
                    .font(.scaled(11, scale: fontScale))
                    .foregroundStyle(.secondary)
            }
        }
    }

    private var outlinePicker: some View {
        HStack {
            Button(outlineFileName ?? "Choose .txt or .docx…") {
                showOutlineImporter = true
            }
            // List rows default a plain Button to a borderless/plain look on
            // macOS, which is what made this read as inert text rather than
            // a clickable control — .bordered restores the visible bezel.
            .buttonStyle(.bordered)
            .font(.scaled(13, scale: fontScale))
            .disabled(isRunning)
            .accessibilityIdentifier("outline")
            if outlineFileName != nil {
                Button(action: clearOutline) {
                    Image(systemName: "xmark.circle.fill")
                }
                .buttonStyle(.plain)
                .disabled(isRunning)
                .accessibilityIdentifier("outlineClear")
            }
            if let outlineError {
                Text(outlineError)
                    .foregroundStyle(.red)
                    .font(.scaled(11, scale: fontScale))
            }
        }
        .fileImporter(
            isPresented: $showOutlineImporter,
            allowedContentTypes: [.plainText, .init(filenameExtension: "docx")].compactMap { $0 }
        ) { result in
            Task { await handleOutlineImport(result) }
        }
    }

    private var isUploadingSermon: Bool { session.sermonUpload == .uploading }

    private var sermonUploadView: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("Finds the sermon in this Sunday's transcripts and uploads it. Stop translation first.")
                .font(.scaled(11, scale: fontScale))
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)

            HStack(spacing: 8) {
                Button("Upload Sermon Transcript") { session.uploadSermon() }
                    .buttonStyle(.bordered)
                    .font(.scaled(13, scale: fontScale))
                    .disabled(isRunning || isUploadingSermon)
                    .accessibilityIdentifier("sermonUpload")
                if isUploadingSermon {
                    ProgressView().controlSize(.small)
                    Text("Finding the sermon and uploading…")
                        .font(.scaled(13, scale: fontScale))
                        .foregroundStyle(.secondary)
                }
            }

            sermonUploadResult
        }
    }

    @ViewBuilder
    private var sermonUploadResult: some View {
        switch session.sermonUpload {
        case .idle, .uploading:
            EmptyView()
        case .succeeded(let sermon):
            VStack(alignment: .leading, spacing: 4) {
                Label("Uploaded \(sermon.file) · \(sermon.start)–\(sermon.end) (\(sermon.duration))",
                      systemImage: "checkmark.circle.fill")
                    .foregroundStyle(.green)
                Text("First: \(sermon.first)")
                Text("Last: \(sermon.last)")
                ForEach(sermon.notes, id: \.self) { Text("Note: \($0)") }
                if !sermon.deleted.isEmpty {
                    Text("Deleted \(sermon.deleted.count) transcript file(s) from before last Sunday.")
                        .foregroundStyle(.secondary)
                }
            }
            .font(.scaled(13, scale: fontScale))
            .fixedSize(horizontal: false, vertical: true)
            .textSelection(.enabled)
        case .failed(let message):
            Label(message, systemImage: "exclamationmark.triangle.fill")
                .font(.scaled(13, scale: fontScale))
                .foregroundStyle(.red)
                .fixedSize(horizontal: false, vertical: true)
                .textSelection(.enabled)
        }
    }

    private func clearOutline() {
        if let outlineTempPath {
            try? FileManager.default.removeItem(atPath: outlineTempPath)
        }
        outlineTempPath = nil
        outlineFileName = nil
        outlineError = nil
    }

    /// Both .txt and .docx end up as a plain UTF-8 temp file — main.py's
    /// --outline just reads a text file (doc §2.3: .docx goes through the
    /// bundled python-docx one-shot, no Swift-side XML parsing).
    private func handleOutlineImport(_ result: Result<URL, Error>) async {
        outlineError = nil
        guard case .success(let url) = result else { return }
        let accessed = url.startAccessingSecurityScopedResource()
        defer { if accessed { url.stopAccessingSecurityScopedResource() } }

        let text: String?
        if url.pathExtension.lowercased() == "docx" {
            text = await session.extractDocxText(at: url)
        } else {
            text = try? String(contentsOf: url, encoding: .utf8)
        }
        guard let text, !text.isEmpty else {
            outlineError = "Could not read outline text"
            return
        }

        let tempURL = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString + ".txt")
        do {
            try text.write(to: tempURL, atomically: true, encoding: .utf8)
            clearOutline()
            outlineTempPath = tempURL.path
            outlineFileName = url.lastPathComponent
        } catch {
            outlineError = "Could not stage outline file"
        }
    }
}
