# Remote access

This guide covers **local control**. AirTap Connect already provides hosted access through the iPhone app. You don't need to set up a tunnel for Connect.

On the Pi’s setup page, go to **Connect your AI → Remote access**. Pick Tailscale Funnel or Cloudflare and copy the commands into a terminal on your Pi. Only use the HTTPS address printed by your own Pi. Choose **Build link**, then **Copy remote link**. The browser adds the secret locally. It does not check who owns the address or start a tunnel for you.

The tunnel publishes port 8790, including the protected setup page. Anyone with your complete link can control the iPhone. To stop, run `sudo tailscale funnel --bg 8790 off` or press **Control + C** in the terminal running the Cloudflare Quick Tunnel. Switching tabs or closing the setup page leaves a running tunnel alone.

A local Pi serves AirTap on your home network. Two kinds of AI app need more than that.

- **AI apps that run in their provider's cloud,** such as Claude.ai, the Claude and ChatGPT phone apps, ChatGPT's connectors and Muse. Their servers make the MCP calls, so they need a public `https://` address even when you are at home.
- **Any AI app while you are away from home.**

AirTap does not open anything to the internet by itself. Use one of the tunnels below. Each gives the Pi a public HTTPS address without changing your router.

Whichever you pick, your address becomes `https://<tunnel-host>/mcp/<secret>`, with the same secret that `sudo airtap link` prints. Anyone who has that address can use your phone from anywhere, so keep it private and [change the secret](install.md#change-the-mcp-address) if it leaks.

## Option 1: Tailscale Funnel

[Tailscale Funnel](https://tailscale.com/kb/1223/funnel) publishes one port of the Pi at `https://<pi-name>.<your-tailnet>.ts.net`. TLS ends on the Pi, so Tailscale's relays carry encrypted traffic they cannot read. The Personal plan is free.

On the Pi:

```sh
if ! command -v tailscale >/dev/null; then
  curl -fsSL https://tailscale.com/install.sh | sh
fi
sudo systemctl start tailscaled && sudo tailscale up
sudo tailscale funnel --bg 8790
```

`tailscale up` prints a link to sign in, and Funnel may ask you to allow it for your tailnet in the admin console. `tailscale funnel status` shows the public address. Your MCP address is that address followed by `/mcp/<secret>`.

## Option 2: Cloudflare Tunnel

[Cloudflare Tunnel](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/) connects the Pi to Cloudflare, which serves it at a public address. Cloudflare decrypts HTTPS traffic at its edge, so it can read screenshots before sending them through the encrypted tunnel. Choose Tailscale Funnel if that matters to you.

To try it without an account, [install cloudflared](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/) on the Pi and run:

```sh
cloudflared tunnel --url http://localhost:8790
```

It prints an address like `https://random-words.trycloudflare.com`. That address changes every time cloudflared restarts and has no uptime guarantee. For a fixed address on your own domain, set up a named tunnel by following Cloudflare's guide.

## Add the address to your AI

- **Claude.ai and the Claude apps (tried on 14 December 2026):** open **Settings › Connectors › Add custom connector** and paste `https://<tunnel-host>/mcp/<secret>`. Leave the OAuth fields empty: the secret in the address is the sign-in.
- **Claude Code or Cursor away from home:** use the same address in place of the `http://airtap.local:8790/...` one.
- **ChatGPT (tried on 14 December 2026):** turn on developer mode in its connector settings, create a connector with **No authentication**, and paste `https://<tunnel-host>/mcp/<secret>`.
- **Muse (tried on 14 December 2026):** add a custom connector with the address `https://<tunnel-host>/mcp` and your secret as its **API key**, and ask Muse to send it as an `Authorization: Bearer` header. Do not put the secret in the address: Muse stores keys as stand-ins that it swaps for the real key only in headers, so a key in the address arrives as the stand-in and gets 404.

AirTap's own server has no OAuth sign-in. The secret is the password, in the address or as an `Authorization: Bearer` API key. AI apps that only accept connectors with OAuth cannot add it yet.

## Only your own devices

If only your own laptop needs to reach the Pi while you are away, you do not need a public address. Put the Pi and the laptop on the same [Tailscale](https://tailscale.com) network and use `http://<pi-name>.<your-tailnet>.ts.net:8790/mcp/<secret>` from Claude Code, Cursor or Claude Desktop with mcp-remote.
