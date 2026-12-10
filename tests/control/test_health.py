from types import SimpleNamespace

from megent.control.health import HealthView
from megent.selfcheck import CheckResult


def test_identical_check_problems_shown_once():
    down = {"reason": "system not running"}
    checks = [
        CheckResult("container_system", False, "health.container_unavailable", down),
        CheckResult("sandbox_image", False, "health.container_unavailable", down),
        CheckResult("container_cli", False, "health.container_unavailable", {"reason": "not installed"}),
    ]
    view = HealthView(lambda: checks, SimpleNamespace(health_problem=lambda: None), object(), lambda: [])
    assert [p["params"] for p in view.problems()] == [down, {"reason": "not installed"}]
