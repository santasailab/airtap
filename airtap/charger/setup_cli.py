"""`airtap setup`, `airtap status`, `airtap link` and `airtap forget`: the charger from the Pi's terminal.

`airtap update` is installer/update.py, which needs only the system Python.

The setup page (setup_page.py) does the same in a browser; `airtap link` prints its address. This is for people
who prefer the terminal, or whose browser cannot reach the Pi.

Setup is three steps the person does on the iPhone while this waits and checks:

1. Plug the iPhone into the Pi, unlock it and tap Trust.
2. Pair it with the charger in Settings › Bluetooth.
3. Turn on AssistiveTouch and keep the phone still while the charger measures its pointer.

Then it prints the MCP address to give an AI. The work itself is phone_setup.PhoneSetup, the same code the
AirTap app drives over Bluetooth; this file only asks it in order and says what it answered in plain words.
"""
import argparse
import getpass
import http.client
import os
import re
import stat
import time
from pathlib import Path
import socket
import subprocess
import sys
import threading

PORT = 8790
CONFIG = Path("/etc/airtap")
STATE_DIR = Path("/var/lib/airtap")
DOCS = "https://github.com/santasailab/airtap/blob/main/docs"

# What each of PhoneSetup's instruction codes asks the person to do.
SAY = {
    "connect_unlock_and_trust_usb": "Plug the iPhone into the Pi with a USB data cable, unlock it, and tap Trust "
                                    "if it asks whether to trust this computer.",
    "unlock_phone_and_accept_usb_trust": "Unlock the iPhone and tap Trust when it asks whether to trust this "
                                         "computer. If it never asks, unplug the cable and plug it in again.",
    "unlock_accept_usb_trust_or_phone_unsupported": "The charger could not read the iPhone's Bluetooth address. "
                                                    "Unlock it, tap Trust, and try again.",
    "connect_only_your_iphone_over_usb": "Plug in exactly one iPhone. Unplug any other Apple device from the Pi.",
    "reconnect_original_phone": "Plug in the iPhone that was set up on this charger.",
    "reconnect_same_phone_and_retry": "The phone on the cable changed. Plug the same iPhone in again and retry.",
    "pair_phone_in_bluetooth_settings": "The iPhone is not paired. Open Settings › Bluetooth on it and tap {name}.",
    "select_charger_in_bluetooth_settings_and_retry": "Nothing paired in time. Open Settings › Bluetooth on the "
                                                      "iPhone, tap {name} under Other Devices, then tap Pair.",
    "forget_charger_in_iphone_bluetooth_settings_and_retry": "The iPhone still holds an old pairing. In Settings › "
                                                             "Bluetooth tap the (i) next to {name}, tap Forget "
                                                             "This Device, then retry.",
    "check_phone_screen_connection": "The charger gets no picture from the iPhone. Unlock it, unplug the cable, "
                                     "plug it in again and retry.",
    "wait_for_charger_controls": "The charger's keyboard service is still starting. Wait a few seconds and retry.",
    "wait_for_live_phone_screen": "Waiting for the iPhone's screen. Keep it unlocked and retry.",
    "phone_did_not_wake": "The iPhone did not wake. Unlock it and retry.",
    "enable_assistive_touch_keep_screen_still_and_complete": "Turn on AssistiveTouch (Settings › Accessibility › "
                                                             "Touch › AssistiveTouch).",
    "enable_assistive_touch_keep_screen_still_and_retry": "Calibration failed. Check that AssistiveTouch is on, "
                                                          "go to the Home Screen, keep the phone unlocked and "
                                                          "still, and retry.",
    "keep_phone_unlocked_still_and_retry": "Calibration took too long. Keep the phone unlocked, on the Home Screen "
                                           "and still, and retry.",
    "finish_phone_connection_setup": "Phone setup is not finished. Run `sudo airtap setup`.",
    "retry_charger_setup": "That step did not finish. Retry; if it keeps failing, see the troubleshooting guide.",
    "reconnect_and_authorize_setup": "The step ran out of time. Retry.",
    "contact_charger_support": "The charger's installation looks incomplete. Run the installer again "
                               "(docs/install.md).",
    "setup_stopped": "Stopped. Start again when you are ready.",
    "phone_connection_ready": "The iPhone is connected.",
    "phone_setup_complete": "The iPhone is set up.",
}


