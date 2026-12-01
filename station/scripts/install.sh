#!/usr/bin/env bash
# One-time setup on the Raspberry Pi 5 (Raspberry Pi OS based on Debian 13 "trixie"):
#
#     bash scripts/install.sh
#
# It is safe to run again after copying a newer version of the project onto the Pi.
#   1. creates config.json (the Pi version: real hardware, auto-dispense on)
#   2. installs the few system packages the station needs
#   3. switches on I2C and Bluetooth and lets your user use them
#   4. runs the station as a background service (starts on boot, restarts if it crashes)
#   5. opens the touchscreen page full-screen at login and stops the screen from going blank
set -e
DIR="$(cd "$(dirname "$0")/.." && pwd)"
USER_NAME="$(whoami)"
echo "Installing PillPal station from $DIR for user $USER_NAME"

# 1. settings
if [ ! -f "$DIR/config.json" ]; then
  cp "$DIR/config.pi.example.json" "$DIR/config.json"
  echo "Created config.json  ->  open it and set api_url to your server's address!"
fi

# 2. packages
#    gpiozero + lgpio: the Pi's pins (break beams, buzzer, vibration) - usually already installed
#    bleak + bluez:    Bluetooth, for the blood pressure cuff
#    i2c-tools:        "i2cdetect" for checking the sensor wiring
sudo apt-get update -y
sudo apt-get install -y python3-gpiozero python3-lgpio python3-bleak bluez i2c-tools curl

# 3. I2C (servo board, scale, finger sensor, temperature) and Bluetooth (cuff)
sudo raspi-config nonint do_i2c 0 || echo "Could not switch on I2C automatically: run 'sudo raspi-config' -> Interface Options -> I2C"
sudo rfkill unblock bluetooth || true
sudo systemctl enable --now bluetooth || true
for group in gpio i2c bluetooth; do          # let this user (and so the station) use the pins, I2C and Bluetooth
  if getent group "$group" > /dev/null; then sudo usermod -aG "$group" "$USER_NAME"; fi
done

# 4. background service
sudo tee /etc/systemd/system/pillpal-station.service > /dev/null <<UNIT
[Unit]
Description=PillPal station (dispenser, vitals sensors, touchscreen backend)
After=network-online.target bluetooth.target
Wants=network-online.target

[Service]
User=$USER_NAME
WorkingDirectory=$DIR
ExecStart=/usr/bin/python3 -m station
Restart=always
RestartSec=3
Environment=PYTHONUNBUFFERED=1
Environment=GPIOZERO_PIN_FACTORY=lgpio

[Install]
WantedBy=multi-user.target
UNIT
sudo systemctl daemon-reload
sudo systemctl enable pillpal-station.service
sudo systemctl restart pillpal-station.service

# 5. open the touchscreen page at login (Raspberry Pi OS desktop uses "labwc")
chmod +x "$DIR/scripts/start-kiosk.sh"
AUTOSTART="$HOME/.config/labwc/autostart"
mkdir -p "$(dirname "$AUTOSTART")"
touch "$AUTOSTART"
sed -i '/start-kiosk\.sh/d' "$AUTOSTART"            # forget where an older copy of the project lived
echo "$DIR/scripts/start-kiosk.sh &" >> "$AUTOSTART"

# keep the screen on
sudo raspi-config nonint do_blanking 1 || true

echo
echo "Done. Next:"
echo "  1. Edit the settings:        nano $DIR/config.json        (api_url = your server)"
echo "  2. Check the wiring:         sudo systemctl stop pillpal-station"
echo "                               cd $DIR && python3 -m station.tools check"
echo "  3. Reboot:                   sudo reboot                   (the touchscreen opens by itself)"
echo
echo "Service status:  systemctl status pillpal-station      Live log:  journalctl -u pillpal-station -f"
