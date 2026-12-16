// Optional local browser checks. Run with playwright-core on NODE_PATH and Chrome installed.
// Every response is local fixture data. No Pi, credentials, clipboard or external network needed.
const { test, before, after } = require("node:test");
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { chromium } = require("playwright-core");

const html = readFileSync(join(__dirname, "../charger/setup_page.html"), "utf8");
const secret = "fixture-" + "x".repeat(35);
const origin = "http://127.0.0.1:8790";
let browser;
before(async () => { browser = await chromium.launch({ channel: "chrome" }); });
after(async () => { await browser?.close(); });

async function setup(t, width = 390) {
  const page = await browser.newPage({ viewport: { width, height: 844 } });
  page.setDefaultTimeout(2500);
  const state = { bound: true, bluetoothName: "AirTap 1C9F", version: "test", job: null,
    phone: { usb: "connected", bluetooth: "connected", screen: "paused", setupComplete: true } };
  const extra = [], steps = [];
  await page.route("**/*", route => {
    const req = route.request();
    const path = origin + "/setup/" + secret;
    if (req.url() === path) return route.fulfill({ contentType: "text/html", body: html });
    if (req.url() === path + "/state") return route.fulfill({ json: state });
    if (req.url() === path + "/step") {
      steps.push(req.postDataJSON().step);
      return route.fulfill({ json: state });
    }
    extra.push(new URL(req.url()).origin);
    return route.abort();
  });
  page.on("pageerror", error => extra.push(error.message));
  await page.addInitScript(() => {
    Object.defineProperty(navigator, "clipboard", { value: { writeText: text => { window.copied = text; } } });
  });
  t.after(async () => {
    await page.close();
    assert.deepEqual(extra, []);
  });
  async function open() {
    await page.goto(origin + "/setup/" + secret);
    await page.locator("#setup:visible, #ready:visible").waitFor();
  }
  return { page, state, steps, open };
}

test("A USB binding alone cannot finish Bluetooth pairing. Retry opens pairing, not calibration.", async t => {
  const { page, state, steps, open } = await setup(t);
  state.phone.setupComplete = false;
  state.phone.bluetooth = "disconnected";
  state.job = { step: "connect", running: false, error: "bluetooth_pairing_timeout", message: "Try pairing again." };
  await open();
  assert.equal(await page.locator("#steps .active").getAttribute("data-step"), "2");
  await page.getByRole("button", { name: "Try again" }).click();
  await page.waitForLoadState();
  assert.deepEqual(steps, ["connect"]);
});

test("Build a private MCP link locally, only for the provider chosen, and keep the Claude Code command private", async t => {
  const { page, open } = await setup(t);
  await open();
  const copied = () => page.evaluate(() => window.copied);
  const local = origin + "/mcp/" + secret;
  await page.locator("#copy-snippet").click();
  assert.match(await copied(), /claude mcp add --transport http airtap "\$url"/);
  assert.equal((await copied()).includes(secret), false);
  const remote = page.locator("#remote");
  assert.equal(await remote.isVisible(), false);
  await page.getByRole("button", { name: "Remote access" }).click();
  const input = page.getByLabel("Tunnel address");
  const link = page.locator("#remote-link");
  for (const value of ["http://pi.tail.ts.net", "https://pi.tail.ts.net/login", "https://example.com",
                       "https://evil@pi.tail.ts.net", "https://pi.tail.ts.net.example.org", "https://a.trycloudflare.com",
                       "https://pi.tail.ts.net?example", "https://pi.tail.ts.net:8000", "https://pi.tail.ts.net/../"]) {
    await input.fill(value);
    await page.getByRole("button", { name: "Build link" }).click();
    assert.equal(await link.isVisible(), false);
    assert.equal(await page.locator("#remote-error").isVisible(), true);
  }
  for (const host of ["pi.tail.ts.net", "fixture.trycloudflare.com"]) {
    if (host.endsWith("trycloudflare.com")) {
      await page.getByRole("button", { name: "Cloudflare" }).click();
      assert.equal(await link.isVisible(), false);
      assert.equal(await input.inputValue(), "");
    }
    await input.fill("https://" + host + "/");
    await page.getByRole("button", { name: "Build link" }).click();
    assert.match(await link.innerText(), new RegExp(host));
    assert.equal((await page.locator("body").innerText()).includes(secret), false);
    await page.getByRole("button", { name: "Copy remote link" }).click();
    assert.equal(await copied(), "https://" + host + "/mcp/" + secret);
    await input.fill("https://different.example");
    assert.equal(await link.isVisible(), false);
  }
  await page.getByRole("button", { name: "Local network" }).click();
  await page.locator("#copy-url").click();
  assert.equal(await copied(), local);
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
});

