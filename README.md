# RK EQ/DRC Studio + MCP + Tuning Skill (`rk-eqdrc-mcp`)

[English](./README_EN.md) | 简体中文

![RK EQ/DRC MCP 封面](./docs/images/cover.jpg)

专为 **Rockchip Linux / Android / RockAA** 打造的解耦式 EQ/DRC 实时声学调音套件（基于 [piaozhiye/rk-eqdrc-tuner](https://github.com/piaozhiye/rk-eqdrc-tuner) 2176 字节协议）：

- **本地所见即所得调参台（`server.py` + `static/index.html`）**：维护唯一 2176B 参数状态源、字段级原地修补（无损保留 SDK 保留位）、防炸喇叭安全护栏（EQ10 ±6dB 步长保护、MBDRC 阈值单调钳位、高 Q 峰值预警）、A/B 盲听切换、一键 Bypass、本地预设管理，并通过 **WebSocket** 把每次改动 0 延迟同步到 PC 和手机浏览器。
- **零依赖 MCP Server（`mcp_server.py`）**：仅用 Python 标准库实现标准 MCP JSON-RPC 2.0 stdio 协议，可直接接入 **Antigravity / Claude Code / Gemini CLI / Cursor / Windsurf / Cline / Cherry Studio**，天然支持多模态看图调音（直接发 REW / AP 频响截图让大模型调参）。
- **专业声学调音 Skill（`skill/SKILL.md`）**：沉淀 Rockchip 8 种滤波器选型、常见听感问题频段对照表、Headroom 守则与 REW 看图调音 SOP。

---

## 架构与界面预览

![RK EQ/DRC MCP 解耦调音架构](./docs/images/architecture.png)

<table>
  <tr>
    <td width="50%" align="center">
      <img src="./docs/images/studio_desktop_eq.png" alt="EQ10 实时频响曲线与 A/B 盲听" />
      <br /><sub>PC 端：EQ10 交互频响曲线与 A/B 盲听</sub>
    </td>
    <td width="50%" align="center">
      <img src="./docs/images/studio_desktop_mbdrc.png" alt="MBDRC 多段动态压缩面板" />
      <br /><sub>PC 端：MBDRC 多段动态压缩传递曲线</sub>
    </td>
  </tr>
  <tr>
    <td width="50%" align="center">
      <img src="./docs/images/studio_desktop_sys.png" alt="8 大 DSP 总开关与 Maximizer 限幅器" />
      <br /><sub>PC 端：8 大 DSP 总开关与 Maximizer 限幅器</sub>
    </td>
    <td width="50%" align="center">
      <img src="./docs/images/studio_mobile_eq.png" alt="手机局域网同屏调音" width="220" />
      <br /><sub>手机端：局域网同屏手拖曲线微调</sub>
    </td>
  </tr>
</table>

---

## 1. 启动本地调参台

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python3 server.py
```

- **默认安全监听本机**：`http://127.0.0.1:8000`（可用 `--port 8088` 或 `EQDRC_STUDIO_PORT` 指定端口）。
- **手机局域网同屏**：使用 `python3 server.py --lan` 启动（绑定 `0.0.0.0` 并自动生成随机访问 Token），在同一受信任局域网打开终端打印的完整带 `?token=...` 链接即可边听边拖曲线。
  - 若通过环境变量手动指定 `EQDRC_STUDIO_TOKEN`，终端不会明文打印 Token，需自行附加 `?token=<URL 编码后的 Token>`，并在 MCP 客户端配置相同的 `EQDRC_STUDIO_TOKEN`。
  - 局域网模式下默认禁用远程 Android 提权（如需开启请显式设置 `EQDRC_ALLOW_ANDROID_ROOT=1`），且仅允许操作当前已探测到的 `.bin` 文件。

---

## 2. USB / 无线 ADB 与多平台热重载

- **USB ADB**：连板后点击 **刷新 → 探测 → Pull 基线**；刷新的同时会自动探测板端 IPv4 并预填无线 ADB 地址。
- **无线 ADB**：开发板开启 5555 端口（`adb tcpip 5555`）后，直接点顶部 **无线连接**。
- **多路径自动兼容**：
  - **Linux / Buildroot / Debian**：自动解析 `/etc/asound.conf`、`~/.asoundrc` 中的 `para_path` 并扫描 `/usr/share/rkaudio/`、`/etc/rkaudio/`；采用同目录临时文件 + 原子 `mv` 触发 `inotify(IN_MOVED_TO)`。
  - **RockAA**：自动解析 `rockaa*/conf/*eqdrc*.json` 中的 `para_path` 并扫描 `/userdata|opt|oem|data/rockaa*/eqdrc/`。
  - **Android**：优先匹配 `/vendor/etc/rkaudio_effect_eqdrc_<fs>hz_<ch>ch.bin`（检测 `/data/vendor/audio/` 覆盖冲突告警）；写入前自动备份并用 `dd conv=notrunc` 原地写入精准触发 `tuner.c` 的 `IN_MODIFY`，同时执行 SHA-256 校验与失败自动回滚，并轮询 `logcat` 校验 `reload profile from tuner`。
- **内置 9 套常用声学预设**（`presets/`）：平直基准、人声明亮、流行耐听、柔和护耳、小喇叭防破音、古典弦乐及 3 档重低音，可在顶部下拉框一键切换对比。

---

## 3. 接入 AI 客户端（MCP + Skill）

`mcp_server.py` 零第三方依赖，可直接使用系统 `python3`（或 `.venv/bin/python3`）。在 **Antigravity / Claude Code / Gemini CLI / Cursor / Cherry Studio** 的 MCP 配置中添加：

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

将 `skill/SKILL.md` 软链或复制到对应客户端的 Skills 目录（例如 `~/.agents/skills/rk-eqdrc-tuning/SKILL.md`），或作为 Project Rule / System Prompt 引入，即可用自然语言或 REW/AP 频响截图实时调音。

---

## 4. 运行单元测试

```bash
.venv/bin/python3 -m unittest discover -s tests -v
```

---

## License & Copyright

Copyright (c) 2026 **piaozhiye**.

Licensed under the [MIT License](./LICENSE).
Based on the Rockchip 2176-byte EQ/DRC binary parameter protocol documented in [piaozhiye/rk-eqdrc-tuner](https://github.com/piaozhiye/rk-eqdrc-tuner).
