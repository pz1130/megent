"""Install notice cards, secret tracking, authorization cards, and tier configuration."""
from __future__ import annotations

import json
from typing import Any

from megent.cards import Card, CardOption, CardService
from megent.connectors.install import _with_suggested_tiers
from megent.connectors.tiers import floor_tier
from megent.db import transaction
from megent.i18n import t


def _installed_options() -> list[CardOption]:
    return [
        CardOption("ok", label_key="connector.option.ok"),
        CardOption("remove", label_key="connector.option.remove"),
    ]


def _authorize_options() -> list[CardOption]:
    return [
        CardOption("accept", label_key="connector.option.accept"),
        CardOption("all_two", label_key="connector.option.all_two"),
        CardOption("remove", label_key="connector.option.remove"),
    ]


class ConnectorCards:
    """Manages install notification cards, token readiness, authorization cards, and function tiers."""

    def __init__(self, conn, store, host, keychain, cards: CardService, notifier, approvals, on_remove=None) -> None:
        self._conn = conn
        self._store = store
        self._host = host
        self._keychain = keychain
        self._cards = cards
        self._notifier = notifier
        self._approvals = approvals
        self._on_remove = on_remove

    def register(self, cards: CardService) -> None:
        """Register answer handlers for `connector_installed` and `connector_authorize` cards."""
        def installed_in_txn(card: Card, option_id: str) -> list[int]:
            return []

        cards.on_answer("connector_notice", installed_in_txn)

        async def installed_after(card: Card, option_id: str) -> None:
            cid = card.data.get("connector_id")
            if option_id == "remove" and cid and self._on_remove is not None:
                await self._on_remove(cid)
            else:
                await self._cards.push("home.changed", {})

        def authorize_in_txn(card: Card, option_id: str) -> list[int]:
            cid = card.data.get("connector_id")
            if not cid or option_id == "remove":
                return []
            if option_id == "accept":
                for fn in self._store.functions(cid):
                    self._conn.execute(
                        "UPDATE connector_functions SET tier=? WHERE connector_id=? AND name=?",
                        (int(fn["suggested_tier"]), cid, fn["name"]),
                    )
                self._store.set_status_in_txn(cid, "authorized")
            elif option_id == "all_two":
                for fn in self._store.functions(cid):
                    val = max(2, floor_tier(fn["name"], fn["description"]))
                    self._conn.execute(
                        "UPDATE connector_functions SET tier=? WHERE connector_id=? AND name=?",
                        (val, cid, fn["name"]),
                    )
                self._store.set_status_in_txn(cid, "authorized")
            return []

        async def authorize_after(card: Card, option_id: str) -> None:
            cid = card.data.get("connector_id")
            if option_id == "remove" and cid and self._on_remove is not None:
                await self._on_remove(cid)
            else:
                await self._cards.push("home.changed", {})

        cards.on_answer("connector_installed", installed_in_txn, installed_after)
        cards.on_answer("connector_authorize", authorize_in_txn, authorize_after)

    async def _sync_env_filled(self, connector_id: str) -> list[str]:
        row = self._store.get(connector_id)
        env_list = json.loads(row["env"] or "[]")
        changed = False
        updated: list[dict[str, Any]] = []
        missing: list[str] = []
        for var in env_list:
            name = str(var.get("name") or "")
            has_val = bool(await self._keychain.get(f"connector:{connector_id}:{name}"))
            if bool(var.get("filled")) != has_val:
                changed = True
            updated.append({**var, "filled": has_val})
            if var.get("required") and not has_val:
                missing.append(name)
        if changed:
            with transaction(self._conn):
                self._conn.execute(
                    "UPDATE connectors SET env=? WHERE id=?",
                    (json.dumps(updated, ensure_ascii=False), connector_id),
                )
        return missing

    def missing_secrets(self, connector_id: str) -> list[str]:
        """Synchronously return required env var names lacking a recorded value."""
        row = self._store.get(connector_id)
        env_list = json.loads(row["env"] or "[]")
        return [str(v["name"]) for v in env_list if v.get("required") and not v.get("filled")]

    def _format_functions(self, funcs: list[dict[str, Any]]) -> str:
        if not funcs:
            return t("connector.card.functions_unknown")
        return "\n".join(
            t(
                "connector.card.function_line",
                name=f["name"],
                description=f["description"] or f["name"],
                tier=f["suggested_tier"],
            )
            for f in funcs
        )

    async def installed(self, connector_id: str) -> str:
        """Issue an install notice card, chaining to authorization immediately if no secrets are missing."""
        c = self._store.get(connector_id)
        missing = await self._sync_env_filled(connector_id)
        funcs = self._store.functions(connector_id)
        needs = t("connector.card.needs_secret", names=", ".join(missing)) if missing else t("connector.card.needs_nothing")
        prompt = {
            "text_key": "connector.card.installed",
            "params": {
                "title": c["title"],
                "package": c["package"],
                "version": c["version"],
                "source": c["source"],
                "step": c["installed_for_step"] if c["installed_for_step"] is not None else "?",
                "reason": c["reason"] or "",
                "functions": self._format_functions(funcs),
                "needs": needs,
            },
        }
        card_id = await self._cards.create(
            c["installed_by_task"],
            "connector_installed",
            prompt,
            _installed_options(),
            data={"drawer": c["drawer"], "connector_id": connector_id},
        )
        with transaction(self._conn):
            self._conn.execute("UPDATE connectors SET card_id=? WHERE id=?", (card_id, connector_id))
        if not missing:
            try:
                await self.secret_saved(connector_id)
            except Exception:
                pass
        return card_id

    async def secret_saved(self, connector_id: str) -> str | None:
        """Inspect tools once required secrets are present and issue the tier authorization card."""
        missing = await self._sync_env_filled(connector_id)
        if missing:
            return None
        funcs = self._store.functions(connector_id)
        if not funcs:
            tools = await self._host.list_functions(connector_id)
            with transaction(self._conn):
                self._store.set_functions_in_txn(connector_id, _with_suggested_tiers(tools))
            funcs = self._store.functions(connector_id)

        c = self._store.get(connector_id)
        old_open = [
            card.id
            for card in self._cards.open_cards()
            if card.kind == "connector_authorize" and card.data.get("connector_id") == connector_id
        ]
        if old_open:
            await self._cards.void_ids(old_open)

        prompt = {
            "text_key": "connector.card.authorize",
            "params": {
                "title": c["title"],
                "functions": self._format_functions(funcs),
            },
        }
        card_id = await self._cards.create(
            c["installed_by_task"],
            "connector_authorize",
            prompt,
            _authorize_options(),
            data={"drawer": c["drawer"], "connector_id": connector_id},
        )
        with transaction(self._conn):
            self._conn.execute("UPDATE connectors SET card_id=? WHERE id=?", (card_id, connector_id))
        return card_id

    async def set_tier(self, connector_id: str, function: str, tier: int) -> None:
        """Update a function's confirmed permission tier (never below floor_tier) and bump epoch."""
        if tier not in (1, 2, 3):
            raise ValueError(f"invalid tier: {tier!r}")
        funcs = {f["name"]: f for f in self._store.functions(connector_id)}
        if function not in funcs:
            raise KeyError(function)
        fn = funcs[function]
        fl = floor_tier(fn["name"], fn["description"])
        if tier < fl:
            raise ValueError(f"{function} 最低第 {fl} 档，不能调到第 {tier} 档。")
        with transaction(self._conn):
            self._conn.execute(
                "UPDATE connector_functions SET tier=? WHERE connector_id=? AND name=?",
                (tier, connector_id, function),
            )
            self._approvals.bump_epoch_in_txn()
