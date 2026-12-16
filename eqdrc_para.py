"""Rockchip EQ/DRC 2176-byte (544 x float32) binary parameter codec.

Bit-exact layout matching piaozhiye/rk-eqdrc-tuner (eqdrc_para.h).
Always patches an existing 544-float buffer in place so unknown/reserved
fields across different Rockchip SDK versions remain untouched.
"""

from __future__ import annotations

import copy
import math
import struct
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

EQDRC_PARA_NUM = 544
EQDRC_PARA_BYTES = EQDRC_PARA_NUM * 4  # 2176 bytes

# Header offsets
P_FS = 0
P_BIT = 1
P_LINK = 2
P_CHANUM = 3
P_VERSION = 4

# Module switches
SWITCH_OFFSETS: Dict[str, int] = {
    "autogain": 10,
    "bass": 11,
    "exciter": 12,
    "deesser": 13,
    "eq10": 14,
    "mbdrc": 15,
    "agc": 16,
    "maximizer": 17,
}


def p_pregain(ch: int) -> int:
    return 20 + ch * 5


P_AUTOGAIN = 30
AUTOGAIN_FIELDS = ("target_i_db", "attack_time", "release_time", "r128_wins", "r128_steps")


def p_bass(ch: int) -> int:
    return 60 + ch * 10


BASS_FIELDS = ("amount_db", "drive", "blend", "freq", "floor_active", "floor_freq")


def p_exciter(ch: int) -> int:
    return 80 + ch * 5


EXCITER_FIELDS = ("even_harm", "dist_amount", "cutoff", "mix")


def p_deesser(ch: int) -> int:
    return 90 + ch * 5


DEESSER_FIELDS = ("f0", "threshold")


def p_eq(ch: int, band: int) -> int:
    return 100 + ch * 50 + band * 5


EQ_FILTER_TYPES: Dict[int, str] = {
    0: "Parametric",
    1: "LowShelf",
    2: "HighShelf",
    3: "GeneralLP",
    4: "GeneralHP",
    5: "GeneralBP",
    6: "ButterLP",
    7: "ButterHP",
}
EQ_FILTER_NAME_TO_ID: Dict[str, int] = {v.lower(): k for k, v in EQ_FILTER_TYPES.items()}
EQ_FILTER_NAME_TO_ID.update({
    "peaking": 0, "peak": 0, "bell": 0,
    "low_shelf": 1, "ls": 1,
    "high_shelf": 2, "hs": 2,
    "lp": 3, "lowpass": 3,
    "hp": 4, "highpass": 4,
    "bp": 5, "bandpass": 5,
    "butter_lp": 6, "butterworth_lp": 6,
    "butter_hp": 7, "butterworth_hp": 7,
})


def p_mbdrc(ch: int) -> int:
    return 200 + ch * 100


MB_BAND_BASES: Dict[str, int] = {
    "LOW": 10,
    "MED1": 30,
    "MED2": 50,
    "HIGH": 70,
}
MB_FIELDS = (
    "freq_start",
    "freq_end",
    "gain_db",
    "drc_enable",
    "compress_start",
    "expand_end",
    "noise_threshold",
    "max_gain",
    "max_peak",
    "attack_time",
    "release_time",
    "hold_time",
)


def p_maxi(ch: int) -> int:
    return 400 + ch * 20


MAXI_FIELDS = ("threshold", "ceiling", "release")
AGC_FIELDS = (
    "compress_start",
    "expand_end",
    "noise_threshold",
    "max_gain",
    "max_peak",
    "attack_time",
    "release_time",
    "hold_time",
)


def validate_channel(ch: int) -> int:
    if not isinstance(ch, int) or isinstance(ch, bool) or ch not in (0, 1):
        raise ValueError("channel must be 0 or 1")
    return ch


def _require_finite(val: float, name: str = "value") -> float:
    f = float(val)
    if not math.isfinite(f):
        raise ValueError(f"{name} must be finite")
    return f


