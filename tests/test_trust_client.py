# tests/test_trust_client.py
from megent.cli import parse_designated, requirement_acceptable

GOOD = 'Executable=/x/MEgent.app/Contents/MacOS/MEgent\ndesignated => identifier "com.megent.client" and certificate leaf = H"0123456789abcdef0123456789abcdef01234567"\n'
ADHOC = 'designated => cdhash H"0123456789abcdef0123456789abcdef01234567"\n'

def test_parse_designated():
    assert parse_designated(GOOD).startswith('identifier "com.megent.client"')
    assert parse_designated("nothing here") is None

def test_acceptable_requires_identifier_and_leaf():
    assert requirement_acceptable(parse_designated(GOOD))
    assert not requirement_acceptable(parse_designated(ADHOC))
    assert not requirement_acceptable('identifier "com.other.app" and certificate leaf = H"00"')

def test_trust_client_rejects_adhoc_and_writes_nothing(home, tmp_path, capsys):
    import shutil, subprocess
    from megent.cli import main
    from megent.db import connect, migrate
    from megent.settings import Settings
    exe = tmp_path / "Adhoc"; shutil.copy("/usr/bin/true", exe)
    subprocess.run(["codesign", "--force", "-s", "-", str(exe)], check=True, capture_output=True)
    assert main(["trust-client", str(exe)]) == 1
    assert "MEgent Local Signing" in capsys.readouterr().err
    c = connect(home.db); migrate(c)
    assert Settings(c).get("client.requirement") is None
    c.close()

def test_trust_client_writes_requirement(home, monkeypatch):
    import subprocess
    from megent.cli import main
    from megent.db import connect, migrate
    from megent.settings import Settings
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 0, "", GOOD))
    assert main(["trust-client", "/x/MEgent.app"]) == 0
    c = connect(home.db); migrate(c)
    assert Settings(c).get("client.requirement") == parse_designated(GOOD)
    c.close()
