"""Tool instructions and a bundled copy of the independent MCP phone guide."""

from pathlib import Path

PREFACE = """## Using a private charger

- Call `airtap_observe` with purpose "act". Read the image in the result.
- For `airtap_execute`, set `expectedObservationId` to the ID of the screen
  you chose from. Give each new move a fresh UUID `commandId` and use the
  same UUID `sessionId` for the whole job. Put the move under `action` and
  pass null for fields that do not apply.
- If the charger is getting its pointer ready or installing an update, wait
  as directed and look again. Use `airtap_finish` to give the phone back.

"""


def write(repository: Path) -> Path:
    guide = (repository / "behavior" / "mcp" / "phone-guide.md").read_text(encoding="utf-8")
    if "'''" in guide:
        raise ValueError("The MCP guide contains the Python string delimiter")
    target = repository / "device" / "supercharger_device" / "private_guide_text.py"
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
