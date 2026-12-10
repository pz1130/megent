"""Read-only checks for the OCU-backed native helper; never grants a lease."""
from __future__ import annotations

from dataclasses import asdict
from pathlib import Path
from typing import Any

from megent.computer.api import HelperComputer, HelperError


async def diagnose(socket_path: Path) -> dict[str, Any]:
    api = HelperComputer(socket_path, timeout=5)
    try:
        info = await api.ping()
        checks = {
            "accessibility": info.accessibility,
            "screen_recording": info.screen_recording,
            "input_monitoring": info.input_monitoring is True,
            "screen": info.screen_w >= 1280 and info.screen_h > 0,
        }
        return {"ok": all(checks.values()), "socket": str(socket_path),
                "helper": asdict(info), "checks": checks}
    except HelperError as exc:
        return {"ok": False, "socket": str(socket_path), "error": exc.code, "detail": exc.detail}
    finally:
        await api.aclose()
