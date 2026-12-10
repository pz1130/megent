import pytest
from megent.i18n import available_langs, load_catalog, t, set_default_lang, MissingString

APPENDIX_F_KEYS = {
    "stop.one_confirmed", "stop.requested", "stop.confirmed", "stop.incomplete", "stop.still_cleaning", "health.stop_incomplete", "health.old_procs",
    "card.resolved_in.client", "card.resolved_in.feishu",
    "card.already_handled", "card.test.prompt", "card.test.option_a", "card.test.option_b",
    "menu.not_yet", "reply.late_note", "task.failed", "task.reason.interrupted", "task.reason.internal_error", "health.ok", "health.check_failed", "health.keychain_locked",
    "health.feishu_down", "health.outbox_failing", "health.model_failing",
    "health.container_unavailable", "health.image_missing", "health.sqlite_too_old",
    "health.disk_low", "health.models_unset", "health.key_missing", "health.provider_missing", "tool.not_open",
    "tool.bad_args", "tool.sandbox_unavailable", "tool.truncated", "binding.started",
    "binding.is_this_you", "binding.yes", "binding.no", "binding.done",
    "task.status.queued", "task.status.running", "task.status.waiting_answer",
    "task.status.waiting_approval", "task.status.paused", "task.status.verifying",
    "task.status.done", "task.status.failed", "task.status.cancelled",
}

def test_both_catalogs_have_exactly_appendix_f_keys():
    expected = (APPENDIX_F_KEYS | set(STAGE1_KEYS) | set(MAP_KEYS)
                | set(STAGE2_KEYS) | set(PROMPT_KEYS) | set(STAGE25_KEYS)
                | set(STAGE3_KEYS) | set(STAGE4_KEYS) | set(STAGE5_KEYS))
    for lang in available_langs():
        assert set(load_catalog(lang)) == expected

def test_default_is_zh_and_formats():
    set_default_lang("zh-Hans")
    assert t("stop.confirmed", count=2) == "已全部停下：2 个任务，沙箱和进程都已结束。"
    assert t("stop.confirmed", lang="en", count=2).startswith("All stopped: 2 task(s)")

def test_switch_default_lang():
    set_default_lang("en")
    try:
        assert t("health.ok") == "All good"
    finally:
        set_default_lang("zh-Hans")

def test_missing_key_raises():
    with pytest.raises(MissingString):
        t("no.such.key")

def test_unknown_lang_rejected():
    with pytest.raises(ValueError):
        set_default_lang("fr")


import json, re, string
from importlib.resources import files

