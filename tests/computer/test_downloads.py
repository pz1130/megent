# tests/computer/test_downloads.py
import os

import pytest

from megent.computer.downloads import DownloadLedger


@pytest.fixture
def dl(hold_env, conn, home):
    hold, api, clock, task = hold_env
    for d in ("work", "personal"):
        home.downloads_dir(d).mkdir(parents=True, exist_ok=True)
    births = {}  # 文件名 → 出生时间；没登记的按当前 clock

    def birth(path):
        return births.get(path.name.removesuffix(".crdownload"), clock["t"])

    led = DownloadLedger(conn, home, hold, clock=lambda: clock["t"], birth=birth)
    led.births = births
    return led, hold, clock, task, home


def put(home, drawer, name, data=b"x"):
    p = home.downloads_dir(drawer) / name
    p.write_bytes(data)
    return p


async def test_file_belongs_to_the_task_holding_when_it_appeared(dl):
    led, hold, clock, task, home = dl
    t1 = task("a")
    await hold.acquire(t1, "work")
    p = put(home, "work", "bill.pdf")
    led.on_file(str(home.downloads_dir("work")), "bill.pdf", os.lstat(p).st_ino)
    assert led.owned(t1) == ["bill.pdf"] and led.fetch(t1, "bill.pdf") == p


async def test_download_finishing_after_release_stays_with_starter(dl):
    led, hold, clock, task, home = dl
    t1, t2 = task("a"), task("b")
    await hold.acquire(t1, "work")
    clock["t"] += 100
    part = put(home, "work", "big.zip.crdownload")
    led.scan("work")
    await hold.release(t1)
    clock["t"] += 60
    await hold.acquire(t2, "work")
    clock["t"] += 60
    os.rename(part, home.downloads_dir("work") / "big.zip")  # 改名不改 inode
    led.scan("work")
    assert led.owned(t1) == ["big.zip"] and led.owned(t2) == []
    assert led.fetch(t2, "big.zip") is None


async def test_file_born_by_starter_but_seen_after_switch_stays_with_starter(dl):
    led, hold, clock, task, home = dl
    t1, t2 = task("a"), task("b")
    await hold.acquire(t1, "work")
    clock["t"] += 100
    led.births["late.pdf"] = clock["t"]  # A 占着时出生
    clock["t"] += 1
    await hold.release(t1)
    clock["t"] += 60
    await hold.acquire(t2, "work")
    clock["t"] += 60
    p = put(home, "work", "late.pdf")  # B 占着时才第一次看到
    led.on_file(str(home.downloads_dir("work")), "late.pdf", os.lstat(p).st_ino)
    assert led.owned(t1) == ["late.pdf"] and led.owned(t2) == []


async def test_file_born_right_after_switch_is_orphan(dl):
    led, hold, clock, task, home = dl
    t1, t2 = task("a"), task("b")
    await hold.acquire(t1, "work")
    clock["t"] += 100
    await hold.release(t1)
    clock["t"] += 1
    await hold.acquire(t2, "work")
    clock["t"] += 5
    put(home, "work", "who.pdf")  # 换手后 5 秒出生：分不清
    led.scan("work")
    assert led.owned(t1) == [] and led.owned(t2) == [] and led.orphans() == [("work", "who.pdf")]


def test_place_in_workdir_numbers_duplicates_and_never_overwrites(tmp_path):
    from megent.computer.downloads import place_in_workdir
    src = tmp_path / "src.xlsx"
    src.write_bytes(b"PK1")
    work = tmp_path / "work"
    work.mkdir()
    assert place_in_workdir(work, "from_computer", "报表.xlsx", src) == "from_computer/报表.xlsx"
    src.write_bytes(b"PK2")
    assert place_in_workdir(work, "from_computer", "报表.xlsx", src) == "from_computer/报表 (2).xlsx"
    assert (work / "from_computer" / "报表.xlsx").read_bytes() == b"PK1"


