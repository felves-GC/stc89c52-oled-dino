# 小恐龙游戏机 · 通信协议与控制命令说明

本项目的串口/HTTP/语音协议均为自定义轻量协议，不是Modbus。镜像服务为COM口的唯一所有者，下位机到PC为只读显示数据，PC到下位机只发送少量单字节控制命令。

## 1. 串口物理参数

- MCU UART：STC89C52RC内置UART，模式1（8位可变波特率），Timer2作波特率发生器；11.0592 MHz、12T、115200 bit/s，8N1。
- 连接：MCU P3.1 TXD → CH340 RX；MCU P3.0 RXD ← CH340 TX；共地。
- 中断策略：UART收发都轮询，不开串口中断；Timer0/P3.3音频不被串口ISR抢占。镜像发送耗时短（32 B块帧约3.4 ms量级）。

## 2. 下位机 → PC：OLED镜像与事件

所有帧同步头为 `A5 5A`，之后是命令字、字段与1字节异或校验。`xor`覆盖同步头之后的所有字节（含命令字），不包括A5、5A。

### 2.1 显存块帧 CMD=0x01

格式：`A5 5A 01 page col len data[len] xor`

| 字段 | 长度 | 含义 |
|---|---:|---|
| A5 5A | 2 B | 同步头 |
| 01 | 1 B | 显存块命令 |
| page | 1 B | OLED页号0～7，每页8行像素 |
| col | 1 B | 起始列0～127 |
| len | 1 B | 本块列数，固件按32列一块；要求len>0且col+len≤128 |
| data[len] | len B | GDDRAM字节：每列1字节，bit0=该页最上行，bit7=最下行 |
| xor | 1 B | `01 ^ page ^ col ^ len ^ data[0] ^ ... ^ data[len-1]` |

SSD1306显存布局是页优先：字节地址对应 `page*128+col`，8行竖直成字节。固件每写一块真实OLED，就同步发同page/col/len/data的块帧；网页按相同布局还原128×64单色画布。每块驱动版本号+1；累计块数与校验坏包计数用于诊断。

示例（离线断言用）：`A5 5A 01 00 00 01 55 55` 表示page0、col0写1字节0x55，校验 `01^00^00^01^55=0x55`。

### 2.2 显示开关帧 CMD=0x02

格式：`A5 5A 02 on xor`，on=1开显示（初始化发0xAF后），on=0关；`xor=02^on`。

- 开：`A5 5A 02 01 03`
- 关：`A5 5A 02 00 02`

晚连接时固件早已过开机阶段，不会重发显示开帧；镜像服务在成功打开串口并请求整屏时自行将显示影子置ON并推进版本，收到重发的显存块即可显示。

### 2.3 游戏事件帧 CMD=0x03

格式：`A5 5A 03 code xor`，`xor=03^code`。事件经串口 TX 上报，网页轮询后用 Web Audio 合成**可选的 PC 音效**；最终版固件同时会通过 P3.3 独立驱动板上无源蜂鸣器，两套声音互不替代。

| code | 事件 | 触发 | 示例完整帧 |
|---:|---|---|---|
| 01 | score | 每越过1个障碍（含15分最后一分） | `A5 5A 03 01 02` |
| 02 | death | 碰撞死亡一次 | `A5 5A 03 02 01` |

事件是通知边沿，不是可回放状态；网页首次打开不补播历史。网页音频：得分square约2093 Hz/35 ms；死亡triangle双响D4→A3后接原创A小调下行BGM，总约1.53 s；静音/过期事件不播。

## 3. PC → 单片机：单字节命令

镜像服务独占串口写端；语音脚本/网页不直接写COM口。MCU在镜像UART RX上轮询，读到已知字节才执行，每次清RI。

