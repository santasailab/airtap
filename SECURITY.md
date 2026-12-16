# Security policy

AirTap controls a phone, so we take security reports seriously.

## Reporting a vulnerability

Email [aman@santasailab.com](mailto:aman@santasailab.com) privately with the subject **AirTap security report**. If GitHub shows **Security › Report a vulnerability**, you can use that private channel instead. Keep security reports out of public issues, discussions and pull requests.

Never include a live setup or MCP link, phone data, passcodes or credentials. Use a test device and replace personal details with placeholders. If a private link was exposed, [revoke it immediately](docs/install.md#change-the-mcp-address).

Please include:

- what an attacker can do, and from where (your network, the internet, physical access)
- the steps to reproduce it
- your setup type, [AirTap or app version](docs/troubleshooting.md#reporting-a-problem) and iOS version, with identifiers and secrets removed

## What to expect

- We aim to reply within 7 days.
- We ask you to wait 90 days, or until a fix is released, before you disclose it publicly.
- We credit you in the release notes unless you ask us not to. There is no bug bounty.

## Scope

During the source preview, report issues against the current main branch and include the commit from `git rev-parse --short HEAD`. For installed images include the firmware version if available. Read the [threat model](THREAT_MODEL.md) first: it says what AirTap protects against and what it does not. These are usually out of scope:

- Someone who has the MCP address using the phone. The address is the password.
- Attacks that need root on the Pi, or physical access to the Pi or to an unlocked iPhone.
- What an AI app chooses to do with the access you gave it, including being misled by text on the phone's screen.
- Reports from automated scanners with no demonstrated impact.
