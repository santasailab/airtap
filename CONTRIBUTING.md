# Contributing to AirTap

Thanks for helping. Bug reports, fixes, documentation and support for new hardware are all welcome.

## Before you start

- **Bugs** — Use the bug report form and include [the details for your setup](docs/troubleshooting.md#reporting-a-problem).
- **Firmware** — Review [where a change belongs](firmware/README.md#where-a-change-belongs) and [how it reaches a charger](firmware/README.md#how-a-fix-reaches-a-charger). You can contribute and test Pi code without access to the hosted backend or release keys.
- **Ideas and larger changes:** open a discussion or an issue first, so nobody builds something that will not be merged.
- **Security problems:** do not open a public issue. Follow [SECURITY.md](SECURITY.md).

## Development setup

You need Python 3.13, the version on Raspberry Pi OS 13. Most of the code and every test run on a Mac or Linux computer, with no Pi and no phone:

```sh
python3.13 -m venv .venv
.venv/bin/pip install -r airtap/hardware/requirements.txt -r requirements_test.txt
.venv/bin/python -m unittest discover -s airtap/tests
.venv/bin/python -m unittest discover -s airtap/hardware/tests
.venv/bin/ruff check .
```

To try the MCP server and the setup page without hardware, run the simulator. It serves a fake phone that describes its screen in text, and a pretend charger that walks the setup page through every step in a few seconds:

```sh
.venv/bin/python -m airtap.charger serve --mode simulation --port 8790 --state-dir .data/airtap
cat .data/airtap/private-mcp-secret
# setup page: http://localhost:8790/setup/<that secret>    MCP: http://localhost:8790/mcp/<that secret>
```

The page is one file, `airtap/charger/setup_page.html`, with no build step and no dependencies. Restart the simulator to see a change.

The tests use fake hardware. If you tried the change on a real Pi and iPhone, include the models and iOS version. If you lack the hardware, you can still open a PR. Tell maintainers how to check any changes to Bluetooth, USB capture, pointer movement or setup on a device before release.

## Pull requests

- Keep each pull request to one change, with tests where the change has logic.
- Fill in the template. Say if the change breaks anything for people who already use AirTap; the release notes quote that.
- CI checks the test suites, `ruff check`, `shellcheck install.sh` and a redacted Gitleaks scan of the source tree and new commits. Keep private links, local credentials, generated images and per-device files outside the checkout.
- If a real credential was committed, revoke it immediately and contact [aman@santasailab.com](mailto:aman@santasailab.com) privately. Removing a file from the latest commit leaves its history accessible.
- By sending a pull request you agree that your contribution is licensed under the [Apache License 2.0](LICENSE), like the rest of the project.

### Evidence for reviewers

Give one check a reviewer can repeat. Choose what fits your change.

- **Bug fix** — Link a test that fails before and passes after, or give the steps and what happened on each version.
- **Speed or reliability claim** — Run the same check on both versions. Name the baseline, test setup and command or steps. Include units, trial counts and any failures or timeouts.
- **Feature** — Show how to try it and what the user should see.
- **Docs** — Say which instructions, links or examples you checked.

Here is an example with illustrative numbers.

> I removed the Bluetooth pairing before each attempt and allowed 30 seconds to pair on the same Pi and phone. Pairing succeeded 6 times out of 10 before the fix and 9 times out of 10 after. The other attempts timed out.

Label simulations and mention any limits. You don't need customer analytics or a recording. Remove phone content, device IDs, names, Wi-Fi details, passcodes and secret links from anything you share.

## Writing style

The code explains *why* in comments and docstrings, with the observed evidence (what was measured, on which phone and iOS version) where a rule came from a real failure. Leave out names, dates and private ticket numbers. Keep doing that: a rule that looks arbitrary tends to be removed by the next person.

User-facing text (the `airtap` command, docs) uses plain words: say what to do on the phone, then why.

A comment that starts with `ponytail:` marks a deliberate shortcut or a value that has not been measured yet, and says what would justify revisiting it.

## AI-assisted contributions

You may use AI tools to write code or docs. You are responsible for what you submit: read it, test it, and be able to explain it in review. Say in the pull request which parts an AI wrote. Pull requests opened by an autonomous agent with no person behind them will be closed.

## Code of conduct

Everyone taking part follows our [code of conduct](CODE_OF_CONDUCT.md).
