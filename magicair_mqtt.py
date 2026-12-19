#!/usr/bin/env python3
import codecs
import glob
import json
import os
import queue
import re
import secrets
import select
import threading
import time
import paho.mqtt.client as mqtt

# --- НАСТРОЙКИ MQTT (из переменных окружения) ---
MQTT_HOST = os.getenv("MQTT_HOST", "127.0.0.1")
MQTT_PORT = int(os.getenv("MQTT_PORT", "1883"))
MQTT_USER = os.getenv("MQTT_USER", "")
MQTT_PASS = os.getenv("MQTT_PASS", "")

PUBLISH_INTERVAL = 10      # Интервал отправки датчиков TION (сек)
SYS_MONITOR_INTERVAL = 60  # Интервал отправки телеметрии хоста (сек)

RE_BS = re.compile(
    r"LogicDevicesSensorsBS:,\s*obt\s+(-?\d+(?:\.\d+)?),\s*extt\s+(-?\d+(?:\.\d+)?),\s*exth\s+(\d+(?:\.\d+)?)\s*%,\s*co2\s+(\d+)"
)
RE_CO2PLUS = re.compile(
    r"dev\s+CO2\+_1001:[^:\r\n]*?([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5}):\s+val:\s+(-?\d+)\s+(\d+)\s+(\d+)"
)

RE_ADDRESS = re.compile(
    r"dev\s+(?P<model>[\w+]+):\s*f\s+(?P<fw>0x[\da-f]+),\s*"
    r"(?P<idx>\d+),\s*la\s+(?P<la>\d+),\s*(?P<mac>(?:[\da-f]{2}:){5}[\da-f]{2}):",
    re.I,
)
RE_BASE_LED = re.compile(
    r"\b(?:Shell\s*:\s*110\s*=\s*|FSd\s*:\s*P:\s*write INT item 110 val )([01])(?=\s|$)"
)
RE_LED_TOPIC = re.compile(r"tion/(tion_magicair_bs310|tion_co2plus_[0-9a-f]{12})/led/set")
BASE_ID = "tion_magicair_bs310"
DIAGNOSTICS_TOPIC = f"tion/{BASE_ID}/diagnostics/get"
RE_IR_INVENTORY = re.compile(
    r"dev\s+(?P<model>IRT_8001):\s*(?P<idx>\d+),\s*la\s+(?P<la>\d+),\s*t\s+0x8001,\s*st\s+0x[\da-f]+,\s*"
    r"f\s+(?P<fw>0x[\da-f]+),\s*(?P<mac>(?:[\da-f]{2}:){5}[\da-f]{2}),",
    re.I,
)
RE_BASE_INVENTORY = re.compile(
    r"dev\s+BS4_4000:\s*(?P<idx>0),\s*la\s+(?P<la>\d+),\s*t\s+0x4000,\s*st\s+0x[\da-f]+,\s*"
    r"f\s+(?P<fw>0x[\da-f]+),\s*(?P<mac>(?:[\da-f]{2}:){5}[\da-f]{2}),",
    re.I,
)
RE_HARDWARE = re.compile(
    r"(CO2 Sensor|TH External Sensor|T On Board Sensor):\s*\d+\s*-\s*\w+?_([A-Za-z0-9_-]+)"
)
HARDWARE_FIELDS = {
    "CO2 Sensor": ("co2_model", "Датчик CO₂"),
    "TH External Sensor": ("th_model", "Датчик температуры и влажности"),
    "T On Board Sensor": ("board_model", "Датчик температуры платы"),
}
discovered_co2plus = {}


