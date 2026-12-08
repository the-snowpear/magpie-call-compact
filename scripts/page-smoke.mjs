import assert from "node:assert/strict";
import { mkdtemp, mkdir, writeFile } from "node:fs/promises";
import { createServer } from "node:net";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { randomBytes } from "node:crypto";
import { execFile, spawn } from "node:child_process";
import { promisify } from "node:util";
import { setTimeout as delay } from "node:timers/promises";
import { digest } from "../src/protocol.mjs";
import { updateSession } from "../src/store.mjs";

const run = promisify(execFile);
const root = await mkdtemp(join(tmpdir(), "call-compact-page-smoke-"));
const plugin = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const config = join(root, "config", "magpie"), stateDir = join(root, "state");
await mkdir(config, { recursive: true });
async function freePort() {
  const probe = createServer(); await new Promise(r => probe.listen(0, "127.0.0.1", r));
  const port = probe.address().port; await new Promise(r => probe.close(r)); return port;
}
const webPort = await freePort(), pagePort = await freePort(), gatewayPort = await freePort();
const options = { providers: ["xingchiapi"], interval: 95, stateDir, pagePort, recoverTurnLimit: true };
await writeFile(join(config, "plugins.json"), JSON.stringify({ plugins: [{ spec: plugin, options }] }));
await writeFile(join(config, "plugins.yml"), "settled: 1\npreset: all\n");
const scenarios = [
  ["codex", "01a22066-6398-76d3-8101-948fc5340806", "Magpie 插件开发", 38, "completed", 0],
  ["claude-desktop", "6542eb10-2985-4dd3-8fe7-4c31d39b547c", "供应商连接调试", 91, "completed", 0],
  ["codex", "bfb6e9d1-12ea-4a5e-8dc2-69f29bbde352", "工具循环与上下文验证", 95, "completed", 1],
  ["claude", "1e13219a-b5b9-4fe9-b497-d25491fa3a2a", "接口错误排查", 12, "failed-or-incomplete", 0],
  ["codex", "63221170-86f3-48c9-b046-ffcd5ede46f3", "", 7, "completed", 0],
];
for (const [i, scenario] of scenarios.entries()) {
  const [agent, session, label, count, lastResponse, cycleSignals] = scenario;
  const at = new Date(Date.now() - (i === 4 ? 3600000 : i * 62000)).toISOString();
  await updateSession(stateDir, digest(JSON.stringify([agent, session, "xingchiapi"])), () => ({
    version: 2, role: i === 2 ? "subagent" : "main", subagent: i === 2 ? "agent-f9b2e030" : "", agent, session, label, provider: "xingchiapi", model: `xingchiapi/${agent === "codex" ? "gpt-6.1-sol" : "claude-sonnet-4-6"}`,
    count, interval: 95, cycle: i === 0 ? 2 : 0, totalRequests: count + (i === 0 ? 190 : 0), signals: cycleSignals,
    cycleSignals, failedResponses: lastResponse === "failed-or-incomplete" ? 1 : 0,
    ...(cycleSignals ? { lastSignalAt: at } : {}), lastResponse, createdAt: new Date(Date.now() - 86400000).toISOString(),
    updatedAt: at, lastRequestAt: at, cwd: "C:/Projects/magpie-call-compact",
    events: [{ type: "request", at, count }, ...(cycleSignals ? [{ type: "signal", at }] : [])],
  }));
}
const bun = process.env.MAGPIE_BUN || (await run("bun", ["-e", "console.log(process.execPath)"], { windowsHide: true })).stdout.trim();
const key = randomBytes(20).toString("hex");
const env = {
  ...process.env, USERPROFILE: root, XDG_CONFIG_HOME: join(root, "config"), XDG_CACHE_HOME: join(root, "cache"),
  LOCALAPPDATA: join(root, "local"), APPDATA: join(root, "roaming"), MAGPIE_BUN: bun, MAGPIE_NO_ACCOUNTS: "1",
  MAGPIE_ADDR: `127.0.0.1:${gatewayPort}`, MAGPIE_WEB_KEY: key,
};
await run("magpie", ["provider", "add", "Fixture", "id=xingchiapi", "responses=http://127.0.0.1:9/v1", "models=probe", "key=fixture-dummy", "list=off"], { env, windowsHide: true });
await run("magpie", ["provider", "add", "Second Fixture", "id=vendor-b", "anthropic=http://127.0.0.1:9", "models=probe", "key=fixture-dummy", "list=off"], { env, windowsHide: true });
const log = [];
await run("magpie", ["provider", "add", "Rikkads Fixture", "id=rikkads", "responses=http://127.0.0.1:9/v1", "models=deepseek-v4.1-flash", "key=page-fixture", "list=off"], { env, windowsHide: true });
const child = spawn("magpie", ["web", "--no-open", "--gateway", "--addr", `127.0.0.1:${webPort}`], { env, windowsHide: true, stdio: ["ignore", "pipe", "pipe"] });
child.stdout.on("data", data => log.push(data.toString())); child.stderr.on("data", data => log.push(data.toString()));
const base = `http://127.0.0.1:${webPort}`;
let stopped = false;
async function stop() {
  if (stopped) return; stopped = true;
  if (child.exitCode === null && child.signalCode === null) {
    const ended = new Promise(r => child.once("exit", r));
    if (process.platform === "win32") await run("taskkill", ["/pid", String(child.pid), "/t", "/f"], { windowsHide: true }); else child.kill();
    await ended;
  }
  await writeFile(join(root, "magpie.log"), log.join(""));
}
try {
  const deadline = Date.now() + 30000;
  let cookie;
  while (Date.now() < deadline) {
    if (child.exitCode !== null) throw new Error(log.join(""));
    try {
      const response = await fetch(`${base}/?k=${key}`, { redirect: "manual", signal: AbortSignal.timeout(800) });
      cookie = response.headers.get("set-cookie")?.split(";")[0];
      if (cookie) break;
    } catch {}
    await delay(150);
  }
  assert.ok(cookie, log.join(""));
  const pagesResponse = await fetch(base + "/api/plugin-pages", { headers: { Cookie: cookie } });
  const pages = await pagesResponse.json();
  const entries = Array.isArray(pages) ? pages : pages.pages;
  const entry = entries.find(p => p.spec === plugin || p.title === "Call Compact");
  assert.ok(entry, JSON.stringify(pages));
  assert.ok(entry.service, "magpie web must proxy the service");
  // Opening the plugin entry starts the actual Bun host, including the service.
  const boot = await fetch(new URL(entry.url, base)); assert.equal(boot.status, 200);
  const service = new URL(entry.service, new URL(entry.url, base));
  const pageResponse = await fetch(service); const html = await pageResponse.text();
  assert.equal(pageResponse.status, 200, html);
  const token = /name="call-compact-token" content="([a-f0-9]+)"/.exec(html)?.[1];
  assert.ok(token, html);
  const headers = { "X-Call-Compact-Token": token, Origin: "null" };
  const sessions = await (await fetch(new URL("api/sessions", service), { headers })).json();
  const catalog = await (await fetch(new URL("api/providers", service), { headers })).json();
  assert.ok(catalog.summaryModels.includes("rikkads/deepseek-v4.1-flash"));
  assert.equal(sessions.sessions.length, 5, JSON.stringify(sessions));
  assert.equal(sessions.sessions.filter(s => s.status === "near").length, 1);
  assert.equal(sessions.sessions.filter(s => s.status === "waiting").length, 1);
  const report = { temporaryDirectory: root, base, url: `${base}/?k=${key}&view=${encodeURIComponent(entry.key)}`, service: service.href, webPort, pagePort, pid: child.pid, runnerPid: process.pid, spec: plugin, entry, sessionCount: sessions.sessions.length };
  await mkdir(join(plugin, ".test-results"), { recursive: true });
  await writeFile(join(plugin, ".test-results", "page-smoke.json"), JSON.stringify(report, null, 2));
  console.log(JSON.stringify(report, null, 2));
  if (process.argv.includes("--keep")) {
    console.log("Preview is running. All data is an isolated fixture.");
    await new Promise(resolve => { process.once("SIGINT", resolve); process.once("SIGTERM", resolve); child.once("exit", resolve); });
  }
} finally { await stop(); }
