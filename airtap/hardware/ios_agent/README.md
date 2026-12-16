# iOS hardware driver

This package gives the Pi an iPhone's screen and a Bluetooth keyboard and pointer for it. The AirTap runtime (`airtap/charger`) decides what to send. This package only sends it, with checks of its own.

| Module | What it does |
| --- | --- |
| `hid_daemon.py`, `le_hid.py`, `hid_core.py`, `bluez.py` | The Bluetooth LE keyboard and pointer (HID over GATT), run as root by `airtap-hid.service`. |
| `pointer.py`, `../calibrate.py` | Moving the pointer to a pixel, and measuring where it lands (calibration). |
| `mirror_daemon.py`, `screen.py` | USB screen capture through `qvh` and the patched `usbmuxd`, run by `airtap-mirror.service`. |
| `identity.py`, `capture_readiness.py` | Which iPhone is on the cable, and whether its picture is fresh. |
| `usb/` | The qvh and usbmuxd patches and the USB reset helper that `installer/build_usb.py` builds and installs. |

## Safety rules in the driver

- **One phone.** Input needs the bound phone's Bluetooth address (`IOS_AGENT_PHONE_ADDRESS`) and USB serial (`AIRTAP_PHONE_SERIAL`). Each input request carries the attachment ID of the plug-in it was planned for. Before every key or pointer report, the daemon checks that ID, the STOP file and the Bluetooth peer. Release reports still go through when stopped.
- **No unverified clicks.** A click is refused when its target cannot be verified or would be clamped to the screen edge. It is never retried by itself. Calibration runs only when asked for.
- **The keyboard is offered only while input is sent.** iOS hides its on-screen keyboard while any keyboard is connected. So the daemon registers the keyboard when input starts, waits up to 8 seconds for the phone to take it, and removes it when the runtime says the task is over. While it is registered, any other paired device that connects is disconnected.
- **The phone pairs, the Pi never calls.** Pairing works only during a setup window, and only for the phone on the cable. A pairing made under any other address is removed.
- **The USB reset helper touches only the bound iPhone.** It reads the root-owned `/etc/airtap/hardware.env` and checks the attachment again before it writes.

## Why Bluetooth LE

The keyboard is HID over GATT (Bluetooth LE only). An earlier version was a classic Bluetooth keyboard that called the phone. iOS 27.2.1 refused every pairing the Pi started, while LE pairing started from the phone works. Calibrations measured over the classic link (saved without `"transport": "le"`) are set aside.

## Tests

`airtap/hardware/tests` runs offline against fake sockets, a scripted BlueZ and phone, fake USB files and synthetic frames. Passing tests show the program logic. They do not show that a given iPhone, iOS version or cable works: try a change on real hardware, and say what you tried in the pull request.
