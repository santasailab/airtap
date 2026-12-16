"""Tool instructions and a bundled copy of the independent MCP phone guide."""

from pathlib import Path

PREFACE = """## Using a private charger

- Call `airtap_observe` with purpose "act" (the default). Use "learn"
  only for a read-only look. A read-only look cannot authorize a move.
- For `airtap_execute`, pass the screen's `observationId` as
  `expectedObservationId` alongside `action`. A tap needs only
  `{"kind":"tap","x":120,"y":200}` in `action`, measured on that picture.
  For a retry, send the same `commandId` and move.
- If the charger reports `preparing`, wait as directed and look again.
  Use `airtap_finish` to give the phone back.

"""


def write(repository: Path) -> Path:
    guide = (repository / "behavior" / "mcp" / "phone-guide.md").read_text(encoding="utf-8")
    if "'''" in guide:
        raise ValueError("The MCP guide contains the Python string delimiter")
    target = repository / "airtap" / "charger" / "private_guide_text.py"
    target.write_text(
        "# Generated from behavior/mcp/phone-guide.md by private_guide.py.\n"
        "PHONE_GUIDE = r'''" + guide + "'''\n",
        encoding="utf-8",
    )
    return target


if __name__ == "__main__":
    print(write(Path(__file__).resolve().parents[2]))
else:
    from .private_guide_text import PHONE_GUIDE
    GUIDE = PREFACE + PHONE_GUIDE
