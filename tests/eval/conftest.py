import pytest

from megent.outbox import render_text


@pytest.fixture
def cards_n(conn):
    from megent.cards import CardService
    from megent.outbox import Notifier
    said = []
    async def push(m, p):
        if m == "chat.appended" and p["item"].get("body"): said.append(render_text(p["item"]["body"]))
    n = Notifier(conn, lambda: [], push)
    return CardService(conn, n, push), n, said