STAGE1_KEYS = [
    "health.quarantine", "profile.changed", "copyme.file_held_out", "exam.blind_date",
    "drawer.personal", "drawer.both", "drawer.assumed", "drawer.moved",
    "memory.remembered", "memory.undo", "memory.undone", "memory.noted_count", "memory.noted_header",
    "memory.item_line", "memory.permission_hint", "memory.forget_prompt", "memory.forget_record_only",
    "memory.forget_with_source", "memory.forgot", "memory.scrubbed", "memory.no_such_item", "memory.moved",
    "memory.fixed", "memory.disabled",
    "copyme.started", "copyme.banner", "copyme.summary_header", "copyme.summary_fix_hint",
    "copyme.nothing_learned", "copyme.no_more", "copyme.file_learned", "copyme.ended",
    "sketch.changed", "sketch.added", "sketch.removed",
    "import.inventory_ready", "import.trial_started", "import.trial_done", "import.card_trial", "import.run_all",
    "import.adjust", "import.cost_paused", "import.continue", "import.stop", "import.summary_header",
    "import.summary_block", "import.summary_thin", "import.summary_conflicts", "import.summary_secrets",
    "import.card_summary", "import.draft", "import.read_more", "import.read_more_hint", "import.draft_sent",
    "import.card_done_reading", "import.done_reading", "import.failed", "import.cancelled", "material.relearn_paused",
    "import.state.inventoried", "import.state.parsing", "import.state.trial", "import.state.trial_done", "import.state.full",
    "import.state.paused_cost", "import.state.summary", "import.state.drafting", "import.state.reviewing",
    "import.unselected.health", "import.unselected.finance", "import.unselected.optional",
    "import.part.docs", "import.part.code", "import.part.ai_memory", "import.part.downloads",
    "cost.money", "cost.tokens_only",
    "profile.title_draft", "profile.title", "profile.generated_at", "profile.sketch", "profile.sketch_preview",
    "profile.chapter", "profile.evidence", "profile.guess", "profile.disputed", "profile.empty",
    "profile.none_empty", "profile.more",
    "profile.drawer", "profile.source_chat", "profile.source_material", "profile.list_sep",  # Task 22
    "review.file_applied", "review.closed",
    "exam.blind_prompt", "exam.pick_a", "exam.pick_b", "exam.cant_tell", "exam.tell_ask",
    "exam.baseline_done", "exam.worse",
    "lang.name", "lang.switched", "format.date", "format.datetime", "format.group", "format.decimal",
    "cmd.lang_names", "cmd.switch_language", "cmd.skip", "cmd.later", "cmd.end", "cmd.noted_which", "cmd.undo",
    "cmd.forget", "cmd.wrong", "cmd.item_drawer", "cmd.task_drawer", "cmd.drawer_words", "cmd.overview",
    "cmd.done_reading", "cmd.copy_me", "cmd.profile", "cmd.upgrade", "cmd.keep",
]
BLOCKS = {"identity": ["name", "org", "study", "family"],
          "people": ["boss", "colleagues", "vendors", "audit", "family", "friends"],
          "projects": ["goal", "status", "deadline", "next", "waiting"],
          "expertise": ["fields", "depth", "standards"],
          "working": ["start", "tools", "acceptance", "files"],
          "speaking": ["words", "never", "zh", "en", "audience", "refuse", "pushed"],
          "deciding": ["priority", "pace", "challenged", "tradeoff", "redlines"],
          "life": ["routine", "prefs", "family", "hobbies"],
          "collab": ["reporting", "when", "dislikes", "never"]}
MAP_KEYS = [f"map.{b}" for b in BLOCKS] + [f"sub.{b}.{s}" for b, subs in BLOCKS.items() for s in subs]

