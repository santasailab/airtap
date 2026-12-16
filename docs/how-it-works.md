# How AirTap works

AirTap turns a Raspberry Pi into a keyboard, a pointer and a screen reader for one iPhone, and offers them to your AI as MCP tools.

The example, service names and file paths below describe the earlier local image and source installations. The [universal image](../firmware/README.md) uses the same drivers. In local mode it serves MCP on your network. With AirTap Connect the Pi opens a connection to AirTap, and the local MCP server stays off.

## One request, step by step

You ask Claude Code, "reply 'on my way' to Sam on WhatsApp".

1. Claude calls `airtap_observe` with the default purpose `act`. The MCP server asks the root setup service to get the controls ready: it checks that the iPhone set up on this charger is the one on the cable, that its Bluetooth link works, and that the pointer calibration still fits. It then presses Shift, which types nothing but wakes a dark screen, and takes a screenshot over USB.
2. Claude gets the screenshot, its size and an observation ID, plus the guide to working the phone on the first look.
3. Claude calls `airtap_execute` with a point on that screenshot and its observation ID. The server checks that the same phone is still attached, records the command and sends the tap over Bluetooth.
4. Claude checks the screen that comes back with the receipt and repeats until the message is sent.
5. Claude calls `airtap_finish`. The phone gets its own keyboard back and screen capture stops. If Claude goes quiet, this happens two minutes after its last call or picture download.

## The services

| Service | Runs as | What it does |
| --- | --- | --- |
| `airtap` | `airtap` | The MCP server on port 8790 (`/mcp/<secret>`), and the setup page on the same port (`/setup/<secret>`). It checks every command and keeps a journal of them. |
| `airtap-setup` | root | Gets the phone's controls ready when the MCP server asks, and runs the setup page's steps. It is reachable only through two local sockets (`/run/airtap-controls/controls.sock` and `/run/airtap-setup/setup.sock`) by root and the `airtap` account. |
| `airtap-hid` | root | The Bluetooth LE keyboard and pointer (HID over GATT). |
| `airtap-mirror` | `airtap` | USB screen capture through `qvh` and the patched `usbmuxd`. |

The setup page asks the root service for each step over its socket and checks progress about once a second. A step that waits on you, such as tapping Trust or Pair, runs in the background for up to a few minutes. `airtap` is the command you run with sudo to do the same from the terminal. Both drive the same setup code.

The hardware services start only once an iPhone is set up. Each one restarts by itself after a failure.

## Rules the charger enforces

- **One phone.** Setup binds one iPhone by its USB serial and its Bluetooth address. Input goes only to that phone, and only while it is on the cable.
- **Unplugging stops everything.** The charger checks the cable before every input and refuses commands from a connection that has ended. It cannot undo an input already sent.
- **Your touch takes priority.** The charger watches for touchscreen events from the paired phone. A touch interrupts the current job, including a sequence of taps. After 20 quiet seconds the AI can look again. If the reader is unavailable, the charger holds input.
- **Every action is tied to a screenshot.** A new move must name the latest action screenshot in this job. It expires after two minutes. A sequence stops if the phone turns between steps. The charger still checks for a screen change between taps in a run.
- **Comparing pixels before a move is optional.** Local and connected control both default to off. This lets the AI tap a stationary button while a banner moves. A different page could also appear under a tap, so check the result after each move. To enable the comparison, set `AIRTAP_SCREEN_GUARD=tasks` in `/etc/airtap/hardware.env` on a source installation or `SUPERCHARGER_SCREEN_GUARD=tasks` in `/etc/supercharger/hardware.env` on the signed universal image and restart the device service. `all` and unrecognized values also enable it.
- **One thing at a time.** Only one capture or action runs at once. A command that may have half-run is reported as `unknown`, never retried by itself.
- **The keyboard is offered only while input is sent.** While a keyboard is connected, iOS hides its on-screen keyboard, so the charger connects its keyboard only for input and lets go when the task ends.
- **Pairing only during setup.** The Bluetooth pairing window opens only while setup runs, on the setup page or in `airtap setup`, and only for the phone on the cable.
- **A saved passcode stays on the Pi.** It is sealed to a key on the Pi and typed only by `airtap_unlock`, only while the iPhone itself reports that it is locked, and at most twice before the phone is given back. No tool result contains it, and after it is typed no picture of the screen is sent until the phone reports that it opened. The AI marks where the passcode field is, so the charger cannot be sure the box is one: see [what that leaves to you](../THREAT_MODEL.md#what-airtap-does-not-defend-against).

## Files on the Pi

| Path | What is in it |
| --- | --- |
| `/etc/airtap/` | This charger's ID and settings, and the bound phone's serial and Bluetooth address. |
| `/var/lib/airtap/` | The MCP secret, the command journal and the service's health file. If you saved one, the sealed passcode (`passcode.json`), the key that opens it (`unlock-key`) and the learned passcode screen (`unlock-recipe.json`). |
| `/var/lib/airtap-hardware/` | The pointer calibration for each phone. |
| `/var/log/airtap/` | Small logs that survive a power cut. Each file is capped in size, and nothing is kept for more than three days. |
| `/opt/airtap/` | The installed code and its Python environments. |

A few protocol identifiers still say `supercharger`, for example the message type `supercharger-controls+jwe` and the phone ID prefix `supercharger-phone-v1`. They are shared with the hosted AirTap service, so they stay as they are.

## Code layout

- `firmware/connected/` contains the Pi client for app setup, the hosted connection and compatibility with older cards. `firmware/export.py` packages it with the local controller and common drivers under the names installed chargers expect. AirTap runs the hosted backend separately.
- `airtap/hardware/ios_agent/`: the drivers. This covers Bluetooth HID (`hid_daemon.py`, `le_hid.py`, `bluez.py`), pointer positioning and calibration (`pointer.py`, `../calibrate.py`), screen capture (`mirror_daemon.py`, `screen.py`), and the USB phone identity checks (`identity.py`).
- `airtap/charger/`: the runtime.
  - `runtime.py` checks and journals commands.
  - `ios_hardware.py` connects the runtime to the drivers.
  - `private_mcp.py` is the MCP server, and `mcp_server.py` defines its tools.
  - `local_unlock.py` is `airtap_unlock` and the saved passcode, which it seals; `unlock.py` holds the key that opens it.
  - `phone_setup.py` and `controls.py` handle setup and control preparation.
  - `setup_page.py` and `setup_page.html` are the setup page, and `local_setup.py` is the root service behind it.
  - `setup_cli.py` is the `airtap` command.
- `installer/`: the steps `install.sh` runs as root, the service launcher, the systemd units, `airtap update` (`update.py`, which installs only a release signed by the release key) and the release checks in `prepare_release.py`. See [the official image](../firmware/README.md) for the signed installation.
- `behavior/mcp/phone-guide.md`: the guide the AI reads on its first look. After editing it, regenerate `private_guide_text.py` with `python3 -m airtap.charger.private_guide`.