class LedControl:
    def __init__(self):
        self.commands = queue.Queue(maxsize=32)
        self.addresses = {}
        self.base_info = {}
        self.irda_info = {}
        self.hardware = {}
        self.board_temp = None
        self.refresh = threading.Event()
        self.read_led = threading.Event()
        self.read_led_at = None

    def on_message(self, client, userdata, message):
        if message.topic == DIAGNOSTICS_TOPIC:
            if not message.retain and message.payload == b"PRESS":
                self.refresh.set()
            return
        match = RE_LED_TOPIC.fullmatch(message.topic)
        if message.retain or not match or message.payload not in (b"ON", b"OFF"):
            return
        try:
            self.commands.put_nowait((match[1], int(message.payload == b"ON"), time.monotonic()))
        except queue.Full:
            print("Очередь команд подсветки заполнена", flush=True)

    def observe(self, client, line, now):
        base_led = RE_BASE_LED.search(line)
        if base_led:
            state = "ON" if base_led[1] == "1" else "OFF"
            client.publish(f"tion/{BASE_ID}/led/state", state, retain=True)
        hardware = RE_HARDWARE.search(line)
        if hardware:
            key, _ = HARDWARE_FIELDS[hardware[1]]
            self.hardware[key] = hardware[2]
            if len(self.hardware) == len(HARDWARE_FIELDS) and key == "board_model":
                self.publish_diagnostics(client)
        base = RE_BASE_INVENTORY.search(line)
        if base:
            info = {"idx": int(base["idx"]), "la": int(base["la"]),
                    "mac": base["mac"].upper(), "fw": base["fw"]}
            if info != self.base_info:
                self.base_info = info
                publish_static_discovery(client, info)
                self.publish_diagnostics(client)
        for remote in RE_IR_INVENTORY.finditer(line):
            self.observe_irda(client, remote)
        for match in RE_ADDRESS.finditer(line):
            idx = int(match["idx"])
            mac = match["mac"].lower()
            key = "tion_co2plus_" + mac.replace(":", "")
            for old_key, (old_idx, _) in list(self.addresses.items()):
                if old_idx == idx or old_key == key:
                    del self.addresses[old_key]
            if match["model"].upper() == "IRT_8001":
                self.observe_irda(client, match)
                continue
            if match["model"] != "CO2+_1001" or not 1 <= idx <= 255:
                continue
            self.addresses[key] = (idx, now)
            values = line[match.end():].split("dev ", 1)[0]
            if not values.lstrip().startswith("val:"):
                continue
            ensure_co2plus_discovery(client, mac.replace(":", ""), mac, match["fw"])
            data = {"mac": mac.upper(), "idx": idx, "la": int(match["la"]), "fw": match["fw"]}
            client.publish(f"tion/{key}/diagnostics", json.dumps(data))
            bright = re.search(r"\bbright\s+([01])\b", values)
            if bright:
                client.publish(f"tion/{key}/led/state", "ON" if bright[1] == "1" else "OFF")

    def observe_irda(self, client, match):
        mac = match["mac"].lower()
        dev_id = "tion_irda_" + mac.replace(":", "")
        info = {
            "mac": mac.upper(),
            "idx": int(match["idx"]),
            "la": int(match["la"]),
            "fw": match["fw"],
            "model": match["model"],
        }
        if self.irda_info.get(dev_id) != info:
            publish_device_discovery(client, {
                **info,
                "dev_id": dev_id,
                "dev_name": f"TION MagicAir IRDA ({mac[-5:].upper()})",
                "manufacturer": "TION",
                "state_topic": f"tion/{dev_id}/diagnostics",
                "expire_after": 60,
                "sensors": [],
                "led_control": False,
                "via_device": BASE_ID,
            })
            self.irda_info[dev_id] = info
        client.publish(f"tion/{dev_id}/diagnostics", json.dumps(info))

    def publish_diagnostics(self, client):
        if self.base_info:
            data = {**self.base_info, **self.hardware}
            if self.board_temp is not None:
                data["board_temp"] = self.board_temp
            client.publish(f"tion/{BASE_ID}/diagnostics", json.dumps(data))

    def send_next(self, fd, now):
        if self.read_led.is_set():
            self.read_led.clear()
            self.read_led_at = now + 0.5
        if self.read_led_at is not None and now >= self.read_led_at:
            send_hid_command(fd, "getparam 110")
            self.read_led_at = None
            return
        try:
            key, value, received = self.commands.get_nowait()
        except queue.Empty:
            return
        if now - received > 10:
            return
        idx = 0
        if key != BASE_ID:
            address = self.addresses.get(key)
            if not address or now - address[1] > 30:
                print(f"Нет свежего адреса для {key}", flush=True)
                return
            idx = address[0]
        command_id = secrets.randbelow(2147483647) + 1
        send_hid_command(fd, f"dpupdate {idx} 76 {value} {command_id}")
        if key == BASE_ID:
            self.read_led_at = now + 0.5


