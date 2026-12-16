"""Studio regressions. No board or running Studio instance required."""
import asyncio
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import server
from adb_bridge import AdbBridge
from eqdrc_para import EqdrcProfile, P_FS, p_eq, p_maxi, p_mbdrc
from mcp_server import MAX_LINE_BYTES


class StateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.st = server.StudioState(Path(temp.name), lan_mode=True, access_token="test")
        binding = patch.object(server, "STATE", self.st)
        binding.start()
        self.addCleanup(binding.stop)
        self.st.active_serial = "boardA"
        self.st.discovered_bins = [self.st.active_remote_path]
        self.st.adb.push_bin_atomic = AsyncMock(return_value={"ok": True, "written": True})
        self.st.adb.pull_bin = AsyncMock(return_value=self.st.profile.to_bytes())

    async def test_invalid_external_profiles_leave_state_intact(self):
        before = self.st.snapshot()
        for offset, value in [(P_FS, float("nan")), (1, 7), (3, 0), (p_eq(0, 0)+3, 0),
                              (p_maxi(0), 2), (p_mbdrc(0)+14, 1)]:
            profile = self.st.profile.clone()
            profile.raw[offset] = value
            with self.assertRaises(server.HTTPException) as exc:
                await server.upload_bin(server.UploadFile(io.BytesIO(profile.to_bytes())))
            self.assertEqual(exc.exception.status_code, 422)
        self.st.adb.pull_bin.return_value = profile.to_bytes()
        with self.assertRaises(server.HTTPException) as exc:
            await server.adb_pull()
        self.assertEqual(exc.exception.status_code, 422)
        self.assertEqual(self.st.snapshot(), before)
        self.assertFalse(self.st.history_stack)

    async def test_presets_are_valid_and_lossless(self):
        for path in server.PRESETS_DIR.glob("*.bin"):
            data = path.read_bytes()
            self.assertEqual(server.decode_external(data).to_bytes(), data)

    async def test_unbound_or_wrong_device_blocked(self):
        for fn in (server.adb_push, server.adb_pull):
            for serial, paths in [("boardB", [self.st.active_remote_path]), ("boardA", [])]:
                self.st.discovered_bins = paths
                with self.assertRaises(server.HTTPException) as exc:
                    await fn(server.DeviceSelectReq(serial=serial))
                self.assertEqual(exc.exception.status_code, 403)
        self.st.adb.push_bin_atomic.assert_not_called()
        self.st.adb.pull_bin.assert_not_called()

    async def test_edit_during_pull(self):
        started, finish = asyncio.Event(), asyncio.Event()

        async def slow_pull(*args, **kwargs):
            started.set()
            await finish.wait()
            return EqdrcProfile().to_bytes()

        self.st.adb.pull_bin = slow_pull
        task = asyncio.create_task(server.adb_pull())
        await asyncio.wait_for(started.wait(), 2)
        await server.patch_eq(server.EqPatchReq(bands=[{"band": 0, "gain": 4}]))
        finish.set()
        with self.assertRaises(server.HTTPException) as exc:
            await task
        self.assertEqual(exc.exception.status_code, 409)
        self.assertEqual(self.st.profile.raw[p_eq(0, 0)+4], 4)

    async def test_queued_push_after_switch(self):
        async with self.st.device_lock:
            task = asyncio.create_task(server.adb_push())
            await asyncio.sleep(0)
            self.st.device_generation += 1
        with self.assertRaises(server.HTTPException) as exc:
            await task
        self.assertEqual(exc.exception.status_code, 409)
        self.st.adb.push_bin_atomic.assert_not_called()

    async def test_dirty_based_on_output_bytes(self):
        await server.adb_push()
        await server.save_preset(server.PresetReq(name="saved"))
        self.assertFalse(self.st.snapshot()["unsynced"])
        await server.patch_eq(server.EqPatchReq(bands=[{"band": 0, "gain": 3}]))
        self.assertTrue(self.st.snapshot()["unsynced"])
        await server.undo()
        self.assertFalse(self.st.snapshot()["unsynced"])

    async def test_no_android_baseline(self):
        bridge = AdbBridge()
        bridge._run = AsyncMock(side_effect=[(0, "", ""), (1, "", "failed"),
                                             (0, "", ""), (0, "WRITE_OK", "")])
        result = await bridge.push_bin_atomic("android", "/vendor/etc/rkaudio_effect_eqdrc_48000hz_2ch.bin",
                                              self.st.profile.to_bytes(), "android")
        self.assertEqual(result["reload_status"], "unverified")
        self.assertTrue(result["written"])
        self.assertIsNone(result["reloaded"])


