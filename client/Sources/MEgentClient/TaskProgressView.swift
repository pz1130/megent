import MEgentCore
import SwiftUI

struct TaskControlActions {
    var actionInFlight = false
    var actionError: String? = nil
    var onResume: (() -> Void)? = nil
    var onStop: (() -> Void)? = nil
    var onUndo: (() -> Void)? = nil
    var onSummarizeSkill: (() async throws -> Void)? = nil
}

/// Native SwiftUI adaptation of Kokonut UI's AI Loading State (v2.0.0),
/// rendered inline in the chat stream alongside the agent's avatar.
struct TaskProgressView: View {
    @Environment(AppModel.self) private var model
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    let task: TaskDetail
    var actions: TaskControlActions = TaskControlActions()
    var collapseWhenDone = true

    @UIState private var isOpen: Bool
    @UIState private var wasCollapsed: Bool
    @UIState private var headerHovered = false
    @UIState private var timerSyncBase: Double
    @UIState private var timerSyncAt = Date.now
    @UIState private var stepStarts: [String: Date] = [:]
    @UIState private var stepDurations: [String: TimeInterval] = [:]

    private static let terminalStates: Set<String> = ["done", "failed", "cancelled"]
    private static let lineHeight: CGFloat = 24
    private static let visibleLines = 3

    init(task: TaskDetail, actions: TaskControlActions = TaskControlActions(), collapseWhenDone: Bool = true) {
        self.task = task
        self.actions = actions
        self.collapseWhenDone = collapseWhenDone
        let initialCollapsed = (task.state == "done") && collapseWhenDone
        self._isOpen = UIState(initialValue: !initialCollapsed)
        self._wasCollapsed = UIState(initialValue: initialCollapsed)
        self._timerSyncBase = UIState(initialValue: max(0, task.runSeconds ?? 0))
    }

    static func motion(_ seconds: Double) -> Animation {
        .timingCurve(0.23, 1, 0.32, 1, duration: seconds)
    }

    // MARK: - Derived State

    private var isRunning: Bool { task.state == "running" || task.state == "verifying" }
    private var isQueued: Bool { task.state == "queued" }
    private var isActive: Bool { isRunning || isQueued }
    private var isFailed: Bool { task.state == "failed" || task.state == "cancelled" }
    private var isDone: Bool { task.state == "done" }
    private var isTerminal: Bool { Self.terminalStates.contains(task.state) }
    private var shouldCollapse: Bool { isDone && collapseWhenDone }
    private var displayStateText: String {
        if task.state == "running" { return model.t("chat.working") }
        return task.stateText.isEmpty ? model.t("task.progress.getting_ready") : task.stateText
    }

    private var toolLines: [StepLogLine] {
        let lastIndex = task.steps.count - 1
        return task.steps.enumerated().map { index, record in
            let isLatestPending = isActive && index == lastIndex && (record.outcome == "pending" || record.outcome == "running")
            let status: ToolOutcomeStatus = isLatestPending ? .running : ToolOutcomeStatus(outcome: record.outcome)
            return StepLogLine(
                id: "tool-\(record.id)",
                number: "#\(record.id)",
                text: record.tool,
                status: status,
                label: model.t("task.page.outcome.\(record.outcome)")
            )
        }
    }

    private var steps: [AgentStep] {
        let planSteps = task.plan?.steps ?? []
        if !planSteps.isEmpty {
            let firstUndone = planSteps.firstIndex { !$0.done }
            var list: [AgentStep] = planSteps.enumerated().map { index, step in
                let status: AgentStepStatus
                if step.done {
                    status = .done
                } else if index == firstUndone {
                    if isActive { status = .running }
                    else if isFailed { status = .error }
                    else { status = .pending }
                } else {
                    status = .pending
                }
                return AgentStep(
                    id: "plan-\(index)-\(step.text)",
                    label: step.text,
                    status: status,
                    detail: status == .running ? toolLines : []
                )
            }
            if isActive && firstUndone == nil {
                list.append(AgentStep(id: "state-active", label: displayStateText, status: .running, detail: toolLines))
            } else if isFailed && firstUndone == nil {
                list.append(AgentStep(id: "state-failed", label: displayStateText, status: .error, detail: []))
            }
            return list
        }

        let fallbackStatus: AgentStepStatus = {
            if isActive { return .running }
            if isDone { return .done }
            if isFailed { return .error }
            return .pending
        }()
        return [
            AgentStep(
                id: "single-\(task.taskId)",
                label: displayStateText,
                status: fallbackStatus,
                detail: isActive ? toolLines : []
            )
        ]
    }

    private var stepStatusSignature: [String] {
        steps.map { "\($0.id):\($0.status.rawValue)" }
    }