def find_magicair():
    for uevent_path in glob.glob("/sys/class/hidraw/hidraw*/device/uevent"):
        with open(uevent_path, "r", encoding="utf-8", errors="ignore") as f:
            content = f.read().lower()
        if "hid_id=0003:00002d45:00003100" in content.splitlines():
            hidraw_name = os.path.basename(os.path.dirname(os.path.dirname(uevent_path)))
            return f"/dev/{hidraw_name}"
    return None

def send_hid_command(fd, cmd):
    payload = cmd.encode("ascii") + b"\n"
    report = b"\x00" + payload.ljust(64, b"\x00")
    if os.write(fd, report) != len(report):
        raise OSError("Неполная запись HID")

def get_host_stats():
    stats = {}
    mem_total = 0
    mem_avail = 0
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    mem_total = int(line.split()[1])
                elif line.startswith("MemAvailable:"):
                    mem_avail = int(line.split()[1])
        if mem_total > 0:
            stats["ram_avail"] = round(mem_avail / 1024.0, 1)
            stats["ram_used_pct"] = round((mem_total - mem_avail) / mem_total * 100.0, 1)
    except Exception:
        pass

    try:
        with open("/proc/loadavg", "r", encoding="utf-8") as f:
            stats["load_1m"] = float(f.read().split()[0])
    except Exception:
        pass

    try:
        with open("/proc/uptime", "r", encoding="utf-8") as f:
            stats["uptime_h"] = round(float(f.read().split()[0]) / 3600.0, 1)
    except Exception:
        pass

    return stats

def publish_device_discovery(client, dev):
    dev_id = dev["dev_id"]
    device = {
        "identifiers": [dev_id],
        "name": dev["dev_name"],
        "manufacturer": dev["manufacturer"],
        "model": dev["model"],
    }
    if dev.get("via_device"):
        device["via_device"] = dev["via_device"]
    if dev.get("mac"):
        device["connections"] = [["mac", dev["mac"].lower()]]
    if dev.get("fw"):
        device["sw_version"] = dev["fw"]
    if dev_id == BASE_ID:
        button = {
            "device": device,
            "name": "Диагностика",
            "unique_id": f"{dev_id}_diagnostics",
            "command_topic": DIAGNOSTICS_TOPIC,
            "payload_press": "PRESS",
            "enabled_by_default": False,
            "icon": "mdi:stethoscope",
            "retain": False,
        }
        client.publish(f"homeassistant/button/{dev_id}_diagnostics/config",
                       json.dumps(button, ensure_ascii=False), retain=True)
    if dev["manufacturer"] == "TION" and dev.get("led_control", True):
        switch = {
            "device": device,
            "name": "Световая индикация",
            "unique_id": f"{dev_id}_led",
            "command_topic": f"tion/{dev_id}/led/set",
            "retain": False,
            "optimistic": False,
            "state_topic": f"tion/{dev_id}/led/state",
        }
        client.publish(f"homeassistant/switch/{dev_id}_led/config", json.dumps(switch), retain=True)

    diagnostics = {
        "mac": "MAC-адрес",
        "idx": "Индекс устройства",
        "la": "Логический адрес (LA)",
        "fw": "Версия прошивки",
    } if dev["manufacturer"] == "TION" else {}
    if dev_id == BASE_ID:
        diagnostics.update(HARDWARE_FIELDS.values())
    if dev_id.startswith("tion_irda_"):
        diagnostics["model"] = "Модель"
    sensors = list(dev["sensors"])
    sensors.extend((key, name, None, None, None, "diagnostic") for key, name in diagnostics.items())
    if dev_id == BASE_ID:
        sensors.append(("board_temp", "Температура платы", "°C", "temperature", "measurement", "diagnostic"))
    for key, name, unit, dev_class, state_class, entity_cat in sensors:
        topic = f"homeassistant/sensor/{dev_id}_{key}/config"
        payload = {
            "name": name,
            "state_topic": dev["state_topic"],
            "value_template": f"{{{{ value_json.{key} }}}}",
            "expire_after": dev["expire_after"],
            "unique_id": f"{dev_id}_{key}",
            "device": device,
        }
        if key == "board_temp":
            payload["state_topic"] = f"tion/{dev_id}/diagnostics"
            payload["value_template"] = "{{ value_json.board_temp | default('None') }}"
        elif key in diagnostics:
            payload["state_topic"] = f"tion/{dev_id}/diagnostics"
            payload["value_template"] = "{{ value_json." + key + " | default('unknown') }}"
        if unit:
            payload["unit_of_measurement"] = unit
        if dev_class:
            payload["device_class"] = dev_class
        if state_class:
            payload["state_class"] = state_class
        if entity_cat:
            payload["entity_category"] = entity_cat

        client.publish(topic, json.dumps(payload, ensure_ascii=False), retain=True)

