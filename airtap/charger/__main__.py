"""python -m airtap.charger serve | setup | status | link | forget | setup-service"""
import argparse
import faulthandler
import logging
import os
from pathlib import Path
import sys

_crash_trace = None  # faulthandler writes to this file's descriptor, so the file must stay open


def _keep_evidence() -> None:
    """For the long-running MCP service only. The Pi keeps its journal in memory, so a power cut loses it: warnings
    and a crash trace also go to small bounded files in /var/log/airtap (paths.keep_log)."""
    global _crash_trace
    from airtap.hardware.ios_agent.paths import crash_log, keep_log
    _crash_trace = crash_log()
    faulthandler.enable(file=_crash_trace or sys.stderr)
    logging.basicConfig(level=logging.WARNING, format="%(message)s")
    # Keep only the adapter's fixed phase and timing markers; other INFO stays filtered.
    logging.getLogger("airtap.charger.ios_hardware").setLevel(logging.INFO)
    keep_log(logging.getLogger(), "charger.log")


def serve(argv):
    from .private_mcp import PORT, run
    parser = argparse.ArgumentParser(prog="serve", description="Serve the phone tools to your AI over MCP")
    parser.add_argument("--mode", choices=["ios-agent", "simulation"],
                        default=os.environ.get("AIRTAP_MODE", "simulation"))
    parser.add_argument("--host", default=os.environ.get("AIRTAP_MCP_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("AIRTAP_MCP_PORT", str(PORT))))
    parser.add_argument("--state-dir", type=Path,
                        default=Path(os.environ.get("AIRTAP_STATE_DIR", ".data/airtap")))
    args = parser.parse_args(argv)
    if args.mode == "ios-agent":
        _keep_evidence()
    else:
        logging.basicConfig(level=logging.WARNING, format="%(message)s")
    run(args.mode, args.state_dir, port=args.port, host=args.host)
    return 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    command, rest = (argv[0], argv[1:]) if argv else (None, [])
    try:
        if command == "serve":
            return serve(rest)
        if command == "setup-service":
            from .local_setup import main as setup_service
            return setup_service()
        from .setup_cli import main as cli
        return cli(argv)
    except (ValueError, RuntimeError, OSError) as error:
        print("AirTap: {}".format(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
