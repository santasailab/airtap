import argparse
import faulthandler
import json
import logging
import os
import signal
import sys
import threading
from pathlib import Path

from .adapters import CommandInput, FFmpegCapture, SimulatedPhone
from .runtime import DeviceRuntime
from .server import create_server
from .trigger import start_session
from .watcher import CommandConnectionProbe, DeviceWatcher, WatcherHTTP, WatcherJournal, load_watcher_config
from .automations import AutomationJournal, StandaloneAutomationClient, handoff_legacy_watcher
from device.hardware.ios_agent.paths import crash_log, keep_log


_crash_trace = None  # faulthandler writes to this file's descriptor, so the file must stay open


def _keep_evidence() -> None:
    """For the long-running link only. Its warnings and a crash trace go to disk as well as the journal: this
    process once died of a segmentation fault and left nothing to say where, and the journal is lost whenever
    the charger loses power. One-off commands run as other users and must not own these files."""
    global _crash_trace
    _crash_trace = crash_log()
    faulthandler.enable(file=_crash_trace or sys.stderr)
    logging.basicConfig(level=logging.WARNING, format="%(message)s")  # what the journal already showed
    # Keep only the adapter's fixed phase/timing markers; unrelated INFO stays filtered.
    logging.getLogger("device.supercharger_device.ios_hardware").setLevel(logging.INFO)
    logging.getLogger("device.supercharger_device.cloud_link.operations").setLevel(logging.INFO)
    logging.getLogger("device.supercharger_device.phone_use").setLevel(logging.INFO)
    logging.getLogger("device.supercharger_device.boots").setLevel(logging.INFO)
    keep_log(logging.getLogger(), "charger.log")


def _keep_boot_record(record, stop) -> None:
    """While the link runs: the boot is alive and how its supply has done (boots.py), and nothing kept on disk
    outlives three days (paths.prune_kept)."""
    from .boots import BEAT_SECONDS
    from device.hardware.ios_agent.paths import prune_kept
    while not stop.wait(BEAT_SECONDS):
        try:
            record.beat()
            prune_kept()
        except Exception:  # the record must never stop the link
            pass


def release_keyboard() -> None:
    """Tell the keyboard service that no task has the phone (grants.GrantedRuntime._task_over)."""
    from device.hardware.ios_agent import hid_client
    hid_client.call_sync("release", timeout=5)


def _diagnostics(controls_client, record=None):
    """What the cloud link sends when a developer asks for this charger's diagnostics (diagnostics.py).
    Everything is imported and read when asked, so nothing here can keep the link from starting. The boot
    record and the kept files go only to a server that took `boot-history` (cloud_link.CloudLink.boot_history)."""
    def collect(minutes, link):
        from . import diagnostics
        from device.hardware.ios_agent import paths
        from device.hardware.ios_agent.identity import phone_attached

        def mirror():
            from device.hardware.ios_agent.screen import mirror_state
            return mirror_state()

        def kept_logs():
            return {'supercharger-device': diagnostics.kept_log(os.path.join(paths.LOG_DIR, 'charger.log')),
                    'supercharger-mirror': diagnostics.kept_log(os.path.join(paths.LOG_DIR, 'phone-connection.log'))}
        try:
            status = link._phone_status()
        except (ValueError, TypeError):
            status = None
        history = getattr(link, 'boot_history', False)
        return diagnostics.collect(minutes, release=link.firmware_version, root=controls_client.diagnostics,
                                   attached=phone_attached(), phone_status=status,
                                   seconds_since_report=link.seconds_since_report(), mirror=mirror, kept_logs=kept_logs,
                                   boots=record.recent if history and record is not None else None,
                                   kept=(lambda: diagnostics.kept_files(paths.LOG_DIR)) if history else None)
    return collect


