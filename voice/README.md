# 可选扩展：离线语音 → 小恐龙虚拟按键

这是最终版的上位机语音控制扩展：在 Windows 电脑上采集模拟耳麦，离线事件门控 + SenseVoice-Small int8 识别五个口令，再把语义命令通过**本地 HTTP**发给 [`../mirror/mirror_server.py`](../mirror/mirror_server.py)。镜像服务仍是串口唯一所有者，固件把虚拟按键并入原有物理键逻辑。

> 语音完全可选。只玩板上的小恐龙不需要麦克风、Python 语音环境或模型权重。

## 最终链路

```text
模拟耳麦 → MME 原始输入（44.1 kHz 单声道，32 ms 块）
  → 因果能量事件门控（10 ms RMS 帧；默认阈值 -42 dBFS；允许合并≤80 ms间隙；事件至少100 ms；前留50 ms/后要求100 ms）
  → SenseVoice-Small int8（zh，use_itn=False，CPU，默认4线程）
  → 一声音事件最多一个语义命令，不自动重试
  → HTTP POST http://127.0.0.1:8765/api/virtual-key/...
  → mirror_server.py 唯一写串口 K / C / A / M
  → STC89C52RC 固件虚拟按键（只在游戏 RUNNING 生效）
```

最终正式模式为 `--emit mcu`；它不注入键盘、不直接打开串口。最终桌面入口的五口令映射：

| 口令 | 语义命令 | 串口 | 固件动作 |
|---|---|---|---|
| 跳跃 | `K1_TAP` | `K` | 普通起跳 |
| 起飞 | `K1_DOUBLE_TAP` | `K`×2，约80 ms | 两次 K1 触发双击飞行 |
| 缩小 | `K2_PULSE` | `C` | 虚拟按住 K2 约1秒后自动释放 |
| 无敌 | `K4_TOGGLE` | `A` | 同物理 K4，翻转自动挡 |
| 手动 | `AUTO_OFF` | `M` | 强制 `auto_mode=0`，不翻转 |

## 文件

- [`voice_asr_events.py`](voice_asr_events.py)：最终识别/事件门控/桥接客户端（公开版把本机绝对路径改为可配置路径、清除了个人姓名和候选状态文案；识别参数未变）。
- [`mcu_k1.py`](mcu_k1.py)：本机 HTTP 客户端，发送 K1 单次/双击、K2 脉冲、K4 翻转、手动命令；单次请求不重试，防止重复触发。
- [`win_key1.py`](win_key1.py)：保留的**可选旧键盘测试** sink，仅当显式 `--emit key1` 时使用，向当前焦点输入数字 `1`，与最终游戏链路无关；日常请用 `--emit mcu`。
- [`requirements.txt`](requirements.txt)：语音虚拟环境依赖。

早期 KWS 回退程序、个人录音、实验日志、安装好的虚拟环境和模型权重不在公开仓库中。

## 环境

- Windows x64，已验证 Python **3.12**；最终使用的依赖版本见 [`requirements.txt`](requirements.txt)：
  `sherpa-onnx==2.0.4`、`numpy==2.5.5`、`sounddevice==0.5.6`、`sentencepiece==0.2.3`、`pypinyin==0.56.0`。
- 最终验证安装还含 `onnxruntime==1.32.0` 等传递依赖。建议用独立虚拟环境，避免与镜像服务的 `pyserial`/其他项目依赖冲突。
- 模拟耳麦输入。最终环境是 Realtek 模拟口的 **MME** 路径；WASAPI shared 在该机被音效处理链失真，不作为最终配置。你的声卡名称/设备编号可能不同。
- 模型权重 **不包含**在本仓库中，见下节。

## 准备模型（必须单独下载）

最终默认寻找仓库根下 `models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/`，其中至少包含 `model.int8.onnx` 与 `tokens.txt`。发布包不会替你下载或重新分发权重。

从 sherpa-onnx 官方模型发布页/上游仓库获取对应的 SenseVoice-Small 模型，放到该目录；也可以任选其一：

- 命令行 `--model-dir <你的模型目录>`；
- 环境变量 `SENSEVOICE_MODEL_DIR=<你的模型目录>`。

模型的许可与权重来源要求由上游决定（详见 [`../THIRD_PARTY_NOTICES.md`](../THIRD_PARTY_NOTICES.md)）。网络下载和模型合规由使用者自行确认。

## 安装与运行

```powershell
cd voice
python -m venv .venv-voice
.\.venv-voice\Scripts\python.exe -m pip install -r requirements.txt
```

先按 [`../mirror/README.md`](../mirror/README.md) 启动镜像服务并连接开发板。然后：

```powershell
# 先只自检麦克风/设备列表或离线 dry-run
.\.venv-voice\Scripts\python.exe voice_asr_events.py --list-devices
.\.venv-voice\Scripts\python.exe voice_asr_events.py --wav path\to\sample.wav --model-dir ..\models\sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17

# 最终五口令 → MCU 虚拟键（推荐保持镜像服务运行，开发板已连接）
.\.venv-voice\Scripts\python.exe -u voice_asr_events.py --emit mcu `
  --command-map "跳跃=K1_TAP,起飞=K1_DOUBLE_TAP,缩小=K2_PULSE,无敌=K4_TOGGLE,手动=AUTO_OFF" `
  --double-gap-ms 80 --model-dir ..\models\sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17
```

不加 `--emit mcu` 时默认 `dry-run`，只打印/统计，不发送任何键或串口命令。`--wav` 离线回放强制 dry-run；`--record` 仅实时模式可保存 WAV，可能包含个人语音，请勿公开上传。可用 `--log` / `--jsonl` 保存本地诊断；公开分享前检查路径和内容。

### 麦克风/阈值调参

- 默认 `--device-name "Microphone (Realtek"` 来自最终实机调优。其他声卡请先用 `--list-devices` 查看，再用 `--device <索引>` 或 `--device-name <子串>` 指定；不要盲目沿用。
- 默认 `--threshold-db -42` 是针对最终 MME 底噪校准的。换麦克风、房间或增益后需要重新调阈值；安静环境误触发多可适当提高阈值，漏触发可降低。
- `--accept-rule loose` 是默认；`pure`/`exact` 更严格但可能降低召回。`--threads 4` 为最终默认，较慢 CPU 可降为1测试。
- 两个实时识别进程不能同时占用同一麦克风；也不要同时运行最终模式与旧键盘模式。
- 仅支持最终验证的 Windows MME 采集路径；Linux/macOS 的音频后端与命令未验证。

## 验证与安全边界

- 最终虚拟键里程碑真机验收：五口令 **17/17** 命中并桥接成功，覆盖跳跃9、起飞3、缩小1、无敌2、手动2；失败计数0、镜像坏包0。
- 362 项离线断言覆盖命令映射、单次/双击桥接、计数隔离、断链/写失败不重试、双击失败分支等。
- 详细验收口径、版本差异与测试局限见 [`../docs/testing.md`](../docs/testing.md)。

如果只需要听命令而不让游戏动作，用默认 dry-run。若发现模型或依赖需要额外数据/许可，请遵守上游要求，不要将个人录音或未授权权重提交到本仓库。