| ASCII | 十六进制 | 语义 | 固件动作 |
|---|---|---:|---|
| R | 0x52 | 请求整屏重发 | 下一主循环置full，重发8页显存（不改变游戏状态） |
| K | 0x4B | K1_TAP 虚拟K1点按 | 并入一次K1新按下沿，与物理K1共用普通跳/双击飞行判断；按压时间由脚本控制 |
| C | 0x43 | K2_PULSE 虚拟按住K2 | 设置约40个25 ms逻辑拍的缩小计时，约1 s后自动释放；不存长按键 |
| A | 0x41 | K4_TOGGLE 虚拟K4点按 | RUNNING时与物理K4一样翻转auto_mode |
| M | 0x4D | AUTO_OFF 手动 | RUNNING时强制auto_mode=0，不翻转；已手动保持手动 |

语音口令最终映射：**跳跃→K1_TAP；起飞→K1_DOUBLE_TAP（写两次K，间隔约80 ms，形成双击飞行）；缩小→K2_PULSE；无敌→K4_TOGGLE；手动→AUTO_OFF**。虚拟命令只在RUNNING生效；K3物理键负责开始/重启。串口意外断开不会卡住按键：K2有自动释放计时，K1/K4是一次性事件。

## 4. 镜像服务 HTTP API（本机127.0.0.1:8765）

| 方法/路径 | 说明 |
|---|---|
| GET / | 返回镜像网页 dino_mirror.html |
| GET /api/frame | 16 B头+1024 B GDDRAM二进制。头按`<4sBBHII`：`DINO`、display_on、协议版本1、保留、version、blocks；后1024 B为page-major显存 |
| GET /api/events?since=N | 返回事件序号>N的通知；无since只取当前游标不重播；环形缓冲128条，溢出报dropped |
| GET /api/status | 连接/端口/波特率/display_on/版本/块数/坏包数/字节数/最后接收年龄/事件计数/虚拟键请求-成功-失败计数/connecting/error |
| GET /api/ports | 扫描系统串口返回device/description/name/hwid、当前connected/port/connecting |
| GET /api/request-full | 向已连接MCU写`'R'`；未连接返回requested=false |
| POST /api/connect | JSON body `{"port":"COM3"}`或`{}`自动选唯一CH340；成功200 `{connected:true,port,baud}`；占用/不存在/超时503带error；坏JSON或非法port400 |
| POST /api/disconnect | 关闭串口但保持HTTP服务，`{connected:false,requested:true}` |
| POST /api/virtual-key/k1 | 写一个`'K'`，返回`{sent,command:"K1_TAP",bytes:1}`；未连接503 |
| POST /api/virtual-key/k2 | 写`'C'`，K2_PULSE；同上计数 |
| POST /api/virtual-key/k4 | 写`'A'`，K4_TOGGLE |
| POST /api/virtual-key/manual | 写`'M'`，AUTO_OFF |

镜像服务串口读取线程：打开端口→清输入缓冲→写`'R'`请求整屏→按`A5 5A`重新同步并增量解析；校验错只丢当前候选并计bad_packets，不退出。网页每约30 ms轮询事件、每25 ms取帧；状态500 ms刷新。‘连接开发板’接口把端口生命周期放入该服务管理，关闭旧句柄后才开新句柄，杜绝两个进程同时占口。

## 5. 语音识别到镜像桥（上位机侧）

- 采集：MME原始模拟耳麦输入，44.1 kHz单声道32 ms块；SenseVoice-Small int8，语言zh，use_itn=False。
- 输出：`voice_asr_events.py --emit mcu`，每次接受事件最多执行一个语义命令，HTTP POST本地镜像服务；不经键盘注入、不直接打开串口。
- 桥接日志字段：keyword、command、end→mcu延迟、infer、bridge ok、http耗时、mcu_ok累计。验收17/17全成功，覆盖跳跃/起飞/缩小/无敌/手动。
- 快捷方式：桌面“小恐龙语音控制.lnk”，运行期间不要重复启动第二个实例抢占麦克风。

## 6. 与Modbus的区别（避免概念混淆）

Modbus是面向PLC/仪表的标准化主从协议，通常带从站地址、功能码、寄存器地址、CRC16（RTU）或MBAP头（TCP），数据对象为线圈/离散输入/保持寄存器/输入寄存器。本项目协议没有从站地址、功能码、CRC16，也不使用Modbus寄存器模型，是专门为OLED显存镜像+轻量事件+虚拟按键设计的紧凑串口帧和本地HTTP接口，二者不能直接互通。
