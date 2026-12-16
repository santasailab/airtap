# Connect your AI

This guide covers **local control**. For AirTap Connect, use the iPhone app. After pairing and calibration, open your bookmarked setup page and choose **copy** under **Connect your AI**. Use that entire address in the examples below. On a universal image, `airtap.local` is only for initial setup.

The Pi runs the MCP server. An AI app on the same network can connect directly. Apps that connect from the cloud need [remote access](remote-access.md).

To check the connection, ask your AI app to call `airtap_status`. An answer means the app reached the charger. Then ask it to look at the phone (`airtap_observe`): a screenshot shows that the phone is connected.

## Available tools

| Tool | What it does |
| --- | --- |
| `airtap_observe` | Takes a screenshot of the phone. It wakes the screen and prepares controls by default. Use `purpose: "learn"` for a read-only look. |
| `airtap_execute` | Sends one tap, scroll, drag, key press, piece of text or wait, tied to the screenshot it was planned on. Use `steps` for up to five follow-up actions or `then` for up to 100 more taps on the same screen. |
| `airtap_unlock` | Unlocks a locked phone: the charger types the passcode saved on it, and no tool result contains it. A saved passcode is typed only while the phone itself reports that it is locked. The first time, the AI marks where the passcode field is on the charger's picture of it. The [threat model](../THREAT_MODEL.md) says what that leaves to you. |
| `airtap_save_passcode` | Saves a passcode you gave the AI, once it has opened the phone and you agreed. |
| `airtap_status` | Confirms that the app reached the charger, and says whether input is switched on for a job in progress. It does not check the phone: a look does. |
| `airtap_guide` | Returns the guide to working the phone, which the first look also includes. |
| `airtap_finish` | Gives the phone back: screen capture and control stop at once. |

Your private address looks like `http://192.168.1.24:8790/mcp/<secret>`. Use the actual link from your setup page. If you have terminal access, `sudo airtap link` also prints it. Anyone with the address can use your phone. Keep commands containing that link out of shared logs and shell history. A client that takes an API key can use `http://192.168.1.24:8790/mcp` with the secret sent as `Authorization: Bearer <secret>`.

For Claude Code, Codex and Gemini CLI, use the two copy buttons on the Pi setup page.

1. **Copy command.** Paste it into Terminal on your computer and press Enter. Keep `$url` exactly as written.
2. **Copy link.** When Terminal prompts for the private MCP address, paste the link and press Enter again. The paste is hidden. Use the full `/mcp/` link from the button.

Build 201 shows an earlier page. **Copy link** sits above the app tabs and the command's button says **Copy**. Do the same two steps. Its command does not check the link before saving it, so paste the full `/mcp/` link.

The link stays out of the typed command and shell history. It can still appear briefly in process arguments and persist in the client’s settings. Use a trusted computer, avoid shared clipboards and never commit a client configuration containing your link. Prefer the client’s private settings where available.

## Codex

Choose **Codex** on the setup page and copy the command into a terminal on your computer.

```sh
bash -c 'IFS= read -rsp "Paste your private MCP address: " url || exit 1; printf "\n"; [[ $url =~ ^https?://[A-Za-z0-9.-]+(:[0-9]+)?/mcp/[A-Za-z0-9_-]{43,}$ ]] || { echo "Invalid MCP address. Run again and use Copy link on the AirTap page." >&2; exit 1; }; codex mcp add airtap-local --url "$url" >/dev/null 2>&1 || { echo "Could not add AirTap. Check that the CLI is installed and the entry does not already exist." >&2; exit 1; }; echo "AirTap added."'
```

