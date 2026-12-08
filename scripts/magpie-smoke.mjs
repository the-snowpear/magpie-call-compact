import assert from "node:assert/strict";
import { createServer } from "node:http";
import { mkdtemp, mkdir, writeFile, readFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { execFile, spawn } from "node:child_process";
import { promisify } from "node:util";
import { setTimeout as delay } from "node:timers/promises";
import { listSessions } from "../src/store.mjs";
import { BRIDGE } from "../src/bridge.js";
import { desktopAliasDigits, desktopAliasNumber } from "../src/desktop-model.mjs";
import { CODEX_SUMMARY_PREFIX, CLAUDE_SUMMARY_PREFIX } from "../src/protocol.mjs";

const run = promisify(execFile);
const bun = process.env.MAGPIE_BUN || (await run("bun", ["-e", "console.log(process.execPath)"], { windowsHide: true })).stdout.trim();
const root = await mkdtemp(join(tmpdir(), "magpie-call-compact-smoke-"));
const plugin = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const config = join(root, "config", "magpie");
const stateDir = join(root, "state");
await mkdir(config, { recursive: true });
const upstreamRequests = [];
function sse(event) { return `event: ${event.type}\ndata: ${JSON.stringify(event)}\n\n`; }
const upstream = createServer(async (req, res) => {
  const requestPath = new URL(req.url, "http://127.0.0.1").pathname;
  if (req.method === "GET" && ["/v1/models", "/models"].includes(requestPath)) {
    res.writeHead(200, { "content-type": "application/json" });
    res.end(JSON.stringify({ data: [{ id: "probe", object: "model" }] }));
    return;
  }
  const chunks = [];
  for await (const part of req) chunks.push(part);
  const body = JSON.parse(Buffer.concat(chunks).toString() || "{}");
  upstreamRequests.push({ path: req.url, body });
  assert.ok(["/v1/responses", "/v1/messages"].includes(requestPath), `Unexpected upstream API path: ${req.url}`);
  assert.equal(Object.keys(req.headers).some(key => key.startsWith("x-call-compact-")), false, "local identity headers must not reach the upstream");
  assert.equal(BRIDGE in body, false, "request handoff must be removed before the provider");
  if (req.url.includes("messages")) {
    const reply = { id: "msg_fixture", type: "message", role: "assistant", model: "probe", content: [{ type: "text", text: "fixture-ok" }], stop_reason: "end_turn", stop_sequence: null, usage: { input_tokens: 100, output_tokens: 5, cache_read_input_tokens: 0, cache_creation_input_tokens: 0 } };
    if (body.stream) {
      res.writeHead(200, { "content-type": "text/event-stream" });
      res.end([
        { type: "message_start", message: { ...reply, content: [], stop_reason: null } },
        { type: "content_block_start", index: 0, content_block: { type: "text", text: "" } },
        { type: "content_block_delta", index: 0, delta: { type: "text_delta", text: "fixture-ok" } },
        { type: "content_block_stop", index: 0 },
        { type: "message_delta", delta: { stop_reason: "end_turn" }, usage: reply.usage },
        { type: "message_stop" },
      ].map(sse).join(""));
    } else { res.writeHead(200, { "content-type": "application/json" }); res.end(JSON.stringify(reply)); }
  } else {
    const reply = { id: "resp_fixture", object: "response", created_at: 1795795200, status: "completed", model: "probe", output: [{ id: "msg_fixture", type: "message", role: "assistant", status: "completed", content: [{ type: "output_text", text: "fixture-ok", annotations: [] }] }], usage: { input_tokens: 100, output_tokens: 5, total_tokens: 105 } };
    if (body.stream) {
      res.writeHead(200, { "content-type": "text/event-stream" });
      res.end(sse({ type: "response.output_item.done", output_index: 0, item: reply.output[0] }) + sse({ type: "response.completed", response: reply }));
    } else { res.writeHead(200, { "content-type": "application/json" }); res.end(JSON.stringify(reply)); }
  }
});
await new Promise(resolve => upstream.listen(0, "127.0.0.1", resolve));
const upstreamPort = upstream.address().port;
const portProbe = createServer();
await new Promise(resolve => portProbe.listen(0, "127.0.0.1", resolve));
const gatewayPort = portProbe.address().port;
await new Promise(resolve => portProbe.close(resolve));
const pageProbe = createServer();
await new Promise(resolve => pageProbe.listen(0, "127.0.0.1", resolve));
const pagePort = pageProbe.address().port;
await new Promise(resolve => pageProbe.close(resolve));

const env = {
  ...process.env, USERPROFILE: root, XDG_CONFIG_HOME: join(root, "config"), XDG_CACHE_HOME: join(root, "cache"),
  LOCALAPPDATA: join(root, "local"), APPDATA: join(root, "roaming"),
  MAGPIE_ADDR: `127.0.0.1:${gatewayPort}`, MAGPIE_NO_ACCOUNTS: "1", MAGPIE_CALL_COMPACT_STATE_DIR: stateDir,
  MAGPIE_BUN: bun,
};
const binary = process.env.MAGPIE_BINARY || "magpie";
const log = [];
let gateway;
async function start() {
  gateway = spawn(binary, ["serve"], { env, windowsHide: true, stdio: ["ignore", "pipe", "pipe"] });
  gateway.stdout.on("data", data => log.push(data.toString()));
  gateway.stderr.on("data", data => log.push(data.toString()));
  const deadline = Date.now() + 30000;
  while (Date.now() < deadline) {
    if (gateway.exitCode !== null) throw new Error(`Magpie exited: ${log.join("").slice(-6000)}`);
    try { if ((await fetch(`http://127.0.0.1:${gatewayPort}/`, { signal: AbortSignal.timeout(500) })).ok) return; }
    catch {}
    await delay(150);
  }
  throw new Error("Magpie startup timed out");
}
async function stop() {
  if (!gateway || gateway.exitCode !== null || gateway.signalCode !== null) return;
  const ended = new Promise(resolve => gateway.once("exit", resolve));
  if (process.platform === "win32") await run("taskkill", ["/pid", String(gateway.pid), "/t", "/f"], { windowsHide: true });
  else gateway.kill();
  await ended;
}

async function ask(agent, session, stream, history, model = "xingchiapi/probe", identityHeaders = {}) {
  const anthropic = agent !== "codex";
  const body = {
    model, stream,
    [anthropic ? "messages" : "input"]: history || [{ role: "user", content: "fixture" }],
    ...(anthropic ? { max_tokens: 100 } : {}),
  };
  const reply = await fetch(`http://127.0.0.1:${gatewayPort}/v1/${anthropic ? "messages" : "responses"}`, {
    method: "POST", headers: {
      "content-type": "application/json", authorization: `Bearer magpie-${agent}`, "x-magpie-session": session,
      "user-agent": agent === "claude-desktop" ? "claude-cli/2.1.330 (external, claude-desktop-3p, agent-sdk/0.3.330)" : anthropic ? "claude-cli/2.1.322 (external, cli)" : "codex_cli_rs/0.171.0",
      ...identityHeaders,
    }, body: JSON.stringify(body), signal: AbortSignal.timeout(30000),
  });
  const text = await reply.text();
  assert.equal(reply.status, 200, text);
  if (!stream) return JSON.parse(text).usage.input_tokens;
  const events = text.split(/\r?\n/).filter(line => line.startsWith("data: {")).map(line => JSON.parse(line.slice(6)));
  const usage = anthropic ? events.findLast(x => x.type === "message_delta")?.usage : events.findLast(x => x.type === "response.completed")?.response.usage;
  assert.ok(usage, text);
  return usage.input_tokens;
}

try {
  const version = (await run(binary, ["--version"], { env, windowsHide: true })).stdout.trim();
  await run(binary, ["provider", "add", "Fixture", "id=xingchiapi", `responses=http://127.0.0.1:${upstreamPort}/v1`, `anthropic=http://127.0.0.1:${upstreamPort}`, "models=probe", "key=fixture-dummy"], { env, windowsHide: true, timeout: 30000 });
  const providersPath = join(config, "providers.json");
  const initial = JSON.parse(await readFile(providersPath, "utf8"));
  const managed = initial.providers.find(p => p.id === "xingchiapi");
  const direct = { ...managed, id: "fixture-direct", name: "Direct fixture" };
  initial.providers.push(direct);
  // A previous CLI host exited leaving its endpoint and registry on different ports.
  await mkdir(stateDir, { recursive: true });
  await writeFile(join(stateDir, "relay-routes.json"), JSON.stringify({ xingchiapi: { port: 1, endpoints: { responses: managed.responses, anthropic: managed.anthropic } } }));
  managed.responses = "http://127.0.0.1:2/relay/xingchiapi";
  await writeFile(providersPath, JSON.stringify(initial));
  await writeFile(join(config, "plugins.json"), JSON.stringify({ plugins: [{ spec: plugin, options: { providers: ["xingchiapi"], interval: 2, triggerTokens: 1000000, stateDir, pagePort } }] }));
  await start();
  assert.equal(await ask("codex", "direct-check", false, undefined, "fixture-direct/probe"), 100);
  // Reproduce the options Magpie passes in a temporary host, through the real entry point.
  const commandProbe = createServer();
  await new Promise(resolve => commandProbe.listen(0, "127.0.0.1", resolve));
  const commandOptions = { providers: ["xingchiapi"], stateDir, pagePort: commandProbe.address().port };
  await new Promise(resolve => commandProbe.close(resolve));
  await run(process.execPath, ["--input-type=module", "-e", `import plugin from './src/plugin.mjs'; await plugin({}, ${JSON.stringify(commandOptions)})`], { cwd: plugin, env, timeout: 20000 });
  const afterCommand = JSON.parse(await readFile(providersPath, "utf8")).providers;
  assert.deepEqual(afterCommand.find(p => p.id === direct.id), direct);
  assert.equal(afterCommand.find(p => p.id === managed.id).responses, `http://127.0.0.1:${pagePort}/relay/xingchiapi/responses-api`);
  const routes = JSON.parse(await readFile(join(stateDir, "relay-routes.json"), "utf8"));
  assert.equal(routes.xingchiapi.port, pagePort);
  assert.equal(routes.xingchiapi.endpoints.responses, direct.responses);
  const results = [];
  for (const [agent, prefix] of [["codex", CODEX_SUMMARY_PREFIX], ["claude", CLAUDE_SUMMARY_PREFIX], ["claude-desktop", CLAUDE_SUMMARY_PREFIX]]) {
    let model = "xingchiapi/probe";
    if (agent === "claude-desktop") {
      const catalog = await (await fetch(`http://127.0.0.1:${gatewayPort}/v1/models`, { headers: { Authorization: "Bearer magpie-claude-desktop" } })).json();
      // The automatic group can advertise the same owner and can fall back
      // to fixture-direct. Exercise the explicitly selected provider's alias.
      const selected = catalog.data.find(row => desktopAliasDigits(row.id) === desktopAliasNumber(model));
      assert.ok(selected, "Desktop catalog must include the provider-specific model");
      model = selected.id.replace(/\[1m\]$/, "") + "[1m]";
      assert.notEqual(model, "xingchiapi/probe[1m]", "Desktop must use Magpie's real alias");
    }
    const session = `${agent}-stream`;
    const first = await ask(agent, session, true, undefined, model);
    const second = await ask(agent, session, true, undefined, model);
    const thresholdUsage = agent === "codex" ? 1000000 : 100;
    if (agent !== "codex") {
      const previous = upstreamRequests.length;
      for (const stream of [true, false]) await assert.rejects(ask(agent, session, stream, undefined, model), /prompt is too long/i);
      assert.equal(upstreamRequests.length, previous, "old history must stay local until the summary arrives");
    }
    const after = await ask(agent, session, true, [{ role: "user", content: prefix + "\nA fresh summary." }], model);
    assert.equal(first, 100, `${agent} first request`);
    assert.equal(second, thresholdUsage, `${agent} threshold reply usage`);
    assert.equal(after, 100, `${agent} counter should reset after compaction`);
    const wholeFirst = await ask(agent, `${agent}-json`, false, undefined, model);
    const wholeSecond = await ask(agent, `${agent}-json`, false, undefined, model);
    assert.deepEqual([wholeFirst, wholeSecond], [100, thresholdUsage]);
    results.push({ agent, clientModel: model, stream: [first, second, after], json: [wholeFirst, wholeSecond] });
    const family = `${agent}-isolated`;
    const childHeaders = id => agent === "codex" ? { "thread-id": id, "x-openai-subagent": "collab_spawn" } : { "x-claude-code-agent-id": id };
    assert.equal(await ask(agent, family, true, undefined, model), 100);
    const children = await Promise.all(["child-a", "child-b"].map(id => ask(agent, family, true, undefined, model, childHeaders(id))));
    assert.deepEqual(children, [100, 100]);
    assert.equal(await ask(agent, family, true, undefined, model, childHeaders("child-a")), thresholdUsage);
    assert.equal(await ask(agent, family, true, [{ role: "user", content: prefix + "\nChild A summary." }], model, childHeaders("child-a")), 100);
    await delay(100);
    const familyStates = (await listSessions(stateDir)).filter(s => s.session === family);
    assert.equal(familyStates.length, 3);
    assert.equal(familyStates.find(s => s.role === "main").count, 1);
    assert.equal(familyStates.find(s => s.role === "main").signals, 0);
    assert.equal(familyStates.find(s => s.subagent === "child-b").count, 1);
    assert.equal(familyStates.find(s => s.subagent === "child-b").cycle, 0);
    assert.equal(familyStates.find(s => s.subagent === "child-a").cycle, 1);
  }
  await stop();
  await start();
  const persisted = await ask("codex", "codex-stream", true, [{ role: "user", content: CODEX_SUMMARY_PREFIX + "\nA fresh summary." }]);
  assert.equal(persisted, 1000000, "counter must survive gateway restart");
  await delay(100);
  const report = { version, results, persistedAfterRestart: persisted, upstreamRequests: upstreamRequests.length, sessions: await listSessions(stateDir), temporaryDirectory: root };
  assert.ok(report.sessions.some(s => s.agent === "claude-desktop"), "Magpie must identify and count Claude Desktop separately");
  const relayed = JSON.parse(await readFile(join(config, "providers.json"), "utf8")).providers.find(p => p.id === "xingchiapi");
  assert.match(relayed.responses, new RegExp(`127\\.0\\.0\\.1:${pagePort}/relay/`));
  await run(process.execPath, [join(plugin, "bin", "call-compact.mjs"), "restore-relay", "--state-dir", stateDir], { env, windowsHide: true });
  const restored = JSON.parse(await readFile(join(config, "providers.json"), "utf8")).providers.find(p => p.id === "xingchiapi");
  assert.equal(restored.responses, `http://127.0.0.1:${upstreamPort}/v1`);
  assert.equal(restored.anthropic, `http://127.0.0.1:${upstreamPort}`);
  assert.equal(restored.key, "fixture-dummy");
  assert.equal(restored.headers?.["X-Call-Compact-Session"] || "", "");
  assert.equal(restored.headers?.["X-Call-Compact-Thread"] || "", "");
  assert.equal(restored.headers?.["X-Call-Compact-Subagent"] || "", "");
  report.relayRestored = true;
  const resultDirectory = join(plugin, ".test-results");
  await mkdir(resultDirectory, { recursive: true });
  await writeFile(join(resultDirectory, "magpie-smoke.json"), JSON.stringify(report, null, 2));
  console.log(JSON.stringify({ version, results, persistedAfterRestart: persisted, temporaryDirectory: root }, null, 2));
} finally {
  await stop();
  upstream.closeAllConnections();
  await new Promise(resolve => upstream.close(resolve));
  await writeFile(join(root, "magpie.log"), log.join(""));
  console.log(`Magpie smoke logs: ${root}`);
}