    private var stepCountSummary: String? {
        let planCount = task.plan?.steps.count ?? 0
        if planCount > 0 {
            return planCount == 1
                ? model.t("task.progress.step_count_one")
                : String(format: model.t("task.progress.step_count"), planCount)
        }
        let toolCount = task.steps.count
        if toolCount > 0 {
            return toolCount == 1
                ? model.t("task.progress.tool_count_one")
                : String(format: model.t("task.progress.tool_count"), toolCount)
        }
        return nil
    }

    private var configTags: [String] {
        task.mode == "fast" ? [model.t("task.page.fast")] : []
    }

    private var hasActions: Bool {
        (isDone && actions.onSummarizeSkill != nil && hasProcessDetails)
            || (task.state == "paused" && actions.onResume != nil)
            || (task.canUndo && actions.onUndo != nil)
    }

    private var hasPlan: Bool { !(task.plan?.steps ?? []).isEmpty }

    private var hasProcessDetails: Bool {
        hasPlan || !task.steps.isEmpty || !task.installs.isEmpty
    }

    private var hasExpandableDetails: Bool {
        if hasPlan { return true }
        if !task.steps.isEmpty || !task.installs.isEmpty { return true }
        if !configTags.isEmpty || hasActions { return true }
        return false
    }

    // MARK: - Body

    var body: some View {
        let currentSteps = steps
        let runningStep = currentSteps.first { $0.status == .running }
        let failedStep = currentSteps.first { $0.status == .error }
        let allDone = isDone || (!currentSteps.isEmpty && currentSteps.allSatisfy { $0.status == .done })
        let expanded = isOpen && hasExpandableDetails

        VStack(alignment: .leading, spacing: 0) {
            if isRunning {
                TimelineView(.periodic(from: .now, by: 0.5)) { timeline in
                    let elapsed = displayedSeconds(at: timeline.date)
                    headerRow(
                        title: headerTitle(running: runningStep, failed: failedStep, allDone: allDone, seconds: elapsed),
                        elapsed: elapsed,
                        allDone: allDone,
                        failed: failedStep != nil,
                        expanded: expanded
                    )
                }
            } else {
                let elapsed = displayedSeconds(at: Date.now)
                headerRow(
                    title: headerTitle(running: runningStep, failed: failedStep, allDone: allDone, seconds: elapsed),
                    elapsed: elapsed,
                    allDone: allDone,
                    failed: failedStep != nil,
                    expanded: expanded
                )
            }

            if expanded {
                VStack(alignment: .leading, spacing: 0) {
                    if hasPlan {
                        VStack(alignment: .leading, spacing: 0) {
                            ForEach(Array(currentSteps.enumerated()), id: \.element.id) { index, step in
                                StepRow(
                                    step: step,
                                    duration: stepDurations[step.id],
                                    isLast: index == currentSteps.count - 1,
                                    reduceMotion: reduceMotion
                                )
                            }
                        }
                    } else if isActive && !toolLines.isEmpty {
                        StepLog(lines: toolLines, reduceMotion: reduceMotion)
                            .padding(.leading, 22)
                            .padding(.top, 6)
                    }

                    if !isActive && !task.steps.isEmpty {
                        completedToolSection
                            .padding(.top, hasPlan ? 10 : 6)
                    }

                    if !task.installs.isEmpty {
                        installsSection
                            .padding(.top, 10)
                    }

                    if !configTags.isEmpty || hasActions {
                        footerBar
                            .padding(.top, 10)
                    }
                }
                .padding(.top, hasPlan ? 4 : 2)
                .clipped()
                .transition(.opacity.combined(with: .scale(scale: 0.98, anchor: .top)))
            }

            if let actionError = actions.actionError {
                WorkspaceNotice(text: actionError)
                    .padding(.top, 8)
            }
        }
        .padding(.horizontal, expanded ? 13 : 11)
        .padding(.vertical, expanded ? 10 : (isActive ? 8 : 6))
        .frame(maxWidth: (hasExpandableDetails || isActive) ? 500 : nil, alignment: .leading)
        .background(
            (expanded || isActive) ? WorkspaceStyle.surface : WorkspaceStyle.surface.opacity(headerHovered && hasExpandableDetails ? 0.92 : 0.72),
            in: RoundedRectangle(cornerRadius: (expanded || isActive) ? 14 : 11, style: .continuous)
        )
        .overlay {
            RoundedRectangle(cornerRadius: (expanded || isActive) ? 14 : 11, style: .continuous)
                .strokeBorder(headerHovered && hasExpandableDetails && !expanded ? WorkspaceStyle.lineStrong : WorkspaceStyle.line, lineWidth: 0.75)
                .allowsHitTesting(false)
        }
        .shadow(color: (expanded || isActive) ? WorkspaceStyle.shadow : .clear, radius: (expanded || isActive) ? 6 : 0, x: 0, y: 2)
        .animation(reduceMotion ? nil : Self.motion(0.25), value: expanded)
        .onChange(of: shouldCollapse) { _, collapse in
            guard wasCollapsed != collapse else { return }
            wasCollapsed = collapse
            withAnimation(reduceMotion ? nil : Self.motion(0.25)) {
                isOpen = !collapse
            }
        }
        .onChange(of: task.taskId) { _, _ in
            wasCollapsed = shouldCollapse
            isOpen = !shouldCollapse
            timerSyncBase = max(0, task.runSeconds ?? 0)
            timerSyncAt = Date.now
            stepStarts = [:]
            stepDurations = [:]
        }
        .onChange(of: task.runSeconds) { _, newValue in
            guard let seconds = newValue, seconds.isFinite else { return }
            let clamped = max(0, seconds)
            if isRunning {
                let current = timerSyncBase + max(0, Date.now.timeIntervalSince(timerSyncAt))
                timerSyncBase = max(current, clamped)
            } else {
                timerSyncBase = clamped
            }
            timerSyncAt = Date.now
        }
        .onChange(of: isRunning) { _, running in
            if running {
                timerSyncBase = max(timerSyncBase, max(0, task.runSeconds ?? 0))
                timerSyncAt = Date.now
            } else if let seconds = task.runSeconds, seconds.isFinite {
                timerSyncBase = max(0, seconds)
                timerSyncAt = Date.now
            }
        }
        .onAppear {
            syncStepTimes(for: currentSteps, initialMount: true)
        }
        .onChange(of: stepStatusSignature) { _, _ in
            syncStepTimes(for: steps, initialMount: false)
        }
    }