def _clamp(val: float, lo: float, hi: float) -> float:
    if not math.isfinite(val):
        return lo
    return max(lo, min(hi, float(val)))


def default_floats(fs: float = 48000.0, bits: float = 16.0, chanum: float = 2.0) -> List[float]:
    buf = [0.0] * EQDRC_PARA_NUM
    buf[P_FS] = fs
    buf[P_BIT] = bits
    buf[P_LINK] = 1.0
    buf[P_CHANUM] = chanum
    buf[P_VERSION] = 1.0

    buf[SWITCH_OFFSETS["eq10"]] = 1.0
    buf[SWITCH_OFFSETS["mbdrc"]] = 1.0
    buf[SWITCH_OFFSETS["maximizer"]] = 1.0

    default_fcs = [32.0, 64.0, 125.0, 250.0, 500.0, 1000.0, 2000.0, 4000.0, 8000.0, 16000.0]
    for ch in (0, 1):
        buf[p_pregain(ch)] = 0.0
        for b, fc in enumerate(default_fcs):
            base = p_eq(ch, b)
            buf[base + 0] = 1.0
            buf[base + 1] = 0.0
            buf[base + 2] = fc
            buf[base + 3] = 1.41
            buf[base + 4] = 0.0

        mb_root = p_mbdrc(ch)
        buf[mb_root] = 3.0
        bands_cfg = {
            "LOW": (20.0, 250.0),
            "MED1": (250.0, 3000.0),
            "MED2": (3000.0, 8000.0),
            "HIGH": (3000.0, 20000.0),
        }
        for name, (f0, f1) in bands_cfg.items():
            s = mb_root + MB_BAND_BASES[name]
            buf[s + 0] = f0
            buf[s + 1] = f1
            buf[s + 2] = 0.0
            buf[s + 3] = 1.0 if name != "MED2" else 0.0
            buf[s + 4] = -12.0
            buf[s + 5] = -55.0
            buf[s + 6] = -75.0
            buf[s + 7] = 6.0
            buf[s + 8] = -1.0
            buf[s + 9] = 10.0
            buf[s + 10] = 120.0
            buf[s + 11] = 20.0

        mx = p_maxi(ch)
        buf[mx + 0] = -3.0
        buf[mx + 1] = -0.5
        buf[mx + 2] = 80.0
        buf[mx + 3] = -18.0
        buf[mx + 4] = -55.0
        buf[mx + 5] = -75.0
        buf[mx + 6] = 12.0
        buf[mx + 7] = -1.0
        buf[mx + 8] = 10.0
        buf[mx + 9] = 150.0
        buf[mx + 10] = 30.0
    return buf