Open a new Codex CLI session and use `/mcp` to check for `airtap-local`. In the desktop app you can also go to **Settings › MCP servers › Add server**, choose **Streamable HTTP**, paste your private link and restart. See [OpenAI’s MCP setup guide](https://developers.openai.com/codex/mcp/).

## Gemini CLI

Choose **Gemini CLI** and run the copied command on your computer. The [user scope](https://geminicli.com/docs/tools/mcp-server/) keeps your link out of the project directory.

```sh
bash -c 'IFS= read -rsp "Paste your private MCP address: " url || exit 1; printf "\n"; [[ $url =~ ^https?://[A-Za-z0-9.-]+(:[0-9]+)?/mcp/[A-Za-z0-9_-]{43,}$ ]] || { echo "Invalid MCP address. Run again and use Copy link on the AirTap page." >&2; exit 1; }; gemini mcp add --scope user --transport http airtap-local "$url" >/dev/null 2>&1 || { echo "Could not add AirTap. Check that the CLI is installed and the entry does not already exist." >&2; exit 1; }; echo "AirTap added."'
```

Restart Gemini CLI and ask it to call `airtap_status`.

## VS Code

Choose **VS Code** on the setup page and copy the JSON. In the Command Palette, run **MCP: Open User Configuration**. Add the `airtap-local` entry to your existing `servers` object or paste the entire example into an empty [user configuration](https://code.visualstudio.com/docs/agents/reference/mcp-configuration). Save the file and start the server. Keep the private link out of shared workspace files.

## Claude Code

```sh
bash -c 'IFS= read -rsp "Paste your private MCP address: " url || exit 1; printf "\n"; [[ $url =~ ^https?://[A-Za-z0-9.-]+(:[0-9]+)?/mcp/[A-Za-z0-9_-]{43,}$ ]] || { echo "Invalid MCP address. Run again and use Copy link on the AirTap page." >&2; exit 1; }; claude mcp add --transport http airtap "$url" >/dev/null 2>&1 || { echo "Could not add AirTap. Check that the CLI is installed and the entry does not already exist." >&2; exit 1; }; echo "AirTap added."'
```

Open a new Claude Code session in the same directory and ask it to call `airtap_status`. The default entry is local to that project.

If an earlier command saved a server name or a setup page as the URL, check `claude mcp get airtap` privately. Its output can show your full address. Only if the local entry is wrong, run `claude mcp remove --scope local airtap` in that directory and repeat both steps.

## Claude Desktop

Claude Desktop's own connector list reaches servers through Anthropic's cloud, which cannot see your home network. Instead, run the server through [mcp-remote](https://www.npmjs.com/package/mcp-remote) on your computer. Open **Settings › Developer › Edit Config** and add:

```json
{
  "mcpServers": {
    "airtap": {
      "command": "npx",
      "args": ["-y", "mcp-remote", "http://192.168.1.24:8790/mcp/<secret>", "--allow-http"]
    }
  }
}
```

`--allow-http` is needed because the Pi serves plain HTTP on your network. This needs [Node.js](https://nodejs.org) on your computer. Restart Claude Desktop afterwards.

## Cursor and other MCP clients

Any client that supports MCP's Streamable HTTP transport can use the address directly. In Cursor, add it to `~/.cursor/mcp.json`:

```json
{
  "mcpServers": {
    "airtap": { "url": "http://192.168.1.24:8790/mcp/<secret>" }
  }
}
```

A client that only runs local (stdio) servers can use the `mcp-remote` command shown for Claude Desktop.

## Claude.ai, ChatGPT on the web and cloud clients

To reach the Pi from a cloud server, you need a public HTTPS address. See [remote access](remote-access.md).

## If a `.local` address does not resolve

Some computers and networks do not resolve `.local` names. `sudo airtap link` also prints the address with the Pi's IP address, for example `http://192.168.1.24:8790/mcp/<secret>`. Use that one, and give the Pi a fixed address in your router so it does not change.

## Screenshots: inside the result or as a link

The charger returns a link in `screen.url`. Claude also gets the picture inside the result. Ask for `picture: "inline"` if the client cannot open a link to your Pi, or `picture: "link"` for just the link. Anyone with the link can open it for two minutes or until you give the phone back, whichever comes first.

For phone control, a screenshot defaults to 720 pixels on the shorter side, or smaller if the screen is smaller. Measure in the returned width and height. When you supply `maxWidth`, the main dimensions stay in phone pixels. Use `coordinateSpace: "picture"` to tap in the smaller picture's pixels.

Pass `expectedObservationId` and `action` directly to `airtap_execute`. For example, a tap needs only `{"kind":"tap","x":120,"y":200}` as the action. The next screen comes back automatically. Check it and use `next.observationId` for the next move. Pass `look: false` to skip the picture. If a call times out, retry the same command ID with the same actions. The job remembers the last 128 move results, including how many steps ran. A retry can return a fresh picture without repeating the actions.

## Good to know

- The AI acts on the phone one step at a time and checks the screen after each step. It is slower than you are.
- To let the AI unlock the phone, save your passcode on the charger ([install guide](install.md#let-your-ai-unlock-the-phone)). Otherwise the AI asks you to unlock it.
- Your touch interrupts the job. After you lift your finger, the charger waits for 20 quiet seconds. The AI must look again before acting.
- Two minutes after the AI's last call or picture download, the phone is given back automatically.
