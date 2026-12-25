# 固件：STC89C52RC + SSD1306 OLED 小恐龙

裸机 C51 固件，面向普中 51-MS 开发板 + STC89C52RC/LE52RC（11.0592 MHz、12T、8 KB Flash）。最终成品由 **SDCC 4.5.0** 构建，不依赖 Keil。

## 目录

```text
firmware/
├─ src/
│  ├─ main.c       主循环、游戏规则、输入去抖/合并、碰撞计分、调度、蜂鸣器 ISR 入口
│  ├─ buzzer.c/.h  音符表、非阻塞音序、Timer1 音频驱动
│  ├─ oled.c/.h    SSD1306 I²C 驱动与显存块镜像挂接
│  ├─ mirror.c/.h  UART 115200 8N1 镜像帧、事件帧、虚拟键命令接收
│  └─ sprites.h    恐龙/障碍/飞鸟/数字/汉字/英文字模
└─ tools/build_sdcc.ps1   可复现构建脚本
```

具体引脚、定时器分工、蜂鸣器硬件隔离见 [`../docs/hardware.md`](../docs/hardware.md)；帧格式和命令见 [`../docs/protocol.md`](../docs/protocol.md)。

## 最终功能

- 开机页显示“第二组 / 12月24日”约 2 秒。
- 物理键：K1 普通跳；约 300 ms 窗口内第二次有效 K1 触发飞行，每局 3 次、越过 2 个障碍自动落地；K2 按住缩成 8 px 高；K3 开始/暂停/重启；K4 自动挡。
- Timer0 约 1 ms 节拍：数码管扫描、按键采样消抖、LED 流水/闪烁；游戏每 25 ms 推进一拍。
- 三档速度：0～4 分 30 px/s、5～9 分 40 px/s、10～14 分 50 px/s；越过第 15 个障碍立即挑战成功并冻结。
- 奖励/事件反馈：OLED 汉字与动画、四位数码管分数、D3～D8 LED、实物无源蜂鸣器的得分音/死亡双响与下行 BGM/胜利号角。
- 碰撞死亡显示 `GAME OVER`，保留最终分数；板上蜂鸣器与网页可选音效互不替代。
- 所有 OLED 真实显存更新同步为镜像块；`K/C/A/M/R` 命令只影响约定的虚拟按键行为。

## 构建

前置：SDCC 4.5.0，`sdcc` 与 `packihx` 在 `PATH` 中；或者用环境变量 `SDCC`、`PACKIHX` 指向可执行文件。

PowerShell（Windows）：

```powershell
cd firmware
powershell -ExecutionPolicy Bypass -File .\tools\build_sdcc.ps1
```

脚本把源码复制到 `firmware/build/` 后构建，因此支持 SDCC 对 ASCII 路径的要求。`build/` 被 `.gitignore` 忽略，产物由构建或 GitHub Releases 提供。

等价手工命令（Linux/macOS 或 Git Bash 可用同样的 SDCC 选项）：

```sh
mkdir -p build && cd build
sdcc -mmcs51 --model-small --std-c11 --opt-code-size -c ../src/main.c
sdcc -mmcs51 --model-small --std-c11 --opt-code-size -c ../src/oled.c
sdcc -mmcs51 --model-small --std-c11 --opt-code-size -c ../src/mirror.c
sdcc -mmcs51 --model-small --std-c11 --opt-code-size -c ../src/buzzer.c
sdcc -mmcs51 --model-small --std-c11 --opt-code-size -o main.ihx main.rel oled.rel mirror.rel buzzer.rel
packihx main.ihx > main.hex
```

本仓库公开源码已按上述流程实际重建。Windows 下 `packihx | Set-Content -Encoding Ascii` 的脚本生成物与最终产物逐字节一致：

| 文件 | 字节 | SHA-256 |
|---|---:|---|
| `main.hex` | 23,020 | `E85B2E224EF35D7178E88280CFBAD16E6C3C46F5A340299549F3411AA4274874` |
| `main.ihx` | 19,757 | `AB316064C33171B276B02270268334D4CFDD2D217BE87FC7AF0D194C2C51D6B6` |

最终资源：ROM 8151 / 8192 B（余 41 B），DSEG 119 B、OSEG 20 B、ISEG 72 B、BSEG 1 B；栈从 `0xAF`（SP=0xAE）起可用 81 B。Flash 几乎用满，增加功能前先做空间预算。

## 烧录

安装 [stcgal](https://github.com/grigorig/stcgal) 与 `pyserial`，停止占用串口的镜像服务，再执行：

```powershell
stcgal -p COM3 -P stc89 -l 2400 -b 115200 build\main.ihx
```

先启动命令等待握手，再给目标板断电重新上电（冷启动）。`COM3`、`2400`、`115200` 只是本项目实测值，需要按你的板卡/串口确认。烧录后镜像服务可重新连接；若板载没有声音或行为不符，先检查老板子硬件改动（P11 跳帽拔除、P3.3 → P11 pin1 飞线）与供电，不要直接归因于代码。

已验证平台是 Windows + SDCC 4.5.0 + 普中51-MS老板子；其他操作系统可能需调整串口名和构建脚本。
