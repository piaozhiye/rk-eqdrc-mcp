"""RK EQ/DRC Studio daemon (FastAPI + WebSocket real-time sync).

Decoupled architecture:
- Holds the single source of truth for the 2176-byte EQ/DRC profile.
- Uses copy-on-write transactional commits, monotonic revisions, and
  device generation guards for multi-client (PC + Mobile + MCP) safety.
- Defaults to localhost (127.0.0.1); LAN mode (0.0.0.0) enforces token auth.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import socket
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import Depends, FastAPI, File, HTTPException, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from adb_bridge import AdbBridge, android_profile_path, validate_remote_bin_path, validate_serial
from eqdrc_para import EQDRC_PARA_BYTES, EqdrcProfile, validate_channel

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
PRESETS_DIR = BASE_DIR / "presets"

app = FastAPI(title="RK EQ/DRC Studio")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def _safe_preset_name(name: str) -> str:
    cleaned = re.sub(r"[^\w\u4e00-\u9fff\-]+", "_", name.strip()).strip("_")
    if not cleaned:
        raise HTTPException(status_code=400, detail="预设名称不能为空")
    return cleaned[:48]


def _extract_token_from_headers_or_query(headers: Any, query_params: Any) -> str:
    tok = headers.get("x-studio-token") or ""
    if not tok:
        auth = headers.get("authorization") or ""
        if auth.lower().startswith("bearer "):
            tok = auth[7:].strip()
    if not tok:
        tok = query_params.get("token") or ""
    return tok.strip()


class _WsClient:
    def __init__(self, ws: WebSocket) -> None:
        self.ws = ws
        self.queue: asyncio.Queue[Dict[str, Any]] = asyncio.Queue(maxsize=32)
        self.task: Optional[asyncio.Task[None]] = None

    def enqueue(self, payload: Dict[str, Any]) -> None:
        if self.queue.full():
            try:
                self.queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            self.queue.put_nowait(payload)
        except asyncio.QueueFull:
            pass


class StudioState:
    def __init__(
        self,
        presets_dir: Path = PRESETS_DIR,
        access_token: Optional[str] = None,
        lan_mode: bool = False,
        allow_android_root_in_lan: bool = False,
    ) -> None:
        self.profile: EqdrcProfile = EqdrcProfile()
        self.baseline: EqdrcProfile = self.profile.clone()
        self.history_stack: List[EqdrcProfile] = []
        self.active_slot: str = "current"  # "current" (B) | "baseline" (A)
        self.bypass_eq: bool = False
        self.session_id = secrets.token_hex(12)
        self.synced_payload: Optional[bytes] = None
        self.revision: int = 1
        self.last_pushed_revision: Optional[int] = None
        self.device_generation: int = 0
        self.presets_dir: Path = presets_dir
        self.access_token: Optional[str] = access_token
        self.lan_mode: bool = lan_mode
        self.allow_android_root_in_lan: bool = allow_android_root_in_lan
        self.adb = AdbBridge()
        self.active_serial: Optional[str] = None
        self.board_network: Dict[str, Any] = {}
        self.active_os_type: str = "linux"
        self.active_remote_path: str = "/usr/share/rkaudio/rkaudio_effect_eqdrc_48000hz_2ch.bin"
        self.discovered_bins: List[str] = []
        self.last_push_status: Dict[str, Any] = {
            "ok": None,
            "written": None,
            "reloaded": None,
            "reload_status": "idle",
            "reload_log": "待推送",
        }
        self.state_lock = asyncio.Lock()
        self.device_lock = asyncio.Lock()
        self.ws_clients: Dict[WebSocket, _WsClient] = {}

    def push_undo(self) -> None:
        self.history_stack.append(self.profile.clone())
        if len(self.history_stack) > 40:
            self.history_stack.pop(0)

    def reset_audition(self) -> None:
        self.active_slot = "current"
        self.bypass_eq = False

    def bump_revision(self) -> int:
        self.revision += 1
        return self.revision

    def active_profile_bytes(self) -> bytes:
        target = self.baseline.clone() if self.active_slot == "baseline" else self.profile.clone()
        if self.bypass_eq:
            target.set_switches({"eq10": False})
        return target.to_bytes()

    def list_presets(self) -> List[str]:
        if not self.presets_dir.exists():
            return []
        return sorted(p.stem for p in self.presets_dir.glob("*.bin") if p.is_file() and not p.is_symlink())

    def resolve_target(self, req) -> tuple:
        serial = validate_serial((req.serial if req else None) or self.active_serial or "")
        if serial != self.active_serial:
            raise ValueError("请先探测所选设备")
        path = validate_remote_bin_path((req.remote_path if req else None) or self.active_remote_path,
                                        allowed_bins=self.discovered_bins)
        if self.lan_mode and path not in self.discovered_bins:
            raise ValueError("局域网模式仅允许访问当前设备已探测的文件")
        return serial, path

    def reset_sync(self) -> None:
        self.last_push_status = {}
        self.last_pushed_revision = None
        self.synced_payload = None

    def snapshot(self, channel: int = 0) -> Dict[str, Any]:
        ch = validate_channel(channel)
        ch0 = self.profile.to_dict(0)
        ch1 = self.profile.to_dict(1)
        b0 = self.baseline.to_dict(0)
        b1 = self.baseline.to_dict(1)
        return {
            "session_id": self.session_id,
            "host_ip": _detect_lan_ip(),
            "lan_mode": self.lan_mode,
            "unsynced": self.synced_payload is not None and self.active_profile_bytes() != self.synced_payload,
            "revision": self.revision,
            "last_pushed_revision": self.last_pushed_revision,
            "device_generation": self.device_generation,
            "current": ch0 if ch == 0 else ch1,
            "baseline": b0 if ch == 0 else b1,
            "channels": {"0": ch0, "1": ch1},
            "baseline_channels": {"0": b0, "1": b1},
            "safety_summary": self.profile.safety_summary((ch0, ch1)),
            "active_slot": self.active_slot,
            "bypass_eq": self.bypass_eq,
            "presets": self.list_presets(),
            "can_undo": len(self.history_stack) > 0,
            "device": {
                "serial": self.active_serial,
                "network": self.board_network,
                "os_type": self.active_os_type,
                "remote_path": self.active_remote_path,
                "discovered_bins": list(self.discovered_bins),
            },
            "last_push": dict(self.last_push_status),
        }

    def register_ws(self, ws: WebSocket) -> _WsClient:
        client = _WsClient(ws)

        async def _sender() -> None:
            try:
                while True:
                    payload = await client.queue.get()
                    await ws.send_json(payload)
            except Exception:
                self.unregister_ws(ws)

        client.task = asyncio.create_task(_sender())
        self.ws_clients[ws] = client
        return client

    def unregister_ws(self, ws: WebSocket) -> None:
        client = self.ws_clients.pop(ws, None)
        if client and client.task and not client.task.done():
            client.task.cancel()

    async def broadcast(self, source: str, summary: str, snap: Optional[Dict[str, Any]] = None) -> None:
        state_snap = snap if snap is not None else self.snapshot(0)
        payload = {
            "type": "state_update",
            "revision": state_snap["revision"],
            "source": source,
            "summary": summary,
            "state": state_snap,
        }
        for client in list(self.ws_clients.values()):
            client.enqueue(payload)


def _init_runtime_state() -> StudioState:
    lan_mode = os.environ.get("EQDRC_STUDIO_LAN", "0").strip().lower() in ("1", "true", "yes")
    env_token = os.environ.get("EQDRC_STUDIO_TOKEN", "").strip() or None
    if lan_mode and not env_token:
        env_token = secrets.token_urlsafe(18)
    allow_root = os.environ.get("EQDRC_ALLOW_ANDROID_ROOT", "0").strip().lower() in ("1", "true", "yes")
    return StudioState(
        presets_dir=PRESETS_DIR,
        access_token=env_token,
        lan_mode=lan_mode,
        allow_android_root_in_lan=allow_root,
    )


STATE = _init_runtime_state()


def decode_external(data: bytes) -> EqdrcProfile:
    try:
        candidate = EqdrcProfile.from_bytes(data)
        candidate.validate()
        json.dumps([candidate.to_dict(ch) for ch in (0, 1)], allow_nan=False)
        return candidate
    except (ValueError, ArithmeticError) as exc:
        raise HTTPException(status_code=422, detail=f"无效的参数文件：{exc}") from exc


def require_auth(request: Request) -> None:
    expected = STATE.access_token
    if not expected:
        return
    provided = _extract_token_from_headers_or_query(request.headers, request.query_params)
    if not provided or not secrets.compare_digest(provided.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="未授权访问：缺少或无效的 Studio Token")


# --- Schemas ---
class WirelessConnectReq(BaseModel):
    host_port: str


class DeviceSelectReq(BaseModel):
    serial: str
    remote_path: Optional[str] = None


class EqPatchItem(BaseModel):
    band: int = Field(ge=0, le=9)
    enable: Optional[bool] = None
    filter_type: Optional[Any] = None
    fc: Optional[float] = None
    q: Optional[float] = None
    gain: Optional[float] = None


class EqPatchReq(BaseModel):
    channel: int = Field(default=0, ge=0, le=1)
    bands: List[EqPatchItem]
    allow_large_step: bool = False
    source: str = "ui"


class MbdrcPatchReq(BaseModel):
    channel: int = Field(default=0, ge=0, le=1)
    band_name: str
    updates: Dict[str, Any]
    source: str = "ui"


class MaxiPatchReq(BaseModel):
    channel: int = Field(default=0, ge=0, le=1)
    threshold: Optional[float] = None
    ceiling: Optional[float] = None
    release: Optional[float] = None
    source: str = "ui"


class SwitchesReq(BaseModel):
    switches: Dict[str, bool]
    source: str = "ui"


class PregainReq(BaseModel):
    channel: int = Field(default=0, ge=0, le=1)
    gain_db: float
    source: str = "ui"


class AbSelectReq(BaseModel):
    slot: str  # "current" | "baseline"
    source: str = "ui"


class BypassReq(BaseModel):
    bypass: bool
    source: str = "ui"


class PresetReq(BaseModel):
    name: str
    source: str = "ui"


# --- Web & WebSocket ---
@app.get("/")
async def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket) -> None:
    if STATE.access_token:
        provided = _extract_token_from_headers_or_query(ws.headers, ws.query_params)
        if not provided or not secrets.compare_digest(provided.encode(), STATE.access_token.encode()):
            await ws.close(code=4401)
            return
    await ws.accept()
    client = STATE.register_ws(ws)
    try:
        async with STATE.state_lock:
            init_snap = STATE.snapshot(0)
        client.enqueue({
            "type": "state_update",
            "revision": init_snap["revision"],
            "source": "init",
            "summary": "已连接实时同步",
            "state": init_snap,
        })
        while True:
            await ws.receive_text()
    except (WebSocketDisconnect, Exception):
        STATE.unregister_ws(ws)


# --- State & Parameter APIs (Copy-on-Write Transactional) ---
@app.get("/api/state", dependencies=[Depends(require_auth)])
async def get_state(channel: int = 0) -> Dict[str, Any]:
    try:
        validate_channel(channel)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    async with STATE.state_lock:
        return STATE.snapshot(channel)


@app.post("/api/eq", dependencies=[Depends(require_auth)])
async def patch_eq(req: EqPatchReq) -> Dict[str, Any]:
    seen_bands = set()
    for b in req.bands:
        if b.band in seen_bands:
            raise HTTPException(status_code=422, detail=f"单次请求不允许重复修改同一频段: band {b.band}")
        seen_bands.add(b.band)

    async with STATE.state_lock:
        candidate = STATE.profile.clone()
        max_step = None if (req.source == "ui" or req.allow_large_step) else 6.0
        changed = []
        try:
            for b in req.bands:
                res = candidate.patch_eq_band(
                    band=b.band, ch=req.channel, enable=b.enable,
                    filter_type=b.filter_type, fc=b.fc, q=b.q, gain=b.gain,
                    max_step_db=max_step,
                )
                changed.append(f"B{b.band + 1}({int(round(res['fc']))}Hz {res['gain']:+.1f}dB)")
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))

        STATE.push_undo()
        STATE.profile = candidate
        STATE.reset_audition()
        STATE.bump_revision()
        snap_broadcast = STATE.snapshot(0)
        key = str(req.channel)
        snap_ret = dict(snap_broadcast, current=snap_broadcast["channels"][key],
                        baseline=snap_broadcast["baseline_channels"][key])

    await STATE.broadcast(req.source, f"更新 EQ10: {', '.join(changed)}", snap=snap_broadcast)
    return snap_ret


@app.post("/api/mbdrc", dependencies=[Depends(require_auth)])
async def patch_mbdrc(req: MbdrcPatchReq) -> Dict[str, Any]:
    async with STATE.state_lock:
        candidate = STATE.profile.clone()
        try:
            candidate.patch_mbdrc_band(req.band_name, req.updates, ch=req.channel)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        STATE.push_undo()
        STATE.profile = candidate
        STATE.reset_audition()
        STATE.bump_revision()
        snap_broadcast = STATE.snapshot(0)
        key = str(req.channel)
        snap_ret = dict(snap_broadcast, current=snap_broadcast["channels"][key],
                        baseline=snap_broadcast["baseline_channels"][key])

    await STATE.broadcast(req.source, f"更新 MBDRC: {req.band_name.upper()}", snap=snap_broadcast)
    return snap_ret


@app.post("/api/maximizer", dependencies=[Depends(require_auth)])
async def patch_maximizer(req: MaxiPatchReq) -> Dict[str, Any]:
    async with STATE.state_lock:
        candidate = STATE.profile.clone()
        try:
            candidate.patch_maximizer(
                {"threshold": req.threshold, "ceiling": req.ceiling, "release": req.release},
                ch=req.channel,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        STATE.push_undo()
        STATE.profile = candidate
        STATE.reset_audition()
        STATE.bump_revision()
        snap_broadcast = STATE.snapshot(0)
        key = str(req.channel)
        snap_ret = dict(snap_broadcast, current=snap_broadcast["channels"][key],
                        baseline=snap_broadcast["baseline_channels"][key])

    await STATE.broadcast(req.source, "更新 Maximizer 限幅参数", snap=snap_broadcast)
    return snap_ret


@app.post("/api/switches", dependencies=[Depends(require_auth)])
async def patch_switches(req: SwitchesReq) -> Dict[str, Any]:
    async with STATE.state_lock:
        candidate = STATE.profile.clone()
        candidate.set_switches(req.switches)
        STATE.push_undo()
        STATE.profile = candidate
        STATE.reset_audition()
        STATE.bump_revision()
        snap = STATE.snapshot(0)

    await STATE.broadcast(req.source, f"切换模块开关: {', '.join(req.switches.keys())}", snap=snap)
    return snap


@app.post("/api/pregain", dependencies=[Depends(require_auth)])
async def patch_pregain(req: PregainReq) -> Dict[str, Any]:
    async with STATE.state_lock:
        candidate = STATE.profile.clone()
        try:
            candidate.set_pregain(req.gain_db, ch=req.channel)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        STATE.push_undo()
        STATE.profile = candidate
        STATE.reset_audition()
        STATE.bump_revision()
        snap_broadcast = STATE.snapshot(0)
        key = str(req.channel)
        snap_ret = dict(snap_broadcast, current=snap_broadcast["channels"][key],
                        baseline=snap_broadcast["baseline_channels"][key])

    await STATE.broadcast(req.source, f"preGain 调整为 {req.gain_db:+.1f} dB", snap=snap_broadcast)
    return snap_ret


@app.post("/api/undo", dependencies=[Depends(require_auth)])
async def undo(source: str = "ui") -> Dict[str, Any]:
    async with STATE.state_lock:
        if not STATE.history_stack:
            raise HTTPException(status_code=400, detail="没有可撤销的历史记录")
        STATE.profile = STATE.history_stack.pop()
        STATE.reset_audition()
        STATE.bump_revision()
        snap = STATE.snapshot(0)

    await STATE.broadcast(source, "已撤销上一步参数改动", snap=snap)
    return snap


@app.post("/api/baseline/set", dependencies=[Depends(require_auth)])
async def set_baseline(source: str = "ui") -> Dict[str, Any]:
    async with STATE.state_lock:
        STATE.baseline = STATE.profile.clone()
        STATE.bump_revision()
        snap = STATE.snapshot(0)

    await STATE.broadcast(source, "已保存当前曲线为 A/B 基线", snap=snap)
    return {"ok": True, "state": snap}


@app.post("/api/ab/select", dependencies=[Depends(require_auth)])
async def select_ab(req: AbSelectReq) -> Dict[str, Any]:
    if req.slot not in ("current", "baseline"):
        raise HTTPException(status_code=400, detail="slot 必须为 current 或 baseline")
    async with STATE.state_lock:
        STATE.active_slot = req.slot
        STATE.bump_revision()
        snap = STATE.snapshot(0)

    label = "A (基线)" if req.slot == "baseline" else "B (当前调音)"
    await STATE.broadcast(req.source, f"A/B 盲听切换至 {label}", snap=snap)
    return snap


@app.post("/api/bypass", dependencies=[Depends(require_auth)])
async def set_bypass(req: BypassReq) -> Dict[str, Any]:
    async with STATE.state_lock:
        STATE.bypass_eq = bool(req.bypass)
        STATE.bump_revision()
        snap = STATE.snapshot(0)

    label = "开启 EQ Bypass (直通)" if req.bypass else "恢复 EQ10 处理"
    await STATE.broadcast(req.source, label, snap=snap)
    return snap


@app.get("/api/presets", dependencies=[Depends(require_auth)])
async def list_presets() -> Dict[str, Any]:
    return {"ok": True, "presets": STATE.list_presets()}


@app.post("/api/presets/save", dependencies=[Depends(require_auth)])
async def save_preset(req: PresetReq) -> Dict[str, Any]:
    safe_name = _safe_preset_name(req.name)
    async with STATE.state_lock:
        STATE.presets_dir.mkdir(parents=True, exist_ok=True)
        path = STATE.presets_dir / f"{safe_name}.bin"
        if path.is_symlink():
            raise HTTPException(status_code=400, detail=f"拒绝写入符号链接预设文件: {safe_name}")
        path.write_bytes(STATE.profile.to_bytes())
        STATE.bump_revision()
        snap = STATE.snapshot(0)

    await STATE.broadcast(req.source, f"已保存预设: {safe_name}", snap=snap)
    return {"ok": True, "name": safe_name, "presets": snap["presets"]}


@app.post("/api/presets/load", dependencies=[Depends(require_auth)])
async def load_preset(req: PresetReq) -> Dict[str, Any]:
    safe_name = _safe_preset_name(req.name)
    path = STATE.presets_dir / f"{safe_name}.bin"
    if path.is_symlink() or not path.exists():
        raise HTTPException(status_code=404, detail=f"预设不存在: {safe_name}")
    data = path.read_bytes()
    if len(data) != EQDRC_PARA_BYTES:
        raise HTTPException(status_code=400, detail=f"预设文件大小异常: {len(data)} 字节")
    candidate = decode_external(data)

    async with STATE.state_lock:
        STATE.push_undo()
        STATE.profile = candidate
        STATE.reset_audition()
        STATE.bump_revision()
        snap = STATE.snapshot(0)

    await STATE.broadcast(req.source, f"已加载预设: {safe_name}", snap=snap)
    return snap


@app.delete("/api/presets/{name}", dependencies=[Depends(require_auth)])
async def delete_preset(name: str) -> Dict[str, Any]:
    safe_name = _safe_preset_name(name)
    path = STATE.presets_dir / f"{safe_name}.bin"
    if path.exists() and not path.is_symlink():
        path.unlink()
    async with STATE.state_lock:
        STATE.bump_revision()
        snap = STATE.snapshot(0)
    await STATE.broadcast("ui", f"已删除预设: {safe_name}", snap=snap)
    return {"ok": True, "presets": snap["presets"]}


@app.post("/api/bin/upload", dependencies=[Depends(require_auth)])
async def upload_bin(file: UploadFile = File(...)) -> Dict[str, Any]:
    data = await file.read(EQDRC_PARA_BYTES + 1)
    if len(data) != EQDRC_PARA_BYTES:
        raise HTTPException(status_code=400, detail=f"文件大小必须恰好为 {EQDRC_PARA_BYTES} 字节")
    candidate = decode_external(data)
    async with STATE.state_lock:
        STATE.push_undo()
        STATE.profile = candidate
        STATE.baseline = candidate.clone()
        STATE.reset_audition()
        STATE.bump_revision()
        snap = STATE.snapshot(0)

    await STATE.broadcast("ui", f"已导入本地文件: {file.filename}", snap=snap)
    return snap


@app.get("/api/bin/download", dependencies=[Depends(require_auth)])
async def download_bin() -> Response:
    async with STATE.state_lock:
        fs = int(round(STATE.profile.raw[0]))
        ch = int(round(STATE.profile.raw[3])) or 2
        blob = STATE.profile.to_bytes()
    fname = f"rkaudio_effect_eqdrc_{fs}hz_{ch}ch.bin"
    return Response(
        content=blob,
        media_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


# --- ADB APIs (Device Lock + Push Snapshot + Generation Guard) ---
@app.post("/api/adb/connect", dependencies=[Depends(require_auth)])
async def adb_connect(req: WirelessConnectReq) -> Dict[str, Any]:
    return await STATE.adb.connect_wireless(req.host_port)


@app.get("/api/adb/devices", dependencies=[Depends(require_auth)])
async def adb_devices() -> Dict[str, Any]:
    try:
        return {"ok": True, "devices": await STATE.adb.list_devices()}
    except Exception as exc:
        return {"ok": False, "devices": [], "error": str(exc)}


@app.post("/api/adb/probe", dependencies=[Depends(require_auth)])
async def adb_probe(req: DeviceSelectReq) -> Dict[str, Any]:
    try:
        serial = validate_serial(req.serial)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    async with STATE.device_lock:
        info = await STATE.adb.probe_device(serial)
        network = await STATE.adb.read_network(serial)
        target_path = info.target_path
        if req.remote_path:
            try:
                target_path = validate_remote_bin_path(req.remote_path, allowed_bins=info.vendor_bins)
            except ValueError as exc:
                raise HTTPException(status_code=403, detail=str(exc))
        async with STATE.state_lock:
            if info.os_type == "android" and not req.remote_path:
                preferred = android_profile_path(STATE.active_profile_bytes())
                if preferred in info.vendor_bins:
                    target_path = preferred
                else:
                    info.warnings.append(f"未发现与当前参数匹配的 {preferred}，请先拉取匹配的配置。")
            info.target_path = target_path
            STATE.reset_sync()
            STATE.device_generation += 1
            STATE.active_serial = serial
            STATE.board_network = network
            STATE.active_os_type = info.os_type
            STATE.active_remote_path = target_path
            STATE.discovered_bins = list(info.vendor_bins or [])
            STATE.bump_revision()
            snap = STATE.snapshot(0)

    await STATE.broadcast("adb", f"已探测设备 {serial} ({info.os_type.upper()})", snap=snap)
    return dict(info.to_dict(), network=network)


@app.post("/api/adb/prepare_android", dependencies=[Depends(require_auth)])
async def adb_prepare_android(req: DeviceSelectReq) -> Dict[str, Any]:
    if STATE.lan_mode and not STATE.allow_android_root_in_lan:
        raise HTTPException(
            status_code=403,
            detail="LAN 模式下默认禁止远程触发 Android root/remount，如需启用请设置 EQDRC_ALLOW_ANDROID_ROOT=1",
        )
    try:
        serial = validate_serial(req.serial)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    async with STATE.device_lock:
        return await STATE.adb.prepare_android(serial)


@app.post("/api/adb/pull", dependencies=[Depends(require_auth)])
async def adb_pull(req: Optional[DeviceSelectReq] = None, source: str = "adb") -> Dict[str, Any]:
    async with STATE.state_lock:
        try:
            serial, remote_path = STATE.resolve_target(req)
        except ValueError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        expected_gen = STATE.device_generation
        expected_rev = STATE.revision
        allowed_bins = list(STATE.discovered_bins)

    def check_current():
        if STATE.device_generation != expected_gen or STATE.revision != expected_rev:
            raise HTTPException(status_code=409, detail="拉取期间设备或参数已改变，请重新拉取")

    async with STATE.device_lock:
        async with STATE.state_lock:
            check_current()
        try:
            raw = await STATE.adb.pull_bin(serial, remote_path, allowed_bins=allowed_bins)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        candidate = decode_external(raw)
        async with STATE.state_lock:
            check_current()
            STATE.push_undo()
            STATE.profile = candidate
            STATE.baseline = candidate.clone()
            STATE.reset_audition()
            STATE.active_remote_path = remote_path
            STATE.device_generation += 1
            STATE.bump_revision()
            STATE.reset_sync()
            STATE.synced_payload = raw
            STATE.last_pushed_revision = STATE.revision
            snap = STATE.snapshot(0)

    await STATE.broadcast(source, f"已拉取板端基线: {remote_path}", snap=snap)
    return {"ok": True, "state": snap}


@app.post("/api/adb/push", dependencies=[Depends(require_auth)])
async def adb_push(req: Optional[DeviceSelectReq] = None, source: str = "ui") -> Dict[str, Any]:
    # Capture immutable push snapshot under state_lock, then release before slow ADB I/O
    async with STATE.state_lock:
        try:
            serial, remote_path = STATE.resolve_target(req)
        except ValueError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

        push_snapshot = {
            "serial": serial,
            "remote_path": remote_path,
            "os_type": STATE.active_os_type,
            "payload": STATE.active_profile_bytes(),
            "revision": STATE.revision,
            "slot": STATE.active_slot,
            "bypass_eq": STATE.bypass_eq,
            "allowed_bins": list(STATE.discovered_bins),
            "device_generation": STATE.device_generation,
        }

    async with STATE.device_lock:
        async with STATE.state_lock:
            if STATE.device_generation != push_snapshot["device_generation"]:
                raise HTTPException(status_code=409, detail="设备或文件已切换，请重新推送")
        res = await STATE.adb.push_bin_atomic(
            push_snapshot["serial"],
            push_snapshot["remote_path"],
            push_snapshot["payload"],
            push_snapshot["os_type"],
            allowed_bins=push_snapshot["allowed_bins"],
        )

        res.update({
            "revision": push_snapshot["revision"],
            "slot": push_snapshot["slot"],
            "bypass_eq": push_snapshot["bypass_eq"],
            "serial": push_snapshot["serial"],
            "remote_path": push_snapshot["remote_path"],
        })

        slot_tag = "A 基线" if push_snapshot["slot"] == "baseline" else "B 调音"
        if push_snapshot["bypass_eq"]:
            slot_tag += " + EQ Bypass"
        rstat = res.get("reload_status", "unknown")
        if rstat == "verified":
            status_txt = "热重载已校验生效"
        elif rstat == "unverified":
            status_txt = "文件已写入，热重载未校验"
        elif rstat == "timeout":
            status_txt = "已写入(等待热重载日志超时)"
        else:
            status_txt = "写入失败"

        async with STATE.state_lock:
            if STATE.device_generation != push_snapshot["device_generation"]:
                raise HTTPException(status_code=409, detail="推送结束时设备已切换，请核对板端文件")
            if res.get("written") is None and not res.get("ok"):
                STATE.reset_sync()
            STATE.last_push_status = res
            if res.get("ok"):
                if STATE.active_remote_path != remote_path:
                    STATE.active_remote_path = remote_path
                    STATE.device_generation += 1
                STATE.synced_payload = push_snapshot["payload"]
                STATE.last_pushed_revision = push_snapshot["revision"]
            snap = STATE.snapshot(0)

    await STATE.broadcast(source, f"ADB 推送 [{slot_tag} · r{push_snapshot['revision']}] 至 {push_snapshot['serial']}: {status_txt}", snap=snap)
    return res


def _detect_lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            return sock.getsockname()[0]
    except Exception:
        return "127.0.0.1"


if __name__ == "__main__":
    import argparse
    import uvicorn

    parser = argparse.ArgumentParser(description="RK EQ/DRC Studio server")
    parser.add_argument("--lan", action="store_true", help="Bind 0.0.0.0 with token auth for phone LAN access")
    parser.add_argument("--port", type=int, default=int(os.environ.get("EQDRC_STUDIO_PORT", "8000")))
    args = parser.parse_args()

    host = "0.0.0.0" if args.lan or STATE.lan_mode else os.environ.get("EQDRC_STUDIO_HOST", "127.0.0.1")
    if host not in ("127.0.0.1", "localhost", "::1"):
        STATE.lan_mode = True
        if not STATE.access_token:
            STATE.access_token = secrets.token_urlsafe(18)

    port = args.port
    lan_ip = _detect_lan_ip()
    print("=" * 64)
    print("  RK EQ/DRC Studio 已启动 (WebSocket 实时同步)")
    if STATE.access_token and os.environ.get("EQDRC_STUDIO_TOKEN", "").strip():
        print("  已启用环境变量认证，请在访问地址后附加 ?token=<URL 编码后的 Token>")
        print(f"  本机 PC 访问:  http://127.0.0.1:{port}/")
        if STATE.lan_mode:
            print(f"  手机局域网访问: http://{lan_ip}:{port}/")
    elif STATE.access_token:
        print(f"  本机 PC 访问:  http://127.0.0.1:{port}/?token={STATE.access_token}")
        if STATE.lan_mode:
            print(f"  手机局域网访问: http://{lan_ip}:{port}/?token={STATE.access_token}")
    else:
        print(f"  本机 PC 访问:  http://127.0.0.1:{port}  (仅本机监听)")
        print("  如需手机局域网访问，请加 --lan 启动（自动开启 Token 认证）")
    print("=" * 64)
    # HTTP access and WebSocket handshake logs can include query credentials.
    uvicorn.run(app, host=host, port=port, reload=False,
                access_log=not STATE.access_token,
                log_level="warning" if STATE.access_token else "info")
