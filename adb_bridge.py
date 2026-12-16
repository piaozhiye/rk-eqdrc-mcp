"""USB and wireless ADB bridge for Rockchip Linux and Android boards."""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import struct
import os
import posixpath
import re
import shlex
import tempfile
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


from eqdrc_para import EQDRC_PARA_BYTES


ALLOWED_BIN_PREFIXES = (
    "/usr/share/rkaudio/",
    "/etc/rkaudio/",
    "/vendor/etc/",
    "/data/vendor/audio/",
    "/userdata/",
    "/opt/",
    "/oem/",
    "/data/",
)


def validate_serial(serial: str) -> str:
    s = serial.strip()
    if not s or s.startswith("-") or not re.fullmatch(r"[A-Za-z0-9._:\-\[\]]+", s):
        raise ValueError(f"Invalid ADB serial: {serial!r}")
    return s


def validate_wireless_target(host_port: str) -> str:
    raw = host_port.strip()
    if not raw or raw.startswith("-") or any(c.isspace() for c in raw):
        raise ValueError("无效的无线 ADB 地址")
    host = raw
    port_str = "5555"
    if raw.startswith("["):
        m = re.fullmatch(r"\[([^\]]+)\](?::(\d+))?", raw)
        if not m:
            raise ValueError("无效的 IPv6 地址格式，应为 [ip]:port")
        host, port_str = m.group(1), m.group(2) or "5555"
        ipaddress.ip_address(host)
    else:
        if raw.count(":") == 1:
            host, port_str = raw.rsplit(":", 1)
        elif raw.count(":") > 1:
            ipaddress.ip_address(raw)
            return f"[{raw}]:5555"
        if not re.fullmatch(r"[A-Za-z0-9.\-]+", host):
            raise ValueError("无效的主机名或 IP 地址")
    port = int(port_str)
    if not (1 <= port <= 65535):
        raise ValueError("端口号必须在 1..65535 之间")
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def validate_remote_bin_path(remote_path: str, allowed_bins: Optional[List[str]] = None) -> str:
    p = remote_path.strip()
    if not p or p.startswith("-") or not p.startswith("/"):
        raise ValueError("目标路径必须为合法绝对路径")
    if "\x00" in p or "\n" in p or "\r" in p:
        raise ValueError("目标路径包含非法控制字符")
    if ".." in p.split("/"):
        raise ValueError("目标路径不允许包含 '..'")
    norm = posixpath.normpath(p)
    if not norm.endswith(".bin"):
        raise ValueError("目标路径必须为 .bin 文件")
    if allowed_bins and norm in allowed_bins:
        return norm
    if any(norm.startswith(prefix) for prefix in ALLOWED_BIN_PREFIXES):
        return norm
    raise ValueError(f"目标路径不在允许目录范围内: {norm}")


def _dedup_paths(paths: List[str]) -> List[str]:
    seen = set()
    out = []
    for p in paths:
        s = p.strip()
        if s and s.startswith("/") and s not in seen:
            seen.add(s)
            out.append(s)
    return out


ANDROID_PROFILE = re.compile(r"/vendor/etc/rkaudio_effect_eqdrc_([0-9]+)hz_([0-9]+)ch\.bin")


def android_profile_path(data: bytes) -> str:
    fs, _, _, channels = struct.unpack_from("<4f", data)
    if not (8000 <= fs <= 192000 and fs.is_integer() and channels in (1, 2)):
        raise ValueError("Android 目标文件的采样率或声道数无效")
    return f"/vendor/etc/rkaudio_effect_eqdrc_{int(fs)}hz_{int(channels)}ch.bin"


def _android_write_script(tmp: str, target: str, digest: str) -> str:
    # One non-truncating write on the existing inode triggers tuner.c IN_MODIFY.
    # The backup survives an unsuccessful restore or a lost shell connection.
    return f"""src={shlex.quote(tmp)}
dst={shlex.quote(target)}
bak="$src.bak"
size={EQDRC_PARA_BYTES}
umask 077
hash_file() {{
    result=$(sha256sum "$1") || return 1
    echo "${{result%% *}}"
}}
valid_file() {{
    [ -f "$1" ] && [ ! -L "$1" ] && [ "$(wc -c < "$1")" -eq "$size" ]
}}
write_and_check() {{
    dd if="$1" of="$dst" bs="$size" count=1 conv=notrunc &&
    sync && valid_file "$dst" && [ "$(hash_file "$dst")" = "$2" ]
}}
trap 'rm -f "$src"' EXIT
valid_file "$src" && [ "$(hash_file "$src")" = "{digest}" ] || exit 10
valid_file "$dst" && [ ! -e "$bak" ] && [ ! -L "$bak" ] || exit 11
old=$(hash_file "$dst") && [ -n "$old" ] || exit 12
cp "$dst" "$bak" && valid_file "$bak" && [ "$(hash_file "$bak")" = "$old" ] || exit 13
if write_and_check "$src" "{digest}"; then
    rm -f "$bak"
    echo WRITE_OK
elif write_and_check "$bak" "$old"; then
    rm -f "$bak"
    echo RESTORED
    exit 14
else
    echo RESTORE_FAILED
    exit 15
fi"""


