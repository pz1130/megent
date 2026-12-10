import subprocess
from types import SimpleNamespace
from megent.selfcheck import CheckContext

async def test_remote_check_does_not_read_secret(conn, home, settings):
    from megent.selfcheck import _connectors_remote
    conn.execute("INSERT INTO connectors(id,name,title,source,package,version,drawer,kind,url,auth,status,enabled,created_at) VALUES ('c_a','a','A','npm','','','work','remote','https://example.com','oauth','authorized',1,'x')")
    class Keys:
        async def contains(self, name):
            assert name == 'connector:c_a:oauth'
            return False
        async def get(self, name):
            raise AssertionError('must not read token values')
    result = await _connectors_remote(CheckContext(home, conn, settings, Keys()))
    assert not result.ok

async def test_skill_check_reports_tamper_without_disabling(conn, home, settings):
    from megent.selfcheck import _skills
    from megent.skills.store import SkillStore
    from megent.skills.pack import find_packs
    root = home.skill_staging_dir / 's'
    root.mkdir()
    (root / 'SKILL.md').write_text('---\nname: demo\ndescription: Example\n---\nhello')
    store = SkillStore(conn, home)
    sid = store.add_in_txn(find_packs(root)[0], drawer='work', origin='file', origin_url=None, from_others=True)
    path = store.dir_of(sid) / 'SKILL.md'
    path.chmod(0o600)
    path.write_text('changed')
    result = await _skills(CheckContext(home, conn, settings, None))
    assert not result.ok
    assert store.get(sid)['enabled'] == 1

def test_keychain_contains_uses_metadata_query(monkeypatch):
    import megent.keychain_helper as helper
    calls=[]
    monkeypatch.setattr(subprocess, 'run', lambda args, **kw: (calls.append(args) or SimpleNamespace(returncode=0)))
    result=helper._handle({'id':1,'op':'contains','service':'MEgent','name':'connector:c_a:oauth'})
    assert result['value'] is True
    assert '-w' not in calls[0] and '-g' not in calls[0]
