#!/usr/bin/env python3
"""
Host listener for ESP32-C3 UART SMS forwarding firmware.

The firmware emits UART_* JSON lines:
  UART_SMS:{...}
  UART_RESP:{...}
  UART_BOOT:{...}

This script supports one or more boards. Legacy single-device config still
works; multi-device config uses a "devices" list.
"""

import datetime as dt
import glob
import json
import logging
import os
import signal as signal_module
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from logging.handlers import RotatingFileHandler
from pathlib import Path

import serial
from serial.serialutil import SerialException

# ============ CONFIG (override via env vars where noted) ============
SERIAL_PORT_HINT = os.environ.get("SMS_PORT", "/dev/cu.usbmodem*")
BAUD_RATE        = int(os.environ.get("SMS_BAUD", "115200"))
LOG_FILE         = os.environ.get("SMS_LOG", str(Path.home() / "sms_listener.log"))

SIGNAL_CLI       = os.environ.get("SIGNAL_CLI", "/opt/homebrew/bin/signal-cli")
SIGNAL_CONFIG    = os.environ.get("SIGNAL_CONFIG", str(Path.home() / ".local/share/signal-cli-sms"))
SIGNAL_RPC_URL   = os.environ.get("SIGNAL_RPC_URL", "http://127.0.0.1:8080/api/v1/rpc")
SIGNAL_CLI_FALLBACK = os.environ.get("SIGNAL_CLI_FALLBACK", "0").lower() in ("1", "true", "yes", "on")
CONFIG_FILE      = os.environ.get("SMS_CONFIG", str(Path(__file__).resolve().parent / "config.json"))

RECONNECT_DELAY  = 5
SIGNAL_TIMEOUT   = 30
SEND_RETRIES     = 2

STATE_FILE       = os.environ.get("SMS_STATE", str(Path.home() / ".sms_listener_state.json"))
HISTORY_FILE     = os.environ.get("SMS_HISTORY", str(Path(__file__).resolve().parent / "history" / "sms_history.jsonl"))
MAX_SERIAL_LINE  = int(os.environ.get("SMS_MAX_SERIAL_LINE", "4096"))

DEFAULT_MONTHLY_PING_ENABLED = os.environ.get(
    "SMS_MONTHLY_PING",
    "1",
).lower() not in ("0", "false", "no")
DEFAULT_PING_HOST = os.environ.get("SMS_PING_HOST", "8.8.8.8")
PING_PACKET_SIZE = 3000
PING_MONTH_DAY = 1
DEFAULT_PING_HOUR = int(os.environ.get("SMS_PING_HOUR", "9"))
NOTIFY_PING = os.environ.get("SMS_NOTIFY_PING", "1").lower() not in ("0", "false", "no")
KEEPALIVE_REMINDER_HOUR = 10
# ================================================================

log = logging.getLogger("sms")
log.setLevel(logging.INFO)
fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
fh = RotatingFileHandler(LOG_FILE, maxBytes=2_000_000, backupCount=5, encoding="utf-8")
fh.setFormatter(fmt)
log.addHandler(fh)
sh = logging.StreamHandler(sys.stderr)
sh.setFormatter(fmt)
log.addHandler(sh)

running = True
state = {}
state_lock = threading.Lock()
signal_lock = threading.Lock()
history_lock = threading.Lock()
claimed_ports = set()
claimed_ports_lock = threading.Lock()


def env_bool(name, default):
    raw = os.environ.get(name)
    if raw is None:
        return bool(default)
    return raw.lower() not in ("0", "false", "no")


def env_int(name, default):
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return int(default)
    try:
        return int(raw)
    except ValueError:
        print(f"FATAL: 环境变量 {name} 必须是整数，当前为 {raw!r}", file=sys.stderr)
        sys.exit(1)


def as_int_list(value):
    if value in (None, "", []):
        return []
    if isinstance(value, int):
        return [value]
    if isinstance(value, str):
        value = [x.strip() for x in value.split(",") if x.strip()]
    if not isinstance(value, list):
        raise ValueError("must be an integer or list of integers")
    result = []
    for item in value:
        days = int(item)
        if days <= 0:
            raise ValueError("days must be positive")
        result.append(days)
    return sorted(set(result))


def parse_activation_date(value):
    if not value:
        return None
    text = str(value).strip()
    try:
        return dt.date.fromisoformat(text[:10])
    except ValueError:
        try:
            return dt.datetime.fromisoformat(text).date()
        except ValueError as exc:
            raise ValueError(f"invalid activation date: {value!r}") from exc