def publish_static_discovery(client, base_info):
    static_devices = [
        {
            **base_info,
            "dev_id": BASE_ID,
            "dev_name": "TION MagicAir BS310",
            "manufacturer": "TION",
            "model": "MagicAir BS310",
            "state_topic": "tion/tion_magicair_bs310/state",
            "expire_after": 60,
            "sensors": [
                ("co2", "CO2", "ppm", "carbon_dioxide", "measurement", None),
                ("temp", "Температура", "°C", "temperature", "measurement", None),
                ("hum", "Влажность", "%", "humidity", "measurement", None),
            ],
        },
        {
            "dev_id": "bbb_magicair_host",
            "dev_name": "BeagleBone Black (MQTT Host)",
            "manufacturer": "BeagleBoard",
            "model": "BeagleBone Black",
            "state_topic": "tion/bbb_magicair_host/state",
            "expire_after": 180,
            "sensors": [
                ("ram_avail", "Свободная RAM", "MB", "data_size", "measurement", "diagnostic"),
                ("ram_used_pct", "Использование RAM", "%", None, "measurement", "diagnostic"),
                ("load_1m", "Нагрузка CPU (1m)", None, None, "measurement", "diagnostic"),
                ("uptime_h", "Аптайм", "h", "duration", "total_increasing", "diagnostic"),
            ],
        },
    ]
    for dev in static_devices:
        publish_device_discovery(client, dev)

def ensure_co2plus_discovery(client, mac_clean, mac_raw, firmware=None):
    if mac_clean in discovered_co2plus and (not firmware or discovered_co2plus[mac_clean] == firmware):
        return
    dev_id = f"tion_co2plus_{mac_clean}"
    short_mac = mac_raw[-5:].upper()
    dev = {
        "dev_id": dev_id,
        "dev_name": f"TION CO2+ ({short_mac})",
        "manufacturer": "TION",
        "model": "MagicAir CO2+ SP320",
        "mac": mac_raw,
        "fw": firmware,
        "state_topic": f"tion/{dev_id}/state",
        "expire_after": 60,
        "sensors": [
            ("co2", "CO2", "ppm", "carbon_dioxide", "measurement", None),
            ("temp", "Температура", "°C", "temperature", "measurement", None),
            ("hum", "Влажность", "%", "humidity", "measurement", None),
        ],
    }
    publish_device_discovery(client, dev)
    discovered_co2plus[mac_clean] = firmware
    print(f"Зарегистрирован датчик CO2+: {mac_raw} -> {dev_id}", flush=True)

def on_connect(client, userdata, flags, rc):
    if rc == 0:
        client.subscribe([("tion/+/led/set", 0), (DIAGNOSTICS_TOPIC, 0)])
        discovered_co2plus.clear()
        userdata.irda_info.clear()
        publish_static_discovery(client, userdata.base_info)
        userdata.read_led.set()