class EqdrcProfile:
    """In-memory representation backed by the raw 544-float array."""

    def __init__(self, floats: Optional[List[float]] = None, *, sanitize: bool = True):
        self._nan_words = {}
        if floats is None:
            self.raw = default_floats()
        else:
            if len(floats) != EQDRC_PARA_NUM:
                raise ValueError(f"Expected {EQDRC_PARA_NUM} floats, got {len(floats)}")
            self.raw = [float(x) for x in floats]
        if sanitize:
            self.sanitize()

    @classmethod
    def from_bytes(cls, data: bytes) -> "EqdrcProfile":
        if len(data) != EQDRC_PARA_BYTES:
            raise ValueError(
                f"Invalid EQDRC bin size: {len(data)} bytes (expected {EQDRC_PARA_BYTES} bytes)"
            )
        floats = list(struct.unpack(f"<{EQDRC_PARA_NUM}f", data))
        profile = cls(floats, sanitize=False)
        # Unpacking a signaling NaN may change its bit pattern in SDK backup slots.
        profile._nan_words = {i: data[4*i:4*i+4] for i, v in enumerate(floats) if math.isnan(v)}
        return profile

    @classmethod
    def from_file(cls, path: Path) -> "EqdrcProfile":
        return cls.from_bytes(Path(path).read_bytes())

    def to_bytes(self) -> bytes:
        data = struct.pack(f"<{EQDRC_PARA_NUM}f", *self.raw)
        if self._nan_words:
            buf = bytearray(data)
            for i, word in self._nan_words.items():
                if math.isnan(self.raw[i]):
                    buf[4*i:4*i+4] = word
            return bytes(buf)
        return data

    def clone(self) -> "EqdrcProfile":
        result = copy.copy(self)
        result.raw = self.raw.copy()
        return result

    def sync_linked_channel(self) -> None:
        if round(self.raw[P_LINK]) != 1:
            return
        self.raw[p_pregain(1)] = self.raw[p_pregain(0)]
        self.raw[p_bass(1):p_bass(1) + len(BASS_FIELDS)] = self.raw[p_bass(0):p_bass(0) + len(BASS_FIELDS)]
        self.raw[p_exciter(1):p_exciter(1) + len(EXCITER_FIELDS)] = self.raw[p_exciter(0):p_exciter(0) + len(EXCITER_FIELDS)]
        self.raw[p_deesser(1):p_deesser(1) + len(DEESSER_FIELDS)] = self.raw[p_deesser(0):p_deesser(0) + len(DEESSER_FIELDS)]
        for b in range(10):
            s0, s1 = p_eq(0, b), p_eq(1, b)
            self.raw[s1:s1 + 5] = self.raw[s0:s0 + 5]
        # Copy only known MBDRC fields so reserved gaps between bands stay bit-exact
        self.raw[p_mbdrc(1)] = self.raw[p_mbdrc(0)]
        for offset in MB_BAND_BASES.values():
            s0, s1 = p_mbdrc(0) + offset, p_mbdrc(1) + offset
            self.raw[s1:s1 + len(MB_FIELDS)] = self.raw[s0:s0 + len(MB_FIELDS)]
        mx_len = len(MAXI_FIELDS) + len(AGC_FIELDS)
        self.raw[p_maxi(1):p_maxi(1) + mx_len] = self.raw[p_maxi(0):p_maxi(0) + mx_len]

    def validate(self) -> None:
        """Validate decoded fields without normalizing reserved SDK data."""
        r = self.raw
        if not (8000 <= r[P_FS] <= 192000 and r[P_FS].is_integer()
                and r[P_BIT] in (16, 24, 32) and r[P_LINK] in (0, 1)
                and r[P_CHANUM] in (1, 2) and math.isfinite(r[P_VERSION])):
            raise ValueError("无效的 EQDRC 文件头")
        if any(r[i] not in (0, 1) for i in SWITCH_OFFSETS.values()):
            raise ValueError("无效的模块开关")
        for ch in (0, 1):
            def check(start: int, count: int) -> None:
                if not all(math.isfinite(v) for v in r[start:start + count]):
                    raise ValueError(f"CH{ch} 参数包含非有限数值，偏移 {start}")
            check(p_pregain(ch), 1)
            if not -24 <= r[p_pregain(ch)] <= 12:
                raise ValueError(f"CH{ch} 前置增益超出范围")
            for b in range(10):
                i = p_eq(ch, b)
                enabled, kind, fc, q, gain = r[i:i+5]
                if not (enabled in (0, 1) and kind in EQ_FILTER_TYPES
                        and 20 <= fc <= r[P_FS] / 2 and 0.1 <= q <= 20 and -18 <= gain <= 18):
                    raise ValueError(f"CH{ch} EQ 第 {b+1} 段参数无效")
            root = p_mbdrc(ch)
            if r[root] not in (2, 3, 4):
                raise ValueError(f"CH{ch} MBDRC 频段数量无效")
            for name, offset in MB_BAND_BASES.items():
                i = root + offset
                check(i, len(MB_FIELDS))
                lo, hi, gain, enabled, comp, expand, noise, boost, peak, attack, release, hold = r[i:i+12]
                if not (0 <= lo <= hi <= max(24000.0, r[P_FS]/2) and -24 <= gain <= 24 and enabled in (0, 1)
                        and -96 <= noise < expand < comp <= 0 and -60 <= comp
                        and -36 <= peak <= 0 and 0 <= boost <= 30 and comp + boost < peak
                        and 0.1 <= attack <= 1000 and 1 <= release <= 5000 and 0 <= hold <= 2000):
                    raise ValueError(f"CH{ch} MBDRC {name} 参数无效")
            mx = p_maxi(ch)
            check(mx, len(MAXI_FIELDS) + len(AGC_FIELDS))
            thr, ceiling, release = r[mx:mx+3]
            if not (-36 <= thr < ceiling <= 0 and ceiling >= -24 and 1 <= release <= 2000):
                raise ValueError(f"CH{ch} Maximizer 参数无效")

    def sanitize(self) -> List[str]:
        warnings: List[str] = []
        fs = self.raw[P_FS]
        if not (8000.0 <= fs <= 192000.0):
            fs = 48000.0
            self.raw[P_FS] = fs
            warnings.append("Invalid fs clamped to 48000 Hz")
        for ch in (0, 1):
            self.raw[p_pregain(ch)] = _clamp(self.raw[p_pregain(ch)], -24.0, 12.0)
            for band in range(10):
                self._sanitize_eq_band_at(ch, band)
            root = p_mbdrc(ch)
            count = int(round(self.raw[root]))
            self.raw[root] = float(max(2, min(4, count or 3)))
            for name in MB_BAND_BASES:
                self._sanitize_mbdrc_band_at(ch, name)
            self._sanitize_maximizer_at(ch)

        self.sync_linked_channel()
        return warnings

    def to_dict(self, ch: int = 0) -> Dict[str, Any]:
        ch = validate_channel(ch)
        eq_bands = []
        for b in range(10):
            base = p_eq(ch, b)
            ftype = int(round(self.raw[base + 1]))
            eq_bands.append({
                "band": b,
                "enable": bool(round(self.raw[base + 0])),
                "type_id": ftype,
                "type": EQ_FILTER_TYPES.get(ftype, "Parametric"),
                "fc": round(self.raw[base + 2], 2),
                "q": round(self.raw[base + 3], 3),
                "gain": round(self.raw[base + 4], 2),
            })

        mb_root = p_mbdrc(ch)
        mb_bands: Dict[str, Any] = {}
        for name, offset in MB_BAND_BASES.items():
            s = mb_root + offset
            mb_bands[name] = {
                field: (bool(round(self.raw[s + i])) if field == "drc_enable" else round(self.raw[s + i], 2))
                for i, field in enumerate(MB_FIELDS)
            }

        mx = p_maxi(ch)
        maximizer = {field: round(self.raw[mx + i], 2) for i, field in enumerate(MAXI_FIELDS)}
        agc = {field: round(self.raw[mx + 3 + i], 2) for i, field in enumerate(AGC_FIELDS)}

        peak_eq_db = self.estimate_eq_peak_db(ch)
        pregain_db = round(self.raw[p_pregain(ch)], 2)
        maxi_on = bool(round(self.raw[SWITCH_OFFSETS["maximizer"]]))
        effective_peak = pregain_db + peak_eq_db
        headroom_warning = (effective_peak > 0.5) and (not maxi_on)
        limiter_overload = (effective_peak > 3.0) and maxi_on

        return {
            "channel": ch,
            "header": {
                "fs": int(round(self.raw[P_FS])),
                "bit": int(round(self.raw[P_BIT])),
                "link": bool(round(self.raw[P_LINK])),
                "chanum": int(round(self.raw[P_CHANUM])),
                "version": round(self.raw[P_VERSION], 2),
            },
            "switches": {k: bool(round(self.raw[idx])) for k, idx in SWITCH_OFFSETS.items()},
            "pregain_db": pregain_db,
            "eq10": eq_bands,
            "mbdrc": {
                "band_count": int(round(self.raw[mb_root])),
                "bands": mb_bands,
            },
            "maximizer": maximizer,
            "agc": agc,
            "safety": {
                "estimated_eq_peak_db": round(peak_eq_db, 2),
                "effective_peak_db": round(effective_peak, 2),
                "clipping_risk": headroom_warning,
                "limiter_overload": limiter_overload,
            },
        }

    def _eval_eq_total_db(self, freq: float, fs: float, ch: int, enabled_bands: List[Tuple[int, float, float, float]]) -> float:
        total_db = 0.0
        for ftype, fc, q, gain in enabled_bands:
            total_db += biquad_mag_db(freq, fs, ftype, fc, q, gain)
        return total_db

    def estimate_eq_peak_db(self, ch: int = 0) -> float:
        ch = validate_channel(ch)
        if not round(self.raw[SWITCH_OFFSETS["eq10"]]):
            return 0.0
        fs = max(8000.0, self.raw[P_FS])
        upper = min(20000.0, fs * 0.48)
        enabled_bands: List[Tuple[int, float, float, float]] = []
        for b in range(10):
            base = p_eq(ch, b)
            if round(self.raw[base + 0]):
                enabled_bands.append((
                    int(round(self.raw[base + 1])),
                    self.raw[base + 2],
                    self.raw[base + 3],
                    self.raw[base + 4],
                ))
        if not enabled_bands:
            return 0.0

        # 256 log-spaced points + exact center frequencies + local neighbors around every band fc
        freqs = [20.0 * ((upper / 20.0) ** (i / 255.0)) for i in range(256)]
        for _, fc, _, _ in enabled_bands:
            if 20.0 <= fc <= upper:
                freqs.append(fc)
                for mul in (0.97, 0.99, 1.01, 1.03):
                    nf = fc * mul
                    if 20.0 <= nf <= upper:
                        freqs.append(nf)

        best_f = 20.0
        max_db = -120.0
        for f in freqs:
            val = self._eval_eq_total_db(f, fs, ch, enabled_bands)
            if val > max_db:
                max_db = val
                best_f = f

        # Local refinement around detected peak (handles multi-band overlap & shelf resonance)
        lo = max(20.0, best_f * 0.92)
        hi = min(upper, best_f * 1.08)
        for i in range(33):
            f = lo + (hi - lo) * (i / 32.0)
            val = self._eval_eq_total_db(f, fs, ch, enabled_bands)
            if val > max_db:
                max_db = val

        return max_db if max_db > -100.0 else 0.0

    def safety_summary(self, channels=None) -> Dict[str, Any]:
        s0 = (channels[0] if channels else self.to_dict(0))["safety"]
        if round(self.raw[P_LINK]) == 1:
            return {
                "worst_channel": 0,
                "estimated_eq_peak_db": s0["estimated_eq_peak_db"],
                "effective_peak_db": s0["effective_peak_db"],
                "clipping_risk": s0["clipping_risk"],
                "limiter_overload": s0["limiter_overload"],
            }
        s1 = (channels[1] if channels else self.to_dict(1))["safety"]
        worst_ch = 1 if s1["effective_peak_db"] > s0["effective_peak_db"] else 0
        worst = s1 if worst_ch == 1 else s0
        return {
            "worst_channel": worst_ch,
            "estimated_eq_peak_db": max(s0["estimated_eq_peak_db"], s1["estimated_eq_peak_db"]),
            "effective_peak_db": worst["effective_peak_db"],
            "clipping_risk": bool(s0["clipping_risk"] or s1["clipping_risk"]),
            "limiter_overload": bool(s0["limiter_overload"] or s1["limiter_overload"]),
        }

    def _check_editable_channel(self, ch: int) -> int:
        ch = validate_channel(ch)
        if ch == 1 and round(self.raw[P_LINK]) == 1:
            raise ValueError("Channel 1 cannot be edited independently while LINK mode is enabled")
        return ch

    def set_switches(self, updates: Dict[str, bool]) -> None:
        for k, v in updates.items():
            key = k.lower()
            if key in SWITCH_OFFSETS:
                self.raw[SWITCH_OFFSETS[key]] = 1.0 if v else 0.0

    def _is_linked(self) -> bool:
        return round(self.raw[P_LINK]) == 1

    def _nyquist_limit(self) -> float:
        fs = self.raw[P_FS]
        if not (8000.0 <= fs <= 192000.0):
            fs = 48000.0
        return fs / 2

    def _sanitize_eq_band_at(self, ch: int, band: int) -> None:
        base = p_eq(ch, band)
        self.raw[base + 0] = 1.0 if self.raw[base + 0] >= 0.5 else 0.0
        ftype = int(round(self.raw[base + 1]))
        self.raw[base + 1] = float(_clamp(ftype, 0, 7))
        self.raw[base + 2] = _clamp(self.raw[base + 2], 20.0, self._nyquist_limit())
        self.raw[base + 3] = _clamp(self.raw[base + 3], 0.1, 20.0)
        self.raw[base + 4] = _clamp(self.raw[base + 4], -18.0, 18.0)

    def _sanitize_mbdrc_band_at(self, ch: int, key: str) -> None:
        s = p_mbdrc(ch) + MB_BAND_BASES[key]
        upper = max(24000.0, self._nyquist_limit())
        self.raw[s + 0] = _clamp(self.raw[s + 0], 0.0, upper)
        self.raw[s + 1] = _clamp(self.raw[s + 1], self.raw[s + 0], upper)
        self.raw[s + 2] = _clamp(self.raw[s + 2], -24.0, 24.0)
        self.raw[s + 3] = 1.0 if self.raw[s + 3] >= 0.5 else 0.0

        max_peak = _clamp(self.raw[s + 8], -36.0, 0.0)
        comp_start = _clamp(self.raw[s + 4], -60.0, 0.0)
        max_gain = _clamp(self.raw[s + 7], 0.0, 30.0)
        expand_end = _clamp(self.raw[s + 5], -90.0, -2.0)
        noise_thr = _clamp(self.raw[s + 6], -96.0, -5.0)

        comp_start = min(comp_start, max_peak - 1.0)
        comp_start = max(-60.0, comp_start)
        if comp_start >= max_peak:
            max_peak = min(0.0, comp_start + 1.0)
        max_gain = min(max_gain, max(0.0, max_peak - comp_start - 0.5))
        expand_end = min(expand_end, comp_start - 1.0)
        expand_end = max(-90.0, expand_end)
        noise_thr = min(noise_thr, expand_end - 1.0)
        noise_thr = max(-96.0, noise_thr)

        self.raw[s + 4] = comp_start
        self.raw[s + 5] = expand_end
        self.raw[s + 6] = noise_thr
        self.raw[s + 7] = max_gain
        self.raw[s + 8] = max_peak
        self.raw[s + 9] = _clamp(self.raw[s + 9], 0.1, 1000.0)
        self.raw[s + 10] = _clamp(self.raw[s + 10], 1.0, 5000.0)
        self.raw[s + 11] = _clamp(self.raw[s + 11], 0.0, 2000.0)

    def _sanitize_maximizer_at(self, ch: int) -> None:
        mx = p_maxi(ch)
        ceiling = _clamp(self.raw[mx + 1], -24.0, 0.0)
        thr = _clamp(self.raw[mx + 0], -36.0, 0.0)
        if thr >= ceiling:
            thr = max(-36.0, ceiling - 0.5)
        self.raw[mx + 0] = thr
        self.raw[mx + 1] = ceiling
        self.raw[mx + 2] = _clamp(self.raw[mx + 2], 1.0, 2000.0)

    def set_pregain(self, gain_db: float, ch: int = 0) -> None:
        ch = self._check_editable_channel(ch)
        val = _clamp(_require_finite(gain_db, "gain_db"), -24.0, 12.0)
        self.raw[p_pregain(ch)] = val
        if ch == 0 and self._is_linked():
            self.raw[p_pregain(1)] = val

    def patch_eq_band(
        self,
        band: int,
        ch: int = 0,
        enable: Optional[bool] = None,
        filter_type: Optional[Any] = None,
        fc: Optional[float] = None,
        q: Optional[float] = None,
        gain: Optional[float] = None,
        max_step_db: Optional[float] = None,
    ) -> Dict[str, Any]:
        ch = self._check_editable_channel(ch)
        if not isinstance(band, int) or isinstance(band, bool) or not (0 <= band <= 9):
            raise ValueError("band must be in 0..9")
        base = p_eq(ch, band)
        changes = {}
        if enable is not None:
            changes[0] = float(bool(enable))
        if filter_type is not None:
            if isinstance(filter_type, str):
                filter_type = EQ_FILTER_NAME_TO_ID.get(filter_type.strip().lower())
            if not isinstance(filter_type, (int, float)) or filter_type not in EQ_FILTER_TYPES:
                raise ValueError(f"Unknown filter_type: {filter_type}")
            changes[1] = float(filter_type)
        if fc is not None:
            changes[2] = _clamp(_require_finite(fc, "fc"), 20, self._nyquist_limit())
        if q is not None:
            changes[3] = _clamp(_require_finite(q, "q"), 0.1, 20)
        if gain is not None:
            target = _require_finite(gain, "gain")
            if max_step_db is not None:
                old = self.raw[base + 4]
                target = _clamp(target, old - max_step_db, old + max_step_db)
            changes[4] = _clamp(target, -18, 18)
        for channel in ((0, 1) if self._is_linked() else (ch,)):
            for offset, value in changes.items():
                self.raw[p_eq(channel, band) + offset] = value
        return self.to_dict(ch)["eq10"][band]

    def _patch_fields(self, ch, fields, updates, base_for, normalize, groups):
        """Mirror requested fields only. Repair coupled constraints on each channel separately."""
        changes = {}
        for i, name in enumerate(fields):
            value = updates.get(name)
            if value is not None:
                changes[i] = float(bool(value)) if name == "drc_enable" else _require_finite(value, name)
        if not changes:
            return
        affected = set(changes)
        for group in groups:
            if affected.intersection(group):
                affected.update(group)
        candidate = self.clone()
        for channel in ((0, 1) if self._is_linked() else (ch,)):
            base = base_for(channel)
            for i, value in changes.items():
                candidate.raw[base + i] = value
            normalize(candidate, channel)
            for i in affected:
                self.raw[base + i] = candidate.raw[base + i]

    def patch_mbdrc_band(self, band_name: str, updates: Dict[str, Any], ch: int = 0) -> Dict[str, Any]:
        ch = self._check_editable_channel(ch)
        key = band_name.upper()
        if key not in MB_BAND_BASES:
            raise ValueError(f"band_name must be one of {list(MB_BAND_BASES.keys())}")
        self._patch_fields(ch, MB_FIELDS, updates,
                           lambda c: p_mbdrc(c) + MB_BAND_BASES[key],
                           lambda p, c: p._sanitize_mbdrc_band_at(c, key),
                           ((0, 1), (4, 5, 6, 7, 8)))
        return self.to_dict(ch)["mbdrc"]["bands"][key]

    def patch_maximizer(self, updates: Dict[str, Any], ch: int = 0) -> Dict[str, Any]:
        ch = self._check_editable_channel(ch)
        self._patch_fields(ch, MAXI_FIELDS, updates, p_maxi,
                           EqdrcProfile._sanitize_maximizer_at, ((0, 1),))
        return self.to_dict(ch)["maximizer"]