def _choose_preferred_bin(candidates: List[str], active_refs: List[str], fallback: str) -> str:
    for ref in active_refs:
        if ref in candidates:
            return ref
    for preferred_name in ("rkaudio_effect_eqdrc_48000hz_2ch.bin", "eqdrc_48000hz_2ch.bin"):
        for c in candidates:
            if os.path.basename(c) == preferred_name:
                return c
    if candidates:
        return candidates[0]
    if active_refs:
        return active_refs[0]
    return fallback


def board_network(serial: str, output: str) -> Dict[str, Any]:
    """Read IPv4 from iproute2 / BusyBox ip or ifconfig, preferring the default interface."""
    default = re.search(r"(?m)^default\b.*?\bdev\s+(\S+)", output)
    port = re.search(r"(?m)^ADB_PORT=(\d+)$", output)
    tcp_port = int(port[1]) if port and 0 < int(port[1]) <= 65535 else None
    addresses = {}
    def add(ip: str, name: str) -> None:
        try:
            addr = ipaddress.IPv4Address(ip)
        except ValueError:
            return
        if not (addr.is_loopback or addr.is_link_local or addr.is_multicast or addr.is_unspecified or addr.is_reserved):
            addresses.setdefault(ip, name)

    endpoint = re.fullmatch(r"([\d.]+):(\d{1,5})", serial)
    if endpoint and 0 < int(endpoint[2]) <= 65535:
        add(endpoint[1], "ADB")
        if addresses:
            tcp_port = int(endpoint[2])
    iface = ""
    for line in output.splitlines():
        header = re.match(r"^\d+:\s+([^:@\s]+)|^([^:\s]+):?\s+(?:Link encap|flags=)", line)
        if header:
            iface = header[1] or header[2]
        match = re.search(r"\binet\s+(?:addr:)?([\d.]+)", line)
        if match:
            add(match[1], iface)
    def rank(ip: str) -> int:
        name = addresses[ip]
        if name == "ADB":
            return 0
        if default and name == default[1]:
            return 1
        return 2 if name.startswith(("wl", "eth", "en")) else 3

    ips = sorted(addresses, key=rank)
    return {"ips": ips, "port": tcp_port}


@dataclass
class DeviceInfo:
    serial: str
    state: str
    os_type: str = "unknown"  # "android" | "linux" | "unknown"
    os_version: str = ""
    build_type: str = ""
    selinux: str = ""
    target_path: str = ""
    vendor_bins: List[str] = None
    data_override_bins: List[str] = None
    warnings: List[str] = None

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["vendor_bins"] = self.vendor_bins or []
        d["data_override_bins"] = self.data_override_bins or []
        d["warnings"] = self.warnings or []
        return d


