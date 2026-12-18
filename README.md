# TION MagicAir USB to MQTT Bridge (BeagleBone Black)

Локальный мост для считывания данных со станции **TION MagicAir BS310** и любого количества беспроводных датчиков **TION CO2+** по USB (HID) и публикации их в **Home Assistant** через MQTT Auto Discovery.

Дополнительно скрипт отправляет диагностическую телеметрию самой платы **BeagleBone Black** (свободная/занятая RAM, Load Average, аптайм).

## Возможности
- Автоматический поиск станции TION MagicAir по USB VID `2d45` (`/dev/hidraw*`).
- **Мульти-поддержка датчиков CO2+:** автоматическое обнаружение и регистрация в Home Assistant каждого привязанного датчика по его уникальному MAC-адресу (`tion_co2plus_<mac>`).
- Передача показаний CO₂, температуры и влажности базовой станции `BS310` и датчиков `CO2+` не чаще одного раза в 10 секунд для каждого устройства (`expire_after: 60`). Интервал зависит от поступления данных по USB.
- Мост проверяет готовность USB к чтению с таймаутом 2 секунды. Если 45 секунд нет корректных показаний ни от одного устройства, мост повторяет команду `logenable`. Через 120 секунд без показаний он закрывает соединение и через 5 секунд заново ищет станцию.
- Диагностика хоста BeagleBone Black в Home Assistant каждые 60 секунд (`expire_after: 180`).
- Хранение учетных данных MQTT вне кода (`/etc/magicair.env`).
- Защита флеш-памяти (eMMC / microSD) от износа: логи `journald` переведены в оперативную память (`Storage=volatile`, лимит `20M`).

## Структура топиков MQTT
- `tion/tion_magicair_bs310/state` — показания базовой станции (`temp`, `hum`, `co2`).
- `tion/tion_co2plus_<mac>/state` — показания каждого датчика CO2+ без двоеточий в MAC (`temp`, `hum`, `co2`).
- `tion/tion_magicair_bs310/co2` и `tion/tion_co2plus_<mac>/co2` — концентрация CO₂ в ppm в виде целого числа без JSON.
- `tion/bbb_magicair_host/state` — диагностика платы (`ram_avail`, `ram_used_pct`, `load_1m`, `uptime_h`).

## Структура репозитория
- `magicair_mqtt.py` — основной сервис-парсер и публикатор MQTT.
- `install.sh` — скрипт развертывания (зависимости, udev, journald, systemd).
- `magicair.env.example` — шаблон файла конфигурации с реквизитами MQTT.

## Установка

1. Клонируйте репозиторий на BeagleBone Black:
   ```bash
   git clone https://github.com/syjet/TionMagicAir_local_integration.git
   cd TionMagicAir_local_integration
   ```

2. Запустите установочный скрипт:
   ```bash
   chmod +x install.sh
   ./install.sh
   ```

3. Укажите актуальный логин и пароль от MQTT-брокера в `/etc/magicair.env` и перезапустите службу:
   ```bash
   sudo nano /etc/magicair.env
   sudo systemctl restart magicair-mqtt.service
   ```

## Проверка работы
```bash
systemctl status magicair-mqtt.service
journalctl -u magicair-mqtt.service -f
```
