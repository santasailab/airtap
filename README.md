# AirTap

[![CI](https://github.com/santasailab/airtap/actions/workflows/ci.yml/badge.svg)](https://github.com/santasailab/airtap/actions/workflows/ci.yml)

AirTap lets an AI app use your iPhone through a Raspberry Pi 5. The Pi sees the screen over USB and taps and types over Bluetooth. Ask your AI to move a meeting, for example, and it can open Calendar, change the time and check the result.

## Get started

- **Local control · source preview** — [Install from source on a Pi 5](docs/install.md#1-prepare-your-pi) with 64-bit Raspberry Pi OS Lite (Debian 13). No reflash is needed on a compatible Pi. It runs your own Model Context Protocol (MCP) server. [Connect Codex, Claude, Gemini, Cursor, VS Code or another MCP app](docs/connect-your-ai.md) without an AirTap account. Keep the setup and MCP links private. Anyone with either link can use your phone.
- **AirTap Connect** — [Flash the official image](https://airtap.com/raspberry-pi), sign in or create an account in the AirTap iPhone app and pair your phone. Your own Pi gets the same hosted service and automatic updates as a charger bought from AirTap.

> [!IMPORTANT]
> The universal Pi 5 image is in development. If you have the browser-enabled image, [set up Wi-Fi in Imager](firmware/README.md#flash-for-browser-setup) or connect Ethernet, then open [http://airtap.local](http://airtap.local) to choose local control or Connect. Switching later requires reflashing and pairing your phone again. Flashing erases the card.

## Learn more

[How it works](docs/how-it-works.md) · [Remote access](docs/remote-access.md) · [Troubleshooting](docs/troubleshooting.md) · [Threat model](THREAT_MODEL.md)

See [Contributing](CONTRIBUTING.md) for development and testing, and [Pi firmware](firmware/README.md#where-a-change-belongs) for how a change reaches chargers. [Report security issues privately](SECURITY.md) to [aman@santasailab.com](mailto:aman@santasailab.com).

## License

[Apache License 2.0](LICENSE). The USB capture build uses [quicktime_video_hack](https://github.com/danielpaulus/quicktime_video_hack) (MIT) and a patched [usbmuxd](https://github.com/libimobiledevice/usbmuxd) (GPL), which are downloaded and built when the image is made, or on your Pi when you install it yourself. The two patch files in `airtap/hardware/ios_agent/usb/` are offered under the licence of the project each one changes: MIT for quicktime_video_hack, GPL-2.0-only or GPL-3.0-only for usbmuxd.

AirTap is an independent project. It is not affiliated with, sponsored by or endorsed by Apple Inc. or Raspberry Pi Ltd. iPhone and iOS are trademarks of Apple Inc. Raspberry Pi is a trademark of Raspberry Pi Ltd.