class ProtocolTests(unittest.TestCase):
    def test_large_line_drained(self):
        data = b"x" * (2 * MAX_LINE_BYTES) + b'\n{"jsonrpc":"2.0","method":"ping","id":7}\n'
        output = subprocess.check_output([sys.executable, str(server.BASE_DIR / "mcp_server.py")],
                                         input=data, timeout=5)
        error, pong = map(json.loads, output.splitlines())
        self.assertEqual(error["error"]["code"], -32600)
        self.assertEqual(pong["id"], 7)


class TransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_authenticated_http_and_ws(self):
        import socket
        import urllib.error
        import urllib.request
        import uvicorn
        import websockets

        state = server.StudioState(access_token="local-test", lan_mode=True)
        with patch.object(server, "STATE", state), socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            host = f"127.0.0.1:{sock.getsockname()[1]}"
            config = uvicorn.Config(server.app, log_level="error", lifespan="off")
            daemon = uvicorn.Server(config)
            task = asyncio.create_task(daemon.serve(sockets=[sock]))
            try:
                for _ in range(500):
                    if daemon.started:
                        break
                    await asyncio.sleep(0.01)
                self.assertTrue(daemon.started)
                def fetch(token):
                    req = urllib.request.Request(f"http://{host}/api/state",
                                                 headers={"X-Studio-Token": token})
                    with urllib.request.urlopen(req, timeout=3) as response:
                        return json.load(response)
                with self.assertRaises(urllib.error.HTTPError) as exc:
                    await asyncio.to_thread(fetch, "")
                self.assertEqual(exc.exception.code, 401)
                snapshot = await asyncio.to_thread(fetch, "local-test")
                self.assertTrue(snapshot["lan_mode"])
                self.assertTrue(snapshot["host_ip"])
                with self.assertRaises(websockets.exceptions.InvalidHandshake):
                    async with websockets.connect(f"ws://{host}/ws?token=wrong"):
                        self.fail("Unauthorized websocket accepted")
                async with websockets.connect(f"ws://{host}/ws?token=local-test") as ws:
                    msg = json.loads(await asyncio.wait_for(ws.recv(), 3))
                    self.assertEqual(msg["state"], snapshot)
            finally:
                daemon.should_exit = True
                await asyncio.wait_for(task, 5)


class BoardNetworkTests(unittest.TestCase):
    def test_default_route_first(self):
        from adb_bridge import board_network
        network = board_network("usb123", """default via 192.168.8.1 dev wlan0
1: lo: <UP>
    inet 127.0.0.1/8 scope host lo
2: eth0: <UP>
    inet 10.0.0.2/24 scope global eth0
3: wlan0: <UP>
    inet 192.168.8.5/24 scope global wlan0
ADB_PORT=5566""")
        self.assertEqual(network, {"ips": ["192.168.8.5", "10.0.0.2"], "port": 5566})

    def test_busybox_and_wireless_serial(self):
        from adb_bridge import board_network
        self.assertEqual(board_network("usb123", "wlan0 Link encap:Ethernet\n  inet addr:192.168.1.9 Mask:255.255.255.0")["ips"], ["192.168.1.9"])
        self.assertEqual(board_network("192.168.1.8:38401", ""), {"ips": ["192.168.1.8"], "port": 38401})
        self.assertEqual(board_network("usb123", "inet 127.0.0.1/8\ninet 169.254.1.1/16\ninet6 fe80::1/64")["ips"], [])