def main() -> None:
    parser = argparse.ArgumentParser(description="SuperCharger device runtime")
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve", help="serve capture and validated input")
    serve.add_argument("--mode", choices=["simulation", "hardware", "ios-agent", "mac-mirror"], default=os.environ.get("SUPERCHARGER_DEVICE_MODE", "simulation"))
    serve.add_argument("--host", default=os.environ.get("SUPERCHARGER_DEVICE_HOST", "127.0.0.1"))
    serve.add_argument("--port", type=int, default=int(os.environ.get("SUPERCHARGER_DEVICE_PORT", "8788")))
    serve.add_argument("--state-dir", type=Path, default=Path(os.environ.get("SUPERCHARGER_DEVICE_STATE_DIR", ".data/device")))
    serve.add_argument("--video-device", default=os.environ.get("SUPERCHARGER_VIDEO_DEVICE", "/dev/video0"))
    serve.add_argument("--max-observation-age", type=float, default=float(os.environ.get("SUPERCHARGER_MAX_OBSERVATION_AGE", "120")))
    commands.add_parser("mcp", help="expose the authenticated running device through MCP stdio")
    link = commands.add_parser("link", help="connect outward to the backend and execute authorized tasks")
    link.add_argument("--config", type=Path, default=Path(os.environ.get("SUPERCHARGER_CLOUD_LINK_CONFIG", "/etc/supercharger/cloud-link.json")))
    link.add_argument("--mode", choices=["simulation", "ios-agent"], default=os.environ.get("SUPERCHARGER_DEVICE_MODE", "ios-agent"))
    link.add_argument("--state-dir", type=Path, default=Path(os.environ.get("SUPERCHARGER_DEVICE_STATE_DIR", ".data/device")))
    link.add_argument("--allow-insecure-localhost", action="store_true")
    trigger = commands.add_parser("trigger", help="queue one authorized backend task")
    trigger.add_argument("--backend-url", default=os.environ.get("SUPERCHARGER_BACKEND_URL", "http://127.0.0.1:8787"))
    trigger.add_argument("--device-id", default=os.environ.get("SUPERCHARGER_DEVICE_ID"))
    trigger.add_argument("--goal", default=os.environ.get("SUPERCHARGER_GOAL"))
    trigger.add_argument("--playbook", default=os.environ.get("SUPERCHARGER_PLAYBOOK", "general"))
    trigger.add_argument("--request-id", default=os.environ.get("SUPERCHARGER_TRIGGER_REQUEST_ID"))
    trigger.add_argument("--allow-insecure-http", action="store_true")
    watch = commands.add_parser("watch", help="watch connection and screen events continuously")
    watch.add_argument("--config", type=Path, default=os.environ.get("SUPERCHARGER_WATCHER_CONFIG"))
    watch.add_argument("--backend-url", default=os.environ.get("SUPERCHARGER_BACKEND_URL", "http://127.0.0.1:8787"))
    watch.add_argument("--local-url", default=os.environ.get("SUPERCHARGER_LOCAL_DEVICE_URL", "http://127.0.0.1:8788"))
    watch.add_argument("--device-id", default=os.environ.get("SUPERCHARGER_DEVICE_ID"))
    watch.add_argument("--goal", default=os.environ.get("SUPERCHARGER_GOAL"))
    watch.add_argument("--state-dir", type=Path, default=Path(os.environ.get("SUPERCHARGER_WATCHER_STATE_DIR", ".data/watcher")))
    watch.add_argument("--allow-insecure-http", action="store_true")
    args = parser.parse_args()
    automation_state_dir = os.environ.get('SUPERCHARGER_AUTOMATION_STATE_DIR')
    try:
        if args.command == "link":
            from . import mode
            choice = mode()
            if choice == 'pending':
                return
            _keep_evidence()
            if choice == 'local':
                from .local_mcp import run
                run(args.mode, args.state_dir)
                return
            from . import is_private
            private_card = is_private()
            if private_card:
                from .private_mcp import ready_to_serve, run
                if ready_to_serve(args.state_dir):
                    # From the first power-up after onboarding, a private card serves its phone tools to the owner's
                    # AI and never starts the cloud link again.
                    run(args.mode, args.state_dir, config=args.config)
                    return
            record = None
            if args.mode == 'ios-agent':
                from .boots import Boots
                record = Boots(args.state_dir)
                record.begin()  # first, so a link that then fails to start still says how the last boot ended
            from .cloud_link import CloudLink, HTTPSLinkTransport, load_config
            from .grants import GrantedRuntime, GrantVerifier
            config = load_config(args.config)
            if args.mode == "simulation":
                capture = SimulatedPhone()
                attachment = lambda: "simulation"
                phone_serial = lambda: "SIMULATION"  # One simulated iPhone, so its account can be linked like a real one.
            else:
                from .ios_hardware import IOSHardware
                capture = IOSHardware.from_environment(allow_unconfigured=True)
                attachment = capture.guard.attachment_id
                phone_serial = None
            controls_client = phone_apps = None
            if args.mode == 'ios-agent':
                from .controls_client import ControlsClient
                from .phone_apps import reader
                controls_client, phone_apps = ControlsClient(), reader()
            runtime = DeviceRuntime(capture, capture, args.state_dir)
            from .unlock import load_unlock_key
            unlock_key = None if args.mode == "simulation" else load_unlock_key(args.state_dir / "unlock-key")
            from .saved_secrets import SavedSecrets
            saved_secrets = None if unlock_key is None else SavedSecrets(args.state_dir / "saved-secrets.json", unlock_key, config["deviceId"])
            granted = GrantedRuntime(runtime, GrantVerifier(config["token"], config["deviceId"]), attachment, args.state_dir / "permissions",
                                     unlock_key=unlock_key, saved_secrets=saved_secrets, controls_client=controls_client, phone_apps=phone_apps,
                                     touch_serial=getattr(getattr(capture, "guard", None), "expected_serial", None),
                                     release_keyboard=release_keyboard if args.mode == "ios-agent" else None)
            transport = HTTPSLinkTransport(config["backendUrl"], config["deviceId"], config["token"], args.allow_insecure_localhost)
            stop = threading.Event()
            previous_term = signal.signal(signal.SIGTERM, lambda *_: stop.set())
            if record is not None:
                threading.Thread(target=_keep_boot_record, args=(record, stop), name='boot-record', daemon=True).start()
            connection = CloudLink(transport, granted, args.state_dir / "link",
                automation_dir=Path(automation_state_dir) if automation_state_dir else None,
                # A private card onboarding on the link never watches the screen or reads notifications.
                watch_observe=None if private_card else lambda: runtime.observe(for_action=False),
                setup_ready=True if args.mode == "simulation" else capture.input_enabled, phone_serial=phone_serial,
                diagnostics=_diagnostics(controls_client, record) if args.mode == 'ios-agent' else None)
            notification_watchers = None
            if args.mode == 'ios-agent' and getattr(capture, 'expected_peer', None) and not private_card:
                import asyncio
                from .notification_watchers import NotificationWatcher
                listener = NotificationWatcher(transport, capture.expected_peer, attachment)
                connection.on_nudge = listener.refresh
                notification_watchers = threading.Thread(target=lambda: asyncio.run(listener.run(stop)),
                                                         name='notification-watchers', daemon=True)
                notification_watchers.start()
            connection.enable_signal_wake()
            previous_hup = signal.signal(signal.SIGHUP, lambda *_: connection.wake()) if hasattr(signal, "SIGHUP") else None
            try:
                connection.run(stop)
            except KeyboardInterrupt:
                pass
            finally:
                if record is not None and stop.is_set():
                    record.stop()  # told to stop (SIGTERM): a shutdown, a reboot or a service restart
                signal.signal(signal.SIGTERM, previous_term)
                if previous_hup is not None:
                    signal.signal(signal.SIGHUP, previous_hup)
                stop.set()
                if notification_watchers is not None:
                    notification_watchers.join(timeout=6)
                connection.close()
                granted.disconnect()
                granted.close()
                runtime.close()
            return
        if args.command == "mcp":
            from .mcp_server import main as mcp_main
            mcp_main()
            return
        if args.command == "watch":
            names = {
                "poll_seconds": "SUPERCHARGER_WATCH_POLL_SECONDS",
                "settle_seconds": "SUPERCHARGER_WATCH_SETTLE_SECONDS",
                "screen_cooldown_seconds": "SUPERCHARGER_WATCH_COOLDOWN_SECONDS",
                "retry_max_seconds": "SUPERCHARGER_WATCH_RETRY_MAX_SECONDS",
                "capture_backoff_max_seconds": "SUPERCHARGER_WATCH_CAPTURE_BACKOFF_MAX_SECONDS",
            }
            overrides = {name: float(os.environ[env]) for name, env in names.items() if env in os.environ}
            if "SUPERCHARGER_WATCH_DISCONNECT_FAILURES" in os.environ:
                overrides["disconnect_failures"] = int(os.environ["SUPERCHARGER_WATCH_DISCONNECT_FAILURES"])
            overrides.update({"device_id": args.device_id, "goal": args.goal})
            config = load_watcher_config(args.config, overrides)
            cloud_config = Path(os.environ.get('SUPERCHARGER_CLOUD_LINK_CONFIG', '/etc/supercharger/cloud-link.json'))
            if cloud_config.exists():
                from .cloud_link import load_config
                enrollment = load_config(cloud_config)
                if enrollment['deviceId'] != config.device_id:
                    raise ValueError('Legacy watcher configuration belongs to another device')
                transferred = handoff_legacy_watcher(Path(os.environ.get('SUPERCHARGER_AUTOMATION_STATE_DIR', '.data/automations')),
                    config.device_id, enrollment['token'], config.goal, config.settle_seconds, config.screen_cooldown_seconds)
                print('Cloud link owns the shared capture; legacy watcher configuration was ' + ('transferred.' if transferred else 'left inactive after enrollment changed.'), flush=True)
                return
            transport = WatcherHTTP(args.local_url, os.environ.get("SUPERCHARGER_DEVICE_TOKEN", ""),
                                    args.backend_url, os.environ.get("SUPERCHARGER_DEVICE_API_TOKEN", ""), args.allow_insecure_http)
            probe = None
            if "SUPERCHARGER_WATCH_PROBE_ARGV" in os.environ:
                probe = CommandConnectionProbe(json.loads(os.environ["SUPERCHARGER_WATCH_PROBE_ARGV"]))
            journal = WatcherJournal(args.state_dir, config.device_id)
            automation_journal = AutomationJournal(Path(automation_state_dir) if automation_state_dir else args.state_dir / 'automations',
                config.device_id, transport.backend_token)
            automations = StandaloneAutomationClient(automation_journal, transport.automation_request)
            stop = threading.Event()
            previous_term = signal.signal(signal.SIGTERM, lambda *_: stop.set())
            try:
                print("SuperCharger watcher started; connection and screen events use durable delivery.", flush=True)
                DeviceWatcher(config, journal, transport.observe, transport.send, probe, automations=automations).run(stop)
            except KeyboardInterrupt:
                pass
            finally:
                signal.signal(signal.SIGTERM, previous_term)
                journal.close()
                automation_journal.close()
            return
        if args.command == "trigger":
            result = start_session(args.backend_url, os.environ.get("SUPERCHARGER_DEVICE_API_TOKEN", ""), args.device_id, args.goal,
                                   args.playbook, args.allow_insecure_http, request_id=args.request_id)
            print(json.dumps(result))
            return
        if args.mode == "simulation":
            capture = SimulatedPhone()
            inputs = capture
        elif args.mode == "ios-agent":
            from .ios_hardware import IOSHardware
            capture = IOSHardware.from_environment()
            inputs = capture
        elif args.mode == "mac-mirror":
            # Desktop test path: the iPhone Mirroring window on this Mac.
            from .mac_mirror import MacMirror
            capture = MacMirror.from_environment(args.state_dir)
            inputs = capture
        else:
            argv = json.loads(os.environ.get("SUPERCHARGER_INPUT_ARGV", "null"))
            if not isinstance(argv, list):
                raise ValueError("Hardware mode requires SUPERCHARGER_INPUT_ARGV as a JSON argument array")
            capture = FFmpegCapture(args.video_device)
            inputs = CommandInput(argv)
        runtime = DeviceRuntime(capture, inputs, args.state_dir, args.max_observation_age)
        try:
            server = create_server(runtime, os.environ.get("SUPERCHARGER_DEVICE_TOKEN", ""), args.host, args.port, args.mode)
            print("SuperCharger device listening on {}:{} (mode={})".format(*server.server_address, args.mode), flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                server.server_close()
        finally:
            runtime.close()
    except (ValueError, RuntimeError, OSError) as error:
        print("Device setup failed: {}".format(error), file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
