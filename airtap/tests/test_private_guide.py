import unittest
from pathlib import Path

from airtap.charger.private_guide import GUIDE, PHONE_GUIDE

ROOT = Path(__file__).resolve().parents[2]


class PrivateGuide(unittest.TestCase):
    def test_the_charger_carries_the_separate_mcp_guide(self):
        self.assertEqual(PHONE_GUIDE, (ROOT / "behavior/mcp/phone-guide.md").read_text(encoding="utf-8"),
                         "MCP guide changed: run python3 -m airtap.charger.private_guide")
        self.assertIn('with purpose "act"', GUIDE)
        self.assertIn("does not take written goals, create queued tasks", GUIDE)
        self.assertNotIn("## What each step is given", GUIDE)


if __name__ == "__main__":
    unittest.main()
