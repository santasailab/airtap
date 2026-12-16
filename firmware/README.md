# One Pi 5 image, two ways to set up a phone

This guide is for testers with a matching universal image and Imager manifest.
The image is still in development. For account-free setup today, [install from
source](../docs/install.md#1-prepare-your-pi). For the existing app setup, use
[AirTap Connect](https://airtap.com/raspberry-pi).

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
   If you received both files together, keep the manifest and image in
   the same folder.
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

For a **local universal card**, download `manifest.json`, `manifest.sig` and
`firmware.tar.gz` from one approved release into a directory on the Pi.
Unplug the phone and run `sudo airtap update /path/to/directory`. The installed
verifier checks the signature, payload and increasing version. Repeat the
command if the native capture update is still pending. For source installs, follow the
[clone update steps](../docs/install.md#update). Do not install a source checkout
on top of the signed image.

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
signs one build. Internal chargers try it first. After hardware testing,
maintainers approve the same build for beta testers, then for everyone else.
Connected chargers check for their approved version automatically. Local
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

`sudo airtap update` installs a release only when `SHA256SUMS.sig` matches
the public key the Pi already holds (`firmware/trusted-public.pem`). Stage
the output files and `SHA256SUMS.sig` on a new draft release for that
version. Run **Verify prepared image** on a ref at the exact release revision.
Supply the version, AirTap revision, compressed and uncompressed image hashes,
signed runtime release and sequence directly from the independent approval
record. The workflow compares the draft file list, source archive, both signatures,
exported runtime files, Imager metadata and both image hashes. Verify these
inputs against the approval before publishing. Keep the full factory record,
unit data and signing credentials out of the draft and workflow inputs.
The factory, website and Imager must use the same compressed SHA-256.
