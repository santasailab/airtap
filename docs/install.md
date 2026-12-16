# Install AirTap

AirTap runs a local server on your Raspberry Pi 5. Your AI app can see the iPhone screen over USB and control it over Bluetooth. Local setup needs no AirTap account. An AI provider may still receive screenshots and run its own services. Use an AI app you trust.

| What you have | Where to start |
| --- | --- |
| A Pi 5 and your own AI app | [Install from source](#1-prepare-your-pi). Keep your existing compatible OS or start with a spare card. |
| A Pi 5 and the AirTap iPhone app | Follow [AirTap Connect setup](https://airtap.com/raspberry-pi) and sign in or create an account. |
| A new microSD card | [Use the matching Imager manifest](../firmware/README.md#flash-for-browser-setup). Set Wi-Fi in Imager or connect Ethernet. SSH is optional. Open [airtap.local](http://airtap.local) and choose Local control or AirTap Connect. |

Use the [official image](https://github.com/santasailab/airtap/releases/tag/2026.12.0) for a fresh card. The steps below are for an existing compatible OS. Never run the source installer over a signed image. Switching modes on the universal image requires erasing and reflashing the card.

## 1. Prepare your Pi

Use a Pi 5, its 27 W supply, a microSD card of at least 16 GB, an iPhone, a USB data cable and a computer on the same trusted network. USB capture can stall on some phones, including iPhone 17 Pro Max and iPhone Air. See [troubleshooting](troubleshooting.md).

- **Already on 64-bit Raspberry Pi OS Lite based on Debian 13 (Trixie)?** You can keep your card. Back up your files first. AirTap changes system Bluetooth, audio and USB settings. A dedicated Pi is best.
- **Starting fresh?** In [Raspberry Pi Imager](https://www.raspberrypi.com/software/), select Pi 5 and the 64-bit Lite edition of Raspberry Pi OS Trixie. Set a hostname, username and password. Enter Wi-Fi credentials unless using Ethernet. Enable SSH if you want a remote terminal. Writing erases the selected card. Boot the Pi and give it a few minutes.

## 2. Install the local server

Open a terminal on the **Pi** or SSH into it using the username and hostname you chose. For example, if you selected the user `pi` and hostname `airtap`, run `ssh pi@airtap.local` from your computer.

```sh
sudo apt-get update
sudo apt-get install -y git
git clone https://github.com/santasailab/airtap.git
cd airtap
sudo ./install.sh
```

The installer builds two USB programs on the Pi. Allow about ten minutes for that first build. It installs under `/opt/airtap` and keeps settings in `/etc/airtap`. The MCP server and screen reader run as the `airtap` user. Setup and Bluetooth input run as root. The service account can run a dedicated USB reset helper through sudo. See [system changes and removal](#remove-airtap).

On your computer, open the **private setup page** printed by the installer. Choose the IP address if the hostname fails. A source install uses the full setup link on port 8790. The bare `airtap.local` welcome page belongs to the universal image.

To find the page again, run `sudo airtap link` on the Pi. Use the **setup** link in your browser and the **MCP** link in your AI app. Both contain the same secret. Keep them out of chats, screenshots, bug reports and shared files.

## 3. Set up your iPhone

On a universal image, choose **Local control**, then **Open phone setup** after confirming the last six serial characters over USB. Save the private setup page somewhere safe. The welcome page closes after you choose.

1. **Plug in and trust.** Connect one unlocked iPhone directly to the Pi with a USB data cable. Tap **Trust** and enter the iPhone passcode on the phone if asked.
2. **Pair over Bluetooth.** Start pairing on the setup page. On the iPhone, open **Settings › Bluetooth**. Under Other Devices, tap the exact AirTap name shown by the page and tap **Pair**. After reflashing, forget any old pairing with this Pi first.
3. **Calibrate.** Turn on **Settings › Accessibility › Touch › AssistiveTouch**. Leave the iPhone still and unlocked on its Home Screen for about a minute. The time can temporarily show 9:41 during USB capture. Capture should stop after calibration when no other session is active.
4. **Connect your AI.** Choose [Codex, Claude Code, Claude Desktop, Gemini CLI, Cursor, VS Code or another MCP client](connect-your-ai.md). Ask it to call `airtap_status` to check that it reaches the charger, then to look at the phone. Leave the phone connected. Unplug it to stop control.

For terminal setup, run `sudo airtap setup`. Check progress with `sudo airtap status`. If anything stalls, use [troubleshooting](troubleshooting.md). For optional remote access, read [how to set up and stop a tunnel](remote-access.md) first.

## Let your AI unlock the phone

This is optional. You can unlock it yourself. To save a passcode after pairing, run `sudo airtap passcode` on the Pi or over SSH. Enter it at the hidden prompt. Avoid sending it through your AI app. Browser setup uses local HTTP, so never enter secrets over an untrusted network.

The Pi seals a saved passcode to its key and the paired phone. A passcode saved before phone binding was introduced needs to be saved again. Use `sudo airtap passcode --forget` to clear the saved passcode and learned unlock method. Each use allows at most two entries. Further sessions can try again, so remove an outdated passcode promptly.

## Update

For a source install, review changes and run the following in your clone on the Pi.

```sh
cd ~/airtap
git pull --ff-only
sudo ./install.sh
```

This keeps pairing and the private links. Use `sudo ./install.sh --rebuild-usb` if the USB programs need rebuilding. To install a published source release instead, use `sudo airtap update` on a source installation. It verifies the signature on the checksums and checks the source archive before installing it.

For a [signed universal card](../firmware/README.md#update-an-existing-pi), use the three matching firmware files. AirTap Connect handles its own updates.

None of these update Raspberry Pi OS. Keep it patched with `sudo apt-get update && sudo apt-get upgrade`. See [operating system updates](../firmware/README.md#operating-system-updates) for the official image.

## Set up a different iPhone

Run `sudo airtap forget` or use **Forget this iPhone** on the private page. This removes the saved passcode, learned unlock method, pairing, USB trust and calibration. On the old iPhone, open **Settings › Bluetooth**, tap the information button next to this charger and choose **Forget This Device**. If anyone else had the link, rotate it before pairing another phone.

## Change the MCP address

If a link leaks, unplug the phone, stop any [remote tunnel](remote-access.md) and finish active sessions. On an updated local installation, run this on the Pi.

```sh
sudo airtap link --rotate
```

The command restarts the local service and checks the new setup and MCP addresses and rejection of the old ones. Replace both links in your bookmarks and clients. Keep the phone unplugged if verification fails.

On an **older version** without `--rotate`, use only the procedure matching your installation. These commands apply only to **local control**.

- **Source install or earlier local image** uses `sudo systemctl stop airtap && sudo rm -f /var/lib/airtap/private-mcp-secret && sudo systemctl start airtap`.
- **Signed universal image in local mode** uses `sudo systemctl stop supercharger-device && sudo rm -f /var/lib/supercharger-device/private-mcp-secret && sudo systemctl start supercharger-device`.

Wait for startup, run `sudo airtap link` privately and verify that the old setup URL no longer opens and the old client can no longer call `airtap_status`. A private window avoids showing a cached page. Reconnect only after verification.

## Remove AirTap

These steps apply only to a **source install**. They delete local settings, pairing, logs and saved secrets. Back up anything you want to keep. Review the files first and restore any custom system settings you previously had.

```sh
sudo airtap forget
sudo systemctl disable --now airtap airtap-setup airtap-hid airtap-mirror airtap-firstboot
sudo rm -f /etc/sudoers.d/airtap-usb-reset /etc/udev/rules.d/90-airtap-phone.rules \
  /etc/wireplumber/wireplumber.conf.d/90-airtap-no-bluetooth-audio.conf \
  /etc/systemd/system/bluetooth.service.d/airtap.conf /etc/systemd/system/usbmuxd.service.d/airtap.conf \
  /etc/tmpfiles.d/airtap-hardware.conf /usr/local/sbin/ios-agent-usb-reset
sudo rm -rf /opt/airtap /usr/local/lib/airtap /usr/local/bin/airtap /etc/airtap \
  /var/lib/airtap /var/lib/airtap-setup /var/lib/airtap-hardware /var/log/airtap
sudo rm -f /etc/systemd/system/airtap.service /etc/systemd/system/airtap-{setup,hid,mirror,firstboot}.service
sudo systemctl daemon-reload
sudo udevadm control --reload-rules
sudo systemctl restart bluetooth usbmuxd
```

Reboot when convenient. The service account, installed packages, source package settings and built binaries `/usr/local/bin/qvh` and `/usr/local/sbin/usbmuxd-iosagent` can remain. Remove them only if nothing else uses them. For a completely clean system, restore your backup or reflash a spare card.
