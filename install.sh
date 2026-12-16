#!/usr/bin/env bash
# Install or update AirTap on a Raspberry Pi 5 running Raspberry Pi OS Lite (64-bit, Debian 13 "trixie").
#
#   git clone https://github.com/santasailab/airtap.git && cd airtap && sudo ./install.sh
#
# Run it again after `git pull` to update. Once a signed release is published, `sudo airtap update` runs it from the
# newest release instead. Your phone setup and MCP address are kept.
# Options: --rebuild-usb  build the USB screen-capture programs again even if they are installed.
#
# The ready-made image's build runs the same steps in two halves:
#   --image       in the image build's chroot: what is the same on every Pi. There is no running system there, so
#                 nothing is started, and nothing that belongs to one charger (its ID and setup key) is written.
#   --first-boot  on the Pi's first boot, from airtap-firstboot.service: this charger's own settings, then the
#                 Bluetooth and USB steps that need the running system.
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  exec sudo "$0" "$@"
fi

if [ -e /etc/supercharger ] || [ -e /usr/local/lib/supercharger-factory ]; then
  echo "This Pi already has the signed AirTap installation. Use its built-in updater." >&2
  exit 1
fi

PROGRAMS=/usr/local/lib/airtap
CONFIG=/etc/airtap
PACKAGES=(ca-certificates bluez python3-venv python3-pip ffmpeg gstreamer1.0-tools gstreamer1.0-plugins-base
          gstreamer1.0-plugins-good gstreamer1.0-plugins-bad gstreamer1.0-plugins-ugly gstreamer1.0-libav
          usbmuxd libimobiledevice-utils sudo)
REBUILD_USB=no
MODE=full
for argument in "$@"; do
  case "$argument" in
    --rebuild-usb) REBUILD_USB=yes ;;
    --image) MODE=image ;;
    --first-boot) MODE=first-boot ;;
    *) echo "Unknown option: $argument" >&2; exit 2 ;;
  esac
done

say() { printf '\n==> %s\n' "$*"; }
die() { printf '\nAirTap install stopped: %s\n' "$*" >&2; exit 1; }