def say(code, name="the charger"):
    return SAY.get(code, "Setup stopped ({}).".format(code)).format(name='"{}"'.format(name))


def hardware_settings():
    from .phone_setup import settings
    try:
        return settings(CONFIG / "hardware.env")
    except Exception:  # noqa: BLE001 - not installed yet: the steps say so themselves
        return {}


def charger_name():
    from airtap.hardware.ios_agent.paths import bluetooth_name, device_id
    return bluetooth_name(hardware_settings().get("IOS_AGENT_BLUETOOTH_NAME"), device_id())


def addresses(secret, port=8790, hostname=None, run=None, kind="mcp"):
    """This charger's addresses on the network for the MCP server (kind "mcp") or the setup page ("setup"): by
    name first, then by each IPv4 address."""
    hostname = hostname or socket.gethostname()
    found = ["http://{}.local:{}/{}/{}".format(hostname, port, kind, secret)]
    try:
        listed = (run or subprocess.run)(["hostname", "-I"], capture_output=True, text=True, timeout=5).stdout.split()
    except (OSError, subprocess.SubprocessError):
        listed = []
    found += ["http://{}:{}/{}/{}".format(ip, port, kind, secret) for ip in listed if ip.count(".") == 3]
    return found


def read_secret(state_dir=None):
    try:
        return (Path(state_dir or STATE_DIR) / "private-mcp-secret").read_text().strip()
    except FileNotFoundError:
        return None


def link_status(kind, secret):
    """Probe only the Pi's own listener. No proxies, redirects, shell arguments or phone input."""
    client = http.client.HTTPConnection("127.0.0.1", PORT, timeout=2)
    try:
        client.request("GET", "/" + kind + "/" + secret)
        response = client.getresponse()
        response.read()
        return response.status
    finally:
        client.close()


def link_ready(secret):
    try:
        # MCP accepts only POST. GET on a recognized path returns Method Not Allowed.
        return bool(secret and re.fullmatch(r"[A-Za-z0-9_-]{43,}", secret)
                    and link_status("setup", secret) == 200 and link_status("mcp", secret) == 405)
    except (OSError, http.client.HTTPException):
        return False


def rotate_link():
    old = read_secret()
    service = "airtap.service"
    try:
        subprocess.run(["systemctl", "stop", service], check=True, timeout=45)
        (STATE_DIR / "private-mcp-secret").unlink(missing_ok=True)
        subprocess.run(["systemctl", "start", service], check=True, timeout=45)
    except (OSError, subprocess.SubprocessError) as error:
        raise RuntimeError(f"Link rotation did not finish. Check {service} before reconnecting.") from error
    for _ in range(30):
        new = read_secret()
        if new != old and link_ready(new):
            if old and re.fullmatch(r"[A-Za-z0-9_-]{43,}", old):
                if any(link_status(kind, old) != 404 for kind in ("setup", "mcp")):
                    raise RuntimeError("Could not verify that the old addresses stopped working.")
            return print_link(secret=new)
        time.sleep(1)
    raise RuntimeError(f"New links unavailable. Check {service} before reconnecting.")


def print_link(out=print, *, secret=None):
    secret = secret or read_secret()
    if not secret:
        out("The MCP server has not started yet: check `systemctl status airtap`.")
        return 1
    page, *page_others = addresses(secret, kind="setup")
    out("")
    out("Set up and manage this charger in your browser:")
    out("")
    out("    " + page)
    for other in page_others:
        out("    " + other + "   (if .local names do not work on your computer)")
    first, *others = addresses(secret)
    out("")
    out("Your AirTap MCP address (keep it private: anyone with it can use your phone):")
    out("")
    out("    " + first)
    for other in others:
        out("    " + other + "   (if .local names do not work on your computer)")
    out("")
    out("Connect Codex, Claude, Gemini, Cursor or VS Code on the setup page.")
    out("Keep the addresses out of shell history, shared files and chat.")
    out("Client instructions: " + DOCS + "/connect-your-ai.md")
    out("From anywhere:   put it behind your own HTTPS tunnel; see " + DOCS + "/remote-access.md")
    return 0


