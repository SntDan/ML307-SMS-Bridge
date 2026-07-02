# ML307-SMS-Bridge

ESP32-C3 + ML307 短信转发固件，附带可选的 macOS/Signal 上位机。

本项目基于 [`chenxuuu/sms_forwarding`](https://github.com/chenxuuu/sms_forwarding) 整理和扩展。测试设备为该项目中推荐的小蓝鲸 WIFI 短信宝，适合需要低成本短信接收、短信转发、SIM 保号 ping 和多卡管理的场景。

本项目在上游基础上新增了直接通过 USB 串口进行双向数据交互的 JSON 接口：不只是从串口读取短信内容，也可以由主机下发命令，完成短信发送、AT 调试、WiFi 写入、状态查询和保号 ping。

上游项目以设备端 Web 后台为主要操作入口，支持网页配置、网页发送短信、网页 Ping 和网页 AT 终端。本项目保留其硬件和固件基础，但把主要自动化入口改为 USB 串口 JSON，初次配置、长期运行和上位机自动化都可以不依赖网页。

主要新增功能：

- USB 串口结构化协议：输出 `UART_BOOT`、`UART_RESP`、`UART_SMS`，方便主机程序稳定解析。
- USB 串口下发命令：支持 `status`、`sms`、`at`、`wifi`、`ping`、`help`，也保留简单文本命令。
- 串口写入 WiFi：主机可通过 JSON 写入 WiFi SSID/密码，并保存到 ESP32 NVS。
- 可配置大小的保号 Ping：支持 `size` 参数，默认 3000 bytes，并按 1000 bytes 分片，避免 ML307 单包过大。
- macOS/Signal 上位机：短信转发到 Signal，支持多设备、多 SIM 识别、短信历史记录和 launchd 常驻。
- 保号自动化：支持每月 Ping、每月短信保号，以及按开卡日期计算的手动保号提醒。

## 效果截图

短信转发到 Signal：

![Signal SMS forward](docs/images/signal-sms-forward.png)

月度保号 ping 通知：

![Signal keepalive ping](docs/images/signal-ping-keepalive.png)

## 固件

ESP32-C3 通过 UART 控制 ML307 模组，并通过 USB 串口向主机提供 JSON 接口。上位机不需要直接操作 ML307，只要按行读写 ESP32-C3 的 USB 串口即可。

固件支持：

- 接收短信，并输出 `UART_SMS:{...}`
- 通过 USB 串口发送短信
- AT 命令透传，便于调试 SIM、信号和网络注册
- 查询状态，包括模组就绪、忙碌状态、WiFi 状态和 IP
- 通过 USB 串口写入 WiFi 配置，并保存到 ESP32 NVS
- 蜂窝网络 ping，可用于 SIM 保号
- ping 自动分片，避免 ML307 单包过大导致失败
- 不需要进入设备网页后台即可完成主要配置和操作

固件源码：

```text
firmware/source/code.ino
firmware/source/wifi_config.h
```

## 测试硬件

本项目实际测试使用 [`chenxuuu/sms_forwarding`](https://github.com/chenxuuu/sms_forwarding) 中推荐的小蓝鲸 WIFI 短信宝。

README 不提供外接 ESP32-C3 与 ML307 模组的接线说明；这部分没有在本项目中单独验证。使用其他板卡时，请以自己的硬件原理图和上游项目说明为准。

## UART 协议

固件输出：

```text
UART_BOOT:{...}    # 启动信息
UART_RESP:{...}    # 命令响应
UART_SMS:{...}     # 收到短信
```

常用 JSON 命令：

```json
{"type":"status"}
{"type":"sms","to":"+10000000000","content":"hello"}
{"type":"at","cmd":"AT+CSQ"}
{"type":"wifi","ssid":"YOUR_WIFI_SSID","password":"YOUR_WIFI_PASSWORD"}
{"type":"ping","host":"8.8.8.8","size":3000}
{"type":"help"}
```

也支持简单文本命令：

```text
STATUS
SMS +10000000000 hello
AT+CSQ
PING 8.8.8.8
help
```

短信事件示例：

```text
UART_SMS:{"type":"sms_received","from":"...","timestamp":"...","content":"..."}
```

状态响应示例：

```text
UART_RESP:{"type":"response","command":"status","success":true,"message":"ok","uptime_ms":28111,"serial1_ready":true,"modem_ready":true,"modem_busy":false,"wifi_connected":false,"wifi_ssid":"YOUR_WIFI_SSID","ip":""}
```

## Ping / SIM 保号

示例命令：

```json
{"type":"ping","host":"8.8.8.8","size":3000}
```

ML307 的 `AT+MPING` 单包大小有限制。固件会把较大的 ping 拆成 1000 bytes 分片，例如：

```text
3000 bytes → 1000 + 1000 + 1000
```

每个分片最多重试 2 次，片间有短暂停顿，不会无限重试。这样即使网络临时波动，也能把保号流量控制在可预期范围内。

成功响应示例：

```text
UART_RESP:{"type":"response","command":"ping","success":true,"message":"总大小: 3000 bytes, 分片: 3, 目标: 8.8.8.8, 包大小: 1000 bytes, 延迟: 401ms, TTL: 106"}
```

上位机还提供三种保号相关功能，每张 SIM 可以单独配置：

- 月度 ping：`monthly_ping_enabled`，每月 1 日 `ping_hour` 点后执行一次 3000 bytes ping。
- 手动保号提醒：填写 `activation_date`、`keepalive_reminder_days` 和 `reminder_hour`，到期当天通过 Signal 提醒你手动保号。
- 月度短信保号：`monthly_sms_enabled`，每月 `monthly_sms_day` 日 `monthly_sms_hour` 点后向 `sms_recipient` 发送一条短信。

示例：

```json
{
  "sim_name": "UKGG",
  "sms_recipient": "+441234567890",
  "monthly_ping_enabled": true,
  "ping_hour": 9,
  "monthly_sms_enabled": false,
  "monthly_sms_day": 1,
  "monthly_sms_hour": 9,
  "monthly_sms_content": "ML307 SMS Bridge monthly keepalive",
  "activation_date": "2026-01-01",
  "keepalive_reminder_days": [350, 360],
  "reminder_hour": 10
}
```

`keepalive_reminder_days` 是从 `activation_date` 开始计算的天数；`reminder_hour` 是当天几点后提醒。这个提醒只发 Signal 通知，不会自动产生短信或流量。`monthly_sms_enabled` 会真正发送短信，开启前请确认目标号码、套餐费用和运营商规则。

## 编译和刷写

安装 Arduino CLI、ESP32 core 和依赖库：

```bash
brew install arduino-cli
arduino-cli config init
arduino-cli config add board_manager.additional_urls https://espressif.github.io/arduino-esp32/package_esp32_index.json
arduino-cli core update-index
arduino-cli core install esp32:esp32
arduino-cli lib install pdulib ReadyMail
```

编译：

```bash
cd firmware
./build_and_flash.sh
```

刷写：

```bash
PORT=/dev/cu.usbmodemXXXX ./build_and_flash.sh
```

默认 FQBN：

```text
esp32:esp32:makergo_c3_supermini
```

如需覆盖：

```bash
FQBN=esp32:esp32:makergo_c3_supermini PORT=/dev/cu.usbmodemXXXX ./build_and_flash.sh
```

如果正在运行上位机监听程序，刷写前先停止它，否则串口可能被占用。

## 可选：macOS/Signal 上位机

`sms_listener.py` 用于把固件输出的短信事件转发到 Signal，也可以管理多块板、识别 SIM、发送保号提醒，并按月执行 ping 或短信保号。

安装依赖：

```bash
python3 -m pip install -r requirements.txt
```

创建配置：

```bash
cp config.example.json config.json
```

配置项说明：

- `signal_sender`：发送 Signal 消息的账号
- `signal_recipient`：接收人手机号或群组 UUID
- `wifi_ssid` / `wifi_password`：上位机会通过 UART 写入 ESP32 NVS
- `devices[].sim_name`：本地显示名，例如 `UKGG`
- `devices[].iccid` 或 `devices[].imsi`：多设备时建议填写至少一个
- `devices[].monthly_ping_enabled`：只给需要保号的 SIM 开启
- `devices[].ping_hour`：月度 ping 在每月 1 日几点后执行
- `devices[].monthly_sms_enabled`：每月发送一条短信用于保号，需同时填写 `sms_recipient`
- `devices[].monthly_sms_day` / `monthly_sms_hour`：月度短信的日期和小时
- `devices[].monthly_sms_content`：月度短信内容，程序会自动追加时间戳
- `devices[].activation_date`：开卡或计时起始日期，格式如 `2026-01-01`
- `devices[].keepalive_reminder_days`：从 `activation_date` 起算的提醒天数，例如 `[350, 360]`
- `devices[].reminder_hour`：手动保号提醒在当天几点后发送

手动运行：

```bash
python3 sms_listener.py
```

识别当前连接的 SIM：

```bash
python3 sms_listener.py --identify-sims
```

默认使用本地 `signal-cli` JSON-RPC：

```text
http://127.0.0.1:8080/api/v1/rpc
```

## 可选：macOS LaunchAgent

复制示例 plist：

```bash
cp launchd/com.example.ml307-sms-bridge.plist ~/Library/LaunchAgents/com.example.ml307-sms-bridge.plist
```

编辑其中的绝对路径和 `SIGNAL_CONFIG`，然后加载：

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.example.ml307-sms-bridge.plist
launchctl kickstart -k gui/$(id -u)/com.example.ml307-sms-bridge
```

重启：

```bash
launchctl kickstart -k gui/$(id -u)/com.example.ml307-sms-bridge
```

查看状态：

```bash
launchctl print gui/$(id -u)/com.example.ml307-sms-bridge
```

## 目录结构

```text
.
├── firmware/
│   ├── source/
│   │   ├── code.ino
│   │   └── wifi_config.h
│   ├── docs/README.md
│   └── build_and_flash.sh
├── docs/images/
│   ├── signal-sms-forward.png
│   └── signal-ping-keepalive.png
├── sms_listener.py
├── config.example.json
├── requirements.txt
└── launchd/
    └── com.example.ml307-sms-bridge.plist
```

## 隐私和安全

不要提交：

- `config.json`
- 日志文件和短信历史
- ICCID / IMSI
- 真实手机号
- Signal 账号或群组 UUID
- WiFi 名称和密码
- 固件编译产物

仓库自带 `.gitignore`，已经排除了常见本地文件。

## 使用前请注意

请在合法、合规、获得授权的前提下使用本项目。短信内容、手机号、ICCID、IMSI、Signal 账号和 WiFi 信息都可能包含敏感信息，部署前应确认日志、配置文件和转发目标不会泄露这些数据。

蜂窝网络 ping、短信发送和长期在线可能产生运营商费用，也可能受运营商公平使用政策、保号规则或当地法规限制。不同 SIM、套餐、国家和运营商的计费方式不同，实际费用和保号效果需要以运营商条款和账单为准。

本项目适合个人实验和自托管使用。长期运行前建议先小规模测试，确认供电、散热、网络、Signal 转发和自动重启策略稳定后再无人值守部署。

## 致谢

感谢 [`chenxuuu/sms_forwarding`](https://github.com/chenxuuu/sms_forwarding) 提供 ESP32-C3 + ML307 低成本短信转发方案。本项目在此基础上整理了 USB 串口 JSON 协议、可选 macOS/Signal 上位机、多设备识别和保号 ping 流程。

## License

MIT. See [LICENSE](LICENSE).

---

## English

ML307-SMS-Bridge is an ESP32-C3 + ML307 SMS forwarding and SIM keepalive project, with an optional macOS/Signal host listener.

This project is based on [`chenxuuu/sms_forwarding`](https://github.com/chenxuuu/sms_forwarding) and was tested on the 小蓝鲸 WIFI 短信宝 board recommended by that upstream project.

The main addition is a bidirectional USB serial JSON interface. Instead of only reading SMS text from serial output, a host can also send structured commands to the firmware for SMS sending, AT debugging, WiFi provisioning, status checks, and keepalive ping.

The upstream project mainly uses the device Web console for configuration, sending SMS, ping tests, and AT terminal access. This project keeps the same hardware and firmware foundation, but moves the primary automation path to USB serial JSON, so initial setup, long-running operation, and host-side automation do not need the Web UI.

### Added features

- Structured USB serial protocol with `UART_BOOT`, `UART_RESP`, and `UART_SMS` events.
- Host-to-device JSON commands for `status`, `sms`, `at`, `wifi`, `ping`, and `help`.
- WiFi provisioning over USB serial, persisted in ESP32 NVS.
- Configurable keepalive ping size, defaulting to 3000 bytes.
- Safe ping chunking into 1000-byte packets to avoid ML307 packet-size limits.
- Optional macOS/Signal listener for forwarding SMS messages to Signal.
- Multi-device and multi-SIM identification using ICCID or IMSI.
- Local SMS history file, generated automatically at runtime.
- Monthly ping keepalive, monthly SMS keepalive, and manual keepalive reminders based on activation date.
- launchd example for running the host listener as a macOS background service.

### Hardware tested

This repository was tested with 小蓝鲸 WIFI 短信宝 from the upstream project.

This README does not provide wiring instructions for a separate ESP32-C3 board and ML307 module, because that setup was not independently tested in this project. If you use other hardware, follow your own board schematic and the upstream project documentation.

### Firmware

The firmware source is located at:

```text
firmware/source/code.ino
firmware/source/wifi_config.h
```

Main serial outputs:

```text
UART_BOOT:{...}    # boot event
UART_RESP:{...}    # command response
UART_SMS:{...}     # incoming SMS
```

Common JSON commands:

```json
{"type":"status"}
{"type":"sms","to":"+10000000000","content":"hello"}
{"type":"at","cmd":"AT+CSQ"}
{"type":"wifi","ssid":"YOUR_WIFI_SSID","password":"YOUR_WIFI_PASSWORD"}
{"type":"ping","host":"8.8.8.8","size":3000}
{"type":"help"}
```

Simple text commands are also supported:

```text
STATUS
SMS +10000000000 hello
AT+CSQ
PING 8.8.8.8
help
```

### Ping and SIM keepalive

Example ping command:

```json
{"type":"ping","host":"8.8.8.8","size":3000}
```

The firmware splits larger ping traffic into 1000-byte chunks:

```text
3000 bytes → 1000 + 1000 + 1000
```

Each chunk has bounded retries, so temporary network issues do not create unlimited traffic.

The optional host listener supports three keepalive-related workflows per SIM:

- Monthly ping: `monthly_ping_enabled`, executed once per month after `ping_hour`.
- Manual keepalive reminder: `activation_date`, `keepalive_reminder_days`, and `reminder_hour`; sends a Signal reminder only.
- Monthly SMS keepalive: `monthly_sms_enabled`; sends one SMS per month to `sms_recipient`.

`monthly_sms_enabled` really sends an SMS. Check your recipient number, carrier pricing, and SIM plan rules before enabling it.

### Optional macOS/Signal host listener

`sms_listener.py` reads firmware events from USB serial, forwards incoming SMS messages to Signal, manages multiple boards, identifies SIMs, records SMS history, and runs keepalive automation.

Install dependencies:

```bash
python3 -m pip install -r requirements.txt
```

Create a local config:

```bash
cp config.example.json config.json
```

Identify connected SIMs:

```bash
python3 sms_listener.py --identify-sims
```

Run manually:

```bash
python3 sms_listener.py
```

The listener uses local `signal-cli` JSON-RPC by default:

```text
http://127.0.0.1:8080/api/v1/rpc
```

### Main files

```text
.
├── firmware/
│   ├── source/
│   │   ├── code.ino
│   │   └── wifi_config.h
│   ├── docs/README.md
│   └── build_and_flash.sh
├── docs/images/
│   ├── signal-sms-forward.png
│   └── signal-ping-keepalive.png
├── sms_listener.py
├── config.example.json
├── requirements.txt
└── launchd/
    └── com.example.ml307-sms-bridge.plist
```

### Notes before use

Use this project only where you are authorized to receive, forward, send, and store SMS messages. SMS content, phone numbers, ICCID, IMSI, Signal accounts, and WiFi credentials may be sensitive.

Cellular ping, SMS sending, and long-running connectivity may incur carrier fees and may be subject to fair-use policies or local regulations. Actual cost and keepalive effectiveness depend on your SIM plan and carrier terms.

For unattended use, test the device first with your own power supply, thermal conditions, cellular network, Signal setup, and restart strategy.
