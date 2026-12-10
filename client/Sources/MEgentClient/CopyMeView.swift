import MEgentCore
import SwiftUI

struct CopyMeView: View {
    @Environment(AppModel.self) private var model
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @AppStorage("copyme.personaListCollapsed") private var listCollapsed = false
    let onOpenImport: (String) -> Void

    @UIState private var selectedId: String?
    @UIState private var editorMode: PersonaEditorMode?
    @UIState private var pendingDelete: Persona?
    @UIState private var togglingCopyMe = false
    @UIState private var actionBusy = false
    @UIState private var actionError: String?

    private var selectedPersona: Persona? {
        if let id = selectedId, let found = model.personas.first(where: { $0.id == id }) {
            return found
        }
        return model.firstPersona
    }

    var body: some View {
        HStack(spacing: 0) {
            if !listCollapsed {
                personaList
                    .transition(.move(edge: .leading).combined(with: .opacity))
                Rectangle().fill(WorkspaceStyle.line).frame(width: 0.75)
            }
            detailPane
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .onAppear {
            if selectedId == nil {
                selectedId = model.copyMePersonaId ?? model.firstPersona?.id
            }
        }
        .onChange(of: model.personas) { _, updated in
            if let id = selectedId, updated.contains(where: { $0.id == id }) {
                return
            }
            selectedId = model.firstPersona?.id
        }
        .sheet(item: $editorMode) { mode in
            PersonaEditorSheet(mode: mode) { createdId in
                if let createdId { selectedId = createdId }
            }
        }
        .alert(
            model.t("persona.delete"),
            isPresented: Binding(
                get: { pendingDelete != nil },
                set: { if !$0 { pendingDelete = nil } }
            ),
            presenting: pendingDelete
        ) { persona in
            Button(model.t("common.cancel"), role: .cancel) { pendingDelete = nil }
            Button(model.t("persona.delete"), role: .destructive) {
                delete(persona)
            }
        } message: { persona in
            Text(String(format: model.t("persona.delete_confirm"), persona.name))
        }
    }

    private func listToggle(collapse: Bool) -> some View {
        let title = model.t(collapse ? "copyme.list.collapse" : "copyme.list.expand")
        return Button {
            withAnimation(reduceMotion ? nil : .easeInOut(duration: 0.2)) { listCollapsed = collapse }
        } label: {
            Image(systemName: "sidebar.left")
                .font(.system(size: 13, weight: .medium))
                .foregroundStyle(.secondary)
                .frame(width: 24, height: 24)
                .contentShape(.rect)
        }
        .buttonStyle(.plain)
        .help(title)
        .accessibilityLabel(title)
    }

    private var personaList: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: 6) {
                Text(model.t("copyme.personas"))
                    .font(.system(size: 11, weight: .semibold))
                    .foregroundStyle(.secondary)
                    .accessibilityAddTraits(.isHeader)
                Spacer(minLength: 0)
                listToggle(collapse: true)
            }
            .padding(.leading, 20)
            .padding(.trailing, 8)
            .padding(.top, 8)
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 3) {
                    ForEach(model.personas) { persona in
                        let isSelected = selectedPersona?.id == persona.id
                        let isCopying = model.copyMeActive && model.copyMePersonaId == persona.id
                        Button {
                            selectedId = persona.id
                            actionError = nil
                        } label: {
                            HStack(spacing: 6) {
                                Text(persona.name)
                                    .font(.system(size: 13, weight: isSelected ? .semibold : .medium))
                                    .lineLimit(1)
                                if persona.first {
                                    Text(model.t("copyme.default_suffix"))
                                        .font(.caption)
                                        .foregroundStyle(.secondary)
                                        .lineLimit(1)
                                }
                                Spacer(minLength: 4)
                                if isCopying {
                                    Circle()
                                        .fill(WorkspaceStyle.tint)
                                        .frame(width: 6, height: 6)
                                }
                            }
                            .padding(.horizontal, 10)
                            .padding(.vertical, 8)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .background(
                                isSelected ? WorkspaceStyle.surface : .clear,
                                in: RoundedRectangle(cornerRadius: 8, style: .continuous)
                            )
                            .overlay {
                                RoundedRectangle(cornerRadius: 8, style: .continuous)
                                    .strokeBorder(isSelected ? WorkspaceStyle.line : .clear, lineWidth: 0.75)
                                    .allowsHitTesting(false)
                            }
                            .contentShape(.rect)
                        }
                        .buttonStyle(.plain)
                    }
                }
                .padding(10)
            }
            Divider()
            Button {
                editorMode = .create
            } label: {
                Text(model.t("copyme.new_persona"))
                    .font(.system(size: 13, weight: .medium))
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(.horizontal, 14)
                    .padding(.vertical, 10)
                    .contentShape(.rect)
            }
            .buttonStyle(.plain)
            .disabled(!model.canSend || actionBusy)
        }
        .frame(width: 168)
        .frame(maxHeight: .infinity)
        .background(WorkspaceStyle.sidebar)
    }

    @ViewBuilder
    private var detailPane: some View {
        if let persona = selectedPersona {
            let isCopying = model.copyMeActive && model.copyMePersonaId == persona.id
            let rank = (model.personas.firstIndex(where: { $0.id == persona.id }) ?? persona.position) + 1
            let isLast = persona.id == model.personas.last?.id
            VStack(spacing: 0) {
                VStack(alignment: .leading, spacing: 8) {
                    HStack(spacing: 10) {
                        if listCollapsed {
                            listToggle(collapse: false)
                        }
                        VStack(alignment: .leading, spacing: 2) {
                            Text(persona.name)
                                .font(.system(size: 16, weight: .semibold))
                                .lineLimit(1)
                            if !persona.about.isEmpty {
                                Text(persona.about)
                                    .font(.caption)
                                    .foregroundStyle(.secondary)
                                    .lineLimit(2)
                            }
                        }
                        Spacer(minLength: 8)
                        Text(String(format: model.t("copyme.rank"), rank))
                            .font(.caption)
                            .foregroundStyle(.secondary)
                            .padding(.horizontal, 8)
                            .padding(.vertical, 3)
                            .background(WorkspaceStyle.surfaceMuted, in: Capsule())
                        if !persona.isMe {
                            Toggle(model.t("copyme.share"), isOn: shareBinding(for: persona))
                                .toggleStyle(.switch)
                                .controlSize(.small)
                                .font(.caption)
                                .disabled(!model.canSend || actionBusy)
                        }
                        Menu {
                            Button(model.t("persona.rename")) {
                                editorMode = .edit(persona)
                            }
                            Button(model.t("persona.move_up")) {
                                move(persona, delta: -1)
                            }
                            .disabled(rank <= 1)
                            Button(model.t("persona.move_down")) {
                                move(persona, delta: 1)
                            }
                            .disabled(isLast)
                            Divider()
                            Button(model.t("persona.delete"), role: .destructive) {
                                pendingDelete = persona
                            }
                            .disabled(persona.first || persona.isMe)
                        } label: {
                            Image(systemName: "ellipsis.circle")
                                .font(.system(size: 16))
                                .foregroundStyle(.secondary)
                        }
                        .menuStyle(.borderlessButton)
                        .fixedSize()
                        .disabled(!model.canSend || actionBusy)
                    }

                    HStack(spacing: 6) {
                        Text(String(format: model.t("copyme.counts"), persona.memoryCount, persona.habitCount))
                            .font(.caption)
                            .foregroundStyle(.secondary)
                        Text("·")
                            .font(.caption)
                            .foregroundStyle(.tertiary)
                        Button(model.t(persona.isMe ? "copyme.import_me" : "copyme.import_them")) {
                            onOpenImport(persona.id)
                        }
                        .buttonStyle(.link)
                        .font(.caption)
                        Spacer(minLength: 0)
                    }

                    if let actionError {
                        WorkspaceNotice(text: actionError)
                    }
                }
                .padding(.horizontal, 20)
                .padding(.vertical, 13)
                .background(WorkspaceStyle.surface)
                .overlay(alignment: .bottom) {
                    Rectangle().fill(WorkspaceStyle.line).frame(height: 0.75)
                }

                ChatView(
                    conversation: "copyme:\(persona.id)",
                    copyme: true,
                    composerDisabled: !isCopying,
                    copyMeActionTitle: model.t(isCopying ? "copyme.end_btn" : "copyme.start_btn"),
                    copyMeActionBusy: togglingCopyMe,
                    copyMeActionProminent: !isCopying,
                    onCopyMeAction: { toggleCopyMe(for: persona, active: isCopying) }
                )
                .id(persona.id)
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
        } else {
            Color.clear
                .frame(maxWidth: .infinity, maxHeight: .infinity)
        }
    }

    private func shareBinding(for persona: Persona) -> Binding<Bool> {
        Binding(
            get: { persona.shareWork },
            set: { next in
                guard !actionBusy else { return }
                actionBusy = true
                actionError = nil
                Task {
                    defer { actionBusy = false }
                    do {
                        _ = try await model.store.updatePersona(id: persona.id, shareWork: next)
                        await model.store.reloadPersonas()
                        await model.pull()
                    } catch {
                        actionError = model.errorText(error)
                    }
                }
            }
        )
    }

    private func move(_ persona: Persona, delta: Int) {
        guard !actionBusy else { return }
        actionBusy = true
        actionError = nil
        Task {
            defer { actionBusy = false }
            do {
                try await model.store.movePersona(id: persona.id, delta: delta)
                await model.store.reloadPersonas()
                await model.pull()
            } catch {
                actionError = model.errorText(error)
            }
        }
    }

    private func delete(_ persona: Persona) {
        pendingDelete = nil
        guard !actionBusy else { return }
        actionBusy = true
        actionError = nil
        Task {
            defer { actionBusy = false }
            do {
                try await model.store.deletePersona(id: persona.id)
                await model.refreshHome()
                if selectedId == persona.id {
                    selectedId = model.firstPersona?.id
                }
            } catch {
                actionError = model.errorText(error)
            }
        }
    }

    private func toggleCopyMe(for persona: Persona, active: Bool) {
        guard !togglingCopyMe else { return }
        togglingCopyMe = true
        actionError = nil
        Task {
            defer { togglingCopyMe = false }
            do {
                if active {
                    try await model.store.endCopyMe()
                } else {
                    try await model.store.startCopyMe(personaId: persona.id)
                }
                await model.refreshHome()
            } catch {
                actionError = model.errorText(error)
            }
        }
    }
}

