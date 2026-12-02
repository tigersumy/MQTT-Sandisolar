#!/usr/bin/env python3
"""
MQTT Power Monitor Daemon for Sandisolar Inverter Control.
Monitors Grid Voltage and Battery SOC via local MQTT, handles debounce, 
and triggers Inverter ON/OFF over local MQTT commands.
"""

import os
import sys
import json
import math
import time
import logging
import threading
from datetime import datetime
from logging.handlers import RotatingFileHandler
import urllib.request

# --- Load .env configuration ---
def _load_env():
    env_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if os.path.isfile(env_file):
        with open(env_file, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    k = k.strip()
                    v = v.strip().strip("'\"")
                    if k and k not in os.environ:
                        os.environ[k] = v

_load_env()

def _env_bool(name, default=False):
    val = os.getenv(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")

def _env_int(name, default, min_val, max_val):
    try:
        v = int(float(os.getenv(name, str(default))))
        return max(min_val, min(max_val, v))
    except (ValueError, TypeError):
        return default

# --- Configuration & Constants ---
MQTT_BROKER = os.getenv("MQTT_BROKER", "localhost")
MQTT_PORT = int(os.getenv("MQTT_PORT", "1883"))
MQTT_USER = os.getenv("MQTT_USER", "sandisolar_inv")
MQTT_PASSWORD = os.getenv("MQTT_PASSWORD", "sandisolar_pass")

# MQTT Topics (ESPHome standard format)
TOPIC_GRID_VOLTAGE = os.getenv("TOPIC_GRID_VOLTAGE", "sandisolar-controller/sensor/grid_voltage/state")
TOPIC_BATTERY_SOC = os.getenv("TOPIC_BATTERY_SOC", "sandisolar-controller/sensor/battery_soc/state")
TOPIC_BATTERY_TEMP = os.getenv("TOPIC_BATTERY_TEMP", "sandisolar-controller/sensor/bms_battery_temperature/state")
TOPIC_BATTERY_CURRENT = os.getenv("TOPIC_BATTERY_CURRENT", "sandisolar-controller/sensor/battery_current/state")
TOPIC_BATTERY_VOLTAGE = os.getenv("TOPIC_BATTERY_VOLTAGE", "sandisolar-controller/sensor/battery_voltage/state")
TOPIC_BMS_MAX_CHARGE_A = os.getenv("TOPIC_BMS_MAX_CHARGE_A", "sandisolar-controller/sensor/bms_max_allowed_charge_current/state")
TOPIC_AC_GRID_CHARGE_A = os.getenv("TOPIC_AC_GRID_CHARGE_A", "sandisolar-controller/number/ac_grid_charge_current/state")
TOPIC_CHARGE_STOP_SOC_STATE = os.getenv("TOPIC_CHARGE_STOP_SOC_STATE", "sandisolar-controller/number/battery_charge_stop_soc/state")
TOPIC_CHARGE_STOP_SOC_CMD = os.getenv("TOPIC_CHARGE_STOP_SOC_CMD", "sandisolar-controller/number/battery_charge_stop_soc/command")
TOPIC_SWITCH_STATE = os.getenv("TOPIC_SWITCH_STATE", "sandisolar-controller/switch/power_switch/state")
TOPIC_SWITCH_CMD = os.getenv("TOPIC_SWITCH_CMD", "sandisolar-controller/switch/power_switch/command")

# Automation Control & Status MQTT Topics (IPC with Telegram Bot / Dashboard)
TOPIC_AUTO_CMD = os.getenv("TOPIC_AUTO_CMD", "sandisolar/automation/command")
TOPIC_AUTO_STATE = os.getenv("TOPIC_AUTO_STATE", "sandisolar/automation/state")

# Control Thresholds
GRID_VOLTAGE_THRESHOLD = float(os.getenv("GRID_VOLTAGE_THRESHOLD", "100.0"))  # Volts. >= 100 is GRID ON (СВІТЛО Є), < 100 is GRID OFF (СВІТЛА НЕМАЄ)
BATTERY_SOC_THRESHOLD = int(os.getenv("BATTERY_SOC_THRESHOLD", "95"))         # Turn OFF target SOC (if < 95, keep ON to charge from grid)
GRID_CHARGE_SOC_THRESHOLD = int(os.getenv("GRID_CHARGE_SOC_THRESHOLD", "75")) # Start grid charging if inverter is OFF and SOC falls below this
BATTERY_COLD_THRESHOLD = float(os.getenv("BATTERY_COLD_THRESHOLD", "3.0"))    # °C. Below this, block automatic grid charge to protect LiFePO4 chemistry
BATTERY_CAPACITY_AH = max(10.0, float(os.getenv("BATTERY_CAPACITY_AH", "100.0")))  # Nominal Ah for Smart Start calculation

# Periodic Battery Balancing (100% full charge + hold on schedule, default: every 14 days / 2 weeks)
BALANCING_ENABLED = _env_bool("BALANCING_ENABLED", True)
BALANCING_INTERVAL_DAYS = _env_int("BALANCING_INTERVAL_DAYS", 14, 1, 60)  # Days between scheduled balancings (14 = every 2 weeks)
BALANCING_DAY_OF_WEEK = _env_int("BALANCING_DAY_OF_WEEK", 0, 0, 6)      # 0=Нд, 1=Пн, 2=Вт, 3=Ср, 4=Чт, 5=Пт, 6=Сб
BALANCING_HOUR = _env_int("BALANCING_HOUR", 2, 0, 23)                   # Local hour to start balancing (0..23)
BALANCING_HOLD_MIN = _env_int("BALANCING_HOLD_MIN", 30, 0, 180)         # Minutes to hold at 100% SOC before SoftOFF
BATTERY_DRIFT_VOLTAGE = float(os.getenv("BATTERY_DRIFT_VOLTAGE", "50.0")) # V (16S LiFePO4): if V < 50.0V while SOC >= 45% (2x), trigger 100% calibration (0 = off)
BATTERY_DRIFT_MIN_SOC = _env_int("BATTERY_DRIFT_MIN_SOC", 45, 20, 90)   # Min BMS SOC to classify low voltage as Coulomb-counter drift

# Night Tariff Charge with Smart Start (Dual-Zone Meter)
NIGHT_CHARGE_ENABLED = _env_bool("NIGHT_CHARGE_ENABLED", False)
NIGHT_CHARGE_START_HOUR = _env_int("NIGHT_CHARGE_START_HOUR", 23, 0, 23)  # Night window start hour (0..23)
NIGHT_CHARGE_END_HOUR = _env_int("NIGHT_CHARGE_END_HOUR", 7, 0, 23)       # Night window end hour (0..23)
NIGHT_CHARGE_TARGET_SOC = _env_int("NIGHT_CHARGE_TARGET_SOC", 95, 50, 100)
NIGHT_CHARGE_SMART_START = _env_bool("NIGHT_CHARGE_SMART_START", True)    # Delay start to finish right before END_HOUR
NIGHT_CHARGE_MARGIN_MIN = _env_int("NIGHT_CHARGE_MARGIN_MIN", 30, 0, 120) # Safety margin before night window ends (min)

# Path Setup
LOG_DIR = os.getenv("LOG_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs"))
LOG_FILE = os.path.join(LOG_DIR, "tuya_power_log.json")
BALANCING_STATE_FILE = os.path.join(LOG_DIR, "balancing_state.json")
LEGACY_REG139_STATE_FILE = os.path.join(LOG_DIR, "balancing_reg139_state.json")

# Telegram Configuration (Loaded from environment variables)
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

import paho.mqtt.client as mqtt

# --- Global State ---
state_lock = threading.Lock()
wake_event = threading.Event()
latest_data = {
    "grid_voltage": None,
    "grid_voltage_ts": 0,
    "battery_soc": None,
    "battery_soc_ts": 0,
    "battery_temp": None,
    "battery_temp_ts": 0,
    "battery_current": None,
    "battery_current_ts": 0,
    "battery_voltage": None,
    "battery_voltage_ts": 0,
    "bms_max_charge_a": None,
    "ac_grid_charge_a": None,
    "charge_stop_soc": None,
    "charge_stop_soc_ts": 0,
    "inverter_running": None,  # True/False (ON/OFF), mapped from power_switch
    "inverter_running_ts": 0,
}

# Debounce states
debounce = {
    "last_sample": None,       # "open" (OFF) or "closed" (ON)
    "consecutive_count": 0,
    "stable_status": "unknown",  # "СВІТЛО Є" or "СВІТЛА НЕМАЄ"
    "outage_alert_sent": False,  # Track if outage notification was sent
    "restored_alert_sent": True, # Track if restored notification was sent (True initially to prevent alert on startup)
    "last_battery_alert_step": None,  # Track battery low alerts (50, 40, 30, 20, 10)
    "cold_battery_alert_sent": False, # Track cold battery alert
    "drift_consecutive": 0,           # Consecutive low-voltage + high-SOC samples (BMS drift detector)
    "drift_alert_sent": False         # Latch to avoid repeated drift alerts until voltage recovers
}

# Periodic Balancing & Night Charge State
auto_features = {
    "force_full_charge": False,
    "force_full_source": "",       # "manual" or "scheduled"
    "force_full_start_ts": 0.0,
    "bal_hold_start_ts": 0.0,
    "bal_pending": False,          # Deferred balancing waiting for grid power to return
    "bal_pending_source": "",      # "manual" or "scheduled"
    "last_bal_done_ts": 0.0,       # Epoch timestamp of last completed 100% + balancing
    "last_bal_yday": -1,
    "bal_status_text": "Вимкнено",
    "saved_charge_stop_soc": None, # Previous Reg 139 value (e.g. 96) to restore after 100% balancing
    "nc_state": "OFF",             # "OFF", "DAY", "DONE", "WAITING", "CHARGING"
    "nc_status_text": "Вимкнено",
    "nc_planned_start": "—",
    "nc_enabled": NIGHT_CHARGE_ENABLED,
    "nc_start_hour": NIGHT_CHARGE_START_HOUR,
    "nc_end_hour": NIGHT_CHARGE_END_HOUR,
    "nc_target_soc": NIGHT_CHARGE_TARGET_SOC,
    "nc_smart_start": NIGHT_CHARGE_SMART_START,
    "nc_margin_min": NIGHT_CHARGE_MARGIN_MIN,
}

DAY_NAMES_UK = ["Нд", "Пн", "Вт", "Ср", "Чт", "Пт", "Сб"]

# Logger Configuration
os.makedirs(LOG_DIR, exist_ok=True)
logger = logging.getLogger("mqtt_power_monitor")
logger.setLevel(logging.INFO)
logger.propagate = False
logger.handlers.clear()

# File handler for JSON events
file_handler = RotatingFileHandler(LOG_FILE, maxBytes=2*1024*1024, backupCount=3, encoding="utf-8")
file_handler.setFormatter(logging.Formatter("%(message)s"))
logger.addHandler(file_handler)

# Console handler for readable logs
console_handler = logging.StreamHandler(sys.stdout)
console_formatter = logging.Formatter("%(asctime)s | %(levelname)-8s | %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
console_handler.setFormatter(console_formatter)
logger.addHandler(console_handler)

def send_telegram(text):
    """Send an HTML-formatted message to Telegram."""
    if not TELEGRAM_BOT_TOKEN:
        logger.warning("Telegram Bot Token not configured. Notification skipped.")
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = json.dumps({
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "parse_mode": "HTML"
    }).encode("utf-8")
    
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as response:
            response.read()
    except Exception as e:
        logger.error(f"Failed to send Telegram notification: {e}")

def log_event(event_type, raw_val, status_text, action_taken=None, error_msg=None):
    """Write standard JSON event to the log file."""
    event = {
        "timestamp": datetime.now().isoformat(),
        "event_type": event_type,
        "grid_voltage": raw_val,
        "status_text": status_text,
        "inverter_status": "running" if latest_data["inverter_running"] else "off",
        "battery_soc": latest_data["battery_soc"],
        "battery_temp": latest_data["battery_temp"],
        "action_taken": action_taken
    }
    if error_msg:
        event["error_msg"] = error_msg
    logger.info(json.dumps(event, ensure_ascii=False))

def wait_for_state_change(client, expected_running, timeout=10):
    """Wait for inverter state to transition to expected boolean running state."""
    start_time = time.time()
    while time.time() - start_time < timeout:
        with state_lock:
            if latest_data["inverter_running"] == expected_running:
                return True
        time.sleep(0.5)
    return False

def control_inverter(client, turn_on):
    """Publish command and verify transition. Returns True if successful, raises exception on timeout."""
    cmd = "ON" if turn_on else "OFF"
    client.publish(TOPIC_SWITCH_CMD, cmd, qos=1, retain=True)
    if not wait_for_state_change(client, turn_on, timeout=10):
        raise TimeoutError("Inverter state did not transition within 10 seconds")

def _load_balancing_state():
    """Load persisted balancing state (saved Reg 139, deferred bal_pending, last_bal_done_ts) on startup."""
    state_path = BALANCING_STATE_FILE
    if not os.path.isfile(state_path) and os.path.isfile(LEGACY_REG139_STATE_FILE):
        state_path = LEGACY_REG139_STATE_FILE
    if not os.path.isfile(state_path):
        return
    try:
        with open(state_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        saved_r139 = data.get("saved_charge_stop_soc")
        if saved_r139 is not None:
            saved_r139 = int(saved_r139)
            if not (10 <= saved_r139 < 100):
                saved_r139 = None
        bal_pending = bool(data.get("bal_pending", False))
        bal_pending_source = str(data.get("bal_pending_source", "scheduled") or "scheduled")
        last_done_ts = float(data.get("last_bal_done_ts", 0.0) or 0.0)
        nc_saved = data.get("night_cfg") if isinstance(data.get("night_cfg"), dict) else {}
        with state_lock:
            auto_features["saved_charge_stop_soc"] = saved_r139
            auto_features["bal_pending"] = bal_pending
            auto_features["bal_pending_source"] = bal_pending_source if bal_pending else ""
            auto_features["last_bal_done_ts"] = last_done_ts
            if "enabled" in nc_saved:
                auto_features["nc_enabled"] = bool(nc_saved["enabled"])
            if "start_hour" in nc_saved:
                auto_features["nc_start_hour"] = max(0, min(23, int(nc_saved["start_hour"])))
            if "end_hour" in nc_saved:
                auto_features["nc_end_hour"] = max(0, min(23, int(nc_saved["end_hour"])))
            if "target_soc" in nc_saved:
                auto_features["nc_target_soc"] = max(50, min(100, int(nc_saved["target_soc"])))
            if "smart_start" in nc_saved:
                auto_features["nc_smart_start"] = bool(nc_saved["smart_start"])
            if "margin_min" in nc_saved:
                auto_features["nc_margin_min"] = max(0, min(120, int(nc_saved["margin_min"])))
        logger.info(
            f"📂 Loaded persisted balancing/night state: saved_reg139={saved_r139}, "
            f"pending={bal_pending} ({bal_pending_source}), last_done_ts={int(last_done_ts)}, "
            f"night_en={auto_features['nc_enabled']} ({auto_features['nc_start_hour']:02d}:00-{auto_features['nc_end_hour']:02d}:00, target={auto_features['nc_target_soc']}%)"
        )
    except Exception as e:
        logger.warning(f"Failed to read {state_path}: {e}")

def _save_balancing_state():
    """Persist balancing & runtime night charge state atomically so it survives daemon restarts."""
    try:
        with state_lock:
            payload = {
                "saved_charge_stop_soc": auto_features["saved_charge_stop_soc"],
                "bal_pending": bool(auto_features["bal_pending"]),
                "bal_pending_source": auto_features["bal_pending_source"],
                "last_bal_done_ts": float(auto_features["last_bal_done_ts"]),
                "night_cfg": {
                    "enabled": bool(auto_features["nc_enabled"]),
                    "start_hour": int(auto_features["nc_start_hour"]),
                    "end_hour": int(auto_features["nc_end_hour"]),
                    "target_soc": int(auto_features["nc_target_soc"]),
                    "smart_start": bool(auto_features["nc_smart_start"]),
                    "margin_min": int(auto_features["nc_margin_min"]),
                },
            }
        os.makedirs(LOG_DIR, exist_ok=True)
        tmp_path = BALANCING_STATE_FILE + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        os.replace(tmp_path, BALANCING_STATE_FILE)
        if os.path.isfile(LEGACY_REG139_STATE_FILE):
            try:
                os.remove(LEGACY_REG139_STATE_FILE)
            except Exception:
                pass
    except Exception as e:
        logger.error(f"Failed to save {BALANCING_STATE_FILE}: {e}")

def _is_balancing_due(now_ts, last_done_ts, interval_days):
    """Return True if at least interval_days have elapsed since last completed balancing (with grace window)."""
    if last_done_ts <= 0:
        return True
    grace_sec = 43200.0 if interval_days >= 2 else 3600.0
    return (now_ts - last_done_ts) >= (interval_days * 86400.0 - grace_sec)

def set_charge_stop_soc(client, target_soc, timeout=8):
    """Publish new Reg 139 (Battery Charge Stop SOC) over MQTT and wait for confirmation.
    Must be called from the polling thread (never inside on_message)."""
    if client is None:
        return False
    target = int(max(10, min(100, target_soc)))
    client.publish(TOPIC_CHARGE_STOP_SOC_CMD, str(target), qos=1, retain=False)
    start_time = time.time()
    while time.time() - start_time < timeout:
        with state_lock:
            if latest_data["charge_stop_soc"] == target:
                return True
        time.sleep(0.5)
    return False

def ensure_charge_stop_soc_100(client):
    """Temporarily raise inverter Reg 139 (Battery Charge Stop SOC) to 100% during balancing/force-100."""
    if client is None:
        return
    with state_lock:
        cur_val = latest_data["charge_stop_soc"]
        saved_val = auto_features["saved_charge_stop_soc"]

    if cur_val is None:
        return
    if cur_val >= 100:
        return
    if not (10 <= cur_val < 100):
        return

    if saved_val is None:
        with state_lock:
            auto_features["saved_charge_stop_soc"] = cur_val
        _save_balancing_state()
        saved_val = cur_val

    logger.warning(f"⬆️ Raising Reg 139 (Battery Charge Stop SOC): {cur_val}% → 100% for balancing...")
    if set_charge_stop_soc(client, 100, timeout=8):
        logger.info(f"✅ Reg 139 (Battery Charge Stop SOC) temporarily set to 100% (saved: {saved_val}%).")
        log_event("reg139_raised", latest_data["grid_voltage"], debounce["stable_status"], action_taken=f"reg139_{saved_val}_to_100")
    else:
        logger.warning(f"⚠️ Reg 139 command (→ 100%) not confirmed within 8s; will retry on next cycle.")

def restore_charge_stop_soc(client, reason=""):
    """Restore saved Reg 139 (Battery Charge Stop SOC) after balancing finishes, cancels, or pauses."""
    with state_lock:
        saved_val = auto_features["saved_charge_stop_soc"]
        cur_val = latest_data["charge_stop_soc"]

    if saved_val is None:
        return None
    if cur_val == saved_val:
        with state_lock:
            auto_features["saved_charge_stop_soc"] = None
        _save_balancing_state()
        logger.info(f"✅ Reg 139 (Battery Charge Stop SOC) already at saved value {saved_val}%; override cleared.")
        return saved_val

    if client is None:
        return None

    logger.warning(f"⬇️ Restoring Reg 139 (Battery Charge Stop SOC): {cur_val}% → {saved_val}% ({reason})...")
    if set_charge_stop_soc(client, saved_val, timeout=8):
        with state_lock:
            auto_features["saved_charge_stop_soc"] = None
        _save_balancing_state()
        logger.info(f"✅ Reg 139 (Battery Charge Stop SOC) restored to {saved_val}%.")
        log_event("reg139_restored", latest_data["grid_voltage"], debounce["stable_status"], action_taken=f"reg139_restored_{saved_val}")
        return saved_val
    else:
        logger.warning(f"⚠️ Reg 139 restore (→ {saved_val}%) not confirmed within 8s; will retry on next cycle.")
        return None

def publish_automation_state(client):
    """Publish retained JSON snapshot of automation features (balancing & night charge) to MQTT."""
    if client is None:
        return
    try:
        with state_lock:
            payload = {
                "force_full_charge": auto_features["force_full_charge"],
                "force_full_source": auto_features["force_full_source"],
                "bal_pending": auto_features["bal_pending"],
                "bal_pending_source": auto_features["bal_pending_source"],
                "bal_enabled": BALANCING_ENABLED,
                "bal_interval_days": BALANCING_INTERVAL_DAYS,
                "bal_day_of_week": BALANCING_DAY_OF_WEEK,
                "bal_day_name": DAY_NAMES_UK[BALANCING_DAY_OF_WEEK],
                "bal_hour": BALANCING_HOUR,
                "bal_hold_min": BALANCING_HOLD_MIN,
                "bal_drift_v": BATTERY_DRIFT_VOLTAGE,
                "bal_status_text": auto_features["bal_status_text"],
                "last_bal_done_ts": int(auto_features["last_bal_done_ts"]),
                "saved_charge_stop_soc": auto_features["saved_charge_stop_soc"],
                "charge_stop_soc": latest_data["charge_stop_soc"],
                "nc_enabled": auto_features["nc_enabled"],
                "nc_start_hour": auto_features["nc_start_hour"],
                "nc_end_hour": auto_features["nc_end_hour"],
                "nc_target_soc": auto_features["nc_target_soc"],
                "nc_smart_start": auto_features["nc_smart_start"],
                "nc_margin_min": auto_features["nc_margin_min"],
                "nc_state": auto_features["nc_state"],
                "nc_status_text": auto_features["nc_status_text"],
                "nc_planned_start": auto_features["nc_planned_start"],
                "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }
        client.publish(TOPIC_AUTO_STATE, json.dumps(payload, ensure_ascii=False), qos=1, retain=True)
    except Exception as e:
        logger.error(f"Failed to publish automation state: {e}")

def defer_balancing_until_grid(source="scheduled", reason="no_grid", client=None):
    """Defer 100% + balancing hold until grid power returns."""
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with state_lock:
        already_pending = auto_features["bal_pending"]
        auto_features["force_full_charge"] = False
        auto_features["force_full_source"] = ""
        auto_features["bal_hold_start_ts"] = 0.0
        auto_features["bal_pending"] = True
        auto_features["bal_pending_source"] = source
        auto_features["bal_status_text"] = f"⏳ Відкладено до появи світла (100% + {BALANCING_HOLD_MIN} хв)"
    _save_balancing_state()

    if already_pending and reason == "no_grid":
        publish_automation_state(client)
        return

    src_label = "Планове балансування (раз на " + str(BALANCING_INTERVAL_DAYS) + " дн)" if source != "manual" else "Примусовий заряд до 100%"
    if reason == "outage_during":
        title = "БАЛАНСУВАННЯ ПРИЗУПИНЕНО (ЗНИКЛО СВІТЛО)"
        desc = f"{src_label} перервано через відсутність мережі та перенесено."
        ev_type = "bal_paused_outage"
    elif source == "drift_calib":
        title = "КАЛІБРУВАННЯ BMS ВІДКЛАДЕНО (НЕМАЄ СВІТЛА)"
        desc = "Виявлено розкалібрування SOC BMS (низька напруга АКБ при високому SOC) — калібрувальний заряд поставлено в чергу."
        ev_type = "bal_deferred_drift"
    else:
        title = "БАЛАНСУВАННЯ ВІДКЛАДЕНО (НЕМАЄ СВІТЛА)"
        desc = f"{src_label} поставлено в чергу — зараз відсутня міська мережа."
        ev_type = "bal_deferred_no_grid"

    logger.warning(f"⏳ {title} (source={source}, hold={BALANCING_HOLD_MIN} min)")
    log_event(ev_type, latest_data["grid_voltage"], debounce["stable_status"], action_taken=ev_type)
    send_telegram(
        f"⏳ <b>{title}</b>\n\n"
        f"{desc}\n"
        f"🎯 Заряд до <b>100% SOC + {BALANCING_HOLD_MIN} хв</b> автоматично запуститься, щойно з'явиться світло.\n"
        f"🕒 Час: {now_str}"
    )
    publish_automation_state(client)
    wake_event.set()

def start_force_full_charge(source="manual", client=None, resumed=False):
    """Activate force charge to 100% + balancing hold (manual button, periodic schedule, or resumed after outage)."""
    now_ts = time.time()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with state_lock:
        v_now = latest_data["grid_voltage"]
        v_ts = latest_data["grid_voltage_ts"]
        soc_now = latest_data["battery_soc"]
        cur_reg139 = latest_data["charge_stop_soc"]
        saved_reg139 = auto_features["saved_charge_stop_soc"]

    # If grid is currently absent when triggered, defer automatically until grid returns
    grid_absent = (v_now is not None and (now_ts - v_ts) <= 180 and v_now < GRID_VOLTAGE_THRESHOLD)
    if grid_absent and not resumed:
        defer_balancing_until_grid(source=source, reason="no_grid", client=client)
        return

    with state_lock:
        auto_features["force_full_charge"] = True
        auto_features["force_full_source"] = source
        auto_features["force_full_start_ts"] = now_ts
        auto_features["bal_hold_start_ts"] = 0.0
        auto_features["bal_pending"] = False
        auto_features["bal_pending_source"] = ""
        soc_txt = f"{soc_now}%" if soc_now is not None else "—"
        if source != "manual":
            auto_features["bal_status_text"] = f"⚖️ Планове балансування → 100% (зараз {soc_txt})"
        else:
            auto_features["bal_status_text"] = f"⚡ Заряд до 100% (ручний, зараз {soc_txt})"
    _save_balancing_state()

    reg139_note = ""
    if saved_reg139 is not None:
        reg139_note = f"⚙️ Ліміт інвертора (Reg 139): тимчасово <b>{saved_reg139}% → 100%</b> (відновиться автоматично)\n"
    elif cur_reg139 is not None and 10 <= cur_reg139 < 100:
        reg139_note = f"⚙️ Ліміт інвертора (Reg 139): піднімається <b>{cur_reg139}% → 100%</b> (відновиться після завершення)\n"

    ev_type = "bal_resumed" if resumed else ("drift_calib_start" if source == "drift_calib" else ("scheduled_bal_start" if source != "manual" else "force_100_start"))
    if resumed:
        title = "ВІДНОВЛЕННЯ БАЛАНСУВАННЯ АКБ (СВІТЛО З'ЯВИЛОСЬ)"
    elif source == "drift_calib":
        title = "КАЛІБРУВАЛЬНИЙ ЗАРЯД 100% (ДРЕЙФ SOC BMS)"
    elif source != "manual":
        title = f"ПЛАНОВЕ БАЛАНСУВАННЯ АКБ (РАЗ НА {BALANCING_INTERVAL_DAYS} ДН)"
    else:
        title = "ПРИМУСОВИЙ ЗАРЯД ДО 100%"

    logger.warning(f"⚖️ {title} activated (source={source}, resumed={resumed}, hold={BALANCING_HOLD_MIN} min)")
    log_event(ev_type, latest_data["grid_voltage"], debounce["stable_status"], action_taken=ev_type)
    send_telegram(
        f"🔋 <b>{title}</b>\n\n"
        f"🎯 Ціль: <b>100% SOC</b> + витримка <b>{BALANCING_HOLD_MIN} хв</b>\n"
        f"{reg139_note}"
        f"🔌 SoftOFF тимчасово заблоковано до завершення балансування.\n"
        f"🕒 Час: {now_str}"
    )
    publish_automation_state(client)
    wake_event.set()

def cancel_force_full_charge(client=None):
    """Cancel active or deferred (pending) force 100% / balancing mode and return to normal SoftOFF rules."""
    with state_lock:
        if not auto_features["force_full_charge"] and not auto_features["bal_pending"]:
            return False
        auto_features["force_full_charge"] = False
        auto_features["force_full_source"] = ""
        auto_features["bal_hold_start_ts"] = 0.0
        auto_features["bal_pending"] = False
        auto_features["bal_pending_source"] = ""
        saved_reg139 = auto_features["saved_charge_stop_soc"]
    _save_balancing_state()

    reg139_note = f"⚙️ Ліміт інвертора (Reg 139) повертається до <b>{saved_reg139}%</b>.\n" if saved_reg139 is not None else ""
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    logger.info("✖️ Force 100% / balancing cancelled; returning to standard automation.")
    log_event("force_100_cancel", latest_data["grid_voltage"], debounce["stable_status"], action_taken="force_100_cancel")
    send_telegram(
        f"✖️ <b>ЗАРЯД ДО 100% / БАЛАНСУВАННЯ СКАСОВАНО</b>\n\n"
        f"{reg139_note}"
        f"Повернення до штатних порогів автоматики (SoftOFF ≥ {BATTERY_SOC_THRESHOLD}%).\n"
        f"🕒 Час: {now_str}"
    )
    publish_automation_state(client)
    wake_event.set()
    return True

def evaluate_balancing_and_night_charge(soc, batt_v, batt_a, bms_max_a, ac_grid_a, now_str,
                                        is_grid_on=True, grid_confirmed_on=True, grid_confirmed_off=False,
                                        temp_val=None, client=None):
    """
    Evaluate Bi-Weekly/Periodic Balancing + Force 100% hold completion (with outage deferral & Reg 139 override),
    and Night Tariff Smart Start.
    Returns (force_full_active: bool, night_charge_demand: bool).
    """
    now_dt = datetime.now()
    now_ts = time.time()
    # Convert Python weekday (0=Mon..6=Sun) to Sunday-first (0=Sun..6=Sat) matching ESP32/cron convention
    dow = (now_dt.weekday() + 1) % 7
    yday = now_dt.timetuple().tm_yday

    # --- A. Periodic Balancing (default every 14 days), Outage Deferral & Manual Force 100% ---
    with state_lock:
        force_active = auto_features["force_full_charge"]
        force_source = auto_features["force_full_source"]
        force_start_ts = auto_features["force_full_start_ts"]
        hold_start_ts = auto_features["bal_hold_start_ts"]
        bal_pending = auto_features["bal_pending"]
        bal_pending_source = auto_features["bal_pending_source"]
        last_bal_done_ts = auto_features["last_bal_done_ts"]
        last_bal_yday = auto_features["last_bal_yday"]

    if force_active:
        # If grid outage confirmed during balancing -> defer until grid returns (do not waste 24h timeout)
        if grid_confirmed_off:
            defer_balancing_until_grid(source=force_source or "scheduled", reason="outage_during", client=client)
            force_active = False
            bal_pending = True
            restore_charge_stop_soc(client, "paused_outage")
        # 24h safety timeout (only while grid is present)
        elif (now_ts - force_start_ts) >= 86400:
            with state_lock:
                auto_features["force_full_charge"] = False
                auto_features["force_full_source"] = ""
                auto_features["bal_hold_start_ts"] = 0.0
            force_active = False
            restored_soc = restore_charge_stop_soc(client, "24h_timeout")
            reg139_line = f"⚙️ Ліміт інвертора (Reg 139) відновлено: <b>{restored_soc}%</b>\n" if restored_soc is not None else ""
            logger.warning("⏱️ Force 100% charge 24h safety timeout reached; returning to normal automation.")
            log_event("force_100_timeout", latest_data["grid_voltage"], debounce["stable_status"], action_taken="force_100_timeout")
            send_telegram(
                f"⏱️ <b>ТАЙМАУТ ЗАРЯДУ ДО 100% (24 ГОД)</b>\n"
                f"{reg139_line}"
                f"Повернення до штатної автоматики.\n"
                f"🕒 Час: {now_str}"
            )
        elif soc >= 100:
            if hold_start_ts == 0.0:
                hold_start_ts = now_ts
                with state_lock:
                    auto_features["bal_hold_start_ts"] = hold_start_ts
                logger.info(f"⚖️ Reached 100% SOC — starting balancing hold ({BALANCING_HOLD_MIN} min).")
                log_event("bal_hold_start", latest_data["grid_voltage"], debounce["stable_status"], action_taken="bal_hold_start")

            held_min = int((now_ts - hold_start_ts) / 60.0)
            tail_done = (held_min >= 10 and batt_a is not None and abs(batt_a) < 1.5)
            if BALANCING_HOLD_MIN == 0 or held_min >= BALANCING_HOLD_MIN or tail_done:
                src_label = f"Планове балансування (раз на {BALANCING_INTERVAL_DAYS} дн)" if force_source != "manual" else "Примусовий заряд до 100%"
                with state_lock:
                    auto_features["force_full_charge"] = False
                    auto_features["force_full_source"] = ""
                    auto_features["bal_hold_start_ts"] = 0.0
                    auto_features["bal_pending"] = False
                    auto_features["bal_pending_source"] = ""
                    auto_features["last_bal_done_ts"] = now_ts
                _save_balancing_state()
                force_active = False
                bal_pending = False
                last_bal_done_ts = now_ts
                restored_soc = restore_charge_stop_soc(client, "completed")
                reg139_line = f"⚙️ Ліміт інвертора (Reg 139) відновлено: <b>{restored_soc}%</b>\n" if restored_soc is not None else ""
                v_str = f"{batt_v:.2f} В" if batt_v is not None else "—"
                a_str = f"{batt_a:.1f} А" if batt_a is not None else "—"
                logger.info(f"✅ {src_label} completed (100% SOC, held {held_min} min). Next scheduled in {BALANCING_INTERVAL_DAYS} days.")
                log_event("force_100_done", latest_data["grid_voltage"], debounce["stable_status"], action_taken="force_100_done")
                send_telegram(
                    f"✅ <b>{src_label} ЗАВЕРШЕНО!</b>\n\n"
                    f"🔋 Батарея: <b>100%</b> ({v_str}, {a_str})\n"
                    f"⏱️ Витримка балансування: <b>{held_min} хв</b>\n"
                    f"{reg139_line}"
                    f"📅 Наступне планове балансування: через <b>{BALANCING_INTERVAL_DAYS} дн</b>\n"
                    f"🔌 Повернення до штатного режиму SoftOFF.\n"
                    f"🕒 Час: {now_str}"
                )
            else:
                ensure_charge_stop_soc_100(client)
                with state_lock:
                    auto_features["bal_status_text"] = f"⚖️ Балансування 100% ({held_min}/{BALANCING_HOLD_MIN} хв)"
        else:
            ensure_charge_stop_soc_100(client)
            with state_lock:
                if soc < 98:
                    auto_features["bal_hold_start_ts"] = 0.0
                if force_source != "manual":
                    auto_features["bal_status_text"] = f"⚖️ Планове балансування → 100% (зараз {soc}%)"
                else:
                    auto_features["bal_status_text"] = f"⚡ Заряд до 100% (ручний, зараз {soc}%)"

    # Resume deferred balancing as soon as grid power is confirmed back (and battery is not cold-blocked)
    if (not force_active) and bal_pending:
        cold_blocked = (temp_val is not None and temp_val < BATTERY_COLD_THRESHOLD)
        if grid_confirmed_on and not cold_blocked:
            start_force_full_charge(source=bal_pending_source or "scheduled", client=client, resumed=True)
            force_active = True
            bal_pending = False
            ensure_charge_stop_soc_100(client)
        else:
            with state_lock:
                if cold_blocked and grid_confirmed_on:
                    auto_features["bal_status_text"] = f"❄️ Відкладено (холод АКБ {temp_val:.1f}°C < {BATTERY_COLD_THRESHOLD:.1f}°C)"
                else:
                    auto_features["bal_status_text"] = f"⏳ Відкладено до появи світла (100% + {BALANCING_HOLD_MIN} хв)"

    # Check BMS SOC Drift Guard (Voltage Anti-Drift Protection for JK-PB / Coulomb-counter BMS)
    if BATTERY_DRIFT_VOLTAGE > 35.0 and batt_v is not None and batt_v > 35.0:
        if batt_v < BATTERY_DRIFT_VOLTAGE and soc >= BATTERY_DRIFT_MIN_SOC:
            debounce["drift_consecutive"] = debounce.get("drift_consecutive", 0) + 1
            if debounce["drift_consecutive"] >= 2 and (not force_active) and (not bal_pending) and (not debounce.get("drift_alert_sent", False)):
                debounce["drift_alert_sent"] = True
                logger.warning(
                    f"⚠️ BMS SOC DRIFT DETECTED! Battery voltage={batt_v:.2f}V (< {BATTERY_DRIFT_VOLTAGE:.1f}V) "
                    f"while BMS reports SOC={soc}% (>= {BATTERY_DRIFT_MIN_SOC}%). Triggering 100% calibration charge!"
                )
                log_event("bms_soc_drift_detected", latest_data["grid_voltage"], debounce["stable_status"],
                          action_taken="trigger_drift_calib", error_msg=f"V={batt_v:.2f}V, SOC={soc}%")
                send_telegram(
                    f"⚠️ <b>ПІДОЗРА НА РОЗКАЛІБРУВАННЯ SOC BMS!</b>\n\n"
                    f"🔋 BMS показує: <b>{soc}%</b>, але реальна напруга АКБ вже <b>{batt_v:.2f} В</b> (&lt; {BATTERY_DRIFT_VOLTAGE:.1f} В)\n"
                    f"🩺 <i>Ймовірний дрейф кулонометра BMS (типово для JK BMS без повних циклів до 100%).</i>\n"
                    f"⚡ Автоматично ініційовано позачерговий калібрувальний заряд до <b>100% + {BALANCING_HOLD_MIN} хв</b>.\n"
                    f"🕒 Час: {now_str}"
                )
                if is_grid_on:
                    start_force_full_charge("drift_calib", client=client)
                    force_active = True
                    ensure_charge_stop_soc_100(client)
                else:
                    defer_balancing_until_grid(source="drift_calib", reason="no_grid", client=client)
                    bal_pending = True
        else:
            debounce["drift_consecutive"] = 0
            if batt_v >= BATTERY_DRIFT_VOLTAGE + 1.5 and (not force_active) and (not bal_pending):
                debounce["drift_alert_sent"] = False

    # Check periodic schedule trigger (default: every 14 days / 2 weeks)
    if (not force_active) and (not bal_pending):
        if BALANCING_ENABLED:
            sched_str = f"{DAY_NAMES_UK[BALANCING_DAY_OF_WEEK]} {BALANCING_HOUR:02d}:00"
            due = _is_balancing_due(now_ts, last_bal_done_ts, BALANCING_INTERVAL_DAYS)
            on_slot = (dow == BALANCING_DAY_OF_WEEK and now_dt.hour == BALANCING_HOUR and last_bal_yday != yday)
            overdue_catchup = (last_bal_done_ts > 0 and (now_ts - last_bal_done_ts) >= (BALANCING_INTERVAL_DAYS + 1) * 86400.0 and last_bal_yday != yday)
            if due and (on_slot or overdue_catchup):
                with state_lock:
                    auto_features["last_bal_yday"] = yday
                if is_grid_on:
                    start_force_full_charge("scheduled", client=client)
                    force_active = True
                    ensure_charge_stop_soc_100(client)
                else:
                    defer_balancing_until_grid(source="scheduled", reason="no_grid", client=client)
                    bal_pending = True
            else:
                if last_bal_done_ts > 0:
                    days_left = max(0, BALANCING_INTERVAL_DAYS - int((now_ts - last_bal_done_ts) // 86400))
                    next_hint = f", через ~{days_left} дн" if days_left > 0 else ", скоро"
                else:
                    next_hint = ""
                with state_lock:
                    auto_features["bal_status_text"] = (
                        f"Раз на {BALANCING_INTERVAL_DAYS} дн ({sched_str}{next_hint}, +{BALANCING_HOLD_MIN} хв)"
                    )
        else:
            with state_lock:
                auto_features["bal_status_text"] = "Вимкнено"

    # If balancing is NOT active, ensure any previously saved Reg 139 override is restored (handles cancel / pause / restart / retry)
    if not force_active:
        restore_charge_stop_soc(client, "inactive")

    # --- B. Night Tariff Charge with Smart Start ---
    night_charge_demand = False
    with state_lock:
        nc_enabled = auto_features["nc_enabled"]
        nc_start_hour = auto_features["nc_start_hour"]
        nc_end_hour = auto_features["nc_end_hour"]
        nc_target_soc = auto_features["nc_target_soc"]
        nc_smart_start = auto_features["nc_smart_start"]
        nc_margin_min = auto_features["nc_margin_min"]

    if not nc_enabled:
        with state_lock:
            auto_features["nc_state"] = "OFF"
            auto_features["nc_status_text"] = "Вимкнено"
            auto_features["nc_planned_start"] = "—"
        return force_active, False

    now_min = now_dt.hour * 60 + now_dt.minute
    start_min = nc_start_hour * 60
    end_min = nc_end_hour * 60

    if start_min < end_min:
        in_night_window = (start_min <= now_min < end_min)
    elif start_min > end_min:
        in_night_window = (now_min >= start_min or now_min < end_min)
    else:
        in_night_window = True

    win_str = f"{nc_start_hour:02d}:00–{nc_end_hour:02d}:00"

    if not in_night_window:
        with state_lock:
            auto_features["nc_state"] = "DAY"
            auto_features["nc_status_text"] = f"☀️ День (ніч {win_str}, ціль {nc_target_soc}%)"
            auto_features["nc_planned_start"] = "—"
        return force_active, False

    if soc >= nc_target_soc:
        with state_lock:
            auto_features["nc_state"] = "DONE"
            auto_features["nc_status_text"] = f"✅ Ціль {nc_target_soc}% досягнуто"
            auto_features["nc_planned_start"] = "—"
        return force_active, False

    rem_min = (end_min - now_min + 1440) % 1440
    if rem_min == 0:
        rem_min = 1440

    eff_a = ac_grid_a if (ac_grid_a is not None and ac_grid_a >= 5.0) else 20.0
    if bms_max_a is not None and bms_max_a >= 5.0 and bms_max_a < eff_a:
        eff_a = bms_max_a

    needed_ah = ((nc_target_soc - soc) / 100.0) * BATTERY_CAPACITY_AH
    needed_min = (needed_ah / eff_a) * 60.0 + float(nc_margin_min)

    plan_start_min = (end_min - (math.ceil(needed_min) % 1440) + 1440) % 1440
    plan_str = f"{plan_start_min // 60:02d}:{plan_start_min % 60:02d}"

    if (not nc_smart_start) or (float(rem_min) <= needed_min):
        night_charge_demand = True
        with state_lock:
            auto_features["nc_state"] = "CHARGING"
            auto_features["nc_status_text"] = f"🌙 Нічний заряд → {nc_target_soc}% (I≈{eff_a:.0f}А)"
            auto_features["nc_planned_start"] = plan_str
    else:
        with state_lock:
            auto_features["nc_state"] = "WAITING"
            auto_features["nc_status_text"] = f"⏳ Розумний старт ~{plan_str} (ціль {nc_target_soc}%)"
            auto_features["nc_planned_start"] = plan_str

    return force_active, night_charge_demand

def evaluate_rules(client):
    """Runs inside the 60-second polling loop to evaluate rules."""
    current_time_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    
    with state_lock:
        v_val = latest_data["grid_voltage"]
        v_ts = latest_data["grid_voltage_ts"]
        soc_val = latest_data["battery_soc"]
        soc_ts = latest_data["battery_soc_ts"]
        temp_val = latest_data["battery_temp"]
        batt_a = latest_data["battery_current"]
        batt_v = latest_data["battery_voltage"]
        bms_max_a = latest_data["bms_max_charge_a"]
        ac_grid_a = latest_data["ac_grid_charge_a"]
        running_val = latest_data["inverter_running"]
        running_ts = latest_data["inverter_running_ts"]
        
    now = time.time()
    
    # 1. Freeze State check (If MQTT reports are missing / stale)
    if (v_val is None or (now - v_ts > 180) or 
        soc_val is None or (now - soc_ts > 180) or 
        running_val is None):
        
        logger.warning(f"⚠️ Freeze State Active: MQTT telemetry is stale or missing! (Grid: {v_val}V, SOC: {soc_val}%, Switch: {running_val})")
        return

    # Determine current sample state
    is_grid_on = v_val >= GRID_VOLTAGE_THRESHOLD
    current_sample = "closed" if is_grid_on else "open"
    sample_text = "СВІТЛО Є" if is_grid_on else "СВІТЛА НЕМАЄ"
    
    # 2. Debounce Counter (guard against rapid manual wakeups distorting the 2-min debounce)
    if current_sample == debounce["last_sample"]:
        if (now - debounce.get("last_debounce_ts", 0)) >= 50:
            debounce["consecutive_count"] += 1
            debounce["last_debounce_ts"] = now
    else:
        debounce["consecutive_count"] = 1
        debounce["last_sample"] = current_sample
        debounce["last_debounce_ts"] = now
        
    # Lock stable status on 2 consecutive samples
    if debounce["consecutive_count"] >= 2:
        debounce["stable_status"] = sample_text

    # Reset alert flags on state change
    if debounce["stable_status"] == "СВІТЛО Є":
        debounce["outage_alert_sent"] = False
    elif debounce["stable_status"] == "СВІТЛА НЕМАЄ":
        debounce["restored_alert_sent"] = False

    # Evaluate Periodic Balancing (bi-weekly) / Outage Deferral / Force 100% and Night Tariff Smart Start
    grid_confirmed_on = (debounce["stable_status"] == "СВІТЛО Є" and debounce["consecutive_count"] >= 2)
    grid_confirmed_off = (debounce["stable_status"] == "СВІТЛА НЕМАЄ" and debounce["consecutive_count"] >= 2)
    force_full_active, night_charge_demand = evaluate_balancing_and_night_charge(
        soc_val, batt_v, batt_a, bms_max_a, ac_grid_a, current_time_str,
        is_grid_on=is_grid_on,
        grid_confirmed_on=grid_confirmed_on,
        grid_confirmed_off=grid_confirmed_off,
        temp_val=temp_val,
        client=client
    )
    publish_automation_state(client)
        
    temp_str = f" | Temp: {temp_val:.1f}°C" if temp_val is not None else ""
    logger.info(f"Grid Status: {sample_text} ({v_val:.1f}V) | Stable: {debounce['stable_status']} (count={debounce['consecutive_count']}) | Inverter: {'ON' if running_val else 'OFF'} | Battery: {soc_val}%{temp_str}")
    
    # 3. Low Battery Step Alert Logic (<= 50%, 40%, 30%, 20%, 10%)
    LOW_BATTERY_STEPS = [50, 40, 30, 20, 10]
    last_alert_step = debounce.get("last_battery_alert_step", None)
    
    current_step = None
    for step in LOW_BATTERY_STEPS:
        if soc_val <= step:
            current_step = step
            break
            
    if current_step is not None:
        if last_alert_step is None or current_step < last_alert_step:
            debounce["last_battery_alert_step"] = current_step
            emoji = "🪫" if current_step <= 20 else "⚠️"
            status_desc = "Критичний рівень заряду" if current_step <= 20 else "Низький рівень заряду"
            msg = (
                f"{emoji} <b>{status_desc}: АКБ ≤ {current_step}% ({soc_val}%)</b>\n\n"
                f"🔋 Поточний заряд: {soc_val}%\n"
                f"⚡ Мережа: {sample_text} ({v_val:.1f}V)\n"
                f"🔌 Інвертор: {'Увімкнено (генерація)' if running_val else 'Вимкнено (байпас)'}\n"
                f"🕒 Час: {current_time_str}"
            )
            send_telegram(msg)
            logger.warning(f"{emoji} Low battery alert sent: SOC={soc_val}% (step <={current_step}%)")
    else:
        # Reset tracker when SOC recovers above 50% with hysteresis (+3% -> > 53%)
        if soc_val > 53:
            debounce["last_battery_alert_step"] = None

    if last_alert_step is not None and current_step is not None and current_step > last_alert_step:
        if soc_val >= current_step + 4:
            debounce["last_battery_alert_step"] = current_step

    # Process actions based on the 2x consecutive stable status
    if debounce["stable_status"] == "СВІТЛА НЕМАЄ" and debounce["consecutive_count"] >= 2:
        # OUTAGE LOGIC
        if running_val:
            # Already ON -> Skip command, but notify once if alert wasn't sent yet
            logger.info("ℹ️ Outage detected, but inverter is already running. Skip command.")
            log_event("trigger_inverter_on_skipped", v_val, "СВІТЛА НЕМАЄ", "skip_already_running")
            if not debounce.get("outage_alert_sent", False):
                debounce["outage_alert_sent"] = True
                msg = (
                    f"⚡ <b>ЗНИКНЕННЯ СВІТЛА (ІНВЕРТОР ВЖЕ ПРАЦЮЄ)</b>\n\n"
                    f"Причина: 2× «СВІТЛА НЕМАЄ» (зникнення живлення)\n"
                    f"Датчик: Power\n"
                    f"Статус: СВІТЛА НЕМАЄ ({v_val:.1f}V)\n"
                    f"Інвертор: Увімкнений (живить дім)\n"
                    f"Батарея: {soc_val}%\n"
                    f"Час: {current_time_str}"
                )
                send_telegram(msg)
        else:
            # Try to turn ON
            logger.warning("⚡ Outage detected (2x consecutive СВІТЛА НЕМАЄ). Sending ON command.")
            try:
                control_inverter(client, turn_on=True)
                log_event("trigger_inverter_on", v_val, "СВІТЛА НЕМАЄ", "inverter_on")
                debounce["outage_alert_sent"] = True
                
                msg = (
                    f"⚡ <b>ІНВЕРТОР УВІМКНЕНО</b>\n\n"
                    f"Причина: 2× «СВІТЛА НЕМАЄ» (зникнення живлення)\n"
                    f"Датчик: Power\n"
                    f"Статус: СВІТЛА НЕМАЄ\n"
                    f"Інвертор був: off\n"
                    f"Батарея: {soc_val}%\n"
                    f"Час: {current_time_str}"
                )
                send_telegram(msg)
            except Exception as e:
                err_msg = str(e)
                logger.error(f"❌ Failed to turn ON inverter during outage: {err_msg}")
                log_event("trigger_inverter_on_failed", v_val, "СВІТЛА НЕМАЄ", "inverter_on", error_msg=err_msg)
                
                msg = (
                    f"❌ <b>ПОМИЛКА УВІМКНЕННЯ ІНВЕРТОРА</b>\n\n"
                    f"Причина: 2× «СВІТЛА НЕМАЄ» (зникнення живлення)\n"
                    f"Помилка: {err_msg}\n"
                    f"Час: {current_time_str}"
                )
                send_telegram(msg)

    elif debounce["stable_status"] == "СВІТЛО Є" and debounce["consecutive_count"] >= 2:
        # POWER RESTORED LOGIC
        if not running_val:
            # Already OFF -> check if we need to turn ON for Grid Charging (Low SOC, Force 100%/Balancing, or Night Tariff)
            need_charge_low_soc = (soc_val < GRID_CHARGE_SOC_THRESHOLD)
            need_charge_force = force_full_active
            need_charge_night = (not need_charge_force) and night_charge_demand

            if need_charge_low_soc or need_charge_force or need_charge_night:
                with state_lock:
                    force_src = auto_features["force_full_source"]
                if need_charge_force:
                    reason_short = f"Планове балансування 100% (раз на {BALANCING_INTERVAL_DAYS} дн)" if force_src != "manual" else "Примусовий заряд до 100%"
                elif need_charge_night:
                    reason_short = f"Нічний тариф (ціль {auto_features['nc_target_soc']}%)"
                else:
                    reason_short = f"Батарея {soc_val}% < {GRID_CHARGE_SOC_THRESHOLD}%"

                # Winter Cold Battery Protection Check (< BATTERY_COLD_THRESHOLD °C)
                if temp_val is not None and temp_val < BATTERY_COLD_THRESHOLD:
                    logger.warning(
                        f"❄️ Cold Battery Protection Active! Temperature ({temp_val:.1f}°C) < {BATTERY_COLD_THRESHOLD}°C. "
                        f"Automatic grid charging blocked [{reason_short}]."
                    )
                    log_event("trigger_inverter_on_grid_charge_blocked_cold", v_val, "СВІТЛО Є", "block_cold_temp", error_msg=f"Battery Temp {temp_val:.1f}C < {BATTERY_COLD_THRESHOLD}C ({reason_short})")
                    if not debounce.get("cold_battery_alert_sent", False):
                        debounce["cold_battery_alert_sent"] = True
                        msg = (
                            f"❄️ <b>ХОЛОДНИЙ ЗАХИСТ АКБ: ЗАРЯДКУ ВІД МЕРЕЖІ ЗАБЛОКОВАНО</b>\n\n"
                            f"🌡️ Температура АКБ: <b>{temp_val:.1f} °C</b> (поріг безпеки: &lt; {BATTERY_COLD_THRESHOLD:.1f} °C)\n"
                            f"🔋 Рівень заряду: <b>{soc_val}%</b> | Причина: {reason_short}\n"
                            f"⚡ Мережа: СВІТЛО Є ({v_val:.1f}V)\n"
                            f"🛡️ <i>Захист LiFePO4: заряджання літієвих осередків при температурі нижче +3 °C викликає незворотну деградацію (металізацію літію).</i>\n"
                            f"🕒 Автозарядка відновиться після прогріву батареї до ≥ {BATTERY_COLD_THRESHOLD + 1.0:.1f} °C.\n"
                            f"Час: {current_time_str}"
                        )
                        send_telegram(msg)
                else:
                    if temp_val is not None and temp_val >= BATTERY_COLD_THRESHOLD + 1.0:
                        debounce["cold_battery_alert_sent"] = False

                    logger.warning(f"🔋 Power is available + {reason_short} -> Sending ON command for Grid Charge.")
                    try:
                        control_inverter(client, turn_on=True)
                        log_event("trigger_inverter_on_grid_charge", v_val, "СВІТЛО Є", "inverter_on_grid_charge")
                        debounce["restored_alert_sent"] = True
                        
                        temp_info = f"\n🌡️ Температура АКБ: {temp_val:.1f} °C" if temp_val is not None else ""
                        msg = (
                            f"🔋 <b>ІНВЕРТОР УВІМКНЕНО (ЗАРЯДКА ВІД МЕРЕЖІ)</b>\n\n"
                            f"Причина: {reason_short}\n"
                            f"Датчик: Power\n"
                            f"Статус: СВІТЛО Є ({v_val:.1f}V)\n"
                            f"Інвертор був: off\n"
                            f"Батарея: {soc_val}%{temp_info}\n"
                            f"Час: {current_time_str}"
                        )
                        send_telegram(msg)
                    except Exception as e:
                        err_msg = str(e)
                        logger.error(f"❌ Failed to turn ON inverter for grid charging: {err_msg}")
                        log_event("trigger_inverter_on_grid_charge_failed", v_val, "СВІТЛО Є", "inverter_on_grid_charge", error_msg=err_msg)
                        
                        msg = (
                            f"❌ <b>ПОМИЛКА УВІМКНЕННЯ ІНВЕРТОРА (ЗАРЯДКА)</b>\n\n"
                            f"Причина: {reason_short}\n"
                            f"Помилка: {err_msg}\n"
                            f"Час: {current_time_str}"
                        )
                        send_telegram(msg)
            else:
                if temp_val is not None and temp_val >= BATTERY_COLD_THRESHOLD + 1.0:
                    debounce["cold_battery_alert_sent"] = False
                logger.info("ℹ️ Power is available, inverter is off, and battery is charged. Skip.")
                log_event("trigger_inverter_off_skipped", v_val, "СВІТЛО Є", "skip_already_off")
                if not debounce.get("restored_alert_sent", False):
                    debounce["restored_alert_sent"] = True
                    msg = (
                        f"🟢 <b>СВІТЛО З'ЯВИЛОСЯ (МЕРЕЖА ВІДНОВЛЕНА)</b>\n\n"
                        f"Причина: 2× «СВІТЛО Є» (напруга мережі повернулася)\n"
                        f"Датчик: Power\n"
                        f"Статус: СВІТЛО Є ({v_val:.1f}V)\n"
                        f"Інвертор: Вимкнено (режим очікування/байпас)\n"
                        f"Батарея: {soc_val}%\n"
                        f"Час: {current_time_str}"
                    )
                    send_telegram(msg)
        else:
            # Inverter is running (ON) -> check if we can turn it OFF (balancing / night charge / SOC check)
            if force_full_active:
                with state_lock:
                    bal_txt = auto_features["bal_status_text"]
                a_info = f", I={batt_a:.1f}A" if batt_a is not None else ""
                logger.info(f"⚖️ Inverter OFF blocked (Balancing/100%): {bal_txt} (SOC={soc_val}%{a_info})")
                log_event("trigger_inverter_off_blocked_bal", v_val, "СВІТЛО Є", "block_off_balancing")
            elif night_charge_demand:
                logger.info(f"🌙 Inverter OFF blocked (Night Tariff Charge): SOC ({soc_val}%) < target {auto_features['nc_target_soc']}%")
                log_event("trigger_inverter_off_blocked_night", v_val, "СВІТЛО Є", "block_off_night_charge")
            elif soc_val >= BATTERY_SOC_THRESHOLD:
                if BATTERY_DRIFT_VOLTAGE > 35.0 and batt_v is not None and 35.0 < batt_v < BATTERY_DRIFT_VOLTAGE:
                    logger.warning(f"🩺 SoftOFF blocked by Voltage Anti-Drift Guard: V_batt={batt_v:.2f}V < {BATTERY_DRIFT_VOLTAGE:.1f}V despite SOC={soc_val}%")
                    log_event("trigger_inverter_off_blocked_drift", v_val, "СВІТЛО Є", "block_off_low_voltage_drift")
                else:
                    logger.warning(f"🔌 Power is restored & Battery SOC ({soc_val}%) >= {BATTERY_SOC_THRESHOLD}% -> Sending OFF command.")
                    try:
                        control_inverter(client, turn_on=False)
                        log_event("trigger_inverter_off", v_val, "СВІТЛО Є", "inverter_off")
                        debounce["restored_alert_sent"] = True
                        
                        msg = (
                            f"🔌 <b>ІНВЕРТОР ВИМКНЕНО</b>\n\n"
                            f"Причина: 2× «СВІТЛО Є» + Running + SOC≥{BATTERY_SOC_THRESHOLD}%\n"
                            f"Датчик: Power\n"
                            f"Статус: СВІТЛО Є ({v_val:.1f}V)\n"
                            f"Інвертор був: running\n"
                            f"Батарея: {soc_val}%\n"
                            f"Час: {current_time_str}"
                        )
                        send_telegram(msg)
                    except Exception as e:
                        err_msg = str(e)
                        logger.error(f"❌ Failed to turn OFF inverter: {err_msg}")
                        log_event("trigger_inverter_off_failed", v_val, "СВІТЛО Є", "inverter_off", error_msg=err_msg)
                        
                        msg = (
                            f"❌ <b>ПОМИЛКА ВИМКНЕННЯ ІНВЕРТОРА</b>\n\n"
                            f"Причина: 2× «СВІТЛО Є» + Running\n"
                            f"Помилка: {err_msg}\n"
                            f"Час: {current_time_str}"
                        )
                        send_telegram(msg)
            else:
                # Blocked from turning off (charging battery)
                logger.info(f"🛑 Inverter OFF blocked: Battery SOC ({soc_val}%) < {BATTERY_SOC_THRESHOLD}%")
                log_event("trigger_inverter_off_blocked", v_val, "СВІТЛО Є", "block_off_low_soc")
                if not debounce.get("restored_alert_sent", False):
                    debounce["restored_alert_sent"] = True
                    msg = (
                        f"🟢 <b>СВІТЛО З'ЯВИЛОСЯ (МЕРЕЖА ВІДНОВЛЕНА)</b>\n\n"
                        f"Причина: 2× «СВІТЛО Є» (напруга мережі повернулася)\n"
                        f"Датчик: Power\n"
                        f"Статус: СВІТЛО Є ({v_val:.1f}V)\n"
                        f"Інвертор: Залишається УВІМКНЕНИМ (триває зарядка АКБ)\n"
                        f"Батарея: {soc_val}% (автовимкнення при досягненні ≥ {BATTERY_SOC_THRESHOLD}%)\n"
                        f"Час: {current_time_str}"
                    )
                    send_telegram(msg)
    else:
        # Regular polling update log
        log_event("status_update", v_val, sample_text)

# --- MQTT Handlers ---
def on_connect(client, userdata, flags, rc, *args, **kwargs):
    if rc == 0:
        logger.info("Connected to local MQTT broker successfully!")
        client.subscribe([
            (TOPIC_GRID_VOLTAGE, 1),
            (TOPIC_BATTERY_SOC, 1),
            (TOPIC_SWITCH_STATE, 1),
            (TOPIC_BATTERY_TEMP, 1),
            (TOPIC_BATTERY_CURRENT, 1),
            (TOPIC_BATTERY_VOLTAGE, 1),
            (TOPIC_BMS_MAX_CHARGE_A, 1),
            (TOPIC_AC_GRID_CHARGE_A, 1),
            (TOPIC_CHARGE_STOP_SOC_STATE, 1),
            (TOPIC_AUTO_CMD, 1),
            ("sandisolar-controller/sensor/+/state", 1),
            ("sandisolar-controller/number/+/state", 1)
        ])
        publish_automation_state(client)
    else:
        logger.error(f"Failed to connect to broker, return code: {rc}")

def handle_automation_command(client, payload):
    """Handle remote automation commands from Telegram Bot or MQTT clients."""
    cmd_str = payload.strip().lower()
    if not cmd_str:
        return
    obj = {}
    try:
        if cmd_str.startswith("{"):
            obj = json.loads(payload)
            cmd_str = str(obj.get("cmd", "")).strip().lower()
    except Exception:
        obj = {}

    parts = cmd_str.split()
    base_cmd = parts[0] if parts else ""

    if base_cmd in ("charge100", "balance", "force100", "start_balancing"):
        logger.info(f"📩 Received MQTT automation command: {base_cmd}")
        start_force_full_charge("manual", client=client)
    elif base_cmd in ("cancel100", "cancel_balancing", "stop_balancing"):
        logger.info(f"📩 Received MQTT automation command: {base_cmd}")
        cancel_force_full_charge(client=client)
    elif base_cmd == "night_on":
        with state_lock:
            auto_features["nc_enabled"] = True
        _save_balancing_state()
        logger.info("🌙 Night Tariff Charge ENABLED via MQTT command.")
        log_event("night_charge_enabled", latest_data["grid_voltage"], debounce["stable_status"], action_taken="night_on")
        publish_automation_state(client)
        wake_event.set()
    elif base_cmd == "night_off":
        with state_lock:
            auto_features["nc_enabled"] = False
        _save_balancing_state()
        logger.info("🌙 Night Tariff Charge DISABLED via MQTT command.")
        log_event("night_charge_disabled", latest_data["grid_voltage"], debounce["stable_status"], action_taken="night_off")
        publish_automation_state(client)
        wake_event.set()
    elif base_cmd == "night_soc":
        try:
            val = int(obj["val"]) if "val" in obj else int(parts[1])
            if 50 <= val <= 100:
                with state_lock:
                    auto_features["nc_target_soc"] = val
                _save_balancing_state()
                logger.info(f"🌙 Night Tariff Target SOC updated via MQTT: {val}%")
                log_event("night_charge_soc", latest_data["grid_voltage"], debounce["stable_status"], action_taken=f"night_soc_{val}")
                publish_automation_state(client)
                wake_event.set()
        except Exception as e:
            logger.warning(f"Invalid night_soc payload '{payload}': {e}")
    elif base_cmd == "night_smart":
        try:
            raw_v = obj["val"] if "val" in obj else (parts[1] if len(parts) > 1 else "on")
            en = raw_v if isinstance(raw_v, bool) else str(raw_v).strip().lower() in ("1", "true", "on", "yes", "увімк")
            with state_lock:
                auto_features["nc_smart_start"] = en
            _save_balancing_state()
            logger.info(f"🌙 Night Tariff Smart Start updated via MQTT: {en}")
            log_event("night_charge_smart", latest_data["grid_voltage"], debounce["stable_status"], action_taken=f"night_smart_{int(en)}")
            publish_automation_state(client)
            wake_event.set()
        except Exception as e:
            logger.warning(f"Invalid night_smart payload '{payload}': {e}")
    elif base_cmd == "night_window":
        try:
            sh = int(obj["start"]) if "start" in obj else int(parts[1])
            eh = int(obj["end"]) if "end" in obj else int(parts[2])
            if 0 <= sh <= 23 and 0 <= eh <= 23:
                with state_lock:
                    auto_features["nc_start_hour"] = sh
                    auto_features["nc_end_hour"] = eh
                _save_balancing_state()
                logger.info(f"🌙 Night Tariff window updated via MQTT: {sh:02d}:00-{eh:02d}:00")
                log_event("night_charge_window", latest_data["grid_voltage"], debounce["stable_status"], action_taken=f"night_win_{sh}_{eh}")
                publish_automation_state(client)
                wake_event.set()
        except Exception as e:
            logger.warning(f"Invalid night_window payload '{payload}': {e}")
    else:
        logger.warning(f"Unknown automation command on {TOPIC_AUTO_CMD}: '{payload}'")

def on_message(client, userdata, msg):
    topic = msg.topic
    try:
        payload = msg.payload.decode("utf-8")
        now = time.time()

        if topic == TOPIC_AUTO_CMD:
            handle_automation_command(client, payload)
            return

        with state_lock:
            if topic == TOPIC_GRID_VOLTAGE or topic.endswith("grid_voltage/state"):
                latest_data["grid_voltage"] = float(payload)
                latest_data["grid_voltage_ts"] = now
            elif topic == TOPIC_BATTERY_SOC or topic.endswith("battery_soc/state"):
                latest_data["battery_soc"] = int(float(payload))
                latest_data["battery_soc_ts"] = now
            elif topic == TOPIC_SWITCH_STATE or topic.endswith("power_switch/state"):
                latest_data["inverter_running"] = (payload.upper() == "ON")
                latest_data["inverter_running_ts"] = now
            elif topic == TOPIC_BATTERY_TEMP or topic.endswith("bms_battery_temperature/state") or topic.endswith("battery_temperature/state"):
                latest_data["battery_temp"] = float(payload)
                latest_data["battery_temp_ts"] = now
            elif topic == TOPIC_BATTERY_CURRENT or topic.endswith("battery_current/state"):
                latest_data["battery_current"] = float(payload)
                latest_data["battery_current_ts"] = now
            elif topic == TOPIC_BATTERY_VOLTAGE or topic.endswith("battery_voltage/state"):
                latest_data["battery_voltage"] = float(payload)
                latest_data["battery_voltage_ts"] = now
            elif topic == TOPIC_BMS_MAX_CHARGE_A or topic.endswith("bms_max_allowed_charge_current/state"):
                latest_data["bms_max_charge_a"] = float(payload)
            elif topic == TOPIC_AC_GRID_CHARGE_A or topic.endswith("ac_grid_charge_current/state"):
                latest_data["ac_grid_charge_a"] = float(payload)
            elif topic == TOPIC_CHARGE_STOP_SOC_STATE or topic.endswith("battery_charge_stop_soc/state"):
                latest_data["charge_stop_soc"] = int(round(float(payload)))
                latest_data["charge_stop_soc_ts"] = now
    except Exception as e:
        logger.error(f"Error processing MQTT message on {topic}: {e}")

# --- Polling Thread ---
def polling_loop(client):
    logger.info("Starting background evaluation loop (1-minute intervals)...")
    while True:
        try:
            evaluate_rules(client)
        except Exception as e:
            logger.error(f"Error in evaluation loop: {e}")
        wake_event.wait(timeout=60)
        wake_event.clear()

def main():
    logger.info("Starting MQTT Power Monitor service daemon...")
    _load_balancing_state()
    import random
    client_id = f"mqtt_power_monitor_local_{random.randint(1000, 9999)}"
    try:
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION1, client_id=client_id, protocol=mqtt.MQTTv311)
    except AttributeError:
        client = mqtt.Client(client_id=client_id, protocol=mqtt.MQTTv311)
    client.username_pw_set(MQTT_USER, MQTT_PASSWORD)
    client.on_connect = on_connect
    client.on_message = on_message
    client.on_disconnect = on_disconnect
    # Enable automatic reconnection
    client.reconnect_delay_set(min_delay=1, max_delay=60)
    
    # Start polling thread
    t = threading.Thread(target=polling_loop, args=(client,))
    t.daemon = True
    t.start()
    
    # Main MQTT loop with automatic reconnection
    client.connect(MQTT_BROKER, MQTT_PORT, keepalive=60)
    client.loop_forever()

def on_disconnect(client, userdata, rc, *args, **kwargs):
    logger.warning(f"MQTT disconnected: reason_code={rc}")

if __name__ == "__main__":
    main()