    // MARK: - Header

    private func headerRow(title: String, elapsed: Int, allDone: Bool, failed: Bool, expanded: Bool) -> some View {
        let showHeaderStatusIcon = !expanded || !hasPlan
        let label = HStack(spacing: 8) {
            if showHeaderStatusIcon {
                if isActive {
                    StepSpinner(reduceMotion: reduceMotion)
                } else if failed {
                    StepErrorGlyph()
                } else if !allDone {
                    Circle()
                        .fill(WorkspaceStyle.statusMuted)
                        .frame(width: 6, height: 6)
                        .frame(width: 14, height: 14)
                }
            }

            Group {
                if !hasPlan && isActive && !reduceMotion {
                    TaskStepWave(label: title)
                } else {
                    Text(title)
                        .foregroundStyle(
                            failed
                                ? AnyShapeStyle(Color.red)
                                : (isActive ? AnyShapeStyle(Color.primary) : AnyShapeStyle(Color.primary.opacity(0.78)))
                        )
                }
            }
            .font(.system(size: 13, weight: .medium))
            .lineLimit(1)
            .truncationMode(.tail)

            if isActive && elapsed > 0 {
                Text(formatDuration(elapsed))
                    .font(.system(size: 12.5).monospacedDigit())
                    .foregroundStyle(.secondary)
                    .fixedSize()
            } else if !isActive && !allDone && elapsed > 0 {
                Text(formatDuration(elapsed))
                    .font(.system(size: 12.5).monospacedDigit())
                    .foregroundStyle(.secondary)
                    .fixedSize()
            }

            if let summary = stepCountSummary, !isActive {
                Text("· \(summary)")
                    .font(.system(size: 12.5))
                    .foregroundStyle(.secondary)
                    .fixedSize()
            }

            if hasExpandableDetails {
                Spacer(minLength: 4)

                Image(systemName: "chevron.down")
                    .font(.system(size: 10.5, weight: .semibold))
                    .foregroundStyle(headerHovered ? Color.primary.opacity(0.75) : Color.secondary.opacity(0.8))
                    .rotationEffect(.degrees(expanded ? 180 : 0))
                    .animation(reduceMotion ? nil : Self.motion(0.20), value: expanded)
            }
        }
        .contentShape(Rectangle())

        return Group {
            if hasExpandableDetails {
                Button {
                    withAnimation(reduceMotion ? nil : Self.motion(0.25)) {
                        isOpen.toggle()
                    }
                } label: {
                    label
                }
                .buttonStyle(.plain)
                .onHover { headerHovered = $0 }
                .accessibilityLabel(title)
                .accessibilityHint(model.t("task.page.details"))
            } else {
                label
                    .accessibilityLabel(title)
            }
        }
    }

    // MARK: - Expanded Supplementary Sections

