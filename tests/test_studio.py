"""Comprehensive unit & integration tests for RK EQ/DRC Studio."""

import asyncio
import json
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from adb_bridge import AdbBridge, validate_remote_bin_path, validate_wireless_target
from eqdrc_para import (
    EQDRC_PARA_BYTES,
    EqdrcProfile,
    MB_BAND_BASES,
    P_LINK,
    SWITCH_OFFSETS,
    p_eq,
    p_maxi,
    p_mbdrc,
    p_pregain,
)
from mcp_server import call_studio_tool, handle_jsonrpc


class TestEqdrcStudio(unittest.TestCase):
    def test_bin_roundtrip_and_reserved_preservation(self):
        p = EqdrcProfile()
        p.raw[99] = 42.75
        p.raw[543] = -13.5
        # Reserved gap inside MBDRC ch1 (offset 200+100 + 25 = 325, between LOW and MED1)
        p.raw[325] = 7.25
        blob = p.to_bytes()
        self.assertEqual(len(blob), EQDRC_PARA_BYTES)
        p2 = EqdrcProfile.from_bytes(blob)
        self.assertEqual(p2.to_bytes(), blob)
        # Mutating CH0 EQ10 in LINK mode must NOT clobber reserved MBDRC gap in CH1
        p2.patch_eq_band(band=0, gain=2.0)
        self.assertAlmostEqual(p2.raw[325], 7.25, places=3)
        self.assertAlmostEqual(p2.raw[99], 42.75, places=3)
        self.assertAlmostEqual(p2.raw[543], -13.5, places=3)

        # Bypass should change ONLY the 4 bytes of eq10 switch
        before = p2.to_bytes()
        p_byp = p2.clone()
        p_byp.set_switches({"eq10": False})
        after = p_byp.to_bytes()
        diffs = [i for i in range(0, EQDRC_PARA_BYTES, 4) if before[i:i + 4] != after[i:i + 4]]
        self.assertEqual(diffs, [SWITCH_OFFSETS["eq10"] * 4])

    def test_surgical_inplace_edits_no_collateral_mutations(self):
        # Simulate official RK bin: LINK=1, CH1 has slightly different MBDRC/EQ values (e.g. LOW freq_start=0.0)
        p = EqdrcProfile()
        p.raw[P_LINK] = 1.0
        p.raw[p_mbdrc(1) + MB_BAND_BASES["LOW"]] = 0.0
        p.raw[p_mbdrc(0) + MB_BAND_BASES["HIGH"] + 1] = 24000.0
        p.raw[p_eq(1, 3) + 4] = -1.25
        p.validate()
        orig = list(p.raw)

        # 1. set_pregain touches ONLY p_pregain(0) and p_pregain(1)
        p_pg = p.clone()
        p_pg.set_pregain(-3.0)
        changed = {i for i in range(544) if p_pg.raw[i] != orig[i]}
        self.assertTrue(changed.issubset({p_pregain(0), p_pregain(1)}))

        # 2. patch_eq_band(0) touches ONLY B1 on CH0 and CH1
        p_eq0 = p.clone()
        p_eq0.patch_eq_band(0, gain=2.5)
        changed_eq = {i for i in range(544) if p_eq0.raw[i] != orig[i]}
        allowed_eq = {p_eq(ch, 0) + 4 for ch in (0, 1)}
        self.assertTrue(changed_eq.issubset(allowed_eq))
        self.assertAlmostEqual(p_eq0.raw[p_eq(1, 3) + 4], -1.25, places=3)
        self.assertAlmostEqual(p_eq0.raw[p_mbdrc(1) + MB_BAND_BASES["LOW"]], 0.0, places=3)

    def test_linked_field_byte_preservation(self):
        p = EqdrcProfile()
        p.raw[0] = 16000.0
        for ch in (0, 1):
            for b in range(10):
                i = p_eq(ch, b) + 2
                p.raw[i] = min(p.raw[i], 8000.0)
            p.raw[p_eq(ch, 9) + 2] = 8000.0
        p.raw[p_eq(1, 9) + 1] = 3.0
        p.raw[p_mbdrc(1) + 10] = 0.0
        p.raw[p_mbdrc(0) + 71] = 24000.0
        p.raw[p_maxi(1)] = -14.0
        data = bytearray(p.to_bytes())
        struct.pack_into("<I", data, 290 * 4, 0x7f800001)
        p = EqdrcProfile.from_bytes(bytes(data))
        p.validate()
        p.patch_eq_band(9)
        p.patch_mbdrc_band("LOW", {})
        p.patch_maximizer({})
        self.assertEqual(p.to_bytes(), data)
        for edit, offsets, value in [
            (lambda q: q.patch_eq_band(9, gain=2.5), (149, 199), 2.5),
            (lambda q: q.patch_mbdrc_band("LOW", {"gain_db": 3}), (212, 312), 3),
            (lambda q: q.patch_maximizer({"release": 123}), (402, 422), 123),
        ]:
            q = p.clone()
            edit(q)
            expected = bytearray(data)
            for offset in offsets:
                struct.pack_into("<f", expected, offset * 4, value)
            self.assertEqual(q.to_bytes(), expected)
            q.validate()

    def test_invalid_channel_rejected(self):
        p = EqdrcProfile()
        before = p.to_bytes()
        for bad_ch in (-1, 2, 99):
            with self.assertRaises(ValueError):
                p.patch_eq_band(band=0, ch=bad_ch, gain=3.0)
            with self.assertRaises(ValueError):
                p.set_pregain(-2.0, ch=bad_ch)
            with self.assertRaises(ValueError):
                p.patch_mbdrc_band("LOW", {"gain_db": 1.0}, ch=bad_ch)
            with self.assertRaises(ValueError):
                p.patch_maximizer({"threshold": -2.0}, ch=bad_ch)
        # CH1 rejected while LINK mode is enabled
        with self.assertRaises(ValueError):
            p.patch_eq_band(band=0, ch=1, gain=3.0)
        self.assertEqual(p.to_bytes(), before)

    def test_eq10_link_mirror_and_step_guard(self):
        p = EqdrcProfile()
        p.raw[P_LINK] = 1.0
        res = p.patch_eq_band(band=0, enable=True, filter_type="ButterHP", fc=85.0, q=0.71, gain=15.0, max_step_db=6.0)
        self.assertEqual(p.raw[p_eq(0, 0) + 1], 7.0)
        self.assertEqual(p.raw[p_eq(1, 0) + 1], 7.0)
        self.assertAlmostEqual(res["gain"], 6.0, places=2)

    def test_mbdrc_extreme_constraints(self):
        p = EqdrcProfile()
        # Exact Codex reproduction case: compress_start=-5, expand_end=-10, max_peak=-30
        p.patch_mbdrc_band("LOW", {
            "compress_start": -5.0,
            "expand_end": -10.0,
            "max_peak": -30.0,
            "noise_threshold": -5.0,
            "max_gain": 30.0,
        })
        s = p_mbdrc(0) + MB_BAND_BASES["LOW"]
        noise_thr, expand_end, comp_start, max_gain, max_peak = (
            p.raw[s + 6], p.raw[s + 5], p.raw[s + 4], p.raw[s + 7], p.raw[s + 8]
        )
        self.assertLess(noise_thr, expand_end)
        self.assertLess(expand_end, comp_start)
        self.assertLess(comp_start + max_gain, max_peak)

        p.patch_maximizer({"threshold": -0.5, "ceiling": -2.0})
        self.assertLess(p.raw[p_maxi(0) + 0], p.raw[p_maxi(0) + 1])

    def test_high_q_peak_detection(self):
        # Exact Codex reproduction case: Fs=48000, Fc=1000, Q=20, Gain=+6, Pregain=-4, Maxi OFF
        p = EqdrcProfile()
        p.set_switches({"eq10": True, "maximizer": False})
        p.set_pregain(-4.0)
        p.patch_eq_band(band=5, enable=True, filter_type="Parametric", fc=1000.0, q=20.0, gain=6.0)
        safety = p.to_dict(0)["safety"]
        self.assertGreaterEqual(safety["estimated_eq_peak_db"], 5.95)
        self.assertGreaterEqual(safety["effective_peak_db"], 1.95)
        self.assertTrue(safety["clipping_risk"])

    def test_unlinked_channel_safety(self):
        p = EqdrcProfile()
        p.raw[P_LINK] = 0.0
        p.set_switches({"eq10": True, "maximizer": False})
        p.patch_eq_band(band=4, ch=1, enable=True, filter_type="Parametric", fc=500.0, q=1.5, gain=5.0)
        summary = p.safety_summary()
        self.assertEqual(summary["worst_channel"], 1)
        self.assertTrue(summary["clipping_risk"])
        self.assertGreater(summary["effective_peak_db"], 4.5)

    def test_two_tier_safety_warning(self):
        p = EqdrcProfile()
        p.patch_eq_band(band=3, enable=True, filter_type="Parametric", fc=250.0, q=1.0, gain=5.0)
        s1 = p.to_dict(0)["safety"]
        self.assertFalse(s1["clipping_risk"])
        self.assertTrue(s1["limiter_overload"])

        p.set_switches({"maximizer": False})
        s2 = p.to_dict(0)["safety"]
        self.assertTrue(s2["clipping_risk"])
        self.assertFalse(s2["limiter_overload"])

    def test_remote_path_and_wireless_validation(self):
        self.assertEqual(
            validate_remote_bin_path("/usr/share/rkaudio/rkaudio_effect_eqdrc_48000hz_2ch.bin"),
            "/usr/share/rkaudio/rkaudio_effect_eqdrc_48000hz_2ch.bin",
        )
        for bad_path in (
            "/etc/passwd",
            "/usr/share/rkaudio/../../etc/shadow.bin",
            "-s/usr/share/rkaudio/a.bin",
            "relative/path.bin",
            "/usr/share/rkaudio/not_a_bin.txt",
        ):
            with self.assertRaises(ValueError):
                validate_remote_bin_path(bad_path)

        self.assertEqual(validate_wireless_target("192.168.1.50"), "192.168.1.50:5555")
        self.assertEqual(validate_wireless_target("[::1]:5555"), "[::1]:5555")
        for bad_host in ("--flag", "192.168.1.50:99999", "192.168.1.50; rm -rf /"):
            with self.assertRaises(ValueError):
                validate_wireless_target(bad_host)

    def test_linux_reload_unverified_and_android_stale_log(self):
        async def run():
            bridge = AdbBridge()
            # 1. Linux push returns written=True, reload_status='unverified', reloaded=None
            bridge._run = AsyncMock(side_effect=[
                (0, "", ""),  # symlink check
                (0, "", ""),  # adb push
                (0, "", ""),  # mv && sync
            ])
            res_linux = await bridge.push_bin_atomic(
                "rk3308", "/usr/share/rkaudio/test.bin", EqdrcProfile().to_bytes(), os_type="linux"
            )
            self.assertTrue(res_linux["ok"])
            self.assertTrue(res_linux["written"])
            self.assertIsNone(res_linux["reloaded"])
            self.assertEqual(res_linux["reload_status"], "unverified")

            # 2. Android push with ONLY stale baseline log must NOT report verified
            stale_line = "12-16 12:00:00.123  100  200 D eqdrc : reload profile from tuner"
            bridge._run = AsyncMock(side_effect=[
                (0, "", ""),          # symlink check
                (0, stale_line, ""),  # baseline logcat
                (0, "", ""),          # adb push
                (0, "WRITE_OK", ""),  # verified Android write
                (0, stale_line, ""),  # poll 1 (still stale)
                (0, stale_line, ""),  # poll 2
                (0, stale_line, ""),  # poll 3
                (0, stale_line, ""),  # poll 4
                (0, stale_line, ""),  # poll 5
            ])
            old_sleep = asyncio.sleep
            asyncio.sleep = AsyncMock()
            try:
                res_and = await bridge.push_bin_atomic(
                    "and01", "/vendor/etc/rkaudio_effect_eqdrc_48000hz_2ch.bin", EqdrcProfile().to_bytes(), os_type="android"
                )
            finally:
                asyncio.sleep = old_sleep
            self.assertTrue(res_and["ok"])
            self.assertFalse(res_and["reloaded"])
            self.assertEqual(res_and["reload_status"], "timeout")

        asyncio.run(run())

    def test_probe_busybox_rockaa(self):
        async def run():
            bridge = AdbBridge()
            bridge._run = AsyncMock(side_effect=[
                (0, "", ""),  # getprop (empty -> Linux)
                (0, "Linux 5.10.226", ""),  # uname
                (0, "/userdata/rockaa/eqdrc/eqdrc_48000hz_2ch.bin\n/usr/share/rkaudio/rkaudio_effect_eqdrc_48000hz_2ch.bin", ""),
                (0, '{"para_path": "/userdata/rockaa/eqdrc/eqdrc_48000hz_2ch.bin"}', ""),
                (0, "/userdata/rockaa/lib/librkaudio_effect_eqdrc.so", ""),
            ])
            info = await bridge.probe_device("rk3308")
            self.assertEqual(info.os_type, "linux")
            self.assertEqual(info.target_path, "/userdata/rockaa/eqdrc/eqdrc_48000hz_2ch.bin")
            self.assertEqual(info.warnings, [])

        asyncio.run(run())

    def test_mcp_initialize_tools_and_error_handling(self):
        init_resp = handle_jsonrpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "rk-eqdrc-studio")

        list_resp = handle_jsonrpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tool_names = [t["name"] for t in list_resp["result"]["tools"]]
        for expected in ("get_eqdrc_state", "patch_eq_bands", "pull_from_device", "set_ab_baseline", "push_to_device", "undo_last_change"):
            self.assertIn(expected, tool_names)

        # Invalid non-dict JSON-RPC request returns -32600 instead of crashing
        bad_resp = handle_jsonrpc(["not", "a", "dict"])
        self.assertEqual(bad_resp["error"]["code"], -32600)

        # Backend ok=False sets isError=True
        err_call = handle_jsonrpc(
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "push_to_device", "arguments": {}}},
            executor=lambda name, args: {"ok": False, "error": "no device"},
        )
        self.assertTrue(err_call["result"]["isError"])

        # Offline Studio returns actionable Chinese guidance
        offline = call_studio_tool("get_eqdrc_state", {}, studio_url="http://127.0.0.1:1")
        self.assertFalse(offline["ok"])
        self.assertIn("server.py", offline["error"])

    def test_fastapi_batch_rollback_lan_auth_and_concurrent_push(self):
        try:
            import server
        except ImportError:
            self.skipTest("fastapi not installed in current interpreter")

        async def run():
            with tempfile.TemporaryDirectory() as td:
                old_state = server.STATE
                st = server.StudioState(presets_dir=Path(td), access_token="secret-tok", lan_mode=True)
                server.STATE = st
                try:
                    # 1. Duplicate band in single EQ batch rejected with 422
                    req_dup = server.EqPatchReq(
                        channel=0,
                        bands=[server.EqPatchItem(band=1, gain=4.0), server.EqPatchItem(band=1, gain=4.0)],
                        source="mcp",
                    )
                    with self.assertRaises(server.HTTPException) as ctx:
                        await server.patch_eq(req_dup)
                    self.assertEqual(ctx.exception.status_code, 422)

                    # 2. Copy-on-write rollback: band 0 valid (+5dB), band 1 invalid filter_type -> profile unchanged!
                    before_bytes = st.profile.to_bytes()
                    before_rev = st.revision
                    req_bad = server.EqPatchReq(
                        channel=0,
                        bands=[
                            server.EqPatchItem(band=0, gain=5.0),
                            server.EqPatchItem(band=1, filter_type="NoSuchFilter"),
                        ],
                        source="ui",
                    )
                    with self.assertRaises(server.HTTPException) as ctx2:
                        await server.patch_eq(req_bad)
                    self.assertEqual(ctx2.exception.status_code, 422)
                    self.assertEqual(st.profile.to_bytes(), before_bytes)
                    self.assertEqual(st.revision, before_rev)
                    self.assertEqual(len(st.history_stack), 0)

                    # 3. LAN mode rejects Android root unless explicitly enabled
                    with self.assertRaises(server.HTTPException) as ctx3:
                        await server.adb_prepare_android(server.DeviceSelectReq(serial="and01"))
                    self.assertEqual(ctx3.exception.status_code, 403)

                    # 4. Concurrent push snapshot freezes slot='baseline' even if client switches to 'current' mid-push
                    st.active_serial = "rk3308"
                    st.active_remote_path = "/usr/share/rkaudio/rkaudio_effect_eqdrc_48000hz_2ch.bin"
                    st.discovered_bins = [st.active_remote_path]
                    st.active_slot = "baseline"
                    push_started = asyncio.Event()
                    allow_finish = asyncio.Event()

                    async def fake_push(serial, path, data, os_type, allowed_bins=None):
                        push_started.set()
                        await allow_finish.wait()
                        return {"ok": True, "written": True, "reloaded": None, "reload_status": "unverified", "reload_log": "ok"}

                    st.adb.push_bin_atomic = fake_push
                    push_task = asyncio.create_task(server.adb_push(source="ui"))
                    await push_started.wait()
                    # Mid-push: another client switches to B (current)
                    await server.select_ab(server.AbSelectReq(slot="current", source="ui"))
                    allow_finish.set()
                    push_res = await push_task
                    self.assertEqual(push_res["slot"], "baseline")

                    # 5. Stale pull rejected with 409 when device_generation changes mid-pull
                    pull_started = asyncio.Event()
                    allow_pull = asyncio.Event()

                    async def fake_pull(serial, path, allowed_bins=None):
                        pull_started.set()
                        await allow_pull.wait()
                        return EqdrcProfile().to_bytes()

                    st.adb.pull_bin = fake_pull
                    pull_task = asyncio.create_task(server.adb_pull(source="adb"))
                    await pull_started.wait()
                    st.device_generation += 1  # simulate device switch
                    allow_pull.set()
                    with self.assertRaises(server.HTTPException) as ctx4:
                        await pull_task
                    self.assertEqual(ctx4.exception.status_code, 409)
                finally:
                    server.STATE = old_state

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