STAGE2_KEYS = [
    "question.stuck.separator", "question.stuck.no_plan", "question.stuck.advice.same_failure",
    "question.stuck.advice.bad_args", "question.stuck.advice.no_progress", "question.stuck.outcome.ok",
    "question.stuck.outcome.error", "question.stuck.outcome.bad_args", "question.stuck.outcome.pending",
    "cmd.pause", "cmd.continue", "cmd.stop_one", "cmd.new_task", "cmd.other_task", "cmd.what_doing",
    "cmd.undo_changes", "cmd.redo_changes", "cmd.notes", "cmd.note_wrong", "cmd.note_delete",
    "cmd.referenced", "cmd.skip_habit", "cmd.pause_habit", "cmd.schedule_cue", "cmd.schedules",
    "cmd.schedule_pause", "cmd.schedule_resume", "cmd.schedule_delete", "cmd.schedule_edit", "cmd.catch_up",
    "cmd.switch", "cmd.no_switch", "task.prefix", "task.reason.no_delivery", "task.reason.fast_no_answer", "task.reason.stuck",
    "task.paused.user", "task.paused.all", "task.continued", "task.continue_blocked_all",
    "task.continued.all", "task.nothing_paused", "task.which", "task.not_found", "task.option_new",
    "task.moved_to_new", "task.already_new", "task.already_moved", "route.ack", "route.which_card",
    "task.system_paused.budget", "task.system_paused.cap", "task.system_paused.cap_kept", "task.system_paused.model",
    "task.system_paused.config", "task.can_continue", "hint.what.budget", "hint.what.model",
    "hint.what.config", "cmd.continue_last", "task.still_exhausted", "cap.cost", "cap.minutes",
    "cap.tool_calls", "budget.warn", "budget.unset", "budget.line", "budget.estimated",
    "budget.currency_locked", "plan.title", "progress.title", "progress.replanned", "progress.next",
    "progress.spent", "progress.installed", "question.card", "question.recommend", "question.blocking",
    "question.free_text", "question.answered", "question.stuck", "question.stuck.option_continue",
    "question.stuck.option_pause", "deliver.verified", "deliver.unverified", "deliver.not_done",
    "deliver.moved", "deliver.noted", "deliver.referenced", "deliver.notes_written", "deliver.late_words",
    "referenced.kind.memory", "referenced.kind.habit", "referenced.kind.note",  # Task 19："参考了哪些"每行的 [类]
    "deliver.skipped_runs", "deliver.prompt_upgraded", "deliver.lookup_first", "notes.title", "notes.empty",
    "notes.void_suffix",
    "notes.voided", "notes.deleted", "undo.done", "undo.redone", "undo.running", "undo.finishing",
    "undo.nothing", "install.reported", "mail.request_noted", "habit.card", "habit.revise_card",
    "habit.option.accept", "habit.option.edit", "habit.option.reject", "habit.option.never", "habit.option.back",
    "habit.edit_prompt", "habit.list_title", "habit.skipped", "habit.paused", "cmd.habits",
    "cmd.habit_learning_pause", "cmd.habit_learning_resume", "cmd.habits_clear", "habit.learning_paused",
    "habit.learning_resumed", "habit.clear_confirm", "habit.cleared", "habit.option.clear",
    "habit.option.keep", "habit.edit_card", "habit.list_empty", "habit.list_line", "task_type.email",
    "task_type.message", "task_type.document", "task_type.other", "aspect.format", "aspect.length",
    "aspect.tone", "aspect.wording", "aspect.language", "aspect.content", "schedule.card",
    "schedule.card_reminder", "schedule.option.confirm", "schedule.option.cancel", "schedule.created",
    "schedule.list_title", "schedule.list_empty", "schedule.missed", "schedule.still_running",
    "schedule.reminder", "schedule.paused", "schedule.resumed", "schedule.resume_expired", "schedule.expired",
    "schedule.edit_unclear", "schedule.deleted", "schedule.edited", "schedule.edited_paused",
    "schedule.edit_stale", "schedule.catch_up_gone", "schedule.when.once", "schedule.when.daily",
    "schedule.when.weekdays", "schedule.when.weekly", "schedule.when.monthly", "weekday.0", "weekday.1",
    "weekday.2", "weekday.3", "weekday.4", "weekday.5", "weekday.6", "status.title", "status.line",
    "status.idle", "status.no_plan", "status.all_done", "home.waiting.answer", "home.waiting.card", "home.waiting.paused", "home.waiting.system",
    "eval.worse", "eval.what.prompt", "eval.what.background_model", "eval.switch_ready", "eval.switched",
    "eval.kept", "eval.bg_too_few", "eval.superseded", "eval.estimate", "eval.option.run", "eval.option.skip",
    "eval.bg_format", "eval.bg_pairs", "eval.bg_template", "eval.bg_worse",
    "eval.upgraded", "eval.not_upgraded",
    "eval.estimate_twice", "eval.option.retry", "eval.paused_overrun", "eval.paused_failed",  # Task 27 修复：基线卡
    "deliver.background_switched", "pause.short.budget_exhausted", "pause.short.cap",
    "pause.short.model_failing", "pause.short.config_missing", "health.budget_unset", "health.mail_failing",
    "habit.audience.all", "habit.audience.category", "habit.audience.recipient",
    "habit.no_counter", "habit.accepted_source", "habit.last_unused",
    "habit.list_paused", "schedule.weekday_separator", "schedule.time_separator",
    "schedule.missed_item", "schedule.list_line", "schedule.edited_source",
    "eval.comparison", "deliver.prompt_manually_upgraded",
    "tool.parked",
]

def _cat(lang):
    return json.loads(files("megent.i18n").joinpath(f"{lang}.json").read_text(encoding="utf-8"))

def _fields(template):
    return {f for _, f, _, _ in string.Formatter().parse(template) if f}

def test_stage1_keys_present_in_both():
    zh, en = _cat("zh-Hans"), _cat("en")
    for k in STAGE1_KEYS + MAP_KEYS + STAGE2_KEYS + PROMPT_KEYS + STAGE25_KEYS:
        assert k in zh and k in en, k

def test_stage1_placeholders_match():
    zh, en = _cat("zh-Hans"), _cat("en")
    for k in STAGE1_KEYS + MAP_KEYS + STAGE2_KEYS + PROMPT_KEYS + STAGE25_KEYS:
        if k.startswith(("cmd.", "format.")):
            continue
        assert _fields(zh[k]) == _fields(en[k]), k