class AdbBridge:
    def __init__(self, adb_bin: str = "adb"):
        self.adb_bin = adb_bin
        self._push_lock = asyncio.Lock()

    async def _run(self, args: List[str], timeout: float = 10.0) -> Tuple[int, str, str]:
        proc = await asyncio.create_subprocess_exec(
            self.adb_bin,
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            try:
                await proc.wait()
            except Exception:
                pass
            return (-1, "", f"adb command timed out after {timeout}s")
        return (
            proc.returncode or 0,
            stdout.decode("utf-8", errors="replace").strip(),
            stderr.decode("utf-8", errors="replace").strip(),
        )

    async def connect_wireless(self, host_port: str) -> Dict[str, Any]:
        try:
            target = validate_wireless_target(host_port)
        except ValueError as exc:
            return {"ok": False, "target": host_port, "message": str(exc)}
        rc, out, err = await self._run(["connect", target], timeout=8.0)
        low = (out or "").lower()
        ok = rc == 0 and ("connected to" in low or "already connected" in low) and "unable to connect" not in low and "failed" not in low
        return {"ok": ok, "target": target, "message": out or err}

    async def read_network(self, serial: str) -> Dict[str, Any]:
        serial = validate_serial(serial)
        _, output, _ = await self._run([
            "-s", serial, "shell",
            "ip -4 route 2>/dev/null; ip -4 addr show 2>/dev/null || ifconfig 2>/dev/null; "
            "echo ADB_PORT=$(getprop service.adb.tcp.port 2>/dev/null)"
        ], timeout=3.0)
        return board_network(serial, output)

    async def list_devices(self) -> List[Dict[str, Any]]:
        rc, out, err = await self._run(["devices"])
        if rc != 0:
            raise RuntimeError(f"adb devices failed: {err or out}")
        devices = []
        for line in out.splitlines()[1:]:
            parts = line.strip().split()
            if len(parts) >= 2:
                devices.append({"serial": parts[0], "state": parts[1]})
        online = [d for d in devices if d["state"] == "device"]
        results = await asyncio.gather(*(self.read_network(d["serial"]) for d in online),
                                       return_exceptions=True)
        for device, network in zip(online, results):
            if isinstance(network, dict):
                device["network"] = network
        return devices

    async def probe_device(self, serial: str) -> DeviceInfo:
        serial = validate_serial(serial)
        info = DeviceInfo(serial=serial, state="device", vendor_bins=[], data_override_bins=[], warnings=[])
        rc, android_ver, _ = await self._run(["-s", serial, "shell", "getprop ro.build.version.release"])
        if rc == 0 and android_ver:
            info.os_type = "android"
            info.os_version = f"Android {android_ver}"
            _, info.build_type, _ = await self._run(["-s", serial, "shell", "getprop ro.build.type"])
            _, info.selinux, _ = await self._run(["-s", serial, "shell", "getenforce"])

            _, vendor_ls, _ = await self._run(
                [
                    "-s", serial, "shell",
                    "ls /vendor/etc/*eqdrc*.bin /vendor/etc/rockaa*/eqdrc/*eqdrc*.bin "
                    "/data/rockaa*/eqdrc/*eqdrc*.bin 2>/dev/null",
                ]
            )
            info.vendor_bins = _dedup_paths(vendor_ls.splitlines())

            _, data_ls, _ = await self._run(
                ["-s", serial, "shell", "ls /data/vendor/audio/*eqdrc*.bin 2>/dev/null"]
            )
            info.data_override_bins = _dedup_paths(data_ls.splitlines())

            all_bins = _dedup_paths(info.vendor_bins + info.data_override_bins)
            defaults = [path for path in info.vendor_bins if ANDROID_PROFILE.fullmatch(path)]
            info.vendor_bins = all_bins
            info.target_path = _choose_preferred_bin(defaults, [], "")
            if not defaults:
                info.warnings.append("未找到 Android tuner 默认文件，其他预设只能拉取，不能实时下发。")
            else:
                info.warnings.append("请确认实际播放链路的采样率和声道数与目标文件一致。")
            if not all_bins:
                info.warnings.append("未在 /vendor/etc/、/data/vendor/audio/ 或 rockaa 目录发现 eqdrc .bin，请确认固件已开启 EQDRC")

            if info.data_override_bins:
                info.warnings.append(
                    f"检测到 /data/vendor/audio/ 存在覆盖配置 ({', '.join(info.data_override_bins)})，"
                    "Android 初始化会优先加载该目录，建议清理或确认当前生效路径。"
                )
            if info.build_type and info.build_type not in ("userdebug", "eng"):
                info.warnings.append(f"当前固件为 {info.build_type} 版本，可能无法执行 adb root/remount。")
            if info.selinux.lower() == "enforcing":
                info.warnings.append("SELinux 当前为 Enforcing，请先点击“Android 提权”执行 setenforce 0。")
        else:
            info.os_type = "linux"
            _, uname, _ = await self._run(["-s", serial, "shell", "uname -sr"])
            info.os_version = uname or "Rockchip Linux"
            _, linux_ls, _ = await self._run(
                [
                    "-s", serial, "shell",
                    "ls /usr/share/rkaudio/*eqdrc*.bin /etc/rkaudio/*eqdrc*.bin "
                    "/userdata/rockaa*/eqdrc/*eqdrc*.bin /opt/rockaa*/eqdrc/*eqdrc*.bin "
                    "/oem/rockaa*/eqdrc/*eqdrc*.bin /data/rockaa*/eqdrc/*eqdrc*.bin "
                    "/userdata/eqdrc/*eqdrc*.bin 2>/dev/null",
                ]
            )
            discovered = _dedup_paths(linux_ls.splitlines())

            # Read config files and parse para_path in Python (BusyBox-safe, no grep -hE)
            _, ref_out, _ = await self._run(
                [
                    "-s", serial, "shell",
                    "cat /etc/asound.conf /root/.asoundrc "
                    "/userdata/rockaa*/conf/*eqdrc*.json /opt/rockaa*/conf/*eqdrc*.json "
                    "/oem/rockaa*/conf/*eqdrc*.json /data/rockaa*/conf/*eqdrc*.json 2>/dev/null",
                ]
            )
            active_refs = _dedup_paths(re.findall(r'para_path["\s:=]+(/[^"\s,]+\.bin)', ref_out))
            info.vendor_bins = _dedup_paths(active_refs + discovered)
            info.target_path = _choose_preferred_bin(
                discovered,
                active_refs,
                "/usr/share/rkaudio/rkaudio_effect_eqdrc_48000hz_2ch.bin",
            )
            if not info.vendor_bins:
                info.warnings.append("未在 /usr/share/rkaudio/ 或 rockaa/eqdrc/ 发现 .bin，请手动确认目标路径。")
            _, plugin_check, _ = await self._run(
                [
                    "-s", serial, "shell",
                    "ls /usr/lib/alsa-lib/*eqdrc* /usr/lib64/alsa-lib/*eqdrc* "
                    "/usr/lib/aarch64-linux-gnu/alsa-lib/*eqdrc* "
                    "/usr/lib/librkaudio_effect_eqdrc.so /userdata/rockaa*/lib/librkaudio_effect_eqdrc.so "
                    "/opt/rockaa*/lib/librkaudio_effect_eqdrc.so 2>/dev/null",
                ]
            )
            if not plugin_check:
                info.warnings.append("未检测到 ALSA pcm_eqdrc 或 RockAA EQDRC 算法库，推送 .bin 后可能不会生效。")

        return info

    async def prepare_android(self, serial: str) -> Dict[str, Any]:
        serial = validate_serial(serial)
        steps = []
        for cmd in (["-s", serial, "root"], ["-s", serial, "remount"], ["-s", serial, "shell", "setenforce 0"]):
            rc, out, err = await self._run(cmd, timeout=15.0)
            steps.append({"cmd": "adb " + " ".join(cmd), "rc": rc, "out": out, "err": err})
            if cmd[-1] == "root":
                await asyncio.sleep(1.0)
        return {"ok": all(s["rc"] == 0 for s in steps), "steps": steps}

    async def pull_bin(self, serial: str, remote_path: str, allowed_bins: Optional[List[str]] = None) -> bytes:
        serial = validate_serial(serial)
        remote_path = validate_remote_bin_path(remote_path, allowed_bins=allowed_bins)
        with tempfile.TemporaryDirectory(prefix="eqdrc_pull_") as td:
            local = Path(td) / "pulled.bin"
            rc, out, err = await self._run(["-s", serial, "pull", remote_path, str(local)], timeout=15.0)
            if rc != 0 or not local.exists():
                raise RuntimeError(f"adb pull failed ({remote_path}): {err or out}")
            return local.read_bytes()

    async def push_bin_atomic(
        self,
        serial: str,
        remote_path: str,
        data: bytes,
        os_type: str = "linux",
        allowed_bins: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        serial = validate_serial(serial)
        remote_path = validate_remote_bin_path(remote_path, allowed_bins=allowed_bins)
        if len(data) != EQDRC_PARA_BYTES:
            raise ValueError("参数文件必须为 2176 字节")
        if os_type == "android":
            expected = android_profile_path(data)
            if remote_path != expected or (allowed_bins is not None and expected not in allowed_bins):
                return {"ok": False, "written": False, "reloaded": False,
                        "stage": "android_target", "reload_status": "failed",
                        "error": f"当前参数需要已探测的 {expected}，请确认播放格式和目标路径"}
        async with self._push_lock:
            remote_dir = posixpath.dirname(remote_path) or "/"
            remote_name = posixpath.basename(remote_path)
            remote_tmp = f"{remote_dir}/.{remote_name}.{uuid.uuid4().hex}.tmp"

            # Reject symlink targets on device to avoid overwriting unexpected locations
            rc_sym, sym_out, _ = await self._run(
                ["-s", serial, "shell", f"if [ -L {shlex.quote(remote_path)} ]; then echo SYMLINK; fi"],
                timeout=5.0,
            )
            if rc_sym != 0 or "SYMLINK" in sym_out:
                return {
                    "ok": False,
                    "written": False,
                    "stage": "symlink_check",
                    "error": f"目标是符号链接或无法检查路径: {remote_path}",
                    "reloaded": False,
                    "reload_status": "failed",
                }

            # Capture Android logcat baseline before push (avoids stale same-second matches)
            baseline_matches: List[str] = []
            if os_type == "android":
                rc_log0, log0, _ = await self._run(
                    ["-s", serial, "logcat", "-d", "-t", "200", "-s", "eqdrc:D", "*:S"],
                    timeout=5.0,
                )
                if rc_log0 == 0 and log0:
                    baseline_matches = [ln for ln in log0.splitlines() if "reload profile from tuner" in ln]

            with tempfile.TemporaryDirectory(prefix="eqdrc_push_") as td:
                local = Path(td) / remote_name
                local.write_bytes(data)
                rc1, out1, err1 = await self._run(["-s", serial, "push", str(local), remote_tmp], timeout=15.0)
                if rc1 != 0:
                    await self._run(["-s", serial, "shell", f"rm -f {shlex.quote(remote_tmp)}"], timeout=5.0)
                    return {
                        "ok": False,
                        "written": False,
                        "stage": "push_tmp",
                        "error": err1 or out1,
                        "reloaded": False,
                        "reload_status": "failed",
                    }

            if os_type == "android":
                cmd = _android_write_script(remote_tmp, remote_path, hashlib.sha256(data).hexdigest())
            else:
                cmd = f"mv -f {shlex.quote(remote_tmp)} {shlex.quote(remote_path)} && sync"
            rc2, out2, err2 = await self._run(["-s", serial, "shell", cmd], timeout=15.0)
            marker = out2.strip().splitlines()[-1] if out2.strip() else ""
            if os_type == "android" and (rc2 or marker != "WRITE_OK"):
                restored = marker == "RESTORED"
                untouched = rc2 in (10, 11, 12, 13)
                if restored:
                    error = "写入或校验失败，原始文件已恢复并校验"
                elif untouched:
                    error = "临时文件、目标文件或备份校验失败，未写入目标"
                else:
                    error = f"无法确认写入或恢复结果，请检查板端文件和备份 {remote_tmp}.bak"
                return {"ok": False, "written": False if restored or untouched else None,
                        "stage": "android_write", "restored": restored, "error": error,
                        "reloaded": None, "reload_status": "failed"}
            if rc2 != 0:
                await self._run(["-s", serial, "shell", f"rm -f {shlex.quote(remote_tmp)}"], timeout=5.0)
                return {"ok": False, "written": False, "stage": "atomic_mv",
                        "error": err2 or out2, "reloaded": False, "reload_status": "failed"}

            if os_type != "android" or rc_log0 != 0:
                return {
                    "ok": True,
                    "written": True,
                    "remote_path": remote_path,
                    "reloaded": None,
                    "reload_status": "unverified",
                    "reload_log": ("已写入，但无法建立 Android 日志基线" if os_type == "android"
                                   else "已原子写入 .bin（Linux inotify 消费状态未直接回传，请确认播放链路运行中）"),
                }

            # Android: poll logcat up to ~2.25s for NEW reload confirmation beyond baseline
            matched_line: Optional[str] = None
            deadline = asyncio.get_running_loop().time() + 2.5
            logcat_failed = False
            for _ in range(5):
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    break
                await asyncio.sleep(min(0.45, remaining))
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    break
                rc_log, log_out, _ = await self._run(
                    ["-s", serial, "logcat", "-d", "-t", "200", "-s", "eqdrc:D", "*:S"],
                    timeout=remaining,
                )
                if rc_log != 0:
                    logcat_failed = True
                    continue
                cur_matches = [ln for ln in log_out.splitlines() if "reload profile from tuner" in ln]
                if len(cur_matches) > len(baseline_matches):
                    matched_line = cur_matches[-1]
                    break
                # Handle ring-buffer rollover where count stayed equal but tail line changed
                if cur_matches and (not baseline_matches or cur_matches[-1] != baseline_matches[-1]):
                    matched_line = cur_matches[-1]
                    break

            if matched_line:
                return {
                    "ok": True,
                    "written": True,
                    "remote_path": remote_path,
                    "reloaded": True,
                    "reload_status": "verified",
                    "reload_log": matched_line,
                }
            if logcat_failed:
                return {
                    "ok": True,
                    "written": True,
                    "remote_path": remote_path,
                    "reloaded": None,
                    "reload_status": "unverified",
                    "reload_log": "logcat 读取失败，无法确认 Android 热重载状态",
                }
            return {
                "ok": True,
                "written": True,
                "remote_path": remote_path,
                "reloaded": False,
                "reload_status": "timeout",
                "reload_log": "未捕获到新的 'reload profile from tuner'（可能未播放音频或未绑定 rkeqdrc）",
            }
