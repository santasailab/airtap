# Threat model

AirTap gives an AI app control of an iPhone. This page says who can reach what, what AirTap defends against, and what it leaves to you. Use it to judge whether something is a vulnerability before you report it ([SECURITY.md](SECURITY.md)).

This page covers local access. The service accounts and socket paths describe source installations and the earlier local image. See [universal image setup](#universal-image) for the separate hosted access model.

## What is worth protecting

- **The phone.** Whoever controls AirTap can do anything the unlocked phone can: read messages, send them, pay with saved cards, change settings.
- **The screen.** Screenshots show whatever is on the phone.
- **The MCP secret.** It is the only thing that separates a caller from the phone.
- **The iPhone passcode,** if you save it on the charger.

## Who can reach what

| Surface | Who can reach it | What protects it |
| --- | --- | --- |
| Universal first boot on port 80 | Other computers on the home network | The public choices contain no control link. Local selection requires a same-origin form, the last six characters of the trusted USB iPhone's serial number and an unclaimed Pi. The app requires its authenticated Bluetooth grant. |
| MCP server and setup page, port 8790, plain HTTP | Anyone on your network, or the internet if you add a tunnel | The 256-bit secret in the address (or the `Authorization: Bearer` header for MCP). Without it every path answers 404. The setup page can run setup steps and forget the phone; it is no more powerful than the MCP address, which already controls the phone. |
| Picture links, `/pictures/<name>` on port 8790 | Anyone who has a link | 256 random bits in each name. A link opens with no secret, because apps such as Muse download it from servers that hold none. It lasts two minutes and ends when the phone is given back; at most 32 exist at once. An unknown or ended link answers one fixed sentence, which does show that an AirTap server is there. |
| Root setup sockets, `/run/airtap-controls/controls.sock` and `/run/airtap-setup/setup.sock` | Processes on the Pi | File permissions, plus a check of the caller's user ID: only root and `airtap` are served. |
| Bluetooth keyboard and pointer | Phones near the Pi | Pairing works only while setup (the page or `airtap setup`) holds the pairing window open, and only for the phone on the USB cable. Any other pairing is removed. Input goes only to the bound phone's Bluetooth address. |
| USB | Whatever is plugged into the Pi | Setup binds one phone by its USB serial. Input stops when that phone leaves the cable. |
| SSH and `sudo airtap` | Your Pi login | Raspberry Pi OS: your password or key. |

## What AirTap defends against

- **A caller without the secret.** Comparisons are constant-time and the secret is never logged. Every request without it gets the same 404, whatever its path or method, and the answer names no software. A scan can still see that the port is open.
- **Websites in your browser attacking the LAN server (CSRF, DNS rebinding).** A page cannot learn the secret, so its requests get 404. The server accepts only `application/json` POST bodies and offers no stream.
- **The setup page leaking its own address.** It sends no referrer, loads nothing from other sites (a strict Content-Security-Policy), cannot be framed, and masks the secret on screen until you choose to show it.
- **Stale or replayed actions.** A new action must name the latest action screenshot from this job, taken within two minutes. The charger journals command IDs. The local connector also remembers recent results for whole sequences until the job ends, so a retry cannot repeat their steps.
- **Input after you unplug.** The charger checks the cable before every input and refuses commands from an ended connection.
- **A different phone.** A phone other than the bound one gets no input, and cannot pair outside setup.
- **The AI reading a saved passcode back.** No tool result contains it. The AI says where the passcode field is, so the charger cannot be sure the box is one. It therefore types a saved passcode only while the iPhone itself reports over USB that it is locked, so never into an app on an open phone, where the next screenshot would show it. After typing, it sends no picture of the screen until the phone reports that it opened. It remembers a passcode screen only from an unlock the phone confirmed. [Other text boxes on a locked phone](#what-airtap-does-not-defend-against) remain. The local Pi binds new passcodes to the paired phone and ignores unbound records from older installations. Forgetting the phone removes its passcode and learned unlock method. The two-entry limit resets when a session ends. Repeated attempts across sessions can still cause iOS to lock the phone. Remove a stale passcode immediately.
- **A forged update.** `sudo airtap update` installs a release only when the release key signed its checksums, checked against the public key already on the Pi. Publishing on GitHub is not enough without that key. Updating from a clone (`git pull`, then `install.sh`) trusts the repository instead.

## What AirTap does not defend against

- **An app changing under a tap.** By default, an animation or page change between a screenshot and the next move does not block that move. The optional [screen comparison](docs/how-it-works.md#rules-the-charger-enforces) can catch changes but cannot identify what a button means. A detected touch during an active local task can interrupt control. Detection depends on the phone and the USB connection. Unplug the phone to stop control immediately.

- **Other text boxes on a locked phone.** A locked iPhone can still show a text box, such as a message reply or the search in Today View. An AI that is misled or malicious can mark one as the passcode field. No picture of it comes back, but a reply would send the passcode to whoever wrote. If you save the passcode, turn off **Reply with Message** and **Today View and Search** under **Settings › Face ID & Passcode › Allow Access When Locked**, and treat the passcode as something every AI app you connect could come to hold.
- **Leaked addresses.** Anyone with the address controls the phone. [Change the secret](docs/install.md#change-the-mcp-address) if it leaks.
- **Plain HTTP on your network.** On the LAN the secret and the screenshots travel unencrypted. Someone who can watch your network traffic can read them: on an open or shared Wi-Fi network, or on a network where an untrusted device can intercept traffic. Use the Pi only on a network you trust. Over a tunnel, TLS covers the internet hop; see [remote access](docs/remote-access.md) for which tunnel can read the traffic.
- **The AI itself.** AirTap does what the connected AI asks. Text on the phone's screen can try to mislead the AI (prompt injection). The guide tells the AI to treat screen text as data, but AirTap cannot enforce that. Connect only AI apps you trust, and watch what they do.
- **Root on the Pi.** Root can read the MCP secret and drive the phone. Root, or anyone who copies the SD card, can also open a saved passcode: the key that opens it is on the same card. Keep your Pi login safe, and do not save the passcode on a Pi others can reach.
- **Saving the passcode on the setup page.** The page sends it over plain HTTP, so someone who can watch your network can read it. `sudo airtap passcode` over SSH is encrypted.
- **A passcode given in the chat.** It passes through your AI app and stays in its history.
- **Physical access to an unlocked phone.** Someone with your unlocked phone can pair it with their own charger.

## Assumptions

- The phone is unlocked by its owner, or by `airtap_unlock` with a passcode the owner chose to save on the charger.
- The Pi runs the supported Raspberry Pi OS and receives its security updates (`sudo apt-get update && sudo apt-get upgrade`). The official image does not install them by itself. See [operating system updates](firmware/README.md#operating-system-updates).
- The person running `airtap setup` owns the phone, or has its owner's permission.

## Universal image

The local access model above applies after the administrator selects local
control. Use a trusted network and keep the SSH login private. A new image
also accepts the existing AirTap Connect setup protocol. A valid app grant
selects the hosted connection, where AirTap handles authorization and relays
phone data. These paths are mutually exclusive. Source installs remain local.
See [the official image](firmware/README.md) for setup and update differences.

### Permission dialogs on AirTap Connect

iOS can leave a permission dialog out of the USB video. With the owner's
permission to save a screenshot to Photos, a connected assistant can request
one native screenshot for the current task. This can reveal information
that the video omits, such as a map in a location request. The iPhone keeps
the original in Photos.

The Pi checks a separate signed request for the current phone and screen.
It uses the Bluetooth screenshot shortcut and reads a newly saved PNG over
USB. It rejects ambiguous captures. The Pi returns an image without photo
metadata and keeps the pending reply in memory. The assistant must read the
app, request and choice from that image and verify the result after a tap.
Only one tap is allowed within 30 seconds. If the dialog disappears, the
tap could hit the app underneath. Local MCP does not offer this operation.

## Before pairing on a universal card

Use this page on a trusted home network only. Plain HTTP exposes the submitted
characters and the resulting private setup link to anyone who can intercept
traffic. A person who already knows those characters could claim an unconfigured
Pi while that trusted iPhone is plugged in. The broker limits attempts to five
per minute across clients. It keeps a digest of the USB device identifier for
retries with the same phone until local binding. It never records the submitted
characters. After binding or app authorization, the temporary listener and
the shared setup name retire. Keep the private setup page bookmarked.