private enum PersonaEditorMode: Identifiable {
    case create
    case edit(Persona)

    var id: String {
        switch self {
        case .create: "create"
        case .edit(let p): "edit:\(p.id)"
        }
    }
}

private struct PersonaEditorSheet: View {
    @Environment(AppModel.self) private var model
    @Environment(\.dismiss) private var dismiss
    let mode: PersonaEditorMode
    let onSaved: (String?) -> Void

    @UIState private var name: String = ""
    @UIState private var about: String = ""
    @UIState private var saving = false
    @UIState private var error: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text(title)
                .font(.system(size: 16, weight: .semibold))

            VStack(alignment: .leading, spacing: 5) {
                Text(model.t("persona.name"))
                    .font(.caption.weight(.medium))
                    .foregroundStyle(.secondary)
                TextField(model.t("persona.name"), text: $name)
                    .textFieldStyle(.roundedBorder)
            }

            VStack(alignment: .leading, spacing: 5) {
                Text(model.t("persona.about"))
                    .font(.caption.weight(.medium))
                    .foregroundStyle(.secondary)
                TextField(model.t("persona.about"), text: $about, axis: .vertical)
                    .textFieldStyle(.roundedBorder)
                    .lineLimit(2...4)
            }

            if let error {
                WorkspaceNotice(text: error)
            }