def biquad_coeffs(
    fs: float, ftype: int, fc: float, q: float, gain_db: float
) -> Tuple[float, float, float, float, float]:
    fc = max(10.0, min(fs * 0.49, fc))
    q = max(0.1, q)
    w0 = 2.0 * math.pi * fc / fs
    cw = math.cos(w0)
    sw = math.sin(w0)
    A = 10.0 ** (gain_db / 40.0)
    q_eff = math.sqrt(0.5) if ftype in (6, 7) else q
    alpha = sw / (2.0 * q_eff)

    if ftype == 0:
        b0, b1, b2 = 1.0 + alpha * A, -2.0 * cw, 1.0 - alpha * A
        a0, a1, a2 = 1.0 + alpha / A, -2.0 * cw, 1.0 - alpha / A
    elif ftype == 1:
        sq = 2.0 * math.sqrt(A) * alpha
        b0 = A * ((A + 1.0) - (A - 1.0) * cw + sq)
        b1 = 2.0 * A * ((A - 1.0) - (A + 1.0) * cw)
        b2 = A * ((A + 1.0) - (A - 1.0) * cw - sq)
        a0 = (A + 1.0) + (A - 1.0) * cw + sq
        a1 = -2.0 * ((A - 1.0) + (A + 1.0) * cw)
        a2 = (A + 1.0) + (A - 1.0) * cw - sq
    elif ftype == 2:
        sq = 2.0 * math.sqrt(A) * alpha
        b0 = A * ((A + 1.0) + (A - 1.0) * cw + sq)
        b1 = -2.0 * A * ((A - 1.0) + (A + 1.0) * cw)
        b2 = A * ((A + 1.0) + (A - 1.0) * cw - sq)
        a0 = (A + 1.0) - (A - 1.0) * cw + sq
        a1 = 2.0 * ((A - 1.0) - (A + 1.0) * cw)
        a2 = (A + 1.0) - (A - 1.0) * cw - sq
    elif ftype in (3, 6):
        b0, b1, b2 = (1.0 - cw) * 0.5, 1.0 - cw, (1.0 - cw) * 0.5
        a0, a1, a2 = 1.0 + alpha, -2.0 * cw, 1.0 - alpha
    elif ftype in (4, 7):
        b0, b1, b2 = (1.0 + cw) * 0.5, -(1.0 + cw), (1.0 + cw) * 0.5
        a0, a1, a2 = 1.0 + alpha, -2.0 * cw, 1.0 - alpha
    elif ftype == 5:
        b0, b1, b2 = alpha, 0.0, -alpha
        a0, a1, a2 = 1.0 + alpha, -2.0 * cw, 1.0 - alpha
    else:
        return (1.0, 0.0, 0.0, 0.0, 0.0)

    return (b0 / a0, b1 / a0, b2 / a0, a1 / a0, a2 / a0)


def biquad_mag_db(freq: float, fs: float, ftype: int, fc: float, q: float, gain_db: float) -> float:
    b0, b1, b2, a1, a2 = biquad_coeffs(fs, ftype, fc, q, gain_db)
    w = 2.0 * math.pi * freq / fs
    c1, s1 = math.cos(w), math.sin(w)
    c2, s2 = math.cos(2.0 * w), math.sin(2.0 * w)
    nr = b0 + b1 * c1 + b2 * c2
    ni = -(b1 * s1 + b2 * s2)
    dr = 1.0 + a1 * c1 + a2 * c2
    di = -(a1 * s1 + a2 * s2)
    num = nr * nr + ni * ni
    den = max(1e-18, dr * dr + di * di)
    return 10.0 * math.log10(max(1e-12, num / den))