@dataclass
class DeviceConfig:
    name: str
    port: str = SERIAL_PORT_HINT
    baud: int = BAUD_RATE
    sms_recipient: str = ""
    debug_mode: bool = False
    monthly_ping_enabled: bool = DEFAULT_MONTHLY_PING_ENABLED
    ping_host: str = DEFAULT_PING_HOST
    ping_hour: int = DEFAULT_PING_HOUR
    monthly_sms_enabled: bool = False
    monthly_sms_day: int = 1
    monthly_sms_hour: int = 9
    monthly_sms_content: str = "ML307 SMS Bridge monthly keepalive"
    wifi_ssid: str = ""
    wifi_password: str = ""
    iccid: str = ""
    imsi: str = ""
    sim_name: str = ""
    activation_date: dt.date | None = None
    keepalive_reminder_days: list[int] = field(default_factory=list)
    reminder_hour: int = KEEPALIVE_REMINDER_HOUR

    def __post_init__(self):
        if not self.sim_name:
            self.sim_name = self.name
        self.name = self.sim_name
        if self.debug_mode and not self.sms_recipient:
            raise ValueError(f"device {self.name}: debug_mode=true requires sms_recipient")
        if self.monthly_sms_enabled and not self.sms_recipient:
            raise ValueError(f"device {self.name}: monthly_sms_enabled=true requires sms_recipient")
        if not 1 <= self.monthly_sms_day <= 28:
            raise ValueError(f"device {self.name}: monthly_sms_day must be 1..28")
        if not 0 <= self.monthly_sms_hour <= 23:
            raise ValueError(f"device {self.name}: monthly_sms_hour must be 0..23")
        if not 0 <= self.ping_hour <= 23:
            raise ValueError(f"device {self.name}: ping_hour must be 0..23")
        if not 0 <= self.reminder_hour <= 23:
            raise ValueError(f"device {self.name}: reminder_hour must be 0..23")
        if self.keepalive_reminder_days and not self.activation_date:
            raise ValueError(f"device {self.name}: keepalive reminders require activation_date")


def load_json_config():
    path = Path(CONFIG_FILE)
    if not path.exists():
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"FATAL: 无法解析 config 文件 {path}: {e}", file=sys.stderr)
        sys.exit(1)


def bool_from_cfg(device_cfg, root_cfg, key, default):
    return bool(device_cfg.get(key, root_cfg.get(key, default)))


def int_from_cfg(device_cfg, root_cfg, key, default):
    return int(device_cfg.get(key, root_cfg.get(key, default)))


def build_device_config(raw_device, root_cfg, idx):
    sim_name = str(raw_device.get("sim_name") or raw_device.get("name") or f"device{idx + 1}").strip()
    reminder_days = (
        raw_device.get("keepalive_reminder_days")
        if "keepalive_reminder_days" in raw_device
        else raw_device.get("keepalive_reminders", raw_device.get("reminder_days", []))
    )
    activation_value = raw_device.get(
        "activation_date",
        raw_device.get("activation_time", raw_device.get("sim_activation_date")),
    )
    return DeviceConfig(
        name=sim_name,
        port=str(os.environ.get("SMS_PORT", SERIAL_PORT_HINT)),
        baud=int(raw_device.get("baud", root_cfg.get("baud", BAUD_RATE))),
        sms_recipient=str(raw_device.get("sms_recipient", root_cfg.get("sms_recipient", ""))).strip(),
        debug_mode=bool_from_cfg(raw_device, root_cfg, "debug_mode", False),
        monthly_ping_enabled=bool_from_cfg(
            raw_device,
            root_cfg,
            "monthly_ping_enabled",
            DEFAULT_MONTHLY_PING_ENABLED,
        ),
        ping_host=str(raw_device.get("ping_host", root_cfg.get("ping_host", DEFAULT_PING_HOST))).strip(),
        ping_hour=int_from_cfg(raw_device, root_cfg, "ping_hour", DEFAULT_PING_HOUR),
        monthly_sms_enabled=bool_from_cfg(raw_device, root_cfg, "monthly_sms_enabled", False),
        monthly_sms_day=int_from_cfg(raw_device, root_cfg, "monthly_sms_day", 1),
        monthly_sms_hour=int_from_cfg(raw_device, root_cfg, "monthly_sms_hour", 9),
        monthly_sms_content=str(
            raw_device.get("monthly_sms_content", root_cfg.get("monthly_sms_content", "ML307 SMS Bridge monthly keepalive"))
        ).strip(),
        wifi_ssid=str(os.environ.get("SMS_WIFI_SSID", root_cfg.get("wifi_ssid", ""))).strip(),
        wifi_password=str(os.environ.get("SMS_WIFI_PASSWORD", root_cfg.get("wifi_password", ""))),
        iccid=str(raw_device.get("iccid", raw_device.get("sim_iccid", ""))).strip(),
        imsi=str(raw_device.get("imsi", raw_device.get("sim_imsi", ""))).strip(),
        sim_name=sim_name,
        activation_date=parse_activation_date(activation_value),
        keepalive_reminder_days=as_int_list(reminder_days),
        reminder_hour=int_from_cfg(raw_device, root_cfg, "reminder_hour", KEEPALIVE_REMINDER_HOUR),
    )


