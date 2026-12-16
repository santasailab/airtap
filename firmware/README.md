# One Pi 5 image, two ways to set up a phone

[AirTap 2026.12.0](https://github.com/santasailab/airtap/releases/tag/2026.12.0) includes build 201 for a US Raspberry Pi 5. Use a 32 GB or larger microSD card. **US** means the image sets the Wi-Fi country to the United States on first boot, which decides the channels the radio may use. There is no image for other regions yet.

**Both setups use the same 828 MB image.** The small Imager file tells Raspberry Pi Imager where to download that image, how to verify it and how to apply your Wi-Fi settings. Choose one method below.

| What you want to do | What to download |
| --- | --- |
| Set Wi-Fi for local control | Open [the Imager file](https://github.com/santasailab/airtap/releases/download/2026.12.0/airtap_rpi5.rpi-imager-manifest) in Raspberry Pi Imager. It downloads and verifies the image. |
| Set up with the app or use Ethernet | Choose **Use custom** in Imager and select [the compressed image (828 MB)](https://github.com/santasailab/airtap/releases/download/2026.12.0/airtap_rpi5-2026.12.0.img.xz). Skip OS customization. |
| Update an existing local image | [Install the signed firmware (5.7 MB)](#update-an-existing-pi). Keep your settings and pairing. |
| Keep an existing Raspberry Pi OS installation | [Install from source](../docs/install.md#1-prepare-your-pi) for local control. |

For **AirTap Connect**, boot the new card with your phone unplugged. In the iPhone app, sign in or create an account and select **Add an AirTap**. The app guides you through Wi-Fi, updates and pairing.

You can flash this image at home and use the same AirTap Connect service as a
charger bought from AirTap. The Pi creates its own identity on first boot and
waits for you to choose how to set it up.

> [!IMPORTANT]
> **Choose one setup.** Switching between local use and AirTap Connect requires
> flashing the image again and pairing your iPhone again. Flashing erases the
> card. Use a spare card if you want to keep your current setup.

## Flash for browser setup

With **Local control**, the Pi runs the server that connects your AI app
to your iPhone using the Model Context Protocol (MCP). You can skip the
AirTap account and app. The private AirTap Connect backend is separate
and isn't included in this repository.

For **Wi-Fi**, use the manifest supplied with your browser-enabled image.
It tells [Raspberry Pi Imager](https://www.raspberrypi.com/software/) how to
apply your settings. Choosing the bare `.img.xz` under **Use custom** skips
that step, so the Pi won't know which Wi-Fi network to join.

1. Open the matching `.rpi-imager-manifest` file in Imager. You can also
   select it under **App Options › Content Repository › Use custom file**.
2. Choose **Raspberry Pi 5**, **AirTap** and the microSD card you want to erase.
3. Continue through **Customisation**. Set your location and, if prompted,
   create a username and password for the Pi. These are local login details.
4. Enter your home Wi-Fi name and password. Leave **SSH** off unless you
   want terminal access. Write the card and wait for verification to finish.

For **Ethernet**, you can write the `.img.xz` directly, skip customisation
and plug the Pi into your router before first boot. If you already wrote
the image without Wi-Fi, connecting Ethernet saves you another flash.

## Start in a browser

1. Insert the card and power on the Pi 5. Allow a few minutes. On a device
   on the same trusted home network, open **[http://airtap.local](http://airtap.local)**.
   If that name is taken or does not resolve, open the Pi's IPv4 address from
   your router, for example `http://192.168.1.42`. Look for `airtap-charger-xxxx`.
2. Choose **Local control** to use your own AI app without an AirTap account.
   Connect one unlocked iPhone over USB, accept **Trust**, and enter the last
   six characters of its serial number from **Settings › General › About**.
   The Pi checks them against the phone on its cable. Keep these characters
   private. Select **Open phone setup** and bookmark that private page.
   Follow the [pairing steps](../docs/install.md#3-set-up-your-iphone) and
   calibrate the pointer. Under **Connect your AI**, copy the private MCP
   address into [your AI app](../docs/connect-your-ai.md). Anyone with the
   setup or MCP link can use the phone. Keep both links private.
3. Or choose **AirTap Connect**. Sign in or create an account in the AirTap
   iPhone app, select **Add an AirTap** and follow the Bluetooth and Wi-Fi
   prompts. Opening the instructions leaves the decision open until the app
   authorizes setup. You can also start in the app immediately after flashing,
   even without Ethernet or Wi-Fi settings. Connect enables automatic signed
   updates and leaves local control off.

The welcome page closes after the app authorizes setup or the local phone
is bound. The local setup page continues at its private address. Use only
a trusted network because local HTTP is unencrypted. If you enabled SSH,
`sudo airtap local` still selects local control and `sudo airtap link`
prints the private addresses. The earlier universal preview requires this
terminal path for local control.

The choice persists on that installation. An outage, reboot or update cannot
select a different controller. Until you choose, the Pi keeps hosted access,
local phone control and automatic downloads off.
A unit with the earlier hosted private connector retains its own protocol.

## Update an existing Pi

**AirTap Connect** checks for approved firmware automatically. **Source installations** use [the source update instructions](../docs/install.md#update).

For **local control on a signed image**, use the command in the [release notes](https://github.com/santasailab/airtap/releases). Use all three files from one version. You can skip the full image. If you are already on build 201, there is nothing to install for this release.

To install build 201 on an older compatible local image, finish active sessions and unplug the iPhone. Run this in a terminal on the Pi or over SSH.

```sh
(
  set -eu
  version=2026.12.0
  base="https://github.com/santasailab/airtap/releases/download/$version"
  dir=$(mktemp -d)
  for file in firmware.tar.gz manifest.json manifest.sig; do
    curl -fLsS --proto '=https' --retry 2 "$base/$file" -o "$dir/$file"
  done
  printf 'Saved update in %s\n' "$dir"
  sudo airtap update "$dir"
)
```

The updater verifies the signature, file hashes and version before installing. If the capture update is pending, keep the phone unplugged and repeat the command. Never run the source installer on a signed image.

### Which build is installed

On a signed image, run this on the Pi. Build 201 prints `"sequence":201`.

```sh
sudo grep -o '"sequence":[0-9]*' /opt/supercharger/current/manifest.json
```

The setup page's footer shows the version on a source install. On build 201 it shows `dev`, so use the command. With AirTap Connect and no terminal, the app says whether the charger is up to date.

### Hear about a new version

A Pi in local control does not check for updates and sends nothing to AirTap to ask. On this repository, choose **Watch › Custom › Releases**, or follow the [releases feed](https://github.com/santasailab/airtap/releases.atom). Each release's notes say what changed and give the update command. AirTap Connect needs no watching. The app says when an update is waiting for you to unplug the iPhone.

### Operating system updates

An AirTap update replaces AirTap's own files and leaves Raspberry Pi OS alone. The image does not install operating system security updates by itself. If you created a login in Imager, run `sudo apt-get update && sudo apt-get upgrade` on the Pi from time to time. The [threat model](../THREAT_MODEL.md#assumptions) assumes you do. Without a login, as on a card set up from the app with customization skipped, operating system fixes arrive only with a new image. Flashing it erases the card, so you pair again.

## Check a download

Download `SHA256SUMS` and `SHA256SUMS.sig` from the same release as your files. From the downloads directory on Linux, verify the checksums with OpenSSL 3 and the public key in a trusted AirTap checkout. Replace `~/airtap` with your checkout path.

```sh
openssl pkeyutl -verify -rawin -pubin -inkey ~/airtap/firmware/trusted-public.pem -in SHA256SUMS -sigfile SHA256SUMS.sig &&
  sha256sum --check --ignore-missing SHA256SUMS
```

On a Mac, the built-in `openssl` is LibreSSL and cannot run this check. Install OpenSSL 3 with [Homebrew](https://brew.sh) (`brew install openssl@3`) and use it by its full path.

```sh
"$(brew --prefix openssl@3)/bin/openssl" pkeyutl -verify -rawin -pubin -inkey ~/airtap/firmware/trusted-public.pem -in SHA256SUMS -sigfile SHA256SUMS.sig &&
  shasum -a 256 --check --ignore-missing SHA256SUMS
```

Raspberry Pi Imager checks the image against the SHA-256 in the Imager file. It does not check the signature. The commands above do.

## What is on the card

The image is 64-bit Raspberry Pi OS Lite (Debian 13) with AirTap installed. AirTap on the card comes from two places.

- **This repository.** In build 201, 77 of the 98 files in the signed firmware are this repository at the release's commit, laid out by `firmware/export.py`. To check, run `git checkout 2026.12.0 && python3 firmware/export.py /tmp/airtap-export` and compare the hashes it prints with the same paths in `manifest.json`.
- **The private release repository.** The other 21 files and the first-boot scripts install, start and update the firmware: the updater, its launcher and service files, first-boot setup, the AirTap Connect enrollment settings, and a prebuilt copy of the USB capture program so the Pi need not compile it. You can read them on the card. They are not published here, so the image cannot be rebuilt from this repository alone.

To run only code you can build from this repository, [install from source](../docs/install.md#1-prepare-your-pi).

## Where a change belongs

Edit the drivers and common phone controls in `airtap/`. The Pi-side hosted
client lives in `firmware/connected/`. It validates permissions and connects
to the server. The hosted server, account database and release signing keys
are outside this repository. The legacy connector and the local connector
have different authorization and tool contracts.

`python3 firmware/export.py /tmp/airtap-export` renders the files under the
paths that installed launchers recognize and prints their SHA-256 hashes.
The mapper preserves the service names, phone binding and storage paths on
existing chargers. It embeds the setup page in a Python module because
installed verifiers refuse arbitrary new file types. The private release
repository imports an exact reviewed commit and checks for changes to this
snapshot before signing it. The welcome page on port 80 reuses the signed
phone setup page’s `setup-styles` and `setup-logo`. Keep both IDs when editing
`airtap/charger/setup_page.html`. The exporter includes only the stylesheet and
embedded icon in the first-boot template. Python dependency pins for official cards must
match the prebuilt environment. Source installs can upgrade separately.

## How a fix reaches a charger

For example, suppose you fix Bluetooth pairing. Submit the change and its
tests here. Merging makes the fix available in the source tree. It does
not start an update on anyone's Pi.

A maintainer imports the reviewed commit into the private release repository
in a separate pull request. That repository checks the exported files and
signs one build. Maintainers test it on their own hardware first. The same
build is then approved for beta testers and, after that, for everyone else.
Each approval is a reviewed change made by a maintainer. There is no fixed
waiting period between them, and the beta step adds real-world use only
when testers are enrolled.

Beta testers are AirTap Connect owners who agreed to receive builds early.
Maintainers add their chargers by hand. There is no sign-up in the app yet.
A release published here is a build already approved for everyone, so local
owners never receive a beta build.

Connected chargers check for their approved version automatically. The
updater refuses a build older than the newest it has installed, and it
tries to restore the previous verified build when an install fails. Local
owners on the universal image install a signed update themselves.

A change to first boot or the operating system also needs a new image.
The factory and people flashing at home receive the same verified file.

## Preparing a release

Build and verify a generic US Pi 5 image with the official signing workflow
and factory tools. The release must have an approved factory record with
`image.universal`, `image.appEnrollment`, `source.airTapRevision`, the runtime
version and sequence, and both image hashes. Check out that exact AirTap
revision on a clean tree with the intended new VERSION. Run

```sh
python3 installer/prepare_release.py /path/to/factory-image.json /path/to/selected.img.xz /path/to/signed-bundle /path/to/new-output
```

This verifies the signature against the public release key, matches the
exported code to the runtime and checks the selected image before copying
the original bytes. Then sign the checksums with the release key, where
that key is kept:

```sh
openssl pkeyutl -sign -rawin -inkey /path/to/release-key.pem -in SHA256SUMS -out SHA256SUMS.sig
```

The source installer checks `SHA256SUMS.sig` against
`firmware/trusted-public.pem`. A signed image uses `sudo airtap update DIR`
and checks the signature on the runtime manifest.

Stage the output files and `SHA256SUMS.sig` on a draft release. Check out the
approved AirTap revision. Set the variables below from the independent
approval record. Use the full revision, compressed and uncompressed SHA-256,
signed runtime release ID and numeric sequence. With a maintainer account
that can read drafts, download and verify the staged files before publishing.

```sh
(
  set -eu
  dir=$(mktemp -d)
  gh release download "$version" --repo santasailab/airtap --dir "$dir"
  python3 -m installer.verify_release "$dir" "$version" "$revision" \
    "$compressed" "$raw" "$release" "$sequence"
)
```

The verifier checks the asset list, source archive, both signatures, exported
runtime files, Imager metadata and both image hashes. Keep the full factory
record, unit data and signing credentials out of release assets and workflow
inputs. Publish only the verified files from the approved revision.

Run **Verify prepared image** again on the published tag with the same values.
The workflow has read-only access and cannot download drafts. Check the
download links without signing in. The factory, website and Imager must use
the same compressed SHA-256.
