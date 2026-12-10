import AppKit
import SwiftUI
import MEgentCore

struct SkillPreviewView: View {
    @Environment(AppModel.self) private var model
    @Environment(\.dismiss) private var dismiss
    let id: String
    @UIState private var draft: SkillDraftView?
    @UIState private var files: [String: String] = [:]
    @UIState private var dropped = Set<String>()
    @UIState private var selected = "SKILL.md"
    @UIState private var warnings = ""
    @UIState private var destination: URL?
    @UIState private var message = ""
    @UIState private var discard = false
    private var editable: Bool { ["ready", "exported"].contains(draft?.status) }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                Text(draft?.name ?? model.t("s5.preview")).font(.system(size: 16, weight: .semibold)); Spacer()
                Stage5Action(model.t("s5.close")) { if editable { try await save() }; dismiss() }
            }
            if !message.isEmpty { WorkspaceNotice(text: message) }
            if let draft {
                if let reason = draft.error { Text(reason).foregroundStyle(.red) }
                if !draft.removed.isEmpty {
                    DisclosureGroup(model.t("s5.removed")) {
                        ForEach(Array(draft.removed.enumerated()), id: \.offset) { _, hit in Text(hit.text).textSelection(.enabled) }
                    }
                }
                if editable {
                    HSplitView {
                        ScrollView {
                            VStack(alignment: .leading) {
                                ForEach(files.keys.sorted(), id: \.self) { path in
                                    HStack {
                                        Button(path) { selected = path }.buttonStyle(.borderless)
                                        if path.hasPrefix("scripts/") {
                                            Button(role: .destructive) {
                                                files.removeValue(forKey: path); dropped.insert(path)
                                                if selected == path { selected = "SKILL.md" }
                                            } label: { Image(systemName: "minus.circle") }
                                        }
                                    }
                                }
                            }
                        }.frame(minWidth: 150)
                        AnnotatedEditor(text: Binding(get: {files[selected] ?? ""}, set: {files[selected] = $0}),
                                        replacements: draft.replacements.filter { $0.file == selected },
                                        flagged: draft.flagged.filter { $0.file == selected }).id(selected)
                    }
                    HStack {
                        Stage5Action(model.t("settings.save")) { try await save() }
                        Stage5Action(model.t("s5.generate")) {
                            let panel = NSOpenPanel()
                            panel.canChooseDirectories = true; panel.canChooseFiles = false; panel.canCreateDirectories = true
                            panel.directoryURL = FileManager.default.urls(for: .downloadsDirectory, in: .userDomainMask).first
                            guard panel.runModal() == .OK, let dest = panel.url else { return }
                            try await save()
                            try await generate(dest, confirmed: false)
                        }
                        Spacer()
                        Button(model.t("s5.discard"), role: .destructive) { discard = true }
                    }
                } else { Text(model.t("s5." + draft.status)) }
            }
        }.padding(20).frame(width: 740, height: 530)
        .task(id: id) {
            do {
                while !Task.isCancelled {
                    let result = try await model.store.draft(id: id)
                    draft = result; files = result.files
                    if result.status != "making" { return }
                    try await Task.sleep(for: .seconds(2))
                }
            } catch { if !Task.isCancelled { message = model.errorText(error) } }
        }
        .alert(model.t("s5.privacyReview"), isPresented: Binding(get: {destination != nil}, set: {if !$0 {destination = nil}})) {
            if let dest = destination {
                Button(model.t("s5.generateAnyway")) {
                    Task { do { try await generate(dest, confirmed: true) } catch { message = model.errorText(error) } }
                }
            }
            Button(model.t("common.cancel"), role: .cancel) {}
        } message: { Text(warnings) }
        .confirmationDialog(model.t("s5.discard"), isPresented: $discard) {
            Button(model.t("s5.discard"), role: .destructive) {
                Task { do { try await model.store.discardDraft(id: id); dismiss() } catch { message = model.errorText(error) } }
            }
        }
    }

    private func save() async throws {
        try await model.store.saveDraft(id: id, files: files, dropScripts: Array(dropped))
        dropped = []
    }
    private func generate(_ dir: URL, confirmed: Bool) async throws {
        let result = try await model.store.generateDraft(id: id, destDir: dir.path, confirmed: confirmed)
        if result["written"]?.boolValue == true {
            message = result["path"]?.stringValue ?? ""
            destination = nil
        } else {
            warnings = (result["warnings"]?.arrayValue ?? []).map { hit in
                [hit["file"]?.stringValue, hit["kind"]?.stringValue, hit["text"]?.stringValue].compactMap { $0 }.joined(separator: " · ")
            }.joined(separator: "\n")
            destination = dir
        }
    }
}

private struct AnnotatedEditor: NSViewRepresentable {
    @Binding var text: String
    let replacements: [Replacement]
    let flagged: [ImportWarning]
    func makeCoordinator() -> Coordinator { Coordinator(self) }
    func makeNSView(context: Context) -> NSScrollView {
        let scroll = NSTextView.scrollableTextView()
        let view = scroll.documentView as! NSTextView
        view.isRichText = false; view.allowsUndo = true
        view.font = .monospacedSystemFont(ofSize: 13, weight: .regular)
        view.delegate = context.coordinator
        return scroll
    }
    func updateNSView(_ scroll: NSScrollView, context: Context) {
        guard let view = scroll.documentView as? NSTextView, let manager = view.layoutManager else { return }
        context.coordinator.parent = self
        if view.string != text { view.string = text }
        let ns = text as NSString
        let full = NSRange(location: 0, length: ns.length)
        manager.removeTemporaryAttribute(.backgroundColor, forCharacterRange: full)
        manager.removeTemporaryAttribute(.toolTip, forCharacterRange: full)
        func highlight(_ fragment: String, _ color: NSColor, _ tip: String) {
            guard !fragment.isEmpty else { return }
            var range = full
            while range.length > 0 {
                let hit = ns.range(of: fragment, options: [], range: range)
                guard hit.location != NSNotFound else { break }
                manager.addTemporaryAttributes([.backgroundColor: color, .toolTip: tip], forCharacterRange: hit)
                range = NSRange(location: NSMaxRange(hit), length: ns.length - NSMaxRange(hit))
            }
        }
        for r in replacements { highlight(r.placeholder, .systemBlue.withAlphaComponent(0.2), r.original) }
        for f in flagged { highlight(f.text, .systemYellow.withAlphaComponent(0.5), f.why ?? "") }
    }
    final class Coordinator: NSObject, NSTextViewDelegate {
        var parent: AnnotatedEditor
        init(_ parent: AnnotatedEditor) { self.parent = parent }
        func textDidChange(_ notification: Notification) {
            if let view = notification.object as? NSTextView { parent.text = view.string }
        }
    }
}