def load_config():
    cfg = load_json_config()
    signal_sender = os.environ.get("SIGNAL_SENDER", cfg.get("signal_sender", "")).strip()
    signal_recipient = os.environ.get("SIGNAL_RECIPIENT", cfg.get("signal_recipient", "")).strip()
    if not signal_sender or not signal_recipient:
        print(f"FATAL: 请在 {CONFIG_FILE} 中填写 signal_sender 与 signal_recipient。", file=sys.stderr)
        sys.exit(1)

    raw_devices = cfg.get("devices")
    if raw_devices is None:
        raw_devices = [{
            "sim_name": cfg.get("sim_name", cfg.get("name", "default")),
            "baud": env_int("SMS_BAUD", cfg.get("baud", BAUD_RATE)),
            "sms_recipient": os.environ.get("SMS_RECIPIENT", cfg.get("sms_recipient", "")),
            "debug_mode": env_bool("SMS_DEBUG_MODE", cfg.get("debug_mode", False)),
            "monthly_ping_enabled": env_bool(
                "SMS_MONTHLY_PING",
                cfg.get("monthly_ping_enabled", DEFAULT_MONTHLY_PING_ENABLED),
            ),
            "ping_host": os.environ.get("SMS_PING_HOST", cfg.get("ping_host", DEFAULT_PING_HOST)),
            "ping_hour": env_int("SMS_PING_HOUR", cfg.get("ping_hour", DEFAULT_PING_HOUR)),
            "monthly_sms_enabled": env_bool("SMS_MONTHLY_SMS", cfg.get("monthly_sms_enabled", False)),
            "monthly_sms_day": env_int("SMS_MONTHLY_SMS_DAY", cfg.get("monthly_sms_day", 1)),
            "monthly_sms_hour": env_int("SMS_MONTHLY_SMS_HOUR", cfg.get("monthly_sms_hour", 9)),
            "monthly_sms_content": os.environ.get("SMS_MONTHLY_SMS_CONTENT", cfg.get("monthly_sms_content", "ML307 SMS Bridge monthly keepalive")),
            "wifi_ssid": os.environ.get("SMS_WIFI_SSID", cfg.get("wifi_ssid", "")),
            "wifi_password": os.environ.get("SMS_WIFI_PASSWORD", cfg.get("wifi_password", "")),
            "iccid": os.environ.get("SMS_ICCID", cfg.get("iccid", cfg.get("sim_iccid", ""))),
            "imsi": os.environ.get("SMS_IMSI", cfg.get("imsi", cfg.get("sim_imsi", ""))),
            "sim_name": cfg.get("sim_name", cfg.get("name", "")),
            "activation_date": cfg.get("activation_date", cfg.get("activation_time", cfg.get("sim_activation_date"))),
            "keepalive_reminder_days": cfg.get("keepalive_reminder_days", cfg.get("keepalive_reminders", cfg.get("reminder_days", []))),
            "reminder_hour": env_int("SMS_REMINDER_HOUR", cfg.get("reminder_hour", KEEPALIVE_REMINDER_HOUR)),
        }]
    if not isinstance(raw_devices, list) or not raw_devices:
        print("FATAL: devices 必须是非空数组。", file=sys.stderr)
        sys.exit(1)

    try:
        devices = [build_device_config(d, cfg, i) for i, d in enumerate(raw_devices)]
    except Exception as e:
        print(f"FATAL: 设备配置错误: {e}", file=sys.stderr)
        sys.exit(1)

    names = [d.name for d in devices]
    if len(names) != len(set(names)):
        print("FATAL: devices[].sim_name 必须唯一。", file=sys.stderr)
        sys.exit(1)

    return signal_sender, signal_recipient, devices


SIGNAL_SENDER, SIGNAL_RECIPIENT, DEVICES = load_config()


def _shutdown(signum, frame):
    global running
    log.info(f"signal {signum} received, shutting down")
    running = False


signal_module.signal(signal_module.SIGINT, _shutdown)
signal_module.signal(signal_module.SIGTERM, _shutdown)


def load_state():
    path = Path(STATE_FILE)
    if not path.exists():
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception as e:
        log.warning(f"unable to load state file {path}: {e}")
        return {}


