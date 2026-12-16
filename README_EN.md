# RK EQ/DRC Studio + MCP + Tuning Skill (`rk-eqdrc-mcp`)

English | [简体中文](./README.md)

![RK EQ/DRC MCP Cover](./docs/images/cover.jpg)

A decoupled real-time acoustic tuning suite for **Rockchip Linux, Android, and RockAA** platforms (based on the 2176-byte EQ/DRC binary parameter protocol documented in [piaozhiye/rk-eqdrc-tuner](https://github.com/piaozhiye/rk-eqdrc-tuner)):

- **Local WYSIWYG Tuning Studio (`server.py` + `static/index.html`)**: Single source of truth for the 2176-byte (`544 × float32`) profile with surgical in-place field patching (preserving unknown SDK/backup fields), speaker-protection guardrails (EQ10 ±6 dB step guard, monotonic MBDRC threshold clamping, high-Q peak detection), non-destructive A/B blind listening, one-click EQ Bypass, local preset management, and zero-latency **WebSocket** sync across PC and mobile browsers.
- **Zero-Dependency MCP Server (`mcp_server.py`)**: Standard MCP JSON-RPC 2.0 stdio server implemented purely with the Python standard library. Plugs directly into **Antigravity, Claude Code, Gemini CLI, Cursor, Windsurf, Cline, Cherry Studio**, and supports multimodal tuning (drop a REW / Audio Precision frequency response screenshot to let an LLM tune your speaker live).
- **Acoustic Tuning Skill (`skill/SKILL.md`)**: Encodes Rockchip's 8 biquad filter types, common acoustic problem-to-frequency mappings, headroom rules, and REW screenshot tuning SOP.

---

## Architecture & Screenshots

![RK EQ/DRC MCP Decoupled Architecture](./docs/images/architecture.png)

<table>
  <tr>
    <td width="50%" align="center">
      <img src="./docs/images/studio_desktop_eq.png" alt="Desktop EQ10 Interactive Curve" />
      <br /><sub>Desktop: Interactive EQ10 Curve &amp; A/B Blind Listening</sub>
    </td>
    <td width="50%" align="center">
      <img src="./docs/images/studio_desktop_mbdrc.png" alt="Desktop MBDRC Transfer Curve" />
      <br /><sub>Desktop: Multi-Band DRC Transfer Curve &amp; Controls</sub>
    </td>
  </tr>
  <tr>
    <td width="50%" align="center">
      <img src="./docs/images/studio_desktop_sys.png" alt="DSP Module Switches and Maximizer" />
      <br /><sub>Desktop: 8 DSP Module Switches &amp; Maximizer Limiter</sub>
    </td>
    <td width="50%" align="center">
      <img src="./docs/images/studio_mobile_eq.png" alt="Mobile Responsive Co-Tuning UI" width="220" />
      <br /><sub>Mobile: Responsive LAN Touch Co-Tuning</sub>
    </td>
  </tr>
</table>

---

## 1. Quick Start (Local Studio)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python3 server.py
```

- **Localhost by default**: Listens on `http://127.0.0.1:8000` (use `--port 8088` or `EQDRC_STUDIO_PORT` to change the port).
- **Phone / LAN co-tuning**: Start with `python3 server.py --lan` to bind `0.0.0.0` with an auto-generated random access token, then open the full `?token=...` URL printed in the terminal on your phone over the same trusted LAN.
  - If you supply `EQDRC_STUDIO_TOKEN` via environment variable, the terminal hides the token; append `?token=<URL-encoded token>` manually and pass the same `EQDRC_STUDIO_TOKEN` to your MCP client.
  - In LAN mode, remote Android root/remount is disabled by default (opt in with `EQDRC_ALLOW_ANDROID_ROOT=1`), and Pull/Push is restricted to `.bin` paths discovered on the currently probed device.

---

## 2. USB / Wireless ADB & Multi-Platform Hot-Reload

- **USB ADB**: Connect your board and click **Refresh → Probe → Pull Baseline**. Refreshing automatically detects the board's IPv4 address and pre-fills the Wireless ADB input.
- **Wireless ADB**: Enable TCP ADB on the board (`adb tcpip 5555`), then click **Wireless Connect**.
- **Automatic multi-path `.bin` discovery**:
  - **Linux (Buildroot / Debian)**: Parses `para_path` from `/etc/asound.conf` and `~/.asoundrc`, scans `/usr/share/rkaudio/` and `/etc/rkaudio/`, and performs atomic `push + mv && sync` to trigger `inotify(IN_MOVED_TO)`.
  - **RockAA**: Parses `para_path` from `rockaa*/conf/*eqdrc*.json` and scans `/userdata|opt|oem|data/rockaa*/eqdrc/`.
  - **Android**: Prefers `/vendor/etc/rkaudio_effect_eqdrc_<fs>hz_<ch>ch.bin` (warns if `/data/vendor/audio/` overrides exist), backs up before writing, writes in-place via `dd conv=notrunc` to trigger `eqdrc/tuner.c`'s `IN_MODIFY`, verifies SHA-256 with automatic rollback on failure, and polls `logcat` for `reload profile from tuner`.
- **9 Built-in Presets (`presets/`)**: Flat reference, Vocal clarity, Pop V-shape, Night/Ear-safe, Small speaker anti-distortion, Classical, and 3 Bass Boost tiers.

---

## 3. Connect Your AI Client (MCP + Skill)

`mcp_server.py` has zero third-party dependencies and runs with system `/usr/bin/python3` (or `.venv/bin/python3`). Add it to your **Antigravity / Claude Code / Gemini CLI / Cursor / Cherry Studio** MCP configuration:

```json
{
  "mcpServers": {
    "rk-eqdrc-studio": {
      "command": "/usr/bin/python3",
      "args": ["/path/to/rk-eqdrc-mcp/mcp_server.py"],
      "env": {
        "EQDRC_STUDIO_URL": "http://127.0.0.1:8000"
      }
    }
  }
}
```

Symlink or copy `skill/SKILL.md` into your client's Skills directory (e.g., `~/.agents/skills/rk-eqdrc-tuning/SKILL.md`), or include it as a Project Rule / System Prompt. Once configured, you can tune live via natural language or by dropping REW/AP frequency response screenshots while watching the curves update in real time on PC and phone.

---

## 4. Unit & Regression Tests

```bash
.venv/bin/python3 -m unittest discover -s tests -v
```

---

## License & Copyright

Copyright (c) 2026 **piaozhiye**.

Licensed under the [MIT License](./LICENSE).  
Based on the Rockchip 2176-byte EQ/DRC binary parameter protocol documented in [piaozhiye/rk-eqdrc-tuner](https://github.com/piaozhiye/rk-eqdrc-tuner).
