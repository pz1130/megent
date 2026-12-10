import pytest
from megent.settings import Settings, InvalidSetting, CLIENT_WRITABLE_KEYS, DEFAULTS

def test_defaults(settings):
    assert settings.get("ui.language") == "zh-Hans"
    assert settings.get("models.slots") == {"work": None, "background": None, "screen": None}
    assert settings.get("feishu.owner_open_id") is None

def test_unknown_key_rejected(settings):
    with pytest.raises(KeyError):
        settings.get("nope")

def test_set_bumps_version_and_persists(conn):
    s = Settings(conn); v0 = s.version()
    assert s.set("ui.language", "en") == v0 + 1
    assert Settings(conn).get("ui.language") == "en"

def test_schema_rejects_bad_provider(settings):
    with pytest.raises(InvalidSetting):
        settings.set("models.providers", [{"id": "x", "kind": "nonsense", "context_size": 1000, "base_url": None}])
    with pytest.raises(InvalidSetting):
        settings.set("models.providers", [{"id": "c", "kind": "openai_compat", "context_size": 8000, "base_url": None}])

def test_schema_accepts_good_provider(settings):
    settings.set("models.providers", [{"id": "anthropic", "kind": "anthropic", "context_size": 200000, "base_url": None}])

def test_secret_index_only_names(settings, conn):
    settings.mark_secret("model:anthropic"); settings.mark_secret("model:anthropic")
    assert settings.secret_names() == ["model:anthropic"]
    settings.unmark_secret("model:anthropic")
    assert settings.secret_names() == []

def test_client_writable_keys_exclude_protected():
    assert {"feishu.owner_open_id", "feishu.owner_chat_id", "client.requirement", "secrets.names"}.isdisjoint(CLIENT_WRITABLE_KEYS)
    assert CLIENT_WRITABLE_KEYS <= set(DEFAULTS)


def test_stage1_defaults(settings):
    assert settings.get("models.prices") == {}
    assert settings.get("profile.names") == []
    assert settings.get("system.quarantine") is False

def test_prices_schema(settings):
    settings.set("models.prices", {"anthropic": {"input_per_mtok": 3, "output_per_mtok": 15.0, "currency": "USD"}})
    with pytest.raises(InvalidSetting):
        settings.set("models.prices", {"anthropic": {"input_per_mtok": -1, "output_per_mtok": 1, "currency": "USD"}})
    with pytest.raises(InvalidSetting):
        settings.set("models.prices", {"anthropic": {"input_per_mtok": 1, "output_per_mtok": 1, "currency": "usd"}})
    with pytest.raises(InvalidSetting):
        settings.set("models.prices", {"x": {"input_per_mtok": 1, "output_per_mtok": 1, "currency": "USD", "y": 1}})

def test_names_schema(settings):
    settings.set("profile.names", ["Alex Chen", "Alex", "江"])
    with pytest.raises(InvalidSetting):
        settings.set("profile.names", [""])

def test_writable_keys():
    assert {"models.prices", "profile.names"} <= CLIENT_WRITABLE_KEYS
    assert "system.quarantine" not in CLIENT_WRITABLE_KEYS


import pytest
from megent.settings import CLIENT_WRITABLE_KEYS, InvalidSetting

def test_stage2_defaults(settings):
    assert settings.get("budget.monthly") is None
    assert settings.get("budget.fallback_price") == {"input_per_mtok": 110, "output_per_mtok": 550}
    assert settings.get("limits.task_default") == {"cost": 20, "minutes": 60, "tool_calls": 200}
    assert settings.get("quiet.hours") == {"start": "23:00", "end": "07:00"}
    assert settings.get("system.paused_all") is None
    assert settings.get("prompts.task_version") == "stage5-2"
    assert settings.get("prompts.lookup_first") is False
    assert settings.get("models.pending_work") is None

def test_stage2_client_writable():
    assert {"budget.monthly", "budget.fallback_price", "limits.task_default", "quiet.hours",
            "habits.learning"} <= CLIENT_WRITABLE_KEYS
    assert not {"system.paused_all", "prompts.task_version", "prompts.lookup_first",
                "models.pending_work"} & CLIENT_WRITABLE_KEYS

@pytest.mark.parametrize("key,bad", [
    ("budget.monthly", {"amount": 0, "currency": "CNY"}),
    ("budget.monthly", {"amount": 10, "currency": "rmb"}),
    ("limits.task_default", {"cost": 5, "minutes": 0, "tool_calls": 200}),
    ("quiet.hours", {"start": "24:00", "end": "07:00"}),
    ("mail.accounts", [{"name": "qq", "imap_host": "h", "imap_port": 993, "smtp_host": "h", "smtp_port": 465,
                        "username": "a@qq.com", "drawer": "both"}]),
    ("models.providers", [{"id": "a", "kind": "anthropic", "context_size": 1000, "max_output_tokens": 100}]),
])
def test_stage2_schema_rejects(settings, key, bad):
    with pytest.raises(InvalidSetting):
        settings.set(key, bad)

def test_mail_drawer_and_max_output_accepted(settings):
    settings.set("mail.accounts", [{"name": "qq", "imap_host": "imap.qq.com", "imap_port": 993,
                                    "smtp_host": "smtp.qq.com", "smtp_port": 465, "username": "a@qq.com",
                                    "drawer": "work"}])
    settings.set("models.providers", [{"id": "a", "kind": "anthropic", "context_size": 1000,
                                       "base_url": None, "max_output_tokens": 4096}])


def test_names_default_empty_but_stored_value_kept(settings, conn):
    assert settings.get("profile.names") == []
    settings.set("profile.names", ["Alex Chen"])
    assert Settings(conn).get("profile.names") == ["Alex Chen"]


def test_work_words_default_and_writable(settings):
    assert settings.get("drawers.work_words") == ["审计", "采购", "合规", "制度", "供应商", "合同", "报销",
                                                   "audit", "procurement", "compliance", "vendor", "contract"]
    assert "drawers.work_words" in CLIENT_WRITABLE_KEYS
    settings.set("drawers.work_words", ["Acme"])
    assert settings.get("drawers.work_words") == ["Acme"]


@pytest.mark.parametrize("value", [[""] , ["x" * 51], ["x"] * 101, "Acme", [1]])
def test_work_words_reject_invalid_values(settings, value):
    with pytest.raises(InvalidSetting):
        settings.set("drawers.work_words", value)
