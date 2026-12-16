"""Exercise tuner path selection and the actual write script without an ADB device."""
import hashlib
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from adb_bridge import AdbBridge, _android_write_script
from eqdrc_para import EqdrcProfile
import server

DEFAULT = "/vendor/etc/rkaudio_effect_eqdrc_48000hz_2ch.bin"
OTHER = DEFAULT.replace("48000", "44100")
PRESET = DEFAULT.replace(".bin", "_meeting.bin")
NESTED = DEFAULT.replace("/etc/", "/etc/rockaa/eqdrc/")
SAVED = DEFAULT.replace("/vendor/etc/", "/data/vendor/audio/")


class AndroidTests(unittest.IsolatedAsyncioTestCase):
    async def test_prefer_matching_default(self):
        state = server.StudioState()
        state.profile.raw[0] = 44100.0
        state.adb.read_network = AsyncMock(return_value={})
        state.adb._run = AsyncMock(side_effect=[
            (0, "14", ""), (0, "userdebug", ""), (0, "Enforcing", ""),
            (0, "\n".join((PRESET, NESTED, DEFAULT, OTHER)), ""), (0, SAVED, "")
        ])
        with patch.object(server, "STATE", state):
            result = await server.adb_probe(server.DeviceSelectReq(serial="dummy"))
        self.assertEqual(result["target_path"], OTHER)
        self.assertEqual(state.active_remote_path, OTHER)
        self.assertIn(SAVED, state.discovered_bins)
        self.assertTrue(any("/data/vendor/audio/" in msg for msg in result["warnings"]))

    async def test_invalid_targets_never_written(self):
        bridge = AdbBridge()
        bridge._run = AsyncMock()
        data = EqdrcProfile().to_bytes()
        for name in (PRESET, SAVED, NESTED, OTHER, DEFAULT):
            result = await bridge.push_bin_atomic("dummy", name, data, "android",
                                                   allowed_bins=[PRESET, SAVED, NESTED, OTHER])
            self.assertEqual(result["stage"], "android_target")
        bridge._run.assert_not_called()

    async def test_android_verified_only_after_new_log(self):
        bridge = AdbBridge()
        bridge._run = AsyncMock(side_effect=[
            (0, "", ""), (0, "", ""), (0, "", ""), (0, "WRITE_OK", ""),
            (0, "eqdrc_fx_process: reload profile from tuner", "")
        ])
        with patch("adb_bridge.asyncio.sleep", new=AsyncMock()):
            result = await bridge.push_bin_atomic("dummy", DEFAULT, EqdrcProfile().to_bytes(), "android")
        self.assertEqual(result["reload_status"], "verified")
        self.assertIn("conv=notrunc", bridge._run.call_args_list[3].args[0][-1])

    async def test_linux_rename(self):
        bridge = AdbBridge()
        bridge._run = AsyncMock(return_value=(0, "", ""))
        await bridge.push_bin_atomic("dummy", "/usr/share/rkaudio/sample.bin", EqdrcProfile().to_bytes())
        self.assertTrue(bridge._run.call_args.args[0][-1].startswith("mv -f "))


class WriteScriptTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.src = Path(td.name) / "temp file"
        self.dst = Path(td.name) / "profile"
        self.old = EqdrcProfile().to_bytes()
        p = EqdrcProfile()
        p.set_pregain(-5)
        self.new = p.to_bytes()
        self.src.write_bytes(self.new)
        self.dst.write_bytes(self.old)
        self.inode = self.dst.stat().st_ino
        self.backup = Path(str(self.src) + ".bak")

    def write(self, inject=""):
        cmd = _android_write_script(str(self.src), str(self.dst), hashlib.sha256(self.new).hexdigest())
        # Avoid flushing unrelated disks in tests.
        result = subprocess.run(["sh", "-c", "sync() { :; }\n" + inject + "\n" + cmd],
                                capture_output=True, text=True, timeout=5)
        self.assertEqual(self.dst.stat().st_ino, self.inode)
        self.assertFalse(self.src.exists())
        return result

    def test_write_keeps_inode(self):
        result = self.write()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.dst.read_bytes(), self.new)
        self.assertFalse(self.backup.exists())

    def test_bad_upload_does_not_touch_target(self):
        for bad in (b"short", self.old):
            self.src.write_bytes(bad)
            self.assertEqual(self.write().returncode, 10)
            self.assertEqual(self.dst.read_bytes(), self.old)

    def test_corrupt_write_restores_backup(self):
        result = self.write('dd() { command dd "$@" 2>/dev/null; if [ "$1" = "if=$src" ]; then printf X > "$dst"; fi; }')
        self.assertEqual(result.returncode, 14, result.stderr)
        self.assertEqual(self.dst.read_bytes(), self.old)
        self.assertFalse(self.backup.exists())

    def test_failed_restore_retains_backup(self):
        result = self.write('dd() { printf X > "$dst"; return 1; }')
        self.assertEqual(result.returncode, 15)
        self.assertEqual(self.backup.read_bytes(), self.old)