def test_commands_compile_and_match_examples():
    zh, en = _cat("zh-Hans"), _cat("en")
    for cat in (zh, en):
        for k, v in cat.items():
            if k.startswith("cmd.") and k not in ("cmd.lang_names", "cmd.drawer_words"):
                re.compile(v, re.IGNORECASE)
    assert re.fullmatch(zh["cmd.wrong"], "第3.2条不对，应该是分点列", re.I).group("n") == "3.2"
    assert re.fullmatch(zh["cmd.wrong"], "2 不对", re.I).group("n") == "2"
    assert re.fullmatch(en["cmd.wrong"], "#2 is wrong: should be short", re.I).group("rest") == "should be short"
    assert re.fullmatch(zh["cmd.forget"], "忘掉第 4 条", re.I).group("n") == "4"
    assert re.fullmatch(zh["cmd.item_drawer"], "第2条归个人", re.I).group("drawer") == "个人"
    assert re.fullmatch(en["cmd.switch_language"], "switch the interface to English", re.I).group("lang") == "English"
    assert re.fullmatch(zh["cmd.switch_language"], "界面换成英文", re.I).group("lang") == "英文"


def test_stage2_commands_match_examples():
    zh, en = _cat("zh-Hans"), _cat("en")
    m = lambda cat, k, s: re.fullmatch(cat[k], s, re.I)
    assert m(zh, "cmd.pause", "暂停审计那个").group("name") == "审计"
    assert m(zh, "cmd.pause", "暂停").group("name") == ""
    assert m(zh, "cmd.continue", "继续").group("name") == ""
    assert m(zh, "cmd.continue", "继续审计那个，上限提到 50").group("cap") == "50"
    assert m(zh, "cmd.stop_one", "停审计那个").group("name") == "审计"
    assert m(zh, "cmd.what_doing", "在干嘛？")
    assert m(zh, "cmd.undo_changes", "撤回这次改动")
    assert m(zh, "cmd.note_wrong", "第3条笔记不对").group("n") == "3"
    assert m(zh, "cmd.schedule_cue", "每周一早上 8 点，把上周审计相关的邮件总结发我")
    assert m(zh, "cmd.schedule_cue", "明天下午3点提醒我交报告")
    assert not m(zh, "cmd.schedule_cue", "把这封邮件改短一点")
    assert m(zh, "cmd.schedule_cue", "3 分钟后提醒我：喝水")              # 阶段 2 验收 #17 的原话（2026-11-21 现场发现）
    assert m(zh, "cmd.schedule_cue", "半小时以后把日报发我")
    assert m(zh, "cmd.schedule_cue", "两个小时之后叫我开会")
    assert m(zh, "cmd.schedule_cue", "提醒我交报告")
    assert not m(zh, "cmd.schedule_cue", "这个脚本跑了 3 分钟，看看为什么这么慢")
    assert m(en, "cmd.schedule_cue", "in 5 minutes tell me to drink water")
    assert m(en, "cmd.schedule_cue", "every Monday at 8am summarise audit mail")
    assert m(zh, "cmd.schedule_edit", "改第2个定时任务：改成每周二").group("rest") == "改成每周二"
    assert m(en, "cmd.pause", "pause audit").group("name") == "audit"
    c = m(en, "cmd.continue", "continue audit, limit to 20")
    assert c.group("name") == "audit" and c.group("cap") == "20"
    assert m(zh, "cmd.switch", "换") and m(zh, "cmd.no_switch", "不换")

