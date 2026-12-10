"""Localized prompt editor payloads; prompt text itself stays in its original language."""
from megent.i18n import t
from megent.prompts import catalog


def task_status(conn, book):
    current, latest = book.current_set(), book.candidate()   # 真正要换上的那套（含程序内置的升级）
    state = "same"
    if current != latest:
        row = conn.execute("SELECT status FROM rollouts WHERE kind='prompt' AND current=? AND candidate=? ORDER BY id DESC LIMIT 1",
                           (current, latest)).fetchone()
        state = {"estimating": "asking_cost", "waiting_you": "waiting_you", "kept": "not_applied",
                 "failed": "failed"}.get(row[0] if row else None, "testing")
    note = book._settings.get("prompts.task_note")
    note_text = t(f"prompt.note.{note['note']}") if note and note["version"] == current else None
    used = [r[0] for r in conn.execute("SELECT prompt_version FROM tasks GROUP BY prompt_version ORDER BY MIN(rowid) DESC")]
    if current not in used:
        used.insert(0, current)
    used = [v for v in used if v and book.selectable(v)]     # 老的内置套（stage0/1）不能选回去
    return {"current": current, "latest": latest, "state": state,
            "state_text": t(f"prompt.state.{state}", version=current if state == "same" else latest),
            "note_text": note_text, "used_sets": [{"version": v} for v in used[:20]]}


# 这些模板的版本写进考试标签：改了就要重跑基线
_BASELINE_ITEMS = frozenset({"bg.extract", "bg.exam_write", "bg.exam_score", "bg.exam_judge"})


def _title(item_id):
    return t(f"prompt.item.{item_id}")


def prompt_list(conn, book):
    groups = []
    for kind in ("task", "bg"):
        sections = {}
        for item_id, item in catalog.items().items():
            if item.kind != kind:
                continue
            sections.setdefault(item.section, []).append({
                "item_id": item_id, "title": _title(item_id),
                "edited": book.editing_version(item_id) != catalog.default_version(item_id),
                "default_updated": book.default_updated(item_id), "notice": book.notice(item_id)})
        groups.append({"id": kind, "title": t(f"prompt.group.{kind}"), "sections": [
            {"id": section, "title": t(f"prompt.section.{section}"), "items": rows}
            for section, rows in sections.items()]})
    return {"groups": groups, "task": task_status(conn, book)}


def prompt_detail(book, item_id, version=None):
    item = catalog.item(item_id)
    editing, active = book.editing_version(item_id), book.active_version(item_id)
    version = editing if version is None else version
    parts = book.parts_of(item_id, version)
    desc_key = item_id
    warning = ("sketch" if item_id == "bg.sketch" else "extract" if item_id in _BASELINE_ITEMS
               else None)
    return {"item_id": item_id, "kind": item.kind, "style": item.style,
            "title": _title(item_id), "desc": t(f"prompt.desc.{desc_key}"),
            "parts": [{"name": name, "text": parts[name],
                       "placeholders": sorted(catalog.placeholders(item.style, catalog.default_parts(item_id)[name]))}
                      for name in item.parts],
            "version": version, "editing_version": editing, "active_version": active,
            "default_version": catalog.default_version(item_id), "default_updated": book.default_updated(item_id),
            "notice_text": t("prompt.notice.incompatible") if book.notice(item_id) else None,
            "save_warning": t(f"prompt.warn.{warning}") if warning else None,
            "history": [{"version": row.version, "created_at": row.created_at,
                         "is_default": row.is_default, "active": row.version == active} for row in book.history(item_id)]}