# The same on every Pi: packages, the service account, the code, its Python environment, the USB programs, the
# services and the `airtap` command.
install_release() {
REPO="$(cd "$(dirname "$0")" && pwd)"
AIRTAP_VERSION="$(cat "$REPO/VERSION")"
# `airtap update` and the image build have no git checkout; they say which revision this is.
REVISION="${AIRTAP_REVISION:-$(git -C "$REPO" rev-parse --short HEAD 2>/dev/null || echo local)}"
RELEASE="/opt/airtap/releases/airtap-$AIRTAP_VERSION-$REVISION"

say "Checking this Pi"
[ "$(uname -m)" = aarch64 ] || die "AirTap needs 64-bit Raspberry Pi OS (this is $(uname -m))."
# shellcheck source=/dev/null
os_version="$(. /etc/os-release && echo "${VERSION_ID:-}")"
# shellcheck source=/dev/null
os_name="$(. /etc/os-release && echo "${PRETTY_NAME:-unknown}")"
[ "$os_version" = 13 ] || die "AirTap needs Raspberry Pi OS based on Debian 13 \"trixie\" (this is $os_name)."
if [ "$MODE" = full ] && ! tr -d '\0' < /proc/device-tree/model 2>/dev/null | grep -q "Raspberry Pi 5"; then
  echo "Warning: AirTap is tested on the Raspberry Pi 5 only."
fi

say "Installing system packages"
# usbmuxd is rebuilt from Debian's signed source package, so apt needs the source lists too.
if [ -f /etc/apt/sources.list.d/debian.sources ]; then
  grep -qE '^Types:.*deb-src' /etc/apt/sources.list.d/debian.sources \
    || sed -i -E 's/^Types: deb$/Types: deb deb-src/' /etc/apt/sources.list.d/debian.sources
elif [ -f /etc/apt/sources.list ] && ! grep -qE '^deb-src .*deb\.debian\.org' /etc/apt/sources.list; then
  sources="$(grep -E '^deb .*deb\.debian\.org' /etc/apt/sources.list | sed 's/^deb /deb-src /')"
  printf '%s\n' "$sources" >> /etc/apt/sources.list
fi
apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y "${PACKAGES[@]}"

say "Creating the airtap service account"
id -u airtap >/dev/null 2>&1 \
  || useradd --system --user-group --home-dir /var/lib/airtap --no-create-home --shell /usr/sbin/nologin airtap
for group in video plugdev; do
  if getent group "$group" >/dev/null; then usermod -aG "$group" airtap; fi
done

say "Copying AirTap $AIRTAP_VERSION ($REVISION) to $RELEASE"
install -d -m 755 /opt/airtap /opt/airtap/releases
rm -rf "$RELEASE.new"
mkdir -m 755 "$RELEASE.new"
cp -R "$REPO/airtap" "$REPO/VERSION" "$RELEASE.new/"
find "$RELEASE.new" -name __pycache__ -prune -exec rm -rf {} +
chown -R root:root "$RELEASE.new"
chmod -R u=rwX,go=rX "$RELEASE.new"
rm -rf "$RELEASE"
mv "$RELEASE.new" "$RELEASE"
install -d -m 755 "$PROGRAMS"
# The release key goes beside the updater, which checks the next release against it.
install -m 644 "$REPO/installer/bootstrap.py" "$REPO/installer/launch.py" "$REPO/installer/build_usb.py" \
  "$REPO/installer/update.py" "$REPO/firmware/trusted-public.pem" "$PROGRAMS/"
# airtap-firstboot.service runs the second half of this script from here.
install -m 755 "$REPO/install.sh" "$PROGRAMS/"

say "Preparing the Python environment"
python3 -B "$PROGRAMS/bootstrap.py" dependencies --release "$RELEASE"
ln -sfn "$RELEASE" /opt/airtap/current.new
mv -T /opt/airtap/current.new /opt/airtap/current

if [ "$REBUILD_USB" = yes ] || [ ! -x /usr/local/bin/qvh ] || [ ! -x /usr/local/sbin/usbmuxd-iosagent ]; then
  say "Building the USB screen-capture programs (about 10 minutes)"
  (cd "$PROGRAMS" && python3 -B build_usb.py --assets "$RELEASE/airtap/hardware/ios_agent/usb")
fi
install -m 755 "$RELEASE/airtap/hardware/ios_agent/usb/ios-agent-usb-reset" /usr/local/sbin/ios-agent-usb-reset

say "Installing the services"
install -m 644 "$REPO"/installer/systemd/*.service /etc/systemd/system/

cat > /usr/local/bin/airtap <<'EOF'
#!/bin/sh
# AirTap: set up and inspect this charger. Run `airtap --help`.
[ "$(id -u)" -eq 0 ] || exec sudo "$0" "$@"
# The updater needs only the system Python, so it works even when the installed release does not.
[ "${1:-}" = update ] && shift && exec /usr/bin/python3 -B /usr/local/lib/airtap/update.py "$@"
exec /usr/bin/python3 /usr/local/lib/airtap/launch.py cli "$@"
EOF
chmod 755 /usr/local/bin/airtap
# Works with no running system too. airtap-firstboot.service does nothing once this charger has its settings.
systemctl enable airtap-firstboot.service airtap-setup.service airtap.service
}

# This charger's own: its ID, setup key and Bluetooth name, then Bluetooth and USB, which need the running system.
configure_charger() {
say "Writing this charger's settings (kept when you update)"
install -d -m 750 -o root -g airtap "$CONFIG"
if [ ! -f "$CONFIG/setup.json" ]; then
  python3 -B - "$CONFIG/setup.json" <<'PY'
import base64, json, os, secrets, sys
record = {"deviceId": "airtap-" + secrets.token_hex(4),
          "setupKey": base64.urlsafe_b64encode(os.urandom(32)).rstrip(b"=").decode()}
descriptor = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(descriptor, "w") as file:
    json.dump(record, file)
PY
fi
DEVICE_ID="$(python3 -B -c 'import json, sys; print(json.load(open(sys.argv[1]))["deviceId"])' "$CONFIG/setup.json")"
LAST4="$(printf '%s' "${DEVICE_ID: -4}" | tr '[:lower:]' '[:upper:]')"
if [ ! -f "$CONFIG/hardware.env" ]; then
  cat > "$CONFIG/hardware.env" <<EOF
IOS_AGENT_USER=airtap
IOS_AGENT_RUN_DIR=/run/airtap-hardware
IOS_AGENT_STATE_DIR=/var/lib/airtap-hardware
IOS_AGENT_LOG_DIR=/var/log/airtap
IOS_AGENT_CONFIG_DIR=/etc/airtap
AIRTAP_STOP_FILE=/var/lib/airtap-hardware/STOP
MIRROR_BACKEND=usb
FRAME_FPS=10
IOS_AGENT_PHONE_ADDRESS=
AIRTAP_PHONE_SERIAL=
IOS_AGENT_BLUETOOTH_NAME=AirTap $LAST4
EOF
fi
if [ ! -f "$CONFIG/device.env" ]; then
  printf 'AIRTAP_MODE=ios-agent\nAIRTAP_INPUT_ENABLED=false\n' > "$CONFIG/device.env"
fi
chown root:airtap "$CONFIG/hardware.env" "$CONFIG/device.env"
chmod 640 "$CONFIG/hardware.env" "$CONFIG/device.env"
# Lets the root setup service get the phone's controls ready when the MCP server asks, with no cloud permit.
install -m 644 /dev/null "$CONFIG/private"

for directory in /var/lib/airtap-hardware /var/log/airtap /var/lib/airtap; do
  install -d -m 750 -o airtap -g airtap "$directory"
done
install -d -m 700 -o airtap -g airtap /var/lib/airtap/permissions \
  /var/lib/airtap/permissions/retired
printf 'd /run/airtap-hardware 0770 airtap airtap -\n' > /etc/tmpfiles.d/airtap-hardware.conf
systemd-tmpfiles --create /etc/tmpfiles.d/airtap-hardware.conf

systemctl daemon-reload
if [ ! -f "$CONFIG/hardware-prepared.json" ]; then
  # Bluetooth as a keyboard and pointer only, the patched usbmuxd, and the iPhone's USB permissions.
  python3 -B "$PROGRAMS/bootstrap.py" prepare-hardware
fi
}

start_services() {
say "Starting AirTap"
systemctl restart airtap-setup.service airtap.service
for unit in airtap-hid.service airtap-mirror.service; do
  if systemctl is-enabled --quiet "$unit"; then systemctl restart "$unit"; fi
done

# A previous installation can leave a secret on disk even if the new server cannot start.
ready=no
for _ in $(seq 1 30); do
  if systemctl is-active --quiet airtap-setup.service && systemctl is-active --quiet airtap.service &&
      /usr/local/bin/airtap link --check; then
    ready=yes
    break
  fi
  sleep 1
done
[ "$ready" = yes ] || die "Setup is unavailable. Check sudo systemctl status airtap airtap-setup and run sudo airtap link after recovery."
printf '\nAirTap %s is installed.\n' "$AIRTAP_VERSION"
if grep -q '^AIRTAP_INPUT_ENABLED=true' "$CONFIG/device.env"; then
  printf 'Your iPhone is still set up.\n'
else
  printf 'Next, open the setup page below in a browser on this network to set up your iPhone.\n'
  printf '(Or set it up here in the terminal: sudo airtap setup)\n'
fi
/usr/local/bin/airtap link || die "Could not read setup addresses. Check sudo systemctl status airtap."
}

case "$MODE" in
  image) install_release ;;
  first-boot) configure_charger ;;
  full) install_release; configure_charger; start_services ;;
esac