def main():
    device_path = find_magicair()
    if not device_path:
        raise RuntimeError("Станция TION MagicAir не найдена в /dev/hidraw*")

    client = mqtt.Client(client_id="magicair_bbb_bridge")
    if MQTT_USER:
        client.username_pw_set(MQTT_USER, MQTT_PASS)
    leds = LedControl()
    client.user_data_set(leds)
    client.on_message = leds.on_message
    client.on_connect = on_connect
    client.connect(MQTT_HOST, MQTT_PORT, 60)
    client.loop_start()

    fd = None
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    buffer = ""
    last_sent = {"bs310": 0.0, "host": 0.0}
    last_valid = last_ping = time.monotonic()

    try:
        fd = os.open(device_path, os.O_RDWR)
        send_hid_command(fd, "logenable")
        next_inventory = time.monotonic() + 1
        next_hardware = None
        while True:
            now = time.monotonic()
            if now - last_valid >= 120:
                raise RuntimeError("Тишина от MagicAir > 120с, переоткрываем USB")
            if now - last_valid >= 45 and now - last_ping >= 45:
                send_hid_command(fd, "logenable")
                last_ping = now

            if now - last_sent["host"] >= SYS_MONITOR_INTERVAL:
                stats = get_host_stats()
                if stats:
                    client.publish("tion/bbb_magicair_host/state", json.dumps(stats))
                last_sent["host"] = now

            if leds.refresh.is_set():
                leds.refresh.clear()
                leds.read_led.set()
                if next_inventory is None and next_hardware is None:
                    next_inventory = now
            if next_inventory is not None and now >= next_inventory:
                send_hid_command(fd, "dev")
                next_inventory = None
                next_hardware = now + 2
            if next_hardware is not None and now >= next_hardware:
                send_hid_command(fd, "bshw")
                next_hardware = None
            leds.send_next(fd, now)
            if not select.select([fd], [], [], 2.0)[0]:
                continue
            raw = os.read(fd, 64)
            if not raw:
                break
            cleaned = raw.replace(b"\x00", b"").replace(b"\xff", b"")
            buffer += decoder.decode(cleaned)

            while "\n" in buffer:
                line, buffer = buffer.split("\n", 1)
                line = line.strip()
                if not line:
                    continue

                now = time.monotonic()

                leds.observe(client, line, now)

                # 1. Базовая станция BS310
                m_bs = RE_BS.search(line)
                if m_bs:
                    leds.board_temp = float(m_bs.group(1))
                if m_bs and (now - last_sent["bs310"] >= PUBLISH_INTERVAL):
                    co2_bs = int(m_bs.group(4))
                    if co2_bs > 0:
                        last_valid = now
                        state = {
                            "temp": float(m_bs.group(2)),
                            "hum": float(m_bs.group(3)),
                            "co2": co2_bs,
                        }
                        client.publish("tion/tion_magicair_bs310/state", json.dumps(state))
                        client.publish("tion/tion_magicair_bs310/co2", str(co2_bs))
                        leds.publish_diagnostics(client)
                        last_sent["bs310"] = now

                # 2. Внешние датчики CO2+ (все вхождения в строке по MAC-адресу)
                for m_co2 in RE_CO2PLUS.finditer(line):
                    co2_val = int(m_co2.group(4))
                    if co2_val <= 0:
                        continue
                    last_valid = now

                    mac_raw = m_co2.group(1).lower()
                    mac_clean = mac_raw.replace(":", "")
                    sensor_key = f"co2plus_{mac_clean}"

                    if now - last_sent.get(sensor_key, 0.0) >= PUBLISH_INTERVAL:
                        ensure_co2plus_discovery(client, mac_clean, mac_raw)
                        state = {
                            "temp": round(int(m_co2.group(2)) / 10.0, 1),
                            "hum": round(int(m_co2.group(3)) / 10.0, 1),
                            "co2": co2_val,
                        }
                        client.publish(f"tion/tion_co2plus_{mac_clean}/state", json.dumps(state))
                        client.publish(f"tion/tion_co2plus_{mac_clean}/co2", str(co2_val))
                        last_sent[sensor_key] = now

    finally:
        if fd is not None:
            os.close(fd)
        client.loop_stop()
        client.disconnect()

if __name__ == "__main__":
    while True:
        try:
            main()
        except Exception as e:
            print(f"Ошибка: {e}. Перезапуск через 5 сек...", flush=True)
            time.sleep(5)
