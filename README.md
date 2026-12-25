# STC89C52RC OLED 小恐龙游戏机

> 在只有 8 KB Flash 的 8 位单片机上，做一台真的能玩、能实时镜像到浏览器、还能离线语音控制的小恐龙游戏机。

**English overview:** A bare-metal dino runner for the STC89C52RC (8051, 11.0592 MHz / 12T) with a 128×64 SSD1306 OLED. The final firmware is built with SDCC 4.5.0 and fits in 8151 of 8192 bytes of ROM. A local Python service mirrors the real OLED framebuffer to a browser over UART, and an optional offline SenseVoice pipeline maps spoken commands to firmware virtual keys through the same serial owner.

> 这是经过整理的**最终成品公开版**：只包含最终采用的技术路线、可复现源码、便携化后的文档与通用化的 MCU51 技能；不包含日常备份、个人语音、内部工作记录或课程资料。

## 特性

- **完整的裸机 8051 游戏**：STC89C52RC 上实现 1 ms 定时节拍、25 ms 游戏逻辑、OLED 渲染、按键消抖、碰撞检测、计分与音效；无 RTOS。
- **真实的掌机玩法**：K1 跳跃/双击起飞，K2 按住缩小，K3 开始或重启，K4 自动挡；仙人掌、飞鸟等障碍；越过第 15 个障碍即挑战成功，三档提速，一条命，碰撞显示 `GAME OVER`。
- **多种板载反馈**：0.96 英寸 SSD1306 OLED、四位数码管、D3～D8 六颗 LED、由 Timer1 翻转 P3.3 驱动的无源蜂鸣器。
- **浏览器实时镜像**：UART 115200 8N1 传输显存块与游戏事件；本地服务独占串口，把真实 OLED 显存还原到网页画布，并可在页面中连接/断开/重连开发板。
- **可选离线语音**：环境音能量事件门控 + SenseVoice-Small int8；识别“跳跃、起飞、缩小、无敌、手动”，只向本地镜像服务发语义命令，不直接打开串口、不注入键盘。
- **可复现构建**：公开源码用 SDCC 4.5.0 重新构建后，`main.ihx` 与 `main.hex` 的 SHA-256 均与最终烧录产物一致。
- **附 MCU51 技能**：一套适用于 51 系列的通用开发技能，涵盖 SDCC、stcgal、常见硬件陷阱、备份约定和与 AI 工程助手协作的方法。

## 系统架构

```mermaid
flowchart LR
    subgraph MCU["STC89C52RC · 11.0592 MHz / 12T · 8 KB Flash"]
        Game["裸机 C51 游戏逻辑<br/>K1–K4 · 计时 · 碰撞 · 计分"]
        OLED["SSD1306 128×64<br/>I²C 显存"]
        BoardIO["数码管 · D3–D8 LED<br/>P3.3 无源蜂鸣器"]
        UART["UART 115200 8N1<br/>mirror.c"]
        Game --> OLED
        Game --> BoardIO
        OLED -->|"每次真实显存写入"| UART
    end
    subgraph PC["上位机 · 可选"]
        Mirror["mirror_server.py<br/>COM 口唯一所有者<br/>127.0.0.1:8765"]
        Page["浏览器镜像页<br/>实时画布 · 可选 Web Audio"]
        Voice["voice_asr_events.py<br/>MME 耳麦 → 事件门控 → SenseVoice int8"]
        UART <-->|"CH340 USB 转串口"| Mirror
        Mirror -->|"显存帧 / 事件"| Page
        Voice -->|"仅本机 HTTP<br/>虚拟按键 K / C / A / M"| Mirror
    end
```

OLED 的每次真实显存更新由 `mirror.c` 同步发出同页、同列、同数据的小块帧，所以网页看到的是板上的真实像素，而不是另跑一套 PC 游戏。镜像服务把 `K`、`C`、`A`、`M`、`R` 单字节写入单片机；语音和网页都不绕过服务直接抢串口。

## 仓库内容

| 路径 | 内容 |
|---|---|
| [`firmware/`](firmware/) | 最终 8 个固件源文件、SDCC 构建脚本与烧录说明 |
| [`mirror/`](mirror/) | 可独立部署的网页前端、Python 镜像服务与依赖 |
| [`voice/`](voice/) | 离线语音事件门控、SenseVoice 调用与 MCU 虚拟按键桥 |
| [`skills/mcu51/`](skills/mcu51/) | 面向 51 系列开发的通用技能；不含具体板卡私有的引脚映射 |
| [`docs/`](docs/) | 硬件引脚、通信协议、测试摘要与许可证 |

## 硬件需求

- 普中 51-MS 开发板，STC89C52RC/LE52RC，11.0592 MHz、12T，8 KB Flash / 512 B RAM。
- 0.96 英寸 SSD1306 I²C OLED（128×64，写地址 `0x78`），SDA → P2.0，SCL → P2.1。
- CH340 USB 转串口；UART 使用 P3.0/P3.1，115200 8N1。
- **蜂鸣器硬件改动**：拔掉 P11 跳帽隔离 P2.1 与蜂鸣器基极，飞线把 P3.3 接到 P11 pin1（R2/Q7 基极侧）；固件用 Timer1 翻转 P3.3 发声。
- 语音为可选上位机扩展，另需 Windows 可用的模拟耳麦输入；镜像网页需要现代浏览器。

完整逐引脚说明、数码管/LED 行为和硬件改动见 [`docs/hardware.md`](docs/hardware.md)。

## 快速开始

