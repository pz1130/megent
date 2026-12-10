# tests/hostrun/test_profile.py
import socket
import subprocess
import sys
import threading
from pathlib import Path
import pytest
from megent.hostrun.profile import SANDBOX_EXEC, ProfileSpec, build_profile, expand, parse_spec, task_spec

PY = (Path(sys.prefix).resolve(), Path(sys.base_prefix).resolve())


def test_order_and_resolution(home, tmp_path):
    real = tmp_path / "real"; real.mkdir()
    link = tmp_path / "link"; link.symlink_to(real)
    text = build_profile(home, tmp_path, ProfileSpec(read=(link,), write=(home.task_dirs("t1").work,)))
    lines = text.splitlines()
    assert lines[:4] == ["(version 1)", "(allow default)", "(deny file-read* file-write*)", "(allow file-read-metadata)"]
    assert f'(allow file-read* (subpath "{real.resolve()}"))' in lines and str(link) not in text
    deny_home = lines.index(f'(deny file-read* file-write* (subpath "{home.home.resolve()}"))')
    work = home.task_dirs("t1").work.resolve()
    allows = [i for i, l in enumerate(lines) if l == f'(allow file-read* file-write* (subpath "{work}"))']
    assert len(allows) == 2 and allows[-1] > deny_home                 # 自己的目录在挡数据目录之后又放回来
    assert lines[-1] == "(deny network*)"


def test_network_outbound_blocks_loopback_but_proxy_port(home, tmp_path):
    text = build_profile(home, tmp_path, ProfileSpec(network="outbound", loopback=(("localhost", 7890),)))
    tail = text.splitlines()[-6:]
    assert tail == ["(deny network*)", "(allow network-outbound)", '(deny network-outbound (regex #"^/"))',
                    '(deny network-outbound (remote ip "localhost:*"))',
                    '(allow network-outbound (literal "/private/var/run/mDNSResponder"))',
                    '(allow network-outbound (remote ip "localhost:7890"))']


def test_task_spec_uses_drawer_folders_and_proxy(home, settings, tmp_path):
    w, p = tmp_path / "w", tmp_path / "p"; w.mkdir(); p.mkdir()
    settings.set("files.folders", [{"path": str(w), "drawer": "work", "access": "write"},
                                   {"path": str(p), "drawer": "personal", "access": "read"}])
    settings.set("host.proxy", {"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"})
    spec = task_spec(home, settings, "t1", "work", user_home=tmp_path)
    assert w.resolve() in spec.read and p.resolve() not in spec.read
    assert w.resolve() not in spec.write and home.task_dirs("t1").work.resolve() in spec.write
    assert spec.network == "outbound" and spec.loopback == (("localhost", 7890),)
    with pytest.raises(ValueError):
        task_spec(home, settings, "t1", "both", user_home=tmp_path)


def test_task_spec_follows_system_proxy_when_unset(home, settings, tmp_path, monkeypatch):
    import megent.hostrun.profile as prof
    monkeypatch.setattr(prof, "system_proxy", lambda: {"http": "http://127.0.0.1:1082", "https": "http://127.0.0.1:1082"})
    assert task_spec(home, settings, "t1", "work", user_home=tmp_path).loopback == (("localhost", 1082),)
    settings.set("host.proxy", {"https": "http://127.0.0.1:7890"})         # 设置里配了的优先
    assert task_spec(home, settings, "t1", "work", user_home=tmp_path).loopback == (("localhost", 7890),)


def test_parse_spec_is_offline_and_narrow(home, tmp_path):
    f = tmp_path / "a.pdf"; f.write_bytes(b"%PDF"); out = tmp_path / "out"; out.mkdir()
    spec = parse_spec(home, f, out)
    assert spec.network == "none" and spec.write == (out.resolve(),) and f.resolve() in spec.read


def test_connector_spec_reads_own_dir_after_deny(home, tmp_path):
    from megent.hostrun.profile import connector_spec
    own = home.connectors_dir / "k_1"
    lines = build_profile(home, tmp_path, connector_spec(home, own, [Path("/opt/homebrew")])).splitlines()
    deny = lines.index(f'(deny file-read* file-write* (subpath "{home.connectors_dir.resolve(strict=False)}"))')
    assert lines.index(f'(allow file-read* (subpath "{own.resolve(strict=False)}"))') > deny
    assert f'(allow file-read* file-write* (subpath "{(own / "home").resolve(strict=False)}"))' in lines


