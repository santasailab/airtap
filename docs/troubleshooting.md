# Troubleshooting

## Which setup are you using?

- **AirTap Connect** — Use the AirTap iPhone app. During setup, keep the phone near the powered Pi and follow the Bluetooth and Wi-Fi prompts. If setup stops, note the step and the exact message. The local setup page is disabled on Connect. Only run `sudo airtap local` if you intend to choose local control on a new card.
- **Universal image with local control** — Use the checks below. If you have not chosen a setup yet, read the [universal setup guide](../firmware/README.md) first.
- **Earlier local image or source install** — Skip to [local installations](#local-installations).

## Universal image with local control

For browser setup, check that the Pi has Ethernet or saved Wi-Fi and that
your browser is on the same home network. Allow a few minutes on first boot.
Use `http://airtap.local` or find `airtap-charger-xxxx` on your router and open
its IPv4 address over HTTP. If you have multiple new Pis, set up one at a time.
Use a USB data cable, unlock one iPhone and accept Trust. After five attempts
in a minute, wait a minute. Once paired, return to the private setup page you
bookmarked. The welcome page closes by design.

If you enabled SSH, sign in and run `sudo airtap status` to check the phone. Use `sudo airtap link` to see the setup address. Keep that output private.

If first boot hasn't finished or the local page won't open, check the relevant services.

```sh
sudo journalctl -b -u supercharger-firstboot -u supercharger-setup -u supercharger-device --since "10 min ago"
```

For a stalled [signed local update](../firmware/README.md), finish any active work, unplug the phone and repeat `sudo airtap update /path/to/directory` with all three signed files. Never run `install.sh` on a signed card.

## Local installations

The service names, update commands and log paths below apply to the earlier local image and source installs.

Start with the setup page (`sudo airtap link` prints its address). Its top row shows whether the phone is connected over USB and Bluetooth and whether the charger gets a picture. From the terminal:

```sh
sudo airtap status
```

It shows the same, plus whether each service is running.

**The setup page says it can't reach the setup service.** Check `systemctl status airtap-setup`. During calibration the page loses the Pi for a few seconds while the MCP server restarts; that is expected.

## Setup

**"Unlock the iPhone and tap Trust…" and the phone never asks.** Unplug the cable and plug it in again with the phone unlocked. If it still does not ask, open **Settings › General › Transfer or Reset iPhone › Reset › Reset Location & Privacy** on the phone, then plug it in again. That resets every computer the phone trusts.

**The charger does not appear in Settings › Bluetooth.** It appears only while setup is on step 2 (on the page or in `airtap setup`), under **Other Devices**, as **AirTap XXXX**. Check that the phone is still on the cable: the pairing window closes when the phone leaves.

**"The iPhone still holds an old pairing."** On the phone, open **Settings › Bluetooth**, tap the (i) next to the charger, tap **Forget This Device**, then start setup again.

**Calibration fails.** Make sure AssistiveTouch is on, the phone is unlocked on the Home Screen and nothing moves on screen. Then retry. A live wallpaper or a widget that animates can disturb the measurement.

**"The charger's installation looks incomplete."** On a source install, rerun `sudo ./install.sh` from your clone. Check `sudo systemctl status airtap airtap-setup` and `sudo airtap link --check`. A successful link check exits silently. Run `sudo airtap link` privately to get the addresses. On a Pi flashed with the image, `journalctl -u airtap-firstboot` shows whether its first boot finished.

**The phone shows 9:41 after calibration.** Finish any active AI session with `airtap_finish`. If screen capture continues, unplug the iPhone, reconnect it and reopen your private setup page. Note the setup step and firmware version if the issue repeats.

**A link or screenshot was shared.** [Revoke both addresses](install.md#change-the-mcp-address) before reconnecting. Send security reports to [aman@santasailab.com](mailto:aman@santasailab.com). Leave private links out of the report.

## Using it

**The AI says the phone is unavailable or not ready.** Run `sudo airtap status`. If Bluetooth is not connected, open the phone's Bluetooth settings and tap the charger to reconnect it.

**Screenshots are black.** The phone is locked or asleep. The AI should call `airtap_unlock`. If no passcode is saved, unlock it yourself or save one ([install guide](install.md#let-your-ai-unlock-the-phone)).

**The unlock types the passcode but the phone stays locked.** The saved passcode may be out of date: save it again. After two typed passcodes the charger stops until the phone is given back, so iOS does not lock you out. If the passcode screen changed (a new iOS version, a different layout), forgetting and saving the passcode again also makes the charger measure the screen afresh.

**The AI cannot reach the address.** Check `systemctl status airtap`, and try the IP-address form of the address from `sudo airtap link`. On the Pi, `curl -s localhost:8790` should answer with a 404 (no secret given), which shows the server is up.

**The on-screen keyboard disappears.** That happens while the charger's Bluetooth keyboard is connected. Ask the AI to call `airtap_finish`, or wait two minutes after its last call or picture download.

## Logs

The services log to the system journal:

```sh
journalctl -u airtap -u airtap-setup -u airtap-hid -u airtap-mirror --since "10 min ago"
```

Raspberry Pi OS keeps the journal in memory, so a power cut erases it. These small files survive one:

| File | What it holds |
| --- | --- |
| `/var/log/airtap/charger.log` | The MCP service's warnings. |
| `/var/log/airtap/phone-connection.log` | Each plug-in, trust check and capture start and stop. |
| `/var/log/airtap/hid.log` | The Bluetooth keyboard service's log. |
| `/var/log/airtap/crash.log` | A Python trace if the MCP service crashes. |

### When the pointer moves but a tap has no visible effect

On a dedicated test device, record the build, orientation and current behavior before restarting anything.
Use Calculator with the display at 0. Ask for one tap on 7 and check a fresh picture for exactly 7.
Record where the pointer landed separately. Keep the same pairing and control mode for each trial.

For builds with gesture tracing, finish active work and temporarily set `Environment=IOS_AGENT_GESTURE_TRACE=1`
under `[Service]` in a systemd override for **both** services. On a source install these are `airtap` and
`airtap-hid`. On the signed image they are `supercharger-device` and `supercharger-hid`. Restart both,
repeat the test, then remove just this override and restart both again. Tracing is off by default.

```sh
sudo journalctl -b -u airtap-hid -u supercharger-hid -o cat --grep='Gesture tag='
```

Each tag combines tap, scroll or drag with the first 16 hex digits of SHA-256 of the UTF-8 command ID.
Follow one tag in order using the Pi's monotonic milliseconds. A portrait tap normally shows
`absolute_sent` once or twice, then `down_sent` and `up_sent`. Relative moves show `motion_finished`.
These lines show how far the driver got. Only the display confirms the result. A `request_failed`,
`down_failed` or `up_failed` can follow partial input. Inspect the screen before deciding what to do next.
The HID log can retain these traces. Share only the relevant trace lines after checking them for private details.

## Reporting a problem

Include your setup type, Pi and iPhone models, iOS version, and steps to reproduce the problem. If you have terminal access, use `sudo readlink /opt/supercharger/current` on a signed card or `readlink /opt/airtap/current` on an earlier local or source install. [Which build is installed](../firmware/README.md#which-build-is-installed) gives the build number. With only the app, report its version and the setup step instead.

Share only the relevant lines. Remove phone content, device IDs, names, Wi-Fi details, tokens, passcodes and secret links. For security issues, [report privately](../SECURITY.md).