### 1. 编译固件

需要 [SDCC 4.5.0](https://sdcc.sourceforge.net/)（已含 `packihx`），**不需要 Keil**。

```powershell
cd firmware
powershell -ExecutionPolicy Bypass -File .\tools\build_sdcc.ps1
```

脚本在 `firmware/build/` 生成 `main.ihx`、`main.hex`、`.map`、`.mem` 等；若工具不在 `PATH`，可通过 `SDCC`、`PACKIHX` 环境变量指定路径。最终固件应得到：

| 产物 | 大小 | SHA-256 |
|---|---:|---|
| `main.ihx` | 19,757 B | `AB316064C33171B276B02270268334D4CFDD2D217BE87FC7AF0D194C2C51D6B6` |
| `main.hex` | 23,020 B | `E85B2E224EF35D7178E88280CFBAD16E6C3C46F5A340299549F3411AA4274874` |

构建报告：ROM **8151 / 8192 B（99.5%）**，栈从 `0xAF` 起可用 **81 B**。不同 SDCC 版本、补丁或选项可能生成不同二进制。详见 [`firmware/README.md`](firmware/README.md)。

### 2. 烧录

先停止会占用串口的镜像服务，再让板子冷启动完成 ISP 握手：

```powershell
stcgal -p COM3 -P stc89 -l 2400 -b 115200 firmware\build\main.ihx
```

COM 号与波特率需按实物确认；板子运行时镜像服务会重新占用串口，烧录前必须释放。

### 3. 启动镜像网页

```powershell
cd mirror
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -B mirror_server.py --no-auto-connect
```

浏览器打开 <http://127.0.0.1:8765/>，在“开发板连接”卡片选择串口并点击“连接开发板”。镜像服务的第三方依赖只有 Python 3.12 和 `pyserial>=3.5`。详见 [`mirror/README.md`](mirror/README.md)。

### 4. 可选：启用离线语音

语音程序使用**自己的虚拟环境**，模型不随仓库分发：

```powershell
cd voice
python -m venv .venv-voice
.\.venv-voice\Scripts\python.exe -m pip install -r requirements.txt
# 把 SenseVoice-Small int8 模型放到 ../models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17
# 确保镜像服务正在运行且开发板已连接，再执行：
.\.venv-voice\Scripts\python.exe -u voice_asr_events.py --emit mcu --command-map "跳跃=K1_TAP,起飞=K1_DOUBLE_TAP,缩小=K2_PULSE,无敌=K4_TOGGLE,手动=AUTO_OFF" --double-gap-ms 80
```

语音程序通过 `http://127.0.0.1:8765/api/virtual-key/...` 发送命令，不直接访问 COM 口。模型路径可用 `--model-dir` 或 `SENSEVOICE_MODEL_DIR` 指定。完整说明见 [`voice/README.md`](voice/README.md)。

## 语音口令与虚拟按键

| 口令 | 语义命令 | 写入串口 | 固件动作 |
|---|---|---|---|
| 跳跃 | `K1_TAP` | `K` | 一次虚拟 K1 新按下沿，普通跳 |
| 起飞 | `K1_DOUBLE_TAP` | `K` 两次，间隔约 80 ms | 触发双击飞行 |
| 缩小 | `K2_PULSE` | `C` | 虚拟按住 K2 约 1 秒后自动释放 |
| 无敌 | `K4_TOGGLE` | `A` | 同物理 K4，翻转自动挡 |
| 手动 | `AUTO_OFF` | `M` | 强制切回手动，不翻转 |

虚拟命令只在游戏 `RUNNING` 时生效；K2 有自动释放计时，不会因脚本退出而卡键。`R` 由镜像服务用于请求整屏重发。

## 协议与验证

- UART：115200 8N1；MCU → PC 使用 `A5 5A` 同步头 + 命令字 + 数据 + 异或校验的显存块/显示开关/事件帧；PC → MCU 为单字节命令。完整格式、HTTP API 与和 Modbus 的区别见 [`docs/protocol.md`](docs/protocol.md)。
- 固件公开源码复现构建，`main.ihx` / `main.hex` 与最终产物的 SHA-256 完全一致。
- 镜像连接自动化测试共 24 项通过，覆盖假串口 + 真实 HTTP 的连接/断开/重连/错误分支；真实 Chromium 中验证了实时帧更新。
- 语音虚拟按键里程碑在真机完成五口令 **17/17** 桥接成功，并累计通过 362 项离线断言。验证口径与已知文档修正见 [`docs/testing.md`](docs/testing.md)。

## 许可证

- **源代码**（`firmware/`、`mirror/`、`voice/`、构建脚本）：[MIT License](LICENSE)。
- **本项目自制的文字文档**（`docs/` 与 `skills/mcu51/`）：[Creative Commons Attribution 4.0 International](docs/LICENSE-CC-BY-4.0.txt)（CC BY 4.0）。
- **第三方工具、库、模型权重及参考素材不属于本项目授权范围**：详见 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)。本仓库不包含语音模型权重、虚拟环境、第三方 IDE/编译器或课程资料。

如果你使用、修改或再发布本项目，建议保留仓库链接、许可证文本，并说明是否修改过源码。本项目与 Google、STC、普中、SenseVoice 或 sherpa-onnx 的维护方没有隶属或背书关系。

## 致谢

感谢 SDCC、stcgal、pyserial、sherpa-onnx、SenseVoice 等开源工具和模型作者，也感谢所有让这台 8 KB 的小游戏机真的跑起来、亮起来、出声并被听见的人。