PROMPT_KEYS = ['prompt.group.task', 'prompt.group.bg', 'prompt.section.body', 'prompt.section.bg', 'prompt.state.same', 'prompt.state.testing', 'prompt.state.asking_cost', 'prompt.state.waiting_you', 'prompt.state.not_applied', 'prompt.state.failed', 'prompt.note.rollback', 'prompt.note.untested', 'prompt.note.no_exam_items', 'prompt.notice.incompatible', 'prompt.warn.sketch', 'prompt.warn.extract', 'prompts.conflict', 'prompt.item.task.system', 'prompt.desc.task.system', 'prompt.item.task.how_like_user.default', 'prompt.desc.task.how_like_user.default', 'prompt.item.task.how_like_user.lookup_first', 'prompt.desc.task.how_like_user.lookup_first', 'prompt.item.task.how_like_user.shared', 'prompt.desc.task.how_like_user.shared', 'prompt.item.bg.route', 'prompt.desc.bg.route', 'prompt.item.bg.extract', 'prompt.desc.bg.extract', 'prompt.item.bg.relate', 'prompt.desc.bg.relate', 'prompt.item.bg.said_vs_did', 'prompt.desc.bg.said_vs_did', 'prompt.item.bg.copyme_ask', 'prompt.desc.bg.copyme_ask', 'prompt.item.bg.sketch', 'prompt.desc.bg.sketch', 'prompt.item.bg.chapter', 'prompt.desc.bg.chapter', 'prompt.item.bg.review', 'prompt.desc.bg.review', 'prompt.item.bg.overview', 'prompt.desc.bg.overview', 'prompt.item.bg.exam_write', 'prompt.desc.bg.exam_write', 'prompt.item.bg.exam_score', 'prompt.desc.bg.exam_score', 'prompt.item.bg.exam_judge', 'prompt.desc.bg.exam_judge', 'prompt.item.bg.exam_questions', 'prompt.desc.bg.exam_questions', 'prompt.item.bg.task_summary', 'prompt.desc.bg.task_summary', 'prompt.item.bg.task_profile', 'prompt.desc.bg.task_profile', 'prompt.item.bg.habit_observe', 'prompt.desc.bg.habit_observe', 'prompt.item.bg.habit_propose', 'prompt.desc.bg.habit_propose', 'prompt.item.bg.schedule_parse', 'prompt.desc.bg.schedule_parse', 'prompt.item.bg.schedule_edit', 'prompt.desc.bg.schedule_edit', 'prompt.item.bg.bg_judge', 'prompt.desc.bg.bg_judge', 'prompt.item.bg.tidy_conflict', 'prompt.desc.bg.tidy_conflict', 'prompt.item.bg.tidy_same_meaning', 'prompt.desc.bg.tidy_same_meaning', 'prompt.item.bg.reflect', 'prompt.desc.bg.reflect', 'prompt.item.bg.skill_intro', 'prompt.desc.bg.skill_intro', 'prompt.item.bg.skill_export', 'prompt.desc.bg.skill_export', 'prompt.item.bg.skill_privacy', 'prompt.desc.bg.skill_privacy', 'prompt.item.bg.plugin_intro', 'prompt.desc.bg.plugin_intro', 'prompt.note.retired']

STAGE25_KEYS = [
    "drawer.work",
    "health.sandbox_exec_missing",
    "health.sandbox_exec_broken",
    "health.folder_unreadable",
    "health.procs_unclean",
    "health.ripgrep_missing",
    "folders.err.not_dir",
    "folders.err.forbidden",
    "folders.err.too_broad",
    "folders.err.nested_drawers",
    "folders.err.too_many",
    "import.folders_err.too_many", "import.folders_err.nested",
    "task.folders_note",
    "task.folders_changed",
    "task.workdir_note",
    "task.workdir_moved",
    "folders.access.read",
    "folders.access.write",
]