def require_root():
    if os.geteuid() != 0:
        raise SystemExit("Run it as root: sudo airtap " + " ".join(sys.argv[1:]))


def wait_for_enter(prompt, ask=input):
    try:
        ask(prompt)
    except EOFError:
        raise SystemExit(1) from None


def step(work, name, out=print, ask=input):
    """Run one PhoneSetup step until it succeeds or the person stops. Returns its result."""
    from .phone_setup import PhoneSetupError
    while True:
        try:
            return work()
        except PhoneSetupError as error:
            out("")
            out("  " + say(error.instruction, name))
            wait_for_enter("  Press Enter to try again, or Ctrl-C to stop. ", ask)


def setup(out=print, ask=input, phone=None):
    from .phone_setup import PAIRING_OPEN, PhoneSetup
    name = charger_name()
    said_pairing = threading.Event()

    def pairing_changed(state):
        if state == PAIRING_OPEN and not said_pairing.is_set():
            said_pairing.set()
            out("")
            out("Step 2 of 3: On the iPhone open Settings › Bluetooth and tap \"{}\" under Other Devices,"
                " then tap Pair. Waiting up to 3 minutes...".format(name))

    phone = phone or PhoneSetup(on_pairing_change=pairing_changed)
    status = step(phone.status, name, out, ask)
    if status.get("complete"):
        out("This charger's iPhone is already set up. To set up another one, run `sudo airtap forget` first.")
        return print_link(out)
    out("AirTap phone setup. Keep the iPhone unlocked throughout.")
    out("")
    out("Step 1 of 3: Plug the iPhone into one of the Pi's USB ports with a data cable. Unlock it and tap"
        " Trust when it asks whether to trust this computer. Waiting up to a minute...")
    result = step(phone.bind, name, out, ask)
    if result.get("stage") != "complete":
        out("")
        out("Step 3 of 3: Turn on AssistiveTouch on the iPhone: Settings › Accessibility › Touch ›"
            " AssistiveTouch. Then go to the Home Screen and leave the phone still on the table.")
        wait_for_enter("Press Enter when it is ready. The charger moves the pointer for about a minute. ", ask)
        step(phone.complete, name, out, ask)
    out("")
    out("Done. The iPhone is set up on this charger.")
    return print_link(out)


def status(out=print):
    from .phone_setup import PhoneSetup
    snapshot = PhoneSetup().snapshot()
    out("USB:        " + str(snapshot.get("usb")))
    out("Bluetooth:  " + str(snapshot.get("bluetooth")))
    out("Screen:     " + str(snapshot.get("screen")))
    out("Set up:     " + ("yes" if snapshot.get("setupComplete") else "no: run `sudo airtap setup`"))
    if snapshot.get("reason") and snapshot.get("reason") != "ready":
        out("Waiting on: " + str(snapshot.get("reason")))
    for unit in ("airtap", "airtap-setup", "airtap-hid", "airtap-mirror"):
        state = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True).stdout.strip()
        out("{:<21} {}".format(unit + ":", state or "unknown"))
    return 0


def forget_local_phone(phone, serial):
    """Clear local unlock state even on retry after interrupted or partial removal."""
    from airtap.hardware.ios_agent.identity import phone_id
    from .local_unlock import PasscodeStore, RecipeStore

    def clear():
        PasscodeStore(STATE_DIR).forget()
        RecipeStore(STATE_DIR).forget()

    clear()
    if serial:
        # Forget restarts the local server. Remove any last save from the outgoing process too.
        try:
            phone.forget(phone_id(serial))
        finally:
            clear()


def forget(out=print):
    from .phone_setup import PhoneSetup
    serial = hardware_settings().get("AIRTAP_PHONE_SERIAL", "")
    forget_local_phone(PhoneSetup(), serial)
    if not serial:
        out("No iPhone is set up on this charger. Cleared any saved passcode.")
        return 0
    out("Forgot the iPhone and its saved passcode. On the iPhone, open Settings › Bluetooth, tap the (i) next to the charger and tap"
        " Forget This Device before setting it up again.")
    return 0


