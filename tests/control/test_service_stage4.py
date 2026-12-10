# tests/control/test_service_stage4.py
from tests.control.test_service_stage2 import deps, in_process_service_factory, preset  # noqa: F401


async def test_computer_wired(in_process_service_factory, home, monkeypatch):
    from tests.computer.fakes import FakeComputer
    preset(home)
    async with in_process_service_factory(**deps(), computer_api=FakeComputer()) as svc:
        names = svc.service_tools._handlers.keys()
        for n in (
            "ComputerScreenshot", "ComputerAct", "ComputerOpenApp", "ComputerChooseFile",
            "ComputerSaveFile", "ComputerFetchDownload", "ComputerPrepareAct",
        ):
            assert n in names, n
        assert "computer_act" in svc.cards._handlers and "computer_upload" in svc.cards._handlers
        assert svc.commands.takeover is not None
        import threading
        import megent.control.service as service
        calls = []
        identity = object()
        loop_thread = threading.get_ident()

        def identify(tid, name, path):
            calls.append(("identify", threading.get_ident()))
            return identity

        def place(*args, expected_identity):
            assert expected_identity is identity
            calls.append(("copy", threading.get_ident()))
            return "copied"

        monkeypatch.setattr(svc.computer_downloads, "source_identity", identify)
        monkeypatch.setattr(service, "place_in_workdir", place)
        assert await svc.computer_tools.fetch_into("a", "x", home.computer_dir / "x") == "copied"
        assert calls[0] == ("identify", loop_thread) and calls[1][1] != loop_thread
        cleaned = []
        def drop(ctx, tid=None):
            assert not ctx.conn.in_transaction
            cleaned.append(tid)
        monkeypatch.setattr(service, "drop_stopped_payloads", drop)
        from megent.drawers import Drawer
        task = svc.tasks.create(svc.history.new_session("test"), "stop", "client", drawer=Drawer.WORK,
                                prompt_version="stage4-1")
        await svc.computer_tools.on_refused_pause(task.id)
        assert svc.conn.execute("SELECT body FROM outgoing WHERE task_id=?", (task.id,)).fetchone()[0].find("computer.refused_pause") >= 0
        rid = svc.stop_ctl.record_task_in_txn(task.id, "test")
        assert not cleaned
        await svc.stop_ctl.clean_task_request(rid, "test")
        assert cleaned == [task.id]
        cleaned.clear()
        await svc.stop_ctl.stop_all("test")
        assert cleaned == [None]


def test_screen_observe_gone():
    from megent.cli import LAUNCHD_LABELS
    assert "com.megent.screen-observe" not in LAUNCHD_LABELS and "com.megent.computer" in LAUNCHD_LABELS
