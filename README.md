# AirTap

[![CI](https://github.com/santasailab/airtap/actions/workflows/ci.yml/badge.svg)](https://github.com/santasailab/airtap/actions/workflows/ci.yml)

AirTap lets an AI app use your iPhone through a Raspberry Pi 5. The Pi sees the screen over USB and taps and types over Bluetooth. Ask your AI to move a meeting, for example, and it can open Calendar, change the time and check the result.

## Get started

[Download AirTap OS for Raspberry Pi 5 (US)](https://github.com/santasailab/airtap/releases/tag/2026.12.0) · [Setup guide](firmware/README.md) · [Update an existing Pi](firmware/README.md#update-an-existing-pi)

One image supports two setups. Use a 32 GB or larger microSD card. Flashing erases the card. Switching setups later requires a fresh flash and pairing again. **(US)** means the image sets the Wi-Fi country to the United States. There is no image for other regions yet.

- **Local control** — [Set Wi-Fi in Imager](firmware/README.md#flash-for-browser-setup) or connect Ethernet. Open [airtap.local](http://airtap.local) on your network and [connect your AI app](docs/connect-your-ai.md). No AirTap account needed. Keep setup and MCP links private.
- **AirTap Connect** — Skip Imager customization. Open the [AirTap iPhone app](https://airtap.com/download), sign in or create an account, then choose **Add an AirTap**. You get the same service and automatic updates as a charger bought from AirTap. AirTap runs this service. Its [privacy policy](https://airtap.com/privacy) and [terms](https://airtap.com/terms) apply.

Already running a compatible Raspberry Pi OS? [Install from source](docs/install.md#1-prepare-your-pi) for local control without erasing your card.

## Updates

- **AirTap Connect** updates itself. The Pi downloads the signed build approved for it and installs it while the iPhone is unplugged. The app tells you when.
- **Local control on the image** does not check for updates. Watch this repository's releases and [install the signed firmware yourself](firmware/README.md#update-an-existing-pi).
- **Source installs** update with `git pull` and `sudo ./install.sh`. See [Update](docs/install.md#update).

None of these update Raspberry Pi OS. Read about [operating system updates](firmware/README.md#operating-system-updates), [what is on the card](firmware/README.md#what-is-on-the-card) and [how a fix reaches a charger](firmware/README.md#how-a-fix-reaches-a-charger), including the internal and beta steps.

## Learn more

[How it works](docs/how-it-works.md) · [Remote access](docs/remote-access.md) · [Troubleshooting](docs/troubleshooting.md) · [Threat model](THREAT_MODEL.md)

See [Contributing](CONTRIBUTING.md) for development and testing, and [Pi firmware](firmware/README.md#where-a-change-belongs) for how a change reaches chargers. [Report security issues privately](SECURITY.md) to [aman@santasailab.com](mailto:aman@santasailab.com).

## License

[Apache License 2.0](LICENSE). The USB capture build uses [quicktime_video_hack](https://github.com/danielpaulus/quicktime_video_hack) (MIT) and a patched [usbmuxd](https://github.com/libimobiledevice/usbmuxd) (GPL), which are downloaded and built when the image is made, or on your Pi when you install it yourself. The two patch files in `airtap/hardware/ios_agent/usb/` are offered under the licence of the project each one changes: MIT for quicktime_video_hack, GPL-2.0-only or GPL-3.0-only for usbmuxd.

AirTap is an independent project. It is not affiliated with, sponsored by or endorsed by Apple Inc. or Raspberry Pi Ltd. iPhone and iOS are trademarks of Apple Inc. Raspberry Pi is a trademark of Raspberry Pi Ltd.
