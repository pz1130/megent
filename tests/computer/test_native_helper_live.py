"""Opt-in native IPC smoke. No mouse/keyboard events are sent.

MEGENT_TEST_COMPUTER_BIN=/absolute/path/to/MEgentComputer \
  pytest -q -m computer_live tests/computer/test_native_helper_live.py
"""
import asyncio
import os
from pathlib import Path

import pytest

from megent.computer.api import HelperComputer, HelperError

pytestmark = pytest.mark.computer_live


async def test_native_protocol_and_readonly_doctor_preserve_control_lease(tmp_path):
    binary = os.environ.get("MEGENT_TEST_COMPUTER_BIN")
    if not binary:
        pytest.skip("MEGENT_TEST_COMPUTER_BIN is not set")
    # macOS sockaddr_un has a 104-byte path limit; pytest's tmp_path can exceed it.
    import tempfile
    with tempfile.TemporaryDirectory(prefix="mg-", dir="/tmp") as directory:
        path = Path(directory) / "c.sock"
        proc = await asyncio.create_subprocess_exec(binary, "--socket", str(path),
                                                    stdout=asyncio.subprocess.DEVNULL,
                                                    stderr=asyncio.subprocess.PIPE)
        owner, doctor = HelperComputer(path), HelperComputer(path)
        try:
            for _ in range(100):
                if path.exists() or proc.returncode is not None: break
                await asyncio.sleep(.05)
            if not path.exists():
                _, stderr = await proc.communicate()
                pytest.fail(stderr.decode())
            assert (path.stat().st_mode & 0o777) == 0o600
            info = await owner.ping()
            assert info.version == "ocu-native-2" and info.instance
            await owner.set_token("test-owner")
            # A second read-only connection must work without taking/revoking ownership.
            assert (await doctor.ping()).instance == info.instance
            await doctor.aclose()
            with pytest.raises(HelperError) as wrong:
                await owner.click("wrong-token", 10, 10)
            assert wrong.value.code == "stale_token" and wrong.value.nothing_sent
            # Another connection cannot seize the control channel.
            with pytest.raises(HelperError) as busy:
                await doctor.set_token("intruder")
            assert busy.value.nothing_sent
            await doctor.aclose()
            await owner.revoke()
            with pytest.raises(HelperError) as revoked:
                await owner.type_text("test-owner", "must not be typed")
            assert revoked.value.code == "stale_token"
            await owner.aclose()
            await asyncio.sleep(.1)
            # Fresh connection after a disconnect starts with no usable lease.
            with pytest.raises(HelperError) as reconnect:
                await doctor.key("test-owner", "cmd+a")
            assert reconnect.value.code == "stale_token"
        finally:
            await owner.aclose(); await doctor.aclose()
            if proc.returncode is None: proc.terminate()
            await asyncio.wait_for(proc.communicate(), 5)
