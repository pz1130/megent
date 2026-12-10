"""The context used to group observations and match habits to tasks."""
from megent.i18n import t

PURPOSES = ("reply", "request", "chase", "inform", "report", "greeting", "thanks", "apology", "other")
TASK_TYPES = ("email", "message", "document", "other")
ASPECTS = ("format", "length", "tone", "wording", "language", "content")


def norm_purpose(p: str | None) -> str:
    return p if p in PURPOSES else "other"


def audience_of(row) -> tuple[str, str]:
    if row["recipient_category"]:
        return "category", row["recipient_category"]
    if row["recipient"]:
        return "recipient", row["recipient"].lower()
    return "all", ""


def scene_key(row) -> tuple:
    aspect = row["aspect"]
    language = "" if aspect == "language" else row["language"] or ""
    return (row["drawer"], row["task_type"], *audience_of(row), norm_purpose(row["purpose"]), language, aspect)


def habit_fits(habit, profile) -> bool:
    if habit["task_type"] != profile["task_type"] or habit["purpose"] != norm_purpose(profile["purpose"]):
        return False
    if habit["aspect"] != "language" and (habit["language"] or "") != (profile["language"] or ""):
        return False
    match habit["audience"]:
        case "category":
            return habit["recipient_category"] == profile["recipient_category"]
        case "recipient":
            return (habit["recipient"] or "").lower() == (profile["recipient"] or "").lower()
        case "all":
            return True
    return False


def describe(row) -> str:
    """Render the actual audience rather than inferring it from the habit's wording."""
    audience, value = audience_of(row)
    if audience == "recipient":
        subject = t("habit.audience.recipient", recipient=value)
    elif audience == "category":
        subject = t("habit.audience.category", category=value)
    else:
        subject = t("habit.audience.all")
    return " · ".join((t(f"task_type.{row['task_type']}"), subject, t(f"aspect.{row['aspect']}")))


def rows_as_dicts(cursor) -> list[dict]:
    columns = [column[0] for column in cursor.description]
    return [dict(zip(columns, row)) for row in cursor.fetchall()]