def test_place_in_workdir_refuses_symlinked_subdir(tmp_path):
    from megent.computer.downloads import place_in_workdir
    src = tmp_path / "src"
    src.write_bytes(b"x")
    work = tmp_path / "work"
    work.mkdir()
    (work / "from_computer").symlink_to(tmp_path)  # 任务把子目录换成了指向外面的链接
    with pytest.raises(PermissionError):
        place_in_workdir(work, "from_computer", "a.txt", src)


async def test_unowned_files_go_to_nobody(dl):
    led, hold, clock, task, home = dl
    put(home, "personal", "stray.pdf")
    led.scan("personal")
    assert led.orphans() == [("personal", "stray.pdf")]


async def test_partial_file_cannot_be_fetched(dl):
    led, hold, clock, task, home = dl
    t1 = task("a")
    await hold.acquire(t1, "work")
    put(home, "work", "x.pdf.crdownload")
    led.scan("work")
    assert led.owned(t1) == [] and led.fetch(t1, "x.pdf.crdownload") is None


async def test_sweep_after_seven_days(dl):
    led, hold, clock, task, home = dl
    t1 = task("a")
    await hold.acquire(t1, "work")
    p = put(home, "work", "old.pdf")
    led.scan("work")
    clock["t"] += 8 * 86400
    assert led.sweep() == 1 and not p.exists()


async def test_replaced_file_is_not_owned_by_original_downloader(dl):
    led, hold, clock, task, home = dl
    first, second = task("a"), task("b")
    await hold.acquire(first, "work")
    file = put(home, "work", "bill.pdf", b"first")
    led.scan("work")
    assert led.fetch(first, file.name) == file
    identity = led.source_identity(first, file.name, file)
    file.rename(file.with_name(".original"))
    await hold.release(first)
    clock["t"] += 60
    await hold.acquire(second, "work")
    put(home, "work", file.name, b"second")
    assert led.owned(first) == [] and led.fetch(first, file.name) is None
    with pytest.raises(PermissionError):
        led.source_identity(first, file.name, file)
    from megent.computer.downloads import place_in_workdir
    with pytest.raises(PermissionError):
        place_in_workdir(home.home, "from_computer", file.name, file, expected_identity=identity)
    led.scan("work")
    assert led.fetch(first, file.name) is None and led.fetch(second, file.name) == file


async def test_reused_inode_and_unidentified_legacy_row_never_inherit_owner(dl, conn, monkeypatch):
    from dataclasses import replace

    from megent.computer.downloads import FileIdentity, place_in_workdir

    led, hold, clock, task, home = dl
    first, second = task("first"), task("second")
    await hold.acquire(first, "work")
    file = put(home, "work", "reuse.txt")
    legacy = put(home, "work", "legacy.txt")
    led.scan("work")
    identity = led.source_identity(first, file.name, file)
    legacy_inode = os.lstat(legacy).st_ino
    conn.execute("UPDATE computer_downloads SET device=NULL, creation=NULL WHERE inode=?", (legacy_inode,))
    assert led.fetch(first, legacy.name) is None
    await hold.release(first)
    clock["t"] += 120
    await hold.acquire(second, "work")
    real_identity = FileIdentity.from_stat

    def new_creation(st):
        current = real_identity(st)
        if current is not None and current.inode == identity.inode:
            return replace(current, creation="new birth on same inode")
        return current

    monkeypatch.setattr(FileIdentity, "from_stat", staticmethod(new_creation))
    assert led.fetch(first, file.name) is None
    with pytest.raises(PermissionError):
        place_in_workdir(home.home, "from_computer", file.name, file, expected_identity=identity)
    led.scan("work")
    assert led.fetch(first, file.name) is None
    assert led.fetch(second, file.name) == file
    assert led.fetch(second, legacy.name) is None
    assert ("work", legacy.name) in led.orphans()