STAGE3_KEYS = [
    "approval.card.send",
    "approval.card.cc",
    "approval.card.attachments",
    "approval.card.commitments",
    "approval.card.truncated",
    "approval.card.letgo",
    "approval.card.trash",
    "approval.card.trash_item",
    "approval.card.connector",
    "approval.option.send",
    "approval.option.edit",
    "approval.option.decline",
    "approval.option.trash",
    "approval.option.keep",
    "approval.option.run",
    "approval.edit_hint",
    "approval.self_done",
    "approval.expired",
    "approval.void",
    "approval.held_paused",
    "mail.trash_unknown",
    "mail.sent_ok",
    "mail.sent_unknown",
    "mail.sent_failed",
    "mail.sent_partial",
    "mail.trash_done",
    "mail.trash_partial",
    "connector.call_done",
    "connector.call_failed",
    "connector.card.installed",
    "connector.card.needs_secret",
    "connector.card.needs_nothing",
    "connector.card.functions_unknown",
    "connector.card.function_line",
    "connector.card.authorize",
    "connector.option.ok",
    "connector.option.accept",
    "connector.option.all_two",
    "connector.option.remove",
    "connector.removed",
    "connector.not_found",
    "connector.which",
    "letgo.card",
    "letgo.tier2_note",
    "letgo.option.accept",
    "letgo.option.later",
    "letgo.option.never",
    "letgo.revoked",
    "letgo.none",
    "ledger.week_title",
    "ledger.line",
    "ledger.empty",
    "ledger.what.mail_send",
    "ledger.what.mail_trash",
    "ledger.what.connector_call",
    "ledger.what.file_write",
    "ledger.status.ok",
    "ledger.status.unknown",
    "ledger.status.failed",
    "ledger.status.self_done",
    "ledger.status.remedied",
    "weekly.summary_title",
    "weekly.tidy_line",
    "weekly.card",
    "weekly.card_still_doing",
    "weekly.card_schedule",
    "weekly.option.accept",
    "weekly.option.decline",
    "weekly.option.ended",
    "weekly.option.still",
    "weekly.stale",
    "weekly.accepted_source",
    "task.stopped_actions",
    "weekly.edit_hint",
    "weekly.tidy_detail_title",
    "weekly.tidy_detail_line",
    "weekly.tidy_nothing",
    "weekly.undone",
    "weekly.undo_stale",
    "cmd.ledger_week",
    "cmd.letgo_revoke",
    "cmd.connector_remove",
    "cmd.tidy_detail",
    "cmd.tidy_undo",
    "health.connector_tampered",
    "health.connector_runtime",
    "settings.weekly.title",
    "settings.connectors.title",
    "ledger.page.title",
    "letgo.page.title",
    "reason.changed",
    "reason.settings",
    "reason.expired",
    "reason.task_stopped",
    "reason.superseded",
    "reason.edit",
    "reason.declined",
    "reason.mailbox",
    "reason.connector_removed",
    "reason.connect",
    "reason.after_data",
    "reason.rejected",
    "approval.card.file",
    "file.write_done",
    "file.write_partial",
    "file.write_changed",
    "file.write_folder_gone",
    "file.undo_done",
    "file.undo_skipped",
    "file.undo_not_found",
    "cmd.undo_writeback",
]

STAGE4_KEYS = [
    "computer.no_windows",
    "computer.need_shot",
    "computer.outside_shot",
    "computer.panel_open",
    "computer.panel.open",
    "computer.panel.save",
    "computer.other_task",
    "computer.action_args",
    "computer.url_unknown",
    "computer.downloads_empty",
    "computer.download_permission",
    "computer.download_duplicates",
    "computer.download_too_large",
    "computer.press_item",
    "computer.press_approved",
    "computer.press_more",
    "computer.prepare_reason.unreadable_target",
    "computer.prepare_reason.default_button",
    "computer.prepare_reason.space",
    "computer.prepare_reason.delete",
    "computer.prepare_reason.browser_shortcut",
    "computer.prepare_reason.enter",
    "computer.prepare_reason.shortcut",
    "computer.prepare_reason.drag",
    "computer.target_changed",
    "computer.address_ambiguous",
    "computer.refresh_failed",
    "computer.disabled",
    "computer.helper_down",
    "computer.busy",
    "computer.in_takeover",
    "computer.waiting_card",
    "computer.no_vision",
    "computer.app_not_allowed",
    "computer.app_never",
    "computer.covered",
    "computer.not_focused",
    "computer.url_blocked",
    "computer.needs_prepare",
    "computer.payment_blocked",
    "computer.key_refused",
    "computer.type_not_field",
    "computer.type_newline",
    "computer.type_prefix",
    "computer.maybe_partial",
    "computer.handback_still_active",
    "computer.keeps_changing",
    "computer.too_many_elements",
    "computer.unclear_result",
    "computer.panel_use_tool",
    "computer.drag_out",
    "computer.no_panel",
    "computer.file_outside",
    "computer.saved",
    "computer.fetched",
    "computer.no_download",
    "computer.downloads",
    "computer.refused_pause",
    "computer.taken_over",
    "computer.human_seen",
    "computer.handed_back",
    "computer.use_handback",
    "computer.nothing_to_handback",
    "computer.takeover_expired",
    "computer.check_failed",
    "computer.option.takeover",
    "computer.marker",
    "computer.shot",
    "approval.card.computer_act",
    "approval.card.computer_upload",
    "deliver.computer_presses",
    "cmd.computer_takeover",
    "cmd.computer_handback",
    "reason.screen_changed",
    "reason.file_changed",
    "computer.approved_done",
    "computer.existing_action",
    "computer.prepared",
    "computer.recovered_unknown",
    "computer.unreadable",
    "computer.where",
    "computer.word.click",
    "computer.word.double_click",
    "computer.word.drag",
    "computer.word.key",
    "ledger.kind.computer_act",
    "ledger.kind.computer_upload",
]