test("Step 3 estimates one minute and stays open until calibration cleanup finishes", async t => {
  const { page, state, open } = await setup(t, 1366);
  state.job = { step: "calibrate", running: true };
  state.phone.screen = "fresh";
  await open();
  assert.match(await page.locator(".waiting").innerText(), /~01:00/);
  assert.equal(await page.locator("#ready").isVisible(), false);
  state.phone.screen = "paused";
  state.job.running = false;
  await page.reload();
  await page.locator("#ready").waitFor();
  assert.equal((await page.locator("#screen").textContent()), "idle");
});

test("Copy only the chosen Pi command. No access key goes into a command.", async t => {
  const { page, open } = await setup(t);
  await open();
  await page.getByRole("button", { name: "Remote access" }).click();
  const commands = [
    ["Tailscale Funnel", "sudo tailscale funnel --bg 8790"],
    ["Cloudflare", "cloudflared tunnel --url http://127.0.0.1:8790"]
  ];
  for (const [name, command] of commands) {
    await page.getByRole("button", { name }).click();
    await page.locator('[data-copy="start-command"]').click();
    assert.equal(await page.evaluate(() => window.copied), command);
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
  }
});

test("AI clients copy the local address in their own format and keep it masked on screen", async t => {
  const { page, open } = await setup(t, 320);
  await open();
  const url = origin + "/mcp/" + secret;
  const examples = {
    "Codex": 'codex mcp add airtap-local --url "$url"',
    "Gemini CLI": 'gemini mcp add --scope user --transport http airtap-local "$url"',
    "VS Code": { servers: { "airtap-local": { type: "http", url } } },
    "Cursor": { mcpServers: { airtap: { url } } },
    "Claude Desktop": { mcpServers: { airtap: { command: "npx", args: ["-y", "mcp-remote", url, "--allow-http"] } } },
    "Other MCP": url,
  };
  for (const [client, expected] of Object.entries(examples)) {
    const button = page.getByRole("button", { name: client, exact: true });
    await button.click();
    assert.equal(await button.getAttribute("aria-pressed"), "true");
    assert.equal(await page.locator(".tabs [aria-pressed=true]").count(), 1);
    assert.equal((await page.locator("body").innerText()).includes(secret), false);
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
    await page.locator("#copy-snippet").click();
    const copied = await page.evaluate(() => window.copied);
    if (client === "Codex" || client === "Gemini CLI") {
      assert.ok(copied.includes(expected));
      assert.ok(copied.includes("read -rsp"));
      assert.equal(copied.includes(secret), false);
    } else {
      assert.deepEqual(typeof expected === "string" ? copied : JSON.parse(copied), expected);
    }
  }
});

test("Terminal setup rejects a server name before contacting the client and never prints the link", async t => {
  const { page, open } = await setup(t, 320);
  await open();
  const { spawnSync } = require("node:child_process");
  const docs = readFileSync(join(__dirname, "../../docs/connect-your-ai.md"), "utf8");
  for (const [tab, cli] of [["Claude Code", "claude"], ["Codex", "codex"], ["Gemini CLI", "gemini"]]) {
    await page.getByRole("button", { name: tab, exact: true }).click();
    await page.locator("#copy-snippet").click();
    const cmd = await page.evaluate(() => window.copied);
    // Run the actual copied command with just a fake client, even on a developer's Mac.
    const run = (value, result = 0) => spawnSync("/bin/bash", ["-c", `
      ${cli}() {
        for arg do :; done
        printf "called:%s\\n" "$arg" >&3
        echo "$arg"
        echo "$arg" >&2
        return ${result}
      }
      export -f ${cli}
      ${cmd}
    `], { input: value + "\n", encoding: "utf8", stdio: ["pipe", "pipe", "pipe", "pipe"], env: { PATH: "/bin:/usr/bin" } });
    for (const value of ["airtap", "", origin + "/setup/" + secret, origin + "/mcp/short", cmd]) {
      const p = run(value);
      assert.equal(p.output[3], "");
      assert.notEqual(p.status, 0);
      assert.match(p.stderr, /Copy link/);
    }
    assert.ok(docs.includes(cmd));
    assert.equal(cmd.includes(secret), false);
    assert.equal(await page.locator("#terminal-first").isVisible(), true);
    assert.equal(await page.locator("#terminal-second").isVisible(), true);
    await page.getByRole("button", { name: "Copy link", exact: true }).click();
    const url = await page.evaluate(() => window.copied);
    assert.equal(url, origin + "/mcp/" + secret);
    for (const status of [0, 1]) {
      const p = run(url, status);
      assert.equal(p.status, status);
      assert.equal(p.output[3], "called:" + url + "\n");
      assert.equal((p.stdout + p.stderr).includes(secret), false);
    }
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
  }
});