    private var completedToolSection: some View {
        VStack(alignment: .leading, spacing: 5) {
            Divider().opacity(0.55)
            Text(model.t("task.page.steps"))
                .font(.system(size: 11, weight: .semibold))
                .foregroundStyle(.secondary)
                .padding(.top, 2)
                .accessibilityAddTraits(.isHeader)

            let scrollNeeded = task.steps.count > 6
            let list = VStack(alignment: .leading, spacing: 2) {
                ForEach(task.steps) { record in
                    let status = ToolOutcomeStatus(outcome: record.outcome)
                    let outcomeLabel = model.t("task.page.outcome.\(record.outcome)")
                    HStack(spacing: 8) {
                        Text("#\(record.id)")
                            .foregroundStyle(.tertiary)
                            .monospacedDigit()
                            .frame(minWidth: 32, alignment: .trailing)
                        Text(record.tool)
                            .foregroundStyle(.secondary)
                            .lineLimit(1)
                            .truncationMode(.tail)
                        Spacer(minLength: 6)
                        ToolOutcomeBox(status: status, label: outcomeLabel, reduceMotion: reduceMotion)
                    }
                    .font(.system(size: 11.5, design: .monospaced))
                    .frame(height: 22)
                    .opacity(status == .done || status == .pending ? 0.72 : 1)
                }
            }
            .textSelection(.enabled)

            if scrollNeeded {
                ScrollView {
                    list.frame(maxWidth: .infinity, alignment: .leading)
                }
                .frame(maxHeight: 140)
            } else {
                list
            }
        }
    }

    private var installsSection: some View {
        VStack(alignment: .leading, spacing: 5) {
            Divider().opacity(0.55)
            Text(model.t("task.page.installs"))
                .font(.system(size: 11, weight: .semibold))
                .foregroundStyle(.secondary)
                .padding(.top, 2)
                .accessibilityAddTraits(.isHeader)

            ForEach(Array(task.installs.enumerated()), id: \.offset) { _, install in
                Text([install.spec, install.source, install.reason].joined(separator: " · "))
                    .font(.system(size: 12))
                    .foregroundStyle(.secondary)
            }
            .textSelection(.enabled)
        }
    }

    private var footerBar: some View {
        VStack(alignment: .leading, spacing: 8) {
            Divider().opacity(0.55)
            ViewThatFits(in: .horizontal) {
                HStack(spacing: 8) {
                    if !configTags.isEmpty { configTagsRow }
                    Spacer(minLength: 4)
                    if hasActions { actionButtonsRow }
                }
                VStack(alignment: .leading, spacing: 6) {
                    if !configTags.isEmpty { configTagsRow }
                    if hasActions {
                        HStack {
                            Spacer(minLength: 0)
                            actionButtonsRow
                        }
                    }
                }
            }
        }
    }

    private var configTagsRow: some View {
        HStack(spacing: 4) {
            ForEach(configTags, id: \.self) { tag in
                Text(tag)
                    .font(.system(size: 11, weight: .medium))
                    .foregroundStyle(.secondary)
                    .padding(.horizontal, 7)
                    .padding(.vertical, 2.5)
                    .background(WorkspaceStyle.surfaceMuted, in: Capsule())
                    .lineLimit(1)
                    .fixedSize()
            }
        }
    }

    private var actionButtonsRow: some View {
        HStack(spacing: 6) {
            if isDone, let onSummarizeSkill = actions.onSummarizeSkill {
                Stage5Action(model.t("s5.summarize"), action: onSummarizeSkill)
                    .controlSize(.small)
                    .fixedSize()
            }
            if task.state == "paused", let onResume = actions.onResume {
                inlineActionButton(key: "task.page.resume", icon: "play", action: onResume)
            }
            if task.canUndo, let onUndo = actions.onUndo {
                inlineActionButton(key: "task.page.undo", icon: "arrow.uturn.backward", action: onUndo)
            }
        }
        .fixedSize()
    }

    private func inlineActionButton(key: String, icon: String, destructive: Bool = false, action: @escaping () -> Void) -> some View {
        Button(role: destructive ? .destructive : nil, action: action) {
            HStack(spacing: 4) {
                Image(systemName: icon)
                    .font(.system(size: 10, weight: .semibold))
                Text(model.t(key))
                    .font(.system(size: 11.5, weight: .medium))
            }
            .foregroundStyle(destructive ? Color.red : Color.primary)
            .padding(.horizontal, 9)
            .padding(.vertical, 4)
            .background(WorkspaceStyle.surfaceMuted, in: Capsule())
            .overlay {
                Capsule()
                    .strokeBorder(WorkspaceStyle.line, lineWidth: 0.5)
                    .allowsHitTesting(false)
            }
        }
        .buttonStyle(.plain)
        .disabled(actions.actionInFlight || !model.canSend)
    }

    // MARK: - Formatting & Timing Helpers