STAGE5_KEYS = [
    "question.fast_card_wait",              # 极速模式：电脑操作卡还在等批
    "question.fast_card_wait.continue",
    "connector.status.off",
    "connector.status.awaiting_secret",
    "connector.status.awaiting_login",
    "connector.status.awaiting_tiers",
    "connector.status.ready",
    "connector.status.login_expired",
    "connector.status.error",
    "connector.by.user",
    "connector.by.agent",
    "connector.origin.registry",
    "connector.origin.pasted",
    "connector.origin.url",
    "connector.unofficial_warning",
    "connector.command_unmanaged",
    "connector.args_secret_hint",
    "connector.container_refused",
    "connector.windows_refused",
    "connector.embedded_secret_refused",
    "connector.login_opening",
    "connector.login_elsewhere",
    "connector.login_needs_client",
    "connector.login_expired_card",
    "connector.login_stale",
    "connector.login_done_page",
    "connector.card.remote_added",
    "connector.next.login",
    "connector.next.token",
    "connector.next.tiers",
    "connector.next.error",
    "connector.probe_failed",
    "reason.connector_off",
    "reason.function_off",
    "reason.tier_changed",
    "reason.relogin",
    "reason.not_ready",
    "approval.relogin",
    "skill.origin.file",
    "skill.origin.url",
    "skill.origin.export",
    "skill.tampered",
    "skill.preset_no_delete",
    "skill.drawer_fixed",
    "skill.drawer_clash",
    "skill.import_from_chat",
    "skill.import_failed",
    "skill.scripts_permissions",
    "skill.scripts_no_folders",
    "skill.clash",
    "skill.export_not_done",
    "skill.export_copyme",
    "skill.export_started",
    "skill.export_ready",
    "skill.export_failed",
    "skill.draft_dropped",
    "skill.export_footer_hint",
    "skill.export_footer_used",
    "skill.hint_declined",
    "skill.not_found",
    "skill.generate_warnings",
    "cmd.skill_export",
    "cmd.skill_import",
    "cmd.skill_hint_decline",
]

STAGE4_KEYS += ["computer.app_inventory_unavailable", "computer.capture_unavailable", "computer.save_exists", "computer.helper_version"]

STAGE5_KEYS += ["health.skills_permissions", "health.skills_changed", "health.connector_oauth_missing", "prompt.item.bg.skill_export", "prompt.desc.bg.skill_export", "prompt.item.bg.skill_privacy", "prompt.desc.bg.skill_privacy", "prompt.item.bg.plugin_intro", "prompt.desc.bg.plugin_intro"]
STAGE5_KEYS += [
    "plugin.skip.hooks", "plugin.skip.bin", "plugin.skip.ui", "plugin.skip.too_big",
    "plugin.skip.bad_skill", "plugin.skip.mcp_bad", "plugin.skip.needs_deps",
    "plugin.skip.unknown_format", "plugin.skip.hint", "plugin.market.unsupported_source",
]

STAGE4_KEYS += ['computer.browser_selection_expired', 'computer.browser_window_hidden', 'computer.browser_not_shared', 'computer.browser_navigate_existing']

STAGE4_KEYS += ["computer.browser_existing_scope"]

# 2026-12-02：首页提示按模型出错的种类说人话
STAGE5_KEYS += ["health.model_unreachable", "health.model_key_rejected", "health.model_rate_limited", "health.model_server_error"]
# 2026-12-10：后台活连续出错时等一等、停下，首页提示
STAGE5_KEYS += ["bg.backoff", "health.bg_gave_up", "bg.kind_sep", "bg.kind.task_summary", "bg.kind.extract", "bg.kind.tidy", "bg.kind.task_profile", "bg.kind.route", "bg.kind.habit_observe", "bg.kind.habit_propose", "bg.kind.copyme", "bg.kind.schedule", "bg.kind.other"]
