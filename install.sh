#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET_USER="${SUDO_USER:-debian}"
TARGET_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6)"
TARGET_GROUP="$(id -gn "$TARGET_USER")"
sudo -v

echo "=== 1. Установка зависимостей ==="
sudo apt-get update -qq
sudo apt-get install -y python3-paho-mqtt mosquitto mosquitto-clients

echo "=== 2. Настройка MQTT ==="
ENV_FILE=/etc/magicair.env
BROKER_DIR=/etc/mosquitto
CONF="$BROKER_DIR/conf.d/magicair.conf"
PASSWD="$BROKER_DIR/passwd"
created=false

check_mqtt() {
    sudo systemd-run --quiet --wait --pipe --collect --uid="$TARGET_USER" \
        -p "EnvironmentFile=$ENV_FILE" -p RuntimeMaxSec=20 /usr/bin/python3 - <<'PY'
import os
import threading
import paho.mqtt.client as mqtt

done = threading.Event()
result = []
def connected(client, userdata, flags, rc):
    result.append(rc)
    done.set()

client = mqtt.Client()
client.on_connect = connected
if os.getenv("MQTT_USER"):
    client.username_pw_set(os.environ["MQTT_USER"], os.getenv("MQTT_PASS", ""))
client.connect(os.getenv("MQTT_HOST", "127.0.0.1"), int(os.getenv("MQTT_PORT", "1883")))
client.loop_start()
try:
    if not done.wait(10) or result != [0]:
        raise SystemExit("MQTT: брокер не подтвердил подключение")
finally:
    client.disconnect()
    client.loop_stop()
PY
}

if sudo test -e "$ENV_FILE" || sudo test -L "$ENV_FILE"; then
    echo "Сохраняем существующие реквизиты и конфигурацию брокера."
    check_mqtt
else
    # Only extend the standard Debian configuration. Never rewrite an existing broker.
    existing_conf=$(sudo find "$BROKER_DIR/conf.d" -name '*.conf' -print -quit)
    if sudo test -e "$PASSWD" || sudo test -L "$PASSWD" ||
       [[ -n "$existing_conf" ]] ||
       ! sudo awk '
          /^[[:space:]]*(#|$)/ {next}
          $1=="include_dir" && $2=="/etc/mosquitto/conf.d" {included=1; next}
          $1 ~ /^(pid_file|persistence|persistence_location|log_dest)$/ {next}
          {custom=1}
          END {exit (!included || custom)}
       ' "$BROKER_DIR/mosquitto.conf"; then
        echo "Обнаружена конфигурация Mosquitto. Создайте $ENV_FILE по magicair.env.example и повторите установку." >&2
        exit 1
    fi

    stage=$(sudo mktemp -d /run/magicair.XXXXXXXX)
    rollback=false
    cleanup() {
        if [[ $rollback == true ]]; then
            sudo rm -f "$CONF" "$PASSWD" "$ENV_FILE"
            sudo systemctl restart mosquitto || echo "Проверьте службу mosquitto" >&2
        fi
        sudo rm -rf -- "$stage"
    }
    trap cleanup EXIT
    password=$(python3 -c 'import secrets; print(secrets.token_urlsafe(18))')
    printf 'magicair:%s\n' "$password" | sudo tee "$stage/passwd" >/dev/null
    sudo mosquitto_passwd -U "$stage/passwd"
    printf 'MQTT_HOST=127.0.0.1\nMQTT_PORT=1883\nMQTT_USER=magicair\nMQTT_PASS=%s\n' "$password" |
        sudo tee "$stage/env" >/dev/null
    printf 'listener 1883\nallow_anonymous false\npassword_file %s\n' "$PASSWD" |
        sudo tee "$stage/broker" >/dev/null

    rollback=true
    sudo install -o root -g mosquitto -m 640 "$stage/passwd" "$PASSWD"
    sudo install -o root -g "$TARGET_GROUP" -m 640 "$stage/env" "$ENV_FILE"
    sudo install -o root -g root -m 644 "$stage/broker" "$CONF"
    sudo systemctl enable mosquitto
    sudo systemctl restart mosquitto
    check_mqtt
    rollback=false
    created=true
fi
echo "MQTT: подключение подтверждено"

echo "=== 3. Копирование скрипта ==="
sudo cp "${SCRIPT_DIR}/magicair_mqtt.py" "${TARGET_HOME}/magicair_mqtt.py"
sudo chown "${TARGET_USER}:${TARGET_GROUP}" "${TARGET_HOME}/magicair_mqtt.py"
sudo chmod +x "${TARGET_HOME}/magicair_mqtt.py"

echo "=== 4. Настройка udev для TION MagicAir (VID 2d45) ==="
echo 'KERNEL=="hidraw*", SUBSYSTEM=="hidraw", ATTRS{idVendor}=="2d45", MODE="0666"' | sudo tee /etc/udev/rules.d/99-magicair.rules > /dev/null
sudo udevadm control --reload-rules
sudo udevadm trigger

echo "=== 5. Оптимизация journald (логи только в RAM до 20 МБ) ==="
sudo mkdir -p /etc/systemd/journald.conf.d
cat << 'EOF' | sudo tee /etc/systemd/journald.conf.d/volatile.conf > /dev/null
[Journal]
Storage=volatile
RuntimeMaxUse=20M
EOF
sudo systemctl restart systemd-journald

echo "=== 6. Настройка systemd-сервиса ==="
cat << EOF | sudo tee /etc/systemd/system/magicair-mqtt.service > /dev/null
[Unit]
Description=TION MagicAir USB to MQTT Bridge
After=network.target mosquitto.service
Wants=mosquitto.service

[Service]
Type=simple
User=${TARGET_USER}
Environment="PYTHONUNBUFFERED=1"
EnvironmentFile=/etc/magicair.env
ExecStartPre=/bin/sleep 10
ExecStart=/usr/bin/python3 ${TARGET_HOME}/magicair_mqtt.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable magicair-mqtt.service
sudo systemctl restart magicair-mqtt.service

echo "=== Готово! Статус службы: ==="
sudo systemctl status magicair-mqtt.service --no-pager

if [[ $created == true ]]; then
    echo "Home Assistant · MQTT · порт 1883 · пользователь magicair"
    echo "Адреса платы: $(hostname -I)"
    if [[ -t 1 ]]; then
        printf 'Пароль MQTT: %s\n' "$password"
    else
        echo "Пароль доступен в /etc/magicair.env"
    fi
fi
