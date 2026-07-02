# ESP32-C3 UART SMS/Ping Firmware

Tested board: 小蓝鲸 WIFI 短信宝, as recommended by https://github.com/chenxuuu/sms_forwarding.

Serial: 115200 8N1.

## Commands

JSON:

```json
{"type":"sms","to":"+10000000000","content":"hello"}
{"type":"ping","host":"8.8.8.8"}
{"type":"at","cmd":"AT+CSQ"}
{"type":"wifi","ssid":"your-wifi","password":"your-password"}
{"type":"status"}
{"type":"help"}
```

Text:

```text
SMS +10000000000 hello
PING 8.8.8.8
AT+CSQ
STATUS
help
```

Responses are printed as:

```text
UART_RESP:{"type":"response","command":"ping","success":true,"message":"目标: 8.8.8.8, 延迟: 490ms, TTL: 107"}
UART_RESP:{"type":"response","command":"status","success":true,"message":"ok","uptime_ms":28111,"serial1_ready":true,"modem_ready":true,"modem_busy":false,"wifi_connected":false,"ip":""}
UART_SMS:{"type":"sms_received","from":"...","timestamp":"...","content":"..."}
```

USB serial is serviced during boot waits, modem power-cycle waits, AT retries, WiFi timeout, NTP wait, SMS sending, and Ping waiting.

WiFi credentials sent with `type=wifi` are saved in ESP32 NVS. `wifi_config.h` is only the fallback when no UART WiFi config has been saved.

## Flash Note

The connected board entered ESP32-C3 download mode automatically, without using physical buttons.
Full-image upload at 921600 was unstable on this USB link. The reliable method was 115200 baud with uncompressed esptool writes, and for the large app image, 128KB chunks.
