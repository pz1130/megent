"""Whether a configured model can interpret computer screenshots."""
from megent.settings import Settings

VISION_KINDS = frozenset({"anthropic", "gemini"})


def can_see(settings: Settings, provider_id: str, model: str) -> bool:
    return (
        {"provider": provider_id, "model": model} in settings.get("models.vision")
        or any(provider["id"] == provider_id and provider["kind"] in VISION_KINDS
               for provider in settings.get("models.providers"))
    )


def work_can_see(settings: Settings) -> bool:
    work = settings.get("models.slots").get("work")
    return bool(work and can_see(settings, work["provider"], work["model"]))
