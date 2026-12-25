# 小恐龙 · 网页上位机（只读真机 OLED 镜像）

本目录包含最终版网页前端、Python 本地镜像服务与唯一第三方依赖 `pyserial>=3.5`。网页打开的是开发板真实 OLED 显存，不是另跑一个 PC 小游戏。

## 文件

- [`dino_mirror.html`](dino_mirror.html)：自包含前端（内联样式/脚本，无需构建、无外部 CDN）。包含真机 GDDRAM 画布、链路诊断、串口“连接开发板/刷新/断开/重新连接”卡片、Web Audio 可选音效、显示偏好。
- [`mirror_server.py`](mirror_server.py)：本地 Python HTTP 服务；串口唯一所有者；增量解析 `A5 5A` 帧、缓存显存、转发事件、接收语音虚拟键并写单字节命令。
- [`requirements.txt`](requirements.txt)：仅 `pyserial>=3.5`；其余为 Python 标准库。

## 环境与快速开始

最终验证环境：Windows 11、**Python 3.12 + pyserial 3.5**、Microsoft Edge / Chromium。其他 Python 3 版本及非 Windows 平台未验收；Linux 上串口名通常是 `/dev/ttyUSB0` 之类。

```powershell
cd mirror
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
# 推荐：只启动 HTTP，由网页负责打开/释放串口
.\.venv\Scripts\python.exe -B mirror_server.py --no-auto-connect
```

打开 <http://127.0.0.1:8765/>：

1. 在右侧“开发板连接”卡片选择 CH340 对应串口（可点“刷新”）；
2. 点“连接开发板”，成功显示 `已连接 COM3 · 115200 baud`（端口以实际枚举为准）；
3. “断开/重新连接”会释放或重开串口；错误在卡片内提示。若自动连接，也可直接运行：

```powershell
.\.venv\Scripts\python.exe -B mirror_server.py --port COM3
```

默认只监听 `127.0.0.1:8765`，不对外网开放。**请勿改成 `0.0.0.0` 或暴露到公网**：HTTP 无鉴权，且 `/api/virtual-key/*` 可写入控制命令。麦克风语音程序也只访问本机这个地址。

## 通信协议摘要

MCU → PC（UART 115200 8N1）：

- 显存块：`A5 5A 01 page col len data[len] xor`
- 显示开关：`A5 5A 02 on xor`
- 事件：`A5 5A 03 code xor`，`code=1` 得分、`code=2` 死亡，供网页可选 Web Audio 音效

PC → MCU 单字节由本服务统一写：

| 字节 | 请求 | 最终用途 |
|---|---|---|
| `R` | `GET /api/request-full` 或连接后自动请求 | 整屏重发 |
| `K` | `POST /api/virtual-key/k1` | 虚拟 K1 点按；起飞时由语音桥连发两次，间隔约80 ms |
| `C` | `POST /api/virtual-key/k2` | 虚拟按住 K2，约1秒后固件自动释放 |
| `A` | `POST /api/virtual-key/k4` | 虚拟 K4 翻自动挡 |
| `M` | `POST /api/virtual-key/manual` | 强制回手动挡 |

端点与校验细节见 [`../docs/protocol.md`](../docs/protocol.md) 和 `mirror_server.py` 顶部说明。镜像服务把端口生命周期集中在一个进程，语音脚本不直接打开串口；这样烧录之外的运行期不会有两进程抢口。

## HTTP API 一览

- `GET /`：返回镜像页；`GET /api/frame`：16 B 头 + 1024 B page-major GDDRAM；`GET /api/events?since=N`：游戏事件；`GET /api/status`：诊断；`GET /api/ports`：系统串口；`GET /api/request-full`：请求重发。
- `POST /api/connect`：JSON `{"port":"COM3"}` 或 `{}` 自动选择 CH340；`POST /api/disconnect`：释放串口但保持 HTTP。
- `POST /api/virtual-key/k1|k2|k4|manual`：本机语音桥使用的虚拟键；未连接返回 503。`k1` 的单次请求只写一个 `K`，双击由调用方显式发两次。

## 最终形态与测试

最终版网页包含“连接开发板”动态开关串口的能力；**PC 音效是可选的 Web Audio 合成**，板上无源蜂鸣器由固件通过 P3.3 独立驱动，两者可同时使用。

验收摘要：Python 语法检查、内联 JS `node --check`、HTML ID 检查；离线模拟串口 + 真实 HTTP 集成测试 24 项全过；真实浏览器中验证了连接、断开、重连和实时帧更新。完整记录见 [`../docs/testing.md`](../docs/testing.md)。