def save_state_locked():
    path = Path(STATE_FILE)
    tmp = path.with_suffix(path.suffix + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception as e:
        log.warning(f"unable to save state file {path}: {e}")


def device_state(name):
    with state_lock:
        return state.setdefault("devices", {}).setdefault(name, {})


def update_device_state(name, updates):
    with state_lock:
        dev = state.setdefault("devices", {}).setdefault(name, {})
        dev.update(updates)
        save_state_locked()


def get_device_state_value(name, key):
    with state_lock:
        return state.setdefault("devices", {}).setdefault(name, {}).get(key)


def format_time_fullwidth(now=None):
    return (now or dt.datetime.now()).strftime("%H:%M:%S")


def format_history_time(now=None):
    return (now or dt.datetime.now()).strftime("%Y-%m-%d %H:%M:%S")


def ensure_sms_history_file():
    path = Path(HISTORY_FILE)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch(exist_ok=True)
    except Exception as e:
        log.error("sms_history init failed path=%s error=%s", path, e)


def append_sms_history(record):
    path = Path(HISTORY_FILE)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        with history_lock:
            with open(path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        log.info(
            "sms_history recorded sim=%r forwarded_local=%s path=%s",
            record.get("sim_name"),
            record.get("forwarded_local"),
            path,
        )
    except Exception as e:
        log.error("sms_history write failed path=%s error=%s", path, e)


def compact_label(value):
    return "".join(str(value or "").split())


def format_short(sms):
    ts = sms.get("timestamp", "")
    time_part = ""
    if "," in ts:
        time_part = ts.split(",", 1)[1]
        for sep in ("+", "-"):
            if sep in time_part:
                time_part = time_part.split(sep, 1)[0]
                break
    if not time_part:
        time_part = time.strftime("%H:%M:%S")
    content = sms.get("content", "")
    device = sms.get("device")
    prefix = f" [{compact_label(device)}]" if device else ""
    return f"[{time_part}]{prefix} {content}"


def _signal_send(msg):
    payload = {
        "jsonrpc": "2.0",
        "method": "send",
        "params": {
            "account": SIGNAL_SENDER,
            "message": msg,
            "recipient": [SIGNAL_RECIPIENT],
        },
        "id": f"sms_listener_{int(time.time() * 1000)}",
    }
    body = json.dumps(payload).encode("utf-8")

    with signal_lock:
        for attempt in range(1, SEND_RETRIES + 2):
            try:
                req = urllib.request.Request(
                    SIGNAL_RPC_URL,
                    data=body,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=SIGNAL_TIMEOUT) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                if "error" not in data:
                    log.info(f"-> Signal OK: {msg[:80]}")
                    return True
                log.error(f"signal RPC attempt {attempt} failed: {str(data.get('error'))[:200]}")
            except (urllib.error.URLError, TimeoutError) as e:
                log.error(f"signal RPC attempt {attempt} failed: {e}")
            except Exception as e:
                log.exception(f"signal RPC attempt {attempt} crashed: {e}")
            time.sleep(2 ** attempt)

    if not SIGNAL_CLI_FALLBACK:
        return False

    cmd = [
        SIGNAL_CLI,
        "--config", SIGNAL_CONFIG,
        "-a", SIGNAL_SENDER,
        "send",
        "-m", msg,
        SIGNAL_RECIPIENT,
    ]
    with signal_lock:
        for attempt in range(1, SEND_RETRIES + 2):
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=SIGNAL_TIMEOUT)
                if r.returncode == 0:
                    log.info(f"-> Signal OK via fallback CLI: {msg[:80]}")
                    return True
                log.error(f"signal-cli fallback attempt {attempt} failed ({r.returncode}): {r.stderr.strip()[:200]}")
            except subprocess.TimeoutExpired:
                log.error(f"signal-cli fallback attempt {attempt} timed out")
            except FileNotFoundError:
                log.error(f"signal-cli not found at {SIGNAL_CLI}, giving up")
                return False
            except Exception as e:
                log.exception(f"signal-cli fallback attempt {attempt} crashed: {e}")
            time.sleep(2 ** attempt)
    return False


def parse_uart_payload(line, prefix):
    if not line.startswith(prefix):
        return None
    payload = line[len(prefix):].strip()
    try:
        data = json.loads(payload)
    except json.JSONDecodeError as e:
        log.warning(f"bad {prefix} json: {e}: {payload[:200]!r}")
        return None
    if not isinstance(data, dict):
        log.warning(f"bad {prefix} payload type: {type(data).__name__}")
        return None
    return data


def write_uart_json(ser, obj):
    line = json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n"
    ser.write(line.encode("utf-8"))
    ser.flush()


class DeviceWorker(threading.Thread):
    def __init__(self, cfg):
        super().__init__(name=f"sms-device-{cfg.name}", daemon=False)
        self.cfg = cfg
        self.status = {}
        self.last_status_request = 0.0
        self.startup_debug_step = "done"
        self.startup_debug_last_action = 0.0
        self.current_port = None

    def log_prefix(self):
        return f"[{self.cfg.name}]"

    def resolve_candidates(self):
        hint = self.cfg.port
        if "*" in hint or "?" in hint:
            return sorted(glob.glob(hint))
        return [hint] if os.path.exists(hint) else []

    def claim_port(self):
        while running:
            for port in self.resolve_candidates():
                with claimed_ports_lock:
                    if port not in claimed_ports:
                        claimed_ports.add(port)
                        self.current_port = port
                        return port
            log.warning(f"{self.log_prefix()} no free serial device matching {self.cfg.port}, retrying...")
            self.maybe_keepalive_reminders()
            time.sleep(RECONNECT_DELAY)
        return None

    def release_port(self):
        if self.current_port:
            with claimed_ports_lock:
                claimed_ports.discard(self.current_port)
            self.current_port = None

    def send_status_request(self, ser, reason, min_interval=60):
        now = time.monotonic()
        if now - self.last_status_request >= min_interval:
            write_uart_json(ser, {"type": "status"})
            self.last_status_request = now
            log.info(f"{self.log_prefix()} {reason}")

    @staticmethod
    def normalize_digits(value):
        return "".join(ch for ch in str(value) if ch.isdigit())

    @staticmethod
    def extract_iccid(message):
        for raw_line in str(message).splitlines():
            line = raw_line.strip()
            if "+ICCID:" in line:
                return DeviceWorker.normalize_digits(line.split(":", 1)[1])
        return DeviceWorker.normalize_digits(message)

    @staticmethod
    def extract_imsi(message):
        best = ""
        for raw_line in str(message).splitlines():
            line = raw_line.strip()
            digits = DeviceWorker.normalize_digits(line)
            if 14 <= len(digits) <= 16 and line not in ("OK", "ERROR"):
                best = digits
                break
        return best or DeviceWorker.normalize_digits(message)

    def read_line_for_identify(self, ser, timeout=20):
        end = time.monotonic() + timeout
        while running and time.monotonic() < end:
            raw = ser.readline(MAX_SERIAL_LINE)
            if not raw:
                continue
            if len(raw) >= MAX_SERIAL_LINE and not raw.endswith((b"\n", b"\r")):
                log.warning(f"{self.log_prefix()} discarding overlong serial line during identify")
                try:
                    ser.reset_input_buffer()
                except Exception:
                    pass
                continue
            line = raw.decode("utf-8", errors="ignore").strip()
            if line:
                return line
        return ""

    def wait_for_modem_ready(self, ser, timeout=150):
        end = time.monotonic() + timeout
        write_uart_json(ser, {"type": "status"})
        self.last_status_request = time.monotonic()
        while running and time.monotonic() < end:
            if self.status.get("modem_ready") is True and self.status.get("modem_busy") is not True:
                return True
            line = self.read_line_for_identify(ser, timeout=2)
            if line:
                self.handle_uart_line(line)
            if time.monotonic() - self.last_status_request >= 10:
                write_uart_json(ser, {"type": "status"})
                self.last_status_request = time.monotonic()
        return False

    def query_at_response(self, ser, cmd, timeout=20):
        write_uart_json(ser, {"type": "at", "cmd": cmd})
        end = time.monotonic() + timeout
        while running and time.monotonic() < end:
            line = self.read_line_for_identify(ser, timeout=2)
            if not line:
                continue
            resp = parse_uart_payload(line, "UART_RESP:")
            if resp is not None and resp.get("command") == "at":
                return resp.get("message", ""), bool(resp.get("success"))
            self.handle_uart_line(line)
        return "", False

    def verify_sim_identity(self, ser):
        if not self.cfg.iccid and not self.cfg.imsi:
            return True
        if not self.wait_for_modem_ready(ser):
            log.warning(f"{self.log_prefix()} modem not ready while identifying SIM")
            return False

        if self.cfg.iccid:
            msg, ok = self.query_at_response(ser, "AT+ICCID")
            actual = self.extract_iccid(msg)
            expected = self.normalize_digits(self.cfg.iccid)
            if not ok or actual != expected:
                log.warning(f"{self.log_prefix()} ICCID mismatch expected={expected} actual={actual or '(empty)'}")
                return False
            log.info(f"{self.log_prefix()} ICCID matched {actual}")

        if self.cfg.imsi:
            msg, ok = self.query_at_response(ser, "AT+CIMI")
            actual = self.extract_imsi(msg)
            expected = self.normalize_digits(self.cfg.imsi)
            if not ok or actual != expected:
                log.warning(f"{self.log_prefix()} IMSI mismatch expected={expected} actual={actual or '(empty)'}")
                return False
            log.info(f"{self.log_prefix()} IMSI matched {actual}")

        return True

    def handle_sms(self, sms):
        normalized = {
            "device": self.cfg.name,
            "sender": sms.get("from") or sms.get("sender", "未知"),
            "timestamp": sms.get("timestamp", ""),
            "content": sms.get("content") or sms.get("message", ""),
            "raw": sms,
        }
        log.info(f"{self.log_prefix()} SMS from={normalized['sender']} content={normalized['content'][:80]!r}")
        print(json.dumps(normalized, ensure_ascii=False), flush=True)
        received_at = format_history_time()
        forwarded_local = _signal_send(format_short(normalized))
        append_sms_history({
            "time": received_at,
            "sim_name": self.cfg.sim_name,
            "content": normalized["content"],
            "forwarded_local": forwarded_local,
        })

    def handle_resp(self, resp):
        command = resp.get("command", "")
        success = resp.get("success")
        message = resp.get("message", "")
        log.info(f"{self.log_prefix()} UART response command={command!r} success={success} message={message!r}")
        if command == "status":
            self.status = resp
        elif command == "ping":
            self.status["modem_busy"] = False
            if NOTIFY_PING:
                ok = "成功" if success else "失败"
                _signal_send(f"[{format_time_fullwidth()}] {compact_label(self.cfg.name)}保号Ping{ok}:{message}")
            if self.startup_debug_step == "waiting_ping":
                self.startup_debug_step = "pending_sms"
                self.startup_debug_last_action = 0.0
        elif command == "sms":
            self.status["modem_busy"] = False
            if self.startup_debug_step == "waiting_sms":
                self.startup_debug_step = "done"
                self.startup_debug_last_action = 0.0
                log.info(f"{self.log_prefix()} startup debug SMS self-test completed success={success}")
        elif command == "wifi":
            log.info(f"{self.log_prefix()} WiFi config response success={success} message={message!r}")

    def handle_uart_line(self, line):
        sms = parse_uart_payload(line, "UART_SMS:")
        if sms is not None:
            self.handle_sms(sms)
            return
        resp = parse_uart_payload(line, "UART_RESP:")
        if resp is not None:
            self.handle_resp(resp)
            return
        boot = parse_uart_payload(line, "UART_BOOT:")
        if boot is not None:
            log.info(f"{self.log_prefix()} UART boot: {boot}")
            return
        log.debug(f"{self.log_prefix()} serial debug: {line}")

    def monthly_ping_key(self, now):
        return now.strftime("%Y-%m")

    def modem_ready_for_command(self, ser, reason, interval=60):
        if self.status.get("modem_ready") is True and self.status.get("modem_busy") is not True:
            return True
        self.send_status_request(ser, reason, interval)
        return False

    def maybe_monthly_ping(self, ser):
        if not self.cfg.monthly_ping_enabled or self.startup_debug_step != "done":
            return
        now = dt.datetime.now()
        if now.day != PING_MONTH_DAY or now.hour < self.cfg.ping_hour:
            return
        key = self.monthly_ping_key(now)
        if get_device_state_value(self.cfg.name, "last_monthly_ping") == key:
            return
        if not self.modem_ready_for_command(ser, "monthly ping waiting for modem_ready status"):
            return
        write_uart_json(ser, {"type": "ping", "host": self.cfg.ping_host, "size": PING_PACKET_SIZE})
        self.status["modem_busy"] = True
        update_device_state(self.cfg.name, {
            "last_monthly_ping": key,
            "last_monthly_ping_at": now.isoformat(timespec="seconds"),
        })
        log.info(f"{self.log_prefix()} monthly ping sent host={self.cfg.ping_host} size={PING_PACKET_SIZE} month={key}")

    def maybe_monthly_sms(self, ser):
        if not self.cfg.monthly_sms_enabled or self.startup_debug_step != "done":
            return
        now = dt.datetime.now()
        if now.day != self.cfg.monthly_sms_day or now.hour < self.cfg.monthly_sms_hour:
            return
        key = now.strftime("%Y-%m")
        if get_device_state_value(self.cfg.name, "last_monthly_sms") == key:
            return
        if not self.modem_ready_for_command(ser, "monthly SMS waiting for modem_ready status"):
            return
        content = f"{self.cfg.monthly_sms_content} {now.isoformat(timespec='seconds')}"
        write_uart_json(ser, {"type": "sms", "to": self.cfg.sms_recipient, "content": content})
        self.status["modem_busy"] = True
        update_device_state(self.cfg.name, {
            "last_monthly_sms": key,
            "last_monthly_sms_at": now.isoformat(timespec="seconds"),
        })
        log.info(f"{self.log_prefix()} monthly SMS sent to {self.cfg.sms_recipient} month={key}")

    def maybe_startup_debug_selftest(self, ser):
        if not self.cfg.debug_mode or self.startup_debug_step == "done":
            return
        now = time.monotonic()
        if self.startup_debug_step.startswith("waiting_"):
            if now - self.startup_debug_last_action > 120:
                log.warning(f"{self.log_prefix()} startup debug step {self.startup_debug_step} timed out")
                self.startup_debug_step = "pending_sms" if self.startup_debug_step == "waiting_ping" else "done"
                self.startup_debug_last_action = 0.0
            return
        if not self.modem_ready_for_command(ser, "startup debug waiting for modem_ready status", interval=10):
            return
        if self.startup_debug_step == "pending_ping":
            write_uart_json(ser, {"type": "ping", "host": self.cfg.ping_host, "size": PING_PACKET_SIZE})
            self.status["modem_busy"] = True
            self.startup_debug_step = "waiting_ping"
            self.startup_debug_last_action = now
            log.info(f"{self.log_prefix()} startup debug ping sent host={self.cfg.ping_host} size={PING_PACKET_SIZE}")
        elif self.startup_debug_step == "pending_sms":
            content = f"ML307 SMS Bridge debug self-test {dt.datetime.now().isoformat(timespec='seconds')}"
            write_uart_json(ser, {"type": "sms", "to": self.cfg.sms_recipient, "content": content})
            self.status["modem_busy"] = True
            self.startup_debug_step = "waiting_sms"
            self.startup_debug_last_action = now
            log.info(f"{self.log_prefix()} startup debug SMS sent to {self.cfg.sms_recipient}")

    def reminder_key(self, days):
        return f"{self.cfg.activation_date.isoformat()}:{days}"

    def maybe_keepalive_reminders(self):
        if not self.cfg.activation_date or not self.cfg.keepalive_reminder_days:
            return
        now = dt.datetime.now()
        if now.hour < self.cfg.reminder_hour:
            return
        reminders = get_device_state_value(self.cfg.name, "keepalive_reminders_sent") or {}
        updates = None
        for days in self.cfg.keepalive_reminder_days:
            due_date = self.cfg.activation_date + dt.timedelta(days=days)
            key = self.reminder_key(days)
            if now.date() == due_date and reminders.get(key) != due_date.isoformat():
                msg = f"[{format_time_fullwidth(now)}] {compact_label(self.cfg.sim_name)}需要保号({days}天)"
                if _signal_send(msg):
                    updates = dict(reminders)
                    updates[key] = due_date.isoformat()
                    reminders = updates
                    log.info(f"{self.log_prefix()} keepalive reminder sent days={days} due={due_date}")
        if updates is not None:
            update_device_state(self.cfg.name, {"keepalive_reminders_sent": reminders})

    def listen_loop(self, port):
        log.info(f"{self.log_prefix()} opening {port} @ {self.cfg.baud}")
        ser = serial.Serial(port, self.cfg.baud, timeout=1, write_timeout=3, exclusive=True)
        log.info(f"{self.log_prefix()} connected")
        try:
            self.status = {}
            self.last_status_request = time.monotonic()
            self.startup_debug_step = "pending_ping" if self.cfg.debug_mode else "done"
            self.startup_debug_last_action = 0.0
            try:
                ser.reset_input_buffer()
            except Exception:
                pass
            write_uart_json(ser, {"type": "status"})
            if not self.verify_sim_identity(ser):
                raise SerialException(f"{self.cfg.name} SIM identity mismatch on {port}")
            if self.cfg.wifi_ssid:
                write_uart_json(ser, {
                    "type": "wifi",
                    "ssid": self.cfg.wifi_ssid,
                    "password": self.cfg.wifi_password,
                })
                log.info(f"{self.log_prefix()} WiFi config sent ssid={self.cfg.wifi_ssid!r}")
            while running:
                self.maybe_keepalive_reminders()
                self.maybe_startup_debug_selftest(ser)
                self.maybe_monthly_sms(ser)
                self.maybe_monthly_ping(ser)
                raw = ser.readline(MAX_SERIAL_LINE)
                if not raw:
                    continue
                if len(raw) >= MAX_SERIAL_LINE and not raw.endswith((b"\n", b"\r")):
                    log.warning(f"{self.log_prefix()} discarding overlong serial line >= {MAX_SERIAL_LINE} bytes")
                    try:
                        ser.reset_input_buffer()
                    except Exception:
                        pass
                    continue
                line = raw.decode("utf-8", errors="ignore").strip()
                if line:
                    self.handle_uart_line(line)
        finally:
            try:
                ser.close()
            except Exception:
                pass

    def run(self):
        log.info(
            f"{self.log_prefix()} config port={self.cfg.port} sms_recipient={self.cfg.sms_recipient or '(unset)'} "
            f"debug={self.cfg.debug_mode} monthly_sms={self.cfg.monthly_sms_enabled} "
            f"sim={self.cfg.sim_name} activation={self.cfg.activation_date} reminders={self.cfg.keepalive_reminder_days}"
        )
        while running:
            port = self.claim_port()
            if not port:
                break
            try:
                self.listen_loop(port)
            except SerialException as e:
                log.warning(f"{self.log_prefix()} serial disconnected: {e}")
            except Exception as e:
                log.exception(f"{self.log_prefix()} unexpected error: {e}")
            finally:
                self.release_port()
            if running:
                self.maybe_keepalive_reminders()
                log.info(f"{self.log_prefix()} reconnecting in {RECONNECT_DELAY}s...")
                time.sleep(RECONNECT_DELAY)


def send_startup_notification():
    deadline = time.monotonic() + 300
    log.info("sending startup notification; waiting up to 300s for signal RPC")
    while running:
        msg = f"[{format_time_fullwidth()}] 转发器已上线,设备数:{len(DEVICES)}"
        if _signal_send(msg):
            return
        if time.monotonic() >= deadline:
            log.error("startup notification not sent within 300s")
            return
        log.warning("startup notification pending; retrying in 10s")
        time.sleep(10)


def identify_sims():
    seen = set()
    candidates = []
    for cfg in DEVICES:
        worker = DeviceWorker(cfg)
        for port in worker.resolve_candidates():
            key = (port, cfg.baud)
            if key not in seen:
                seen.add(key)
                candidates.append((port, cfg.baud))

    if not candidates:
        print("未找到串口设备。")
        return 1

    exit_code = 0
    for port, baud in candidates:
        result = {"port": port, "baud": baud, "iccid": "", "imsi": "", "ready": False, "error": ""}
        try:
            with serial.Serial(port, baud, timeout=1, write_timeout=3, exclusive=True) as ser:
                ser.reset_input_buffer()
                worker = DeviceWorker(DeviceConfig(name="identify", port=port, baud=baud))
                if not worker.wait_for_modem_ready(ser, timeout=60):
                    result["error"] = "modem not ready"
                    exit_code = 1
                else:
                    result["ready"] = True
                    msg, ok = worker.query_at_response(ser, "AT+ICCID", timeout=15)
                    if ok:
                        result["iccid"] = worker.extract_iccid(msg)
                    else:
                        result["error"] = "AT+ICCID failed"
                        exit_code = 1
                    msg, ok = worker.query_at_response(ser, "AT+CIMI", timeout=15)
                    if ok:
                        result["imsi"] = worker.extract_imsi(msg)
                    else:
                        result["error"] = (result["error"] + "; " if result["error"] else "") + "AT+CIMI failed"
                        exit_code = 1
        except SerialException as e:
            result["error"] = str(e)
            exit_code = 1
        except Exception as e:
            result["error"] = repr(e)
            exit_code = 1

        print(json.dumps(result, ensure_ascii=False))
        if result["iccid"] or result["imsi"]:
            snippet = {k: v for k, v in (("iccid", result["iccid"]), ("imsi", result["imsi"])) if v}
            print("config:", json.dumps(snippet, ensure_ascii=False))

    return exit_code


def main():
    global state
    if "--identify-sims" in sys.argv:
        sys.exit(identify_sims())

    state = load_state()
    ensure_sms_history_file()

    log.info("=== sms_listener starting ===")
    log.info(f"config_file={CONFIG_FILE} log={LOG_FILE}")
    log.info(f"signal: {SIGNAL_SENDER} -> {SIGNAL_RECIPIENT}")
    log.info(f"signal_rpc={SIGNAL_RPC_URL} fallback_cli={SIGNAL_CLI_FALLBACK}")
    log.info(f"state={STATE_FILE} history={HISTORY_FILE} devices={len(DEVICES)}")
    threading.Thread(
        target=send_startup_notification,
        name="startup-notification",
        daemon=True,
    ).start()

    workers = [DeviceWorker(cfg) for cfg in DEVICES]
    for worker in workers:
        worker.start()
    try:
        while running and any(worker.is_alive() for worker in workers):
            for worker in workers:
                worker.join(timeout=1)
    finally:
        for worker in workers:
            worker.join(timeout=3)
    log.info("=== sms_listener stopped ===")


if __name__ == "__main__":
    main()
