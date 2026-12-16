# RK EQ/DRC Studio + MCP + Tuning Skill

专为 **Linux PC** 打造的 Rockchip EQ/DRC 解耦调音套件（基于 [piaozhiye/rk-eqdrc-tuner](https://github.com/piaozhiye/rk-eqdrc-tuner) 2176 字节协议）：
- **本地调参台（`server.py` + `static/index.html`）**：只管曲线可视化、2176B 协议安全钳位、Linux/Android 双端 USB/无线 ADB 热重载，并通过 **WebSocket** 把每次改动 0 延迟同步到 PC 和手机浏览器。
- **零依赖 MCP Server（`mcp_server.py`）**：标准 JSON-RPC 2.0 stdio 协议，直接接入 **Claude Code / Gemini CLI / Cursor / Windsurf / Cline / Cherry Studio**，天然兼容各家大模型与多模态看图调音（直接丢 REW/AP 截图给 AI）。
- **专业调音 Skill（`skill/SKILL.md`）**：沉淀 Rockchip 8 种滤波器用法、人声/防破音频段对照表与安全守则。

## 1. 启动本地调参台（PC + 手机同屏）

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python3 server.py
```

默认只允许本机访问 `http://127.0.0.1:8000`。用 USB ADB 接上开发板后点「刷新」，选择设备即可看到板端 IPv4。无线连接框会自动填写地址，未检测到端口时默认填 5555，可手动修改。没有可用地址时请先让开发板接入 Wi-Fi 或有线网络，再刷新。

手机同屏请用 `python3 server.py --lan` 启动，在同一受信任的局域网内打开终端打印的完整带 Token 链接。请勿分享该链接。若已设置 `EQDRC_STUDIO_TOKEN`，终端只显示基础地址，需自行附加 `?token=<URL 编码后的 Token>`。MCP 客户端需设置相同的 `EQDRC_STUDIO_TOKEN`。局域网模式下默认禁用 Android 提权，Pull 和 Push 只允许当前设备探测到的文件。切换设备后请重新探测。

## 2. 无线 / USB ADB 连接（Linux & Android 通用）

- **USB ADB**：插上线后点击网页顶部 **刷新 → 探测 → Pull 基线**。
- **无线网络 ADB**：开发板开启 5555 端口（`adb tcpip 5555`）后，在网页顶部输入 `<板子IP>:5555` 点 **无线连接**。
- **Android 特别说明**：`userdebug` 固件点击 **Android 提权**（自动执行 `adb root && adb remount && adb shell setenforce 0`）；若 `/data/vendor/audio/` 存在覆盖文件，顶部会自动弹黄条提示。

### 文件写入与热重载

- Linux 通过同目录原子替换触发 `IN_MOVED_TO`。写入成功时界面显示「已写入 · 未校验」，播放器是否采用新参数需另行确认。
- Android tuner 只向已探测且匹配当前输出文件头的 `/vendor/etc/rkaudio_effect_eqdrc_<采样率>hz_<声道数>ch.bin` 下发。其他预设和覆盖文件可用于 Pull。请确认实际播放格式一致，且固件启用了 tuner。
- Android 先校验 2176 字节长度和 SHA-256，备份原文件，再用 `dd conv=notrunc` 原地写入以触发 `IN_MODIFY`。此操作不具备原子性。写后校验失败会尝试恢复原文件。若连接中断或恢复失败，请根据提示检查板端目标和备份，暂勿继续自动下发。仅新增的重载日志能确认本次热重载。
- 切换采样率或声道数后请重新探测，或手动选择对应的默认文件。导入其他配置不会自动切换写入路径。

## 3. 接入你常用的 AI 客户端（MCP + Skill）

在 Claude Code / Gemini CLI / Cursor / Cherry Studio 的 MCP 配置中添加：

```json
{
  "mcpServers": {
    "rk-eqdrc-studio": {
      "command": "/path/to/rk_eqdrc_studio/.venv/bin/python3",
      "args": ["/path/to/rk_eqdrc_studio/mcp_server.py"],
      "env": {
        "EQDRC_STUDIO_URL": "http://127.0.0.1:8000"
      }
    }
  }
}
```

同时将 `skill/SKILL.md` 放入对应客户端的 Skills 目录（或作为 System Prompt/Project Rule 引用），即可直接语音/文字/发频响截图让 AI 实时调音，网页曲线自动同步更新。

## 4. 运行单元测试

```bash
python3 -m unittest discover -s tests -v
```