def test_expand(tmp_path):
    assert expand("~/.local", tmp_path) == (tmp_path / ".local").resolve()
    assert expand("/opt/homebrew", tmp_path) == Path("/opt/homebrew").resolve()


# ---- 真跑 sandbox-exec（只在 macOS）----

def run(profile_text, tmp_path, code, env=None):
    prof = tmp_path / "p.sb"; prof.write_text(profile_text)
    return subprocess.run([SANDBOX_EXEC, "-f", str(prof), sys.executable, "-I", "-c", code],
                          capture_output=True, text=True, timeout=30, env=env or {"PATH": "/usr/bin:/bin"})


@pytest.mark.hostsandbox
def test_private_file_not_in_any_list_is_denied(home, tmp_path):
    user = tmp_path / "u"; (user / ".kube").mkdir(parents=True)
    (user / ".kube" / "config").write_text("token: abc"); (user / ".netrc").write_text("password z")
    work = home.task_dirs("t1").work
    text = build_profile(home, user, ProfileSpec(read=PY, write=(work,)))
    for f in (user / ".kube" / "config", user / ".netrc"):
        r = run(text, tmp_path, f"open({str(f)!r}).read()")
        assert r.returncode != 0 and "PermissionError" in r.stderr, f
    r = run(text, tmp_path, f"open({str(work / 'x.txt')!r}, 'w').write('ok')")
    assert r.returncode == 0 and (work / "x.txt").read_text() == "ok"
    r = run(text, tmp_path, f"open({str(tmp_path / 'outside.txt')!r}, 'w').write('no')")
    assert r.returncode != 0


@pytest.mark.hostsandbox
def test_megent_data_and_other_tasks_denied(home, tmp_path):
    (home.task_dirs("t2").work / "secret.txt").write_text("别的任务的")
    text = build_profile(home, tmp_path, ProfileSpec(read=PY, write=(home.task_dirs("t1").work,)))
    r = run(text, tmp_path, f"open({str(home.task_dirs('t2').work / 'secret.txt')!r}).read()")
    assert r.returncode != 0


@pytest.mark.hostsandbox
def test_loopback_denied_proxy_port_allowed(home, tmp_path):
    def server():
        s = socket.socket(); s.bind(("127.0.0.1", 0)); s.listen(5); return s
    blocked, proxy = server(), server()
    threading.Thread(target=lambda: [blocked.accept() for _ in range(2)], daemon=True).start()
    threading.Thread(target=lambda: [proxy.accept() for _ in range(2)], daemon=True).start()
    text = build_profile(home, tmp_path, ProfileSpec(read=PY, network="outbound",
                                                    loopback=(("localhost", proxy.getsockname()[1]),)))
    code = "import socket,sys; socket.create_connection(('127.0.0.1', int(sys.argv[1])), timeout=3)"
    def conn(port):
        prof = tmp_path / "p.sb"; prof.write_text(text)
        return subprocess.run([SANDBOX_EXEC, "-f", str(prof), sys.executable, "-I", "-c", code, str(port)],
                              capture_output=True, text=True, timeout=30)
    assert conn(blocked.getsockname()[1]).returncode != 0
    assert conn(proxy.getsockname()[1]).returncode == 0


@pytest.mark.hostsandbox
@pytest.mark.live
def test_outbound_internet_works(home, tmp_path):
    text = build_profile(home, tmp_path, ProfileSpec(read=PY, network="outbound"))
    r = run(text, tmp_path, "import socket; socket.create_connection(('example.com', 443), timeout=10)")
    assert r.returncode == 0, r.stderr


def test_task_cannot_access_approval_payloads_or_named_upload_copies(home, settings, tmp_path):
    from megent.harness.payloads import Payloads
    spec = task_spec(home, settings, "task1", "work", user_home=tmp_path)
    lines = build_profile(home, tmp_path, spec).splitlines()
    deny = lines.index(f'(deny file-read* file-write* (subpath "{home.home.resolve()}"))')
    for protected in (Payloads(home).root, home.computer_dir):
        assert protected.resolve().is_relative_to(home.home.resolve())
        for line in lines[deny + 1:]:
            if line.startswith("(allow file-") and '(subpath "' in line:
                granted = Path(line.split('(subpath "', 1)[1].split('"', 1)[0])
                assert not protected.resolve().is_relative_to(granted)
