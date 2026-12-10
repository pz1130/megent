from dataclasses import replace
import pytest
from tests.control.test_service_stage2 import deps, in_process_service_factory, preset  # noqa
from tests.computer.fakes import FakeComputer
from megent.computer.api import Window
from megent.drawers import Drawer
from megent.rpc.protocol import RpcError
from megent.cards import CardOption

async def test_client_picks_one_window_for_all_tasks_and_mode_switch_revokes(in_process_service_factory, home):
    preset(home)
    api = FakeComputer()
    window = Window(1, 100, 'com.google.Chrome', 'Signed in', 'normal', 0, 0, 800, 600, 0, process_start='100:1')
    api.windows_list = [window, replace(window, id=2, title='Private', z=1)]
    async with in_process_service_factory(**deps(), computer_api=api) as svc:
        svc.computer_browser._process_reader = lambda _: ('/Applications/Google Chrome.app/Contents/MacOS/Google Chrome', [])
        assert (await svc.client_api.call('computer.set_browser_mode', {'mode':'existing'}))['ok']
        assert (await svc.client_api.call('computer.policy_commands', {}))['commands'] == []
        listing = await svc.client_api.call('computer.browser_windows', {})
        assert [w['title'] for w in listing['windows']] == ['Signed in','Private'] and listing['shared'] is None
        await svc.client_api.call('computer.share_browser', {'selection_id': listing['windows'][0]['id']})
        assert svc.computer_browser.shared_window(api.windows_list) == window
        listing = await svc.client_api.call('computer.browser_windows', {})
        assert listing['shared'] == {'title': 'Signed in', 'visible': True}
        api.windows_list = [replace(window, id=2, title='Private', z=1)]     # minimized
        listing = await svc.client_api.call('computer.browser_windows', {})
        assert listing['shared'] == {'title': 'Signed in', 'visible': False}
        api.windows_list = [window]
        await svc.client_api.call('computer.enable', {'on':True})
        task = svc.tasks.create(svc.history.new_session('test'), 'Invoice', 'client', drawer=Drawer.WORK, prompt_version='stage5-1')
        cid = await svc.cards.create(task.id, 'computer_act', {'text':'Submit'}, [CardOption('approve', label='Approve')])
        svc.conn.execute("INSERT INTO actions(task_id,generation,kind,account,target,idem_key,status,created_at,updated_at) VALUES (?,1,'computer_act','work','{}','x','prepared','x','x')", (task.id,))
        aid=svc.conn.execute('SELECT max(id) FROM actions').fetchone()[0]
        svc.conn.execute("INSERT INTO approvals(action_id,card_id,status,binding_sha256,epoch,created_at) VALUES (?,?,'pending','b',0,'x')", (aid,cid))
        await svc.client_api.call('computer.set_browser_mode', {'mode':'isolated'})
        assert svc.computer_browser.grant is None
        assert not svc.settings.get('computer.enabled')
        assert svc.conn.execute('SELECT status FROM approvals WHERE action_id=?',(aid,)).fetchone()[0] == 'void'
        with pytest.raises(RpcError):
            await svc.client_api.call('settings.set', {'key':'computer.browser_mode','value':'existing'})
        with pytest.raises(RpcError):
            await svc.client_api.call('settings.set', {'key':'computer.shared_window','value':None})

async def test_stale_pick_changes_nothing_and_unshare_works(in_process_service_factory, home):
    preset(home, computer__browser_mode='existing')
    api = FakeComputer()
    window = Window(1,100,'com.google.Chrome','Login','normal',0,0,800,600,0,process_start='100:1')
    api.windows_list = [window]
    async with in_process_service_factory(**deps(), computer_api=api) as svc:
        svc.computer_browser._process_reader = lambda _: ('/Applications/Google Chrome.app/Contents/MacOS/Google Chrome', [])
        choice = (await svc.client_api.call('computer.browser_windows',{}))['windows'][0]['id']
        api.windows_list = [replace(window, process_start='100:2')]
        with pytest.raises(RpcError):
            await svc.client_api.call('computer.share_browser',{'selection_id':choice})
        assert svc.computer_browser.grant is None
        api.windows_list = [window]
        choice = (await svc.client_api.call('computer.browser_windows',{}))['windows'][0]['id']
        await svc.client_api.call('computer.share_browser',{'selection_id':choice})
        assert svc.computer_browser.grant is not None
        await svc.client_api.call('computer.share_browser',{'selection_id':None})
        assert svc.computer_browser.grant is None


async def test_enable_without_permissions_asks_the_helper_and_names_the_missing_ones(in_process_service_factory, home):
    preset(home, computer__browser_mode='existing')
    api = FakeComputer(accessibility=False, input_monitoring=False)
    async with in_process_service_factory(**deps(), computer_api=api) as svc:
        with pytest.raises(RpcError) as err:
            await svc.client_api.call('computer.enable', {'on': True})
        keys = [p['key'] for p in err.value.data['problems']]
        assert 'computer.perm_accessibility' in keys and 'computer.perm_input_monitoring' in keys
        assert 'computer.perm_screen_recording' not in keys
        assert ('request_permissions', {}) in api.events
        assert not svc.settings.get('computer.enabled')
        perms = await svc.client_api.call('computer.permissions', {})
        assert perms == {'available': True, 'accessibility': False, 'screen_recording': True, 'input_monitoring': False}
        api.perms.update(accessibility=True, input_monitoring=True)
        assert (await svc.client_api.call('computer.permissions', {}))['accessibility'] is True


async def test_permissions_report_helper_down(in_process_service_factory, home):
    preset(home)
    api = FakeComputer()
    api.down = True
    async with in_process_service_factory(**deps(), computer_api=api) as svc:
        assert await svc.client_api.call('computer.permissions', {}) == {'available': False}