            HStack {
                Spacer()
                Button(model.t("common.cancel")) { dismiss() }
                    .keyboardShortcut(.cancelAction)
                Button(model.t("persona.save")) { save() }
                    .buttonStyle(PrimaryBrandButtonStyle(compact: true))
                    .disabled(saving || name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                    .keyboardShortcut(.defaultAction)
            }
        }
        .padding(20)
        .frame(width: 380)
        .onAppear {
            if case .edit(let persona) = mode {
                name = persona.name
                about = persona.about
            }
        }
    }

    private var title: String {
        switch mode {
        case .create: model.t("copyme.new_persona")
        case .edit: model.t("persona.rename")
        }
    }

    private func save() {
        let trimmedName = name.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmedName.isEmpty, trimmedName.count <= 30 else {
            error = model.t("persona.err.bad_name")
            return
        }
        let trimmedAbout = about.trimmingCharacters(in: .whitespacesAndNewlines)
        guard trimmedAbout.count <= 200 else {
            error = model.t("persona.err.bad_about")
            return
        }
        saving = true
        error = nil
        Task {
            defer { saving = false }
            do {
                let saved: Persona
                switch mode {
                case .create:
                    saved = try await model.store.createPersona(name: trimmedName, about: trimmedAbout)
                case .edit(let existing):
                    saved = try await model.store.updatePersona(id: existing.id, name: trimmedName, about: trimmedAbout)
                }
                await model.refreshHome()
                onSaved(saved.id)
                dismiss()
            } catch {
                self.error = model.errorText(error)
            }
        }
    }
}