    private func displayedSeconds(at date: Date) -> Int {
        if isRunning {
            let live = timerSyncBase + max(0, date.timeIntervalSince(timerSyncAt))
            return Int(floor(max(task.runSeconds ?? 0, live)))
        }
        return Int(floor(max(0, task.runSeconds ?? 0)))
    }

    private func headerTitle(running: AgentStep?, failed: AgentStep?, allDone: Bool, seconds: Int) -> String {
        if let failed {
            if failed.label != displayStateText && !failed.label.isEmpty {
                return String(format: model.t("task.progress.stopped_at"), failed.label)
            }
            return displayStateText
        }
        if allDone {
            if seconds > 0 {
                return String(format: model.t("task.progress.worked_for"), formatDuration(seconds))
            }
            return displayStateText
        }
        if let running {
            return running.label
        }
        return displayStateText
    }

    private func formatDuration(_ seconds: Int) -> String {
        let clamped = max(0, seconds)
        if model.lang.hasPrefix("zh") {
            if clamped < 60 { return "\(clamped)秒" }
            return "\(clamped / 60)分\(String(format: "%02d", clamped % 60))秒"
        }
        if clamped < 60 { return "\(clamped)s" }
        return "\(clamped / 60)m \(String(format: "%02d", clamped % 60))s"
    }

    private func syncStepTimes(for currentSteps: [AgentStep], initialMount: Bool) {
        let now = Date.now
        for step in currentSteps {
            switch step.status {
            case .pending:
                stepStarts.removeValue(forKey: step.id)
                stepDurations.removeValue(forKey: step.id)
            case .running:
                if stepDurations[step.id] != nil {
                    stepDurations.removeValue(forKey: step.id)
                    stepStarts[step.id] = now
                } else if stepStarts[step.id] == nil {
                    stepStarts[step.id] = now
                }
            case .done, .error:
                if !initialMount, stepDurations[step.id] == nil, let started = stepStarts[step.id] {
                    stepDurations[step.id] = max(0.1, now.timeIntervalSince(started))
                }
            }
        }
    }
}

// MARK: - Step Models

private enum AgentStepStatus: String, Hashable {
    case pending, running, done, error

    var accessibilityKey: String {
        switch self {
        case .pending: "task.progress.pending"
        case .running: "task.page.outcome.running"
        case .done: "task.page.outcome.ok"
        case .error: "task.page.outcome.error"
        }
    }
}

private enum ToolOutcomeStatus: Hashable {
    case pending, running, done, failed

    init(outcome: String) {
        switch outcome {
        case "ok": self = .done
        case "running": self = .running
        case "pending": self = .pending
        case "error", "bad_args", "denied", "cancelled": self = .failed
        default: self = .pending
        }
    }
}

private struct StepLogLine: Identifiable, Equatable {
    let id: String
    let number: String
    let text: String
    let status: ToolOutcomeStatus
    let label: String
}

private struct AgentStep: Identifiable, Equatable {
    let id: String
    let label: String
    let status: AgentStepStatus
    let detail: [StepLogLine]
}

// MARK: - Step Row

private struct StepRow: View {
    @Environment(AppModel.self) private var model
    let step: AgentStep
    let duration: TimeInterval?
    let isLast: Bool
    let reduceMotion: Bool