def passcode(forget=False, out=print, ask_secret=getpass.getpass, state_dir=None):
    """Save the iPhone passcode on this Pi, sealed to its own key, for airtap_unlock (local_unlock.py)."""
    import pwd
    from .local_unlock import PasscodeStore, RecipeStore
    state_dir = Path(state_dir or STATE_DIR)
    try:
        account = pwd.getpwnam("airtap")
        owner = (account.pw_uid, account.pw_gid)
    except KeyError:
        owner = None  # a development checkout: the files stay with whoever runs this
    serial = hardware_settings().get("AIRTAP_PHONE_SERIAL", "")
    store = PasscodeStore(state_dir, owner=owner, serial=serial)
    if forget:
        store.forget()
        RecipeStore(state_dir).forget()
        out("Forgot the passcode. Your AI can no longer unlock the iPhone by itself.")
        return 0
    out("Your AI never sees this passcode: the charger types it when the AI calls airtap_unlock.")
    first = ask_secret("iPhone passcode: ")
    if ask_secret("Again: ") != first:
        out("The two did not match. Nothing was saved.")
        return 1
    try:
        store.save(first)
    except ValueError as error:
        out(str(error) + " Nothing was saved.")
        return 1
    RecipeStore(state_dir).forget()  # a new passcode may come with a new passcode screen
    out("Saved on this charger, sealed to its own key. If the iPhone is locked, your AI can now unlock it.")
    return 0


def configure_hardware():
    """Use the services' paths before importing the drivers, which read them once at import."""
    path = CONFIG / "hardware.env"
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise PermissionError("Unsafe hardware settings")
    allowed = {"IOS_AGENT_RUN_DIR", "IOS_AGENT_CONFIG_DIR", "IOS_AGENT_LOG_DIR", "IOS_AGENT_STATE_DIR",
               "IOS_AGENT_USER", "IOS_AGENT_ADAPTER", "IOS_AGENT_PHONE_ADDRESS", "AIRTAP_PHONE_SERIAL",
               "AIRTAP_STOP_FILE", "MIRROR_BACKEND", "FRAME_FPS"}
    for line in path.read_text().splitlines():
        key, sep, value = line.partition("=")
        if sep and key in allowed:
            os.environ[key] = value.strip().strip('"').strip("'")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="airtap", description="Set up and inspect this AirTap charger.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("setup", help="pair an iPhone with this charger, step by step")
    commands.add_parser("status", help="show the phone connection and services")
    link = commands.add_parser("link", help="print the setup page and the MCP address for your AI")
    options = link.add_mutually_exclusive_group()
    options.add_argument("--rotate", action="store_true", help="invalidate both links and verify their replacements")
    options.add_argument("--check", action="store_true", help="check local server readiness without printing secrets")
    commands.add_parser("forget", help="remove the iPhone set up on this charger")
    saving = commands.add_parser("passcode", help="save the iPhone passcode so your AI can unlock the phone")
    saving.add_argument("--forget", action="store_true", help="remove the saved passcode")
    updating = commands.add_parser("update", help="install the newest signed AirTap release, once one is published")
    updating.add_argument("--force", action="store_true", help="install it even if it is already installed")
    args = parser.parse_args(argv)
    require_root()
    if args.command in ("setup", "status", "forget"):
        configure_hardware()
    if args.command == "update":
        # The /usr/local/bin/airtap wrapper runs the updater itself; this is for `python -m airtap.charger update`.
        updater = "/usr/local/lib/airtap/update.py"
        os.execv("/usr/bin/python3", ["/usr/bin/python3", "-B", updater] + (["--force"] if args.force else []))
    try:
        if args.command == "link":
            if args.rotate:
                return rotate_link()
            if args.check:
                return 0 if link_ready(read_secret()) else 1
        if args.command == "passcode":
            return passcode(forget=args.forget)
        return {"setup": setup, "status": status, "link": print_link, "forget": forget}[args.command]()
    except KeyboardInterrupt:
        print("\nStopped. Run `sudo airtap setup` again to continue where you left off.")
        return 130