    var body: some View {
        HStack(alignment: .top, spacing: 11) {
            StepIcon(status: step.status, reduceMotion: reduceMotion)
                .padding(.top, 1)
                .accessibilityHidden(true)

            VStack(alignment: .leading, spacing: 4) {
                HStack(alignment: .firstTextBaseline, spacing: 8) {
                    Group {
                        if step.status == .running && !reduceMotion {
                            TaskStepWave(label: step.label)
                        } else {
                            Text(step.label)
                                .foregroundStyle(labelColor)
                        }
                    }
                    .font(.system(size: 13))
                    .lineLimit(1)
                    .truncationMode(.tail)
                    .animation(reduceMotion ? nil : TaskProgressView.motion(0.20), value: step.status)
                    .accessibilityLabel(step.label)
                    .accessibilityValue(model.t(step.status.accessibilityKey))

                    Spacer(minLength: 4)

                    if let duration {
                        Text(Self.formatStepTime(duration))
                            .font(.system(size: 11.5).monospacedDigit())
                            .foregroundStyle(.tertiary)
                            .fixedSize()
                            .transition(.opacity)
                    }
                }

                if step.status == .running && !step.detail.isEmpty {
                    StepLog(lines: step.detail, reduceMotion: reduceMotion)
                        .padding(.top, 2)
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .padding(.top, 11)
        .padding(.bottom, isLast ? 2 : 0)
        .background(alignment: .topLeading) {
            if !isLast {
                GeometryReader { geometry in
                    // Rail connects consecutive step icons (16x16 centered at x = 7.5).
                    let railTop: CGFloat = 31
                    let railHeight = max(0, geometry.size.height - railTop + 9)
                    Rectangle()
                        .fill(WorkspaceStyle.lineStrong.opacity(0.75))
                        .overlay(alignment: .top) {
                            Rectangle()
                                .fill(WorkspaceStyle.statusMuted)
                                .scaleEffect(y: step.status == .done ? 1 : 0, anchor: .top)
                                .animation(reduceMotion ? nil : TaskProgressView.motion(0.50), value: step.status)
                        }
                        .frame(width: 1, height: railHeight)
                        .offset(x: 7.5, y: railTop)
                }
                .accessibilityHidden(true)
            }
        }
    }

    private var labelColor: Color {
        switch step.status {
        case .pending: return .secondary.opacity(0.72)
        case .running: return .primary
        case .done: return .secondary
        case .error: return .red
        }
    }

    private static func formatStepTime(_ seconds: TimeInterval) -> String {
        seconds < 10 ? String(format: "%.1fs", seconds) : "\(Int(round(seconds)))s"
    }
}

// MARK: - Step Icon (Blur + Opacity Crossfade)

private struct BlurFadeModifier: ViewModifier {
    let blur: CGFloat
    let opacity: Double

    func body(content: Content) -> some View {
        content
            .blur(radius: blur)
            .opacity(opacity)
    }
}

private extension AnyTransition {
    static var blurFade: AnyTransition {
        .modifier(
            active: BlurFadeModifier(blur: 2, opacity: 0),
            identity: BlurFadeModifier(blur: 0, opacity: 1)
        )
    }
}

private struct StepIcon: View {
    let status: AgentStepStatus
    let reduceMotion: Bool

    var body: some View {
        ZStack {
            Group {
                switch status {
                case .pending:
                    Circle()
                        .fill(WorkspaceStyle.statusMuted.opacity(0.55))
                        .frame(width: 6, height: 6)
                case .running:
                    StepSpinner(reduceMotion: reduceMotion)
                case .done:
                    StepCheck(reduceMotion: reduceMotion)
                case .error:
                    StepErrorGlyph()
                }
            }
            .id(status)
            .transition(reduceMotion ? .opacity : .blurFade)
        }
        .frame(width: 16, height: 16)
        .animation(reduceMotion ? nil : TaskProgressView.motion(0.18), value: status)
    }
}

private struct StepSpinner: View {
    let reduceMotion: Bool
    @UIState private var start = Date.now

    var body: some View {
        TimelineView(.animation(minimumInterval: 1.0 / 30, paused: reduceMotion || !AppVisibility.shared.visible)) { frame in
            let seconds = max(0, frame.date.timeIntervalSince(start))
            let angle = reduceMotion ? 0 : seconds.truncatingRemainder(dividingBy: 0.8) / 0.8 * 360
            Circle()
                .stroke(WorkspaceStyle.lineStrong, lineWidth: 1.5)
                .overlay {
                    Circle()
                        .trim(from: 0, to: 0.25)
                        .stroke(WorkspaceStyle.ink, style: StrokeStyle(lineWidth: 1.5, lineCap: .round))
                        .rotationEffect(.degrees(angle - 90))
                }
        }
        .frame(width: 13.5, height: 13.5)
    }
}

private struct StepCheck: View {
    let reduceMotion: Bool
    @UIState private var drawn = false

    var body: some View {
        Path { path in
            path.move(to: CGPoint(x: 2.5, y: 7.5))
            path.addLine(to: CGPoint(x: 5.5, y: 10.5))
            path.addLine(to: CGPoint(x: 11.5, y: 3.5))
        }
        .trim(from: 0, to: drawn || reduceMotion ? 1 : 0)
        .stroke(WorkspaceStyle.inkSecondary, style: StrokeStyle(lineWidth: 1.75, lineCap: .round, lineJoin: .round))
        .frame(width: 14, height: 14)
        .task {
            if reduceMotion {
                drawn = true
            } else {
                withAnimation(TaskProgressView.motion(0.30).delay(0.05)) {
                    drawn = true
                }
            }
        }
    }
}

private struct StepErrorGlyph: View {
    var body: some View {
        Path { path in
            path.move(to: CGPoint(x: 3.5, y: 3.5))
            path.addLine(to: CGPoint(x: 10.5, y: 10.5))
            path.move(to: CGPoint(x: 10.5, y: 3.5))
            path.addLine(to: CGPoint(x: 3.5, y: 10.5))
        }
        .stroke(Color.red, style: StrokeStyle(lineWidth: 1.75, lineCap: .round))
        .frame(width: 14, height: 14)
    }
}

// MARK: - Scrolling Masked Step Log

private struct StepLog: View {
    let lines: [StepLogLine]
    let reduceMotion: Bool

    private static let lineHeight: CGFloat = 24
    private static let visibleLines = 3

    var body: some View {
        let count = lines.count
        let visibleCount = min(count, Self.visibleLines)
        let offset = max(0, count - Self.visibleLines)
        let containerHeight = CGFloat(visibleCount) * Self.lineHeight

        ZStack(alignment: .topLeading) {
            VStack(alignment: .leading, spacing: 0) {
                ForEach(lines) { line in
                    StepLogRow(line: line, height: Self.lineHeight, reduceMotion: reduceMotion)
                }
            }
            .offset(y: -CGFloat(offset) * Self.lineHeight)
            .animation(reduceMotion ? nil : TaskProgressView.motion(0.30), value: offset)
        }
        .frame(height: containerHeight, alignment: .top)
        .frame(maxWidth: .infinity, alignment: .leading)
        .clipped()
        .mask {
            if count > Self.visibleLines - 1 {
                LinearGradient(
                    stops: [
                        .init(color: .black.opacity(0.25), location: 0),
                        .init(color: .black, location: 0.70),
                        .init(color: .black, location: 1.0),
                    ],
                    startPoint: .top,
                    endPoint: .bottom
                )
            } else {
                Color.black
            }
        }
        .animation(reduceMotion ? nil : TaskProgressView.motion(0.24), value: containerHeight)
        .accessibilityHidden(true)
    }
}

private struct StepLogRow: View {
    let line: StepLogLine
    let height: CGFloat
    let reduceMotion: Bool
    @UIState private var appeared = false

    var body: some View {
        let isDone = line.status == .done
        HStack(spacing: 8) {
            Text(line.number)
                .foregroundStyle(.tertiary)
                .monospacedDigit()
                .frame(minWidth: 28, alignment: .trailing)
            Text(line.text)
                .foregroundStyle(.secondary)
                .lineLimit(1)
                .truncationMode(.tail)
            Spacer(minLength: 6)
            ToolOutcomeBox(status: line.status, label: line.label, reduceMotion: reduceMotion)
        }
        .font(.system(size: 11.5, design: .monospaced))
        .frame(height: height)
        .opacity((appeared || reduceMotion) ? (isDone ? 0.72 : 1) : 0)
        .offset(y: isDone && !reduceMotion ? 1 : 0)
        .animation(reduceMotion ? nil : .spring(duration: 0.25, bounce: 0.1), value: line.status)
        .overlay(alignment: .bottom) {
            if line.status == .running && !reduceMotion {
                ToolRunningUnderline()
            }
        }
        .onAppear {
            if reduceMotion {
                appeared = true
            } else {
                withAnimation(TaskProgressView.motion(0.20)) {
                    appeared = true
                }
            }
        }
    }
}

// MARK: - SmoothUI-style Tool Outcome Symbol & Travelling Underline

/// Native SwiftUI adaptation of SmoothUI's AI Task List status box (14×14 rounded square,
/// self-drawing emerald check on success, coral X on failure, neutral box while running/pending).
private struct ToolOutcomeBox: View {
    let status: ToolOutcomeStatus
    let label: String
    let reduceMotion: Bool
    @UIState private var drawn = false

    // oklch(72% 0.17 150) & oklch(63% 0.21 25) approximations in sRGB
    private static let successColor = Color(red: 0.251, green: 0.776, blue: 0.451)
    private static let dangerColor = Color(red: 0.902, green: 0.298, blue: 0.235)

    private var strokeColor: Color {
        switch status {
        case .done: return Self.successColor
        case .failed: return Self.dangerColor
        case .running, .pending: return .secondary
        }
    }

    private var fillColor: Color {
        status == .done ? Self.successColor.opacity(0.12) : .clear
    }

    var body: some View {
        ZStack {
            RoundedRectangle(cornerRadius: 3.5, style: .continuous)
                .fill(fillColor)
                .overlay {
                    RoundedRectangle(cornerRadius: 3.5, style: .continuous)
                        .strokeBorder(strokeColor, lineWidth: 1.4)
                }
                .frame(width: 12, height: 12)
                .animation(reduceMotion ? nil : .easeOut(duration: 0.20), value: status)

            if status == .done {
                Path { path in
                    path.move(to: CGPoint(x: 3.5, y: 7.5))
                    path.addLine(to: CGPoint(x: 6.0, y: 10.0))
                    path.addLine(to: CGPoint(x: 10.5, y: 4.5))
                }
                .trim(from: 0, to: drawn || reduceMotion ? 1 : 0)
                .stroke(
                    Self.successColor,
                    style: StrokeStyle(lineWidth: 1.8, lineCap: .round, lineJoin: .round)
                )
                .frame(width: 14, height: 14)
            } else if status == .failed {
                Path { path in
                    path.move(to: CGPoint(x: 5.0, y: 5.0))
                    path.addLine(to: CGPoint(x: 9.0, y: 9.0))
                    path.move(to: CGPoint(x: 9.0, y: 5.0))
                    path.addLine(to: CGPoint(x: 5.0, y: 9.0))
                }
                .trim(from: 0, to: drawn || reduceMotion ? 1 : 0)
                .stroke(
                    Self.dangerColor,
                    style: StrokeStyle(lineWidth: 1.8, lineCap: .round)
                )
                .frame(width: 14, height: 14)
            }
        }
        .frame(width: 14, height: 14)
        .help(label)
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(label)
        .task(id: status) {
            guard status == .done || status == .failed else {
                drawn = false
                return
            }
            if reduceMotion {
                drawn = true
            } else {
                drawn = false
                await Task.yield()
                withAnimation(TaskProgressView.motion(0.20)) {
                    drawn = true
                }
            }
        }
    }
}

/// Travelling shimmer underline shown beneath an actively running tool row (1.4s ease-in-out).
private struct ToolRunningUnderline: View {
    @UIState private var start = Date.now
    private static let cycle: TimeInterval = 1.4

    var body: some View {
        TimelineView(.animation(minimumInterval: 1.0 / 30, paused: !AppVisibility.shared.visible)) { frame in
            let t = frame.date.timeIntervalSince(start).truncatingRemainder(dividingBy: Self.cycle) / Self.cycle
            // Smooth ease-in-out approximating cubic-bezier(0.645, 0.045, 0.355, 1)
            let eased = t < 0.5 ? 2 * t * t : 1 - pow(-2 * t + 2, 2) / 2
            GeometryReader { geo in
                let width = geo.size.width
                let highlightWidth = width * 0.5
                LinearGradient(
                    stops: [
                        .init(color: .clear, location: 0),
                        .init(color: WorkspaceStyle.ink.opacity(0.5), location: 0.5),
                        .init(color: .clear, location: 1),
                    ],
                    startPoint: .leading,
                    endPoint: .trailing
                )
                .frame(width: highlightWidth, height: 1)
                .offset(x: -highlightWidth + CGFloat(eased) * (width + highlightWidth))
            }
        }
        .frame(height: 1)
        .clipped()
        .allowsHitTesting(false)
        .accessibilityHidden(true)
    }
}

/// Lightweight Kokonut-style processing card shown while a message is being sent/routed
/// before a TaskDetail snapshot arrives, ensuring a seamless transition into TaskProgressView.
struct TaskPendingCard: View {
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    let label: String

    var body: some View {
        HStack(spacing: 9) {
            StepSpinner(reduceMotion: reduceMotion)
            Group {
                if reduceMotion {
                    Text(label).foregroundStyle(.primary)
                } else {
                    TaskStepWave(label: label)
                }
            }
            .font(.system(size: 13, weight: .medium))
            .lineLimit(1)
            Spacer(minLength: 4)
        }
        .padding(.horizontal, 13)
        .padding(.vertical, 9)
        .frame(maxWidth: 500, alignment: .leading)
        .background(WorkspaceStyle.surface, in: RoundedRectangle(cornerRadius: 14, style: .continuous))
        .overlay {
            RoundedRectangle(cornerRadius: 14, style: .continuous)
                .strokeBorder(WorkspaceStyle.line, lineWidth: 0.75)
                .allowsHitTesting(false)
        }
        .shadow(color: WorkspaceStyle.shadow, radius: 6, x: 0, y: 2)
    }
}

// MARK: - Brightness Wave Text

private struct TaskStepWave: View {
    let label: String
    @UIState private var start = Date.now

    var body: some View {
        TimelineView(.animation(minimumInterval: 1.0 / 30, paused: !AppVisibility.shared.visible)) { frame in
            let elapsed = max(0, frame.date.timeIntervalSince(start))
            let animated = label.prefix(160).enumerated().reduce(into: AttributedString()) { text, item in
                let age = max(0, elapsed - Double(item.offset) * 0.05)
                let phase = age.truncatingRemainder(dividingBy: 1.6) / 1.6
                var letter = AttributedString(String(item.element))
                // Matches @keyframes kokonut-ai-wave { 50% { opacity: 0.3; } }
                letter.foregroundColor = WorkspaceStyle.ink.opacity(0.65 + 0.35 * cos(phase * 2 * .pi))
                text += letter
            }
            Text(animated + AttributedString(label.dropFirst(160)))
        }
    }
}
