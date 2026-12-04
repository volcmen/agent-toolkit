// live-browser helper: gives each task its own background tab in the browser
// that is already running, so parallel agents never take the foreground.
// Runs unchanged under bun or node >= 22 on Linux and macOS. No dependencies.
//
// Why it exists: agent-browser (checked on 0.45.0) brings a tab to the front
// whenever it creates one or switches to one (upstream issue #1247). This
// helper creates the tab itself with `background: true`, hands it to a new
// pinned session by writing the session's binding file before the daemon first
// starts, and turns on `tab keep live` so the hidden tab behaves like a visible
// one. If a future agent-browser stops honouring the binding file, `start`
// notices and falls back to a normal (foreground) tab with a warning.
//
// Agents run every browser command through `lb x <session> <command>`, which
// adds the session flags and refuses commands outside the page-level
// allowlist. That guard is a typo-and-habit rail, not a security boundary.

import { spawnSync } from "node:child_process";
import { createHash, randomBytes } from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const PORT = process.env.LIVE_BROWSER_CDP || "9222";
const HTTP = `http://127.0.0.1:${PORT}`;
const MIN_AB = [0, 44, 0]; // `tab keep` arrived in 0.44.0
const AB_PINNED = "agent-browser@0.45.0"; // the tested version, for the bunx and npx fallbacks
const NAME_PATTERN = /^[\p{L}\p{N}_-]+$/u;
const MAX_SLUG = 40;
const LB_PATH = path.join(path.dirname(fileURLToPath(import.meta.url)), "lb");

const PAGE_COMMANDS = new Set([
  "open", "goto", "navigate", "back", "forward", "reload", "pushstate", "snapshot", "get", "read", "find", "is",
  "wait", "screenshot", "pdf", "frame", "console", "errors", "click", "dblclick", "tap", "hover", "focus", "fill", "type", "press", "key",
  "keydown", "keyup", "keyboard", "mouse", "check", "uncheck", "select", "scroll", "scrollintoview", "scrollinto",
  "drag", "upload", "download", "eval", "batch", "dialog", "skills",
]);
const FORBIDDEN_FLAGS = new Set([
  "--session", "--session-name", "--cdp", "--auto-connect", "--profile", "--restore", "--state", "--init-script",
  "--enable", "--allow-file-access", "--action-policy", "--headed", "--extension", "--args", "--executable-path",
  "--proxy", "--headers", "--no-pin-tab", "--namespace", "--config", "--relaunch", "--provider", "-p", "--engine",
  "--cdp-headers", "--capture", "--ignore-https-errors", "--download-path", "--allowed-domains", "--confirm-actions",
  "--ca-cert", "--no-ca-cert", "--restore-save",
]);

const die = (msg, code = 1) => {
  console.error(`lb: ${msg}`);
  process.exit(code);
};

// Same rule as agent-browser's get_socket_dir().
function socketDir() {
  if (process.env.AGENT_BROWSER_SOCKET_DIR) return process.env.AGENT_BROWSER_SOCKET_DIR;
  if (process.env.XDG_RUNTIME_DIR) return path.join(process.env.XDG_RUNTIME_DIR, "agent-browser");
  return path.join(os.homedir(), ".agent-browser");
}
const stateDir = () => path.join(socketDir(), "lb");
const statePath = (name) => path.join(stateDir(), `${name}.json`);
const targetPath = (name) => path.join(socketDir(), `${name}.target`);
const lockPath = (name) => path.join(socketDir(), `${name}.lock`);

function onPath(bin) {
  return (process.env.PATH || "").split(path.delimiter).some((d) => {
    try {
      fs.accessSync(path.join(d, bin), fs.constants.X_OK);
      return true;
    } catch {
      return false;
    }
  });
}

// How to invoke agent-browser on this machine, as an argv prefix; null when it cannot be run.
function abCommand() {
  if (process.env.LIVE_BROWSER_AB) return process.env.LIVE_BROWSER_AB.split(/\s+/).filter(Boolean);
  if (onPath("agent-browser")) return ["agent-browser"];
  if (onPath("bunx")) return ["bunx", AB_PINNED];
  if (onPath("npx")) return ["npx", "-y", AB_PINNED];
  return null;
}

function needAbCommand() {
  return abCommand() ?? die("agent-browser not found. Install it, or install bun or node so it can be run with bunx or npx.");
}

// agent-browser settings can override the house rules, so only the socket directory is passed on.
function childEnv() {
  const env = { ...process.env };
  for (const key of Object.keys(env)) if (key.startsWith("AGENT_BROWSER_") && key !== "AGENT_BROWSER_SOCKET_DIR") delete env[key];
  return env;
}

function ab(args, { timeout = 60000 } = {}) {
  const [bin, ...pre] = needAbCommand();
  const r = spawnSync(bin, [...pre, ...args], { encoding: "utf8", timeout, env: childEnv() });
  return { ok: r.status === 0, out: (r.stdout || "").trim(), err: (r.stderr || "").trim() };
}

// agent-browser enforces this over --cdp, inside batch too, and keeps it until the session is closed.
const DENIED_ACTIONS = [
  "cookies_get", "cookies_set", "cookies_clear", "storage_get", "storage_set", "storage_clear", "state_save", "state_load",
  "har_start", "route", "recording_start", "inspect", "tab_new", "tab_switch", "tab_close",
];

function policyFile() {
  const body = JSON.stringify({ default: "allow", deny: DENIED_ACTIONS });
  const file = path.join(socketDir(), `lb-policy-${createHash("sha256").update(body).digest("hex").slice(0, 8)}.json`);
  if (!fs.existsSync(file)) {
    const temp = `${file}.${process.pid}.tmp`;
    writePrivate(temp, JSON.parse(body));
    fs.renameSync(temp, file);
  }
  return file;
}

const sessionArgs = (name) => ["--session", name, "--cdp", PORT, "--pin-tab", "--action-policy", policyFile()];

async function version() {
  try {
    const r = await fetch(`${HTTP}/json/version`, { signal: AbortSignal.timeout(2000) });
    return await r.json();
  } catch {
    return null;
  }
}

async function needBrowser() {
  const v = await version();
  if (!v) die(`no browser answers on CDP port ${PORT}. Ask David to start it with remote debugging on; do not launch one yourself.`, 2);
  return v;
}

// One short-lived browser-level CDP connection.
async function cdp(wsUrl) {
  if (typeof WebSocket === "undefined") die("this runtime has no WebSocket. Use bun or node >= 22.");
  const ws = new WebSocket(wsUrl);
  await new Promise((res, rej) => {
    ws.onopen = res;
    ws.onerror = () => rej(new Error("CDP websocket failed"));
  });
  let id = 0;
  const pending = new Map();
  ws.onmessage = (e) => {
    const m = JSON.parse(e.data);
    const p = pending.get(m.id);
    if (!p) return;
    pending.delete(m.id);
    m.error ? p.rej(new Error(m.error.message)) : p.res(m.result);
  };
  return {
    send(method, params = {}, timeout = 8000) {
      const i = ++id;
      return new Promise((res, rej) => {
        const t = setTimeout(() => {
          pending.delete(i);
          rej(new Error(`${method} timed out`));
        }, timeout);
        pending.set(i, {
          res: (v) => (clearTimeout(t), res(v)),
          rej: (e) => (clearTimeout(t), rej(e)),
        });
        ws.send(JSON.stringify({ id: i, method, params }));
      });
    },
    close: () => ws.close(),
  };
}

// Page targets only: ids, urls and opener ids. Titles are never read.
async function pages(conn) {
  const { targetInfos } = await conn.send("Target.getTargets");
  return targetInfos.filter((t) => t.type === "page").map((t) => ({ id: t.targetId, url: t.url, openerId: t.openerId }));
}

function readJson(file) {
  try {
    return JSON.parse(fs.readFileSync(file, "utf8"));
  } catch {
    return null;
  }
}

function writePrivate(file, data, flag = "w") {
  fs.mkdirSync(path.dirname(file), { recursive: true, mode: 0o700 });
  fs.writeFileSync(file, JSON.stringify(data), { mode: 0o600, flag });
}

function sessionName(name) {
  if (!name || !NAME_PATTERN.test(name)) die("session names are letters, digits, - and _ only; use the name `lb start` printed.", 2);
  return name;
}

function abVersion() {
  if (!abCommand()) return null;
  const m = ab(["--version"]).out.match(/(\d+)\.(\d+)\.(\d+)/);
  return m ? m.slice(1).map(Number) : null;
}

function age(iso) {
  const seconds = Math.max(0, Math.round((Date.now() - Date.parse(iso)) / 1000));
  if (seconds < 60) return `${seconds}s`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h`;
  return `${Math.floor(seconds / 86400)}d`;
}

const older = (a, b) => {
  for (let i = 0; i < 3; i++) if (a[i] !== b[i]) return a[i] < b[i];
  return false;
};

// ---------------------------------------------------------------- commands

const oldVersionMessage = (av) => `agent-browser ${av.join(".")} is older than ${MIN_AB.join(".")}; background tabs need \`tab keep\`. Tell David.`;

async function doctor() {
  const v = await version();
  console.log(`runtime:        ${process.versions.bun ? `bun ${process.versions.bun}` : `node ${process.versions.node}`} on ${process.platform}`);
  console.log(`browser:        ${v ? `${v.Browser} on CDP port ${PORT}` : `NOT REACHABLE on CDP port ${PORT}`}`);
  const av = abVersion();
  console.log(`agent-browser:  ${av ? av.join(".") : "NOT FOUND"} (${abCommand()?.join(" ") ?? "none on PATH"})`);
  console.log(`session files:  ${socketDir()}`);
  if (!v) die("ask David to start the browser with remote debugging on; do not launch one yourself.", 2);
  if (!av) die("agent-browser did not run.");
  if (older(av, MIN_AB)) die(oldVersionMessage(av));
  console.log("ok");
}

async function start(slug) {
  if (!slug || !NAME_PATTERN.test(slug) || slug.length > MAX_SLUG) die(`usage: lb start <agent>-<task-slug>   (letters, digits, - and _ only, at most ${MAX_SLUG} characters)`);
  const v = await needBrowser();
  const av = abVersion();
  if (!av) die("agent-browser did not run. Run `lb doctor`.");
  if (older(av, MIN_AB)) die(oldVersionMessage(av));

  const conn = await cdp(v.webSocketDebuggerUrl);
  const before = new Set((await pages(conn)).map((t) => t.id));
  const marker = `about:blank#lb-${randomBytes(6).toString("hex")}`;
  const { targetId } = await conn.send("Target.createTarget", { url: marker, background: true });

  const state = { created: new Date().toISOString(), port: PORT, tabs: [targetId], mode: "background" };
  for (let tries = 0; !state.name; tries++) {
    const name = `${slug}-${randomBytes(2).toString("hex")}`;
    try {
      writePrivate(statePath(name), { ...state, name }, "wx");
      state.name = name;
    } catch (e) {
      if (e.code !== "EEXIST" || tries >= 5) {
        await conn.send("Target.closeTarget", { targetId }).catch(() => {});
        throw e;
      }
    }
  }
  const { name } = state;
  console.log(`session: ${name}`);

  // Hand the tab to the session before its daemon first starts.
  writePrivate(targetPath(name), { targetId, url: marker, pinned: true });

  const got = ab([...sessionArgs(name), "get", "url"], { timeout: 30000 });
  const bound = got.ok && got.out.split("\n").pop().trim() === marker;

  if (!bound) {
    // The binding file was not honoured: the session opened its own tab in front.
    const own = readJson(targetPath(name))?.targetId;
    await conn.send("Target.closeTarget", { targetId }).catch(() => {});
    state.mode = "foreground";
    state.tabs = own && own !== targetId && !before.has(own) ? [own] : [];
    // Blank tabs the CLI left behind while attaching. Tabs made by other
    // helpers carry an #lb- marker, so they are never matched here.
    for (const t of await pages(conn)) {
      if (!before.has(t.id) && t.id !== own && t.url === "about:blank" && !t.openerId) {
        await conn.send("Target.closeTarget", { targetId: t.id }).catch(() => {});
      }
    }
    writePrivate(statePath(name), state);
    if (!state.tabs.length) {
      conn.close();
      ab(["--session", name, "close"], { timeout: 30000 });
      for (const file of [statePath(name), targetPath(name), lockPath(name)]) fs.rmSync(file, { force: true });
      if (own && before.has(own)) die("could not start a session: agent-browser bound itself to a tab that was already open. Left that tab alone.");
      die(`could not start a session: ${got.err || got.out || "agent-browser gave no output"}`);
    }
  }

  const live = ab([...sessionArgs(name), "tab", "keep", "live"], { timeout: 30000 });
  conn.close();

  console.log(`tab:     ${state.tabs[0]} (${state.mode}${live.ok ? ", live" : ", throttled"})`);
  console.log(`run:     ${LB_PATH} x ${name} <command>`);
  if (!bound) console.log("warning: fell back to a foreground tab; this agent-browser ignored the binding file. The session works, but it took the front once. Tell David.");
  if (!live.ok) console.log(`warning: \`tab keep live\` failed (${live.err || live.out}). A hidden tab may ignore clicks and stall screenshots.`);
}

// Tabs the session owns: the ones recorded at start, its currently bound tab,
// and, until David has been shown the tab, every tab opened from one of those
// (popups, target=_blank links).
async function ownedTabs(conn, name, state) {
  const owned = new Set(state?.tabs || []);
  const boundNow = readJson(targetPath(name));
  if (state && boundNow?.targetId) owned.add(boundNow.targetId);
  const all = await pages(conn);
  for (let grew = !state?.shown; grew; ) {
    grew = false;
    for (const t of all) {
      if (t.openerId && owned.has(t.openerId) && !owned.has(t.id)) {
        owned.add(t.id);
        grew = true;
      }
    }
  }
  const open = new Set(all.map((t) => t.id));
  return [...owned].filter((id) => open.has(id));
}

async function stop(name, flags) {
  sessionName(name);
  const state = readJson(statePath(name));
  if (!state) die(`no session ${name} was started by this helper. Run \`lb list\`.`);
  const keep = flags.includes("--keep-tab");
  const v = await version();
  let closed = 0;
  let kept = [];
  let daemonClosed;
  if (v) {
    const conn = await cdp(v.webSocketDebuggerUrl);
    const tabs = await ownedTabs(conn, name, state);
    daemonClosed = ab(["--session", name, "close"], { timeout: 30000 }); // ends the daemon and its focus emulation
    if (keep) kept = tabs;
    else {
      for (const targetId of tabs) {
        await conn.send("Target.closeTarget", { targetId }).then(() => closed++, () => {});
      }
    }
    conn.close();
  } else {
    daemonClosed = ab(["--session", name, "close"], { timeout: 30000 });
  }
  const summary = `closed ${closed} tab(s)${kept.length ? `, kept ${kept.join(", ")} open for David` : ""}${v ? "" : " (browser not reachable, nothing to close)"}`;
  if (!daemonClosed.ok) {
    console.log(`${name}: ${summary}`);
    die(`\`agent-browser close\` failed (${daemonClosed.err || daemonClosed.out || "no output"}); the daemon may still be running. Kept the session file; run \`lb stop ${name}\` again.`);
  }
  for (const file of [targetPath(name), lockPath(name), statePath(name)]) fs.rmSync(file, { force: true });
  console.log(`stopped ${name}: ${summary}`);
}

async function show(name) {
  sessionName(name);
  const state = readJson(statePath(name));
  if (!state) die(`no session ${name} was started by this helper.`);
  const v = await needBrowser();
  const targetId = readJson(targetPath(name))?.targetId || state.tabs[0];
  const conn = await cdp(v.webSocketDebuggerUrl);
  await conn.send("Target.activateTarget", { targetId }).catch((e) => die(`could not show the tab: ${e.message}`));
  conn.close();
  writePrivate(statePath(name), { ...state, shown: true });
  console.log(`tab ${targetId} is now in front`);
}

// Why `words` (one command) may not run, or null. A typo-and-habit rail, not a security boundary.
function refusal(words) {
  const [command, ...tail] = words;
  if (!command) return "empty command";
  if (command.startsWith("-")) return "put flags after the command";
  if (["close", "quit", "exit"].includes(command)) return `\`${command}\` would end the daemon; use \`lb stop\``;
  if (command === "tab") return words.join(" ") === "tab keep live" ? null : "only `tab keep live` is allowed; other tab forms reach other tabs";
  if (!PAGE_COMMANDS.has(command)) return `\`${command}\` is not a page-level command`;
  const flag = words.map((w) => w.split("=")[0]).find((w) => FORBIDDEN_FLAGS.has(w) || /^-p[^-]/.test(w));
  if (flag) return `${flag} is not allowed`;
  if (command === "click" && tail.includes("--new-tab")) return "--new-tab would open a foreground tab; read the href with `snapshot -i -u` and `open` it";
  if (["open", "goto", "navigate"].includes(command)) {
    const scheme = tail.find((a) => !a.startsWith("-"))?.match(/^([a-z][a-z0-9+.-]*):(?!\d+([/?#]|$))/i)?.[1].toLowerCase();
    if (scheme && !["http", "https", "about"].includes(scheme)) return `${scheme}: URLs are not allowed; only http, https and about`;
  }
  if (command !== "batch") return null;
  const items = tail.filter((a) => !(a.startsWith("--") && !/\s/.test(a)));
  if (!items.length) return "batch needs its commands as quoted arguments";
  for (const item of items) {
    const why = item.includes("\n") ? "a batch item must be a single line" : refusal(item.split(/\s+/).filter(Boolean));
    if (why) return `batch item "${item}": ${why}`;
  }
  return null;
}

function run(name, words) {
  sessionName(name);
  if (!readJson(statePath(name))) die(`no session ${name} was started by this helper. Run \`lb list\`.`, 2);
  const why = words.length ? refusal(words) : "no command given";
  if (why) die(`refused: ${why}`, 2);
  const [bin, ...pre] = needAbCommand();
  const r = spawnSync(bin, [...pre, ...sessionArgs(name), "--content-boundaries", ...words], { stdio: "inherit", env: childEnv() });
  if (r.error) die(r.error.message);
  process.exit(r.status ?? 1);
}

async function list() {
  let files = [];
  try {
    files = fs.readdirSync(stateDir()).filter((f) => f.endsWith(".json"));
  } catch {}
  if (!files.length) return console.log("no sessions");
  const v = await version();
  let open = null;
  if (v) {
    const conn = await cdp(v.webSocketDebuggerUrl);
    open = new Set((await pages(conn)).map((t) => t.id));
    conn.close();
  }
  for (const f of files) {
    const s = readJson(path.join(stateDir(), f));
    if (!s) continue;
    const alive = open ? (s.tabs.some((id) => open.has(id)) ? "tab open" : "tab gone") : "browser down";
    console.log(`${s.name}  ${s.mode}  ${alive}  ${age(s.created)}`);
  }
}

const [cmd, ...rest] = process.argv.slice(2);
const args = rest.filter((a) => !a.startsWith("-"));
const flags = rest.filter((a) => a.startsWith("-"));
const commands = { doctor, start: () => start(args[0]), stop: () => stop(args[0], flags), show: () => show(args[0]), list, x: () => run(rest[0], rest.slice(1)) };
const ownFlags = { stop: ["--keep-tab"] };
if (!commands[cmd]) {
  console.log(`usage: lb <command>
  doctor                     check the browser, agent-browser and this runtime
  start <agent>-<task-slug>  open a background tab, bind a new pinned session to it, print how to run commands
  x <session> <command...>   run one agent-browser page command in the session (anything else is refused)
  show <session>             bring the session's tab to the front (human handoff only)
  stop <session> [--keep-tab]  end the session and close its tabs (or keep them for David)
  list                       sessions started by this helper, with their age

environment: LIVE_BROWSER_CDP (port, default 9222), LIVE_BROWSER_AB (agent-browser command)`);
  process.exit(cmd ? 1 : 0);
}
const unknownFlag = cmd === "x" ? null : flags.find((f) => !(ownFlags[cmd] || []).includes(f));
if (unknownFlag) die(`unknown option ${unknownFlag} for \`lb ${cmd}\``, 2);
try {
  await commands[cmd]();
} catch (e) {
  die(e.message);
}
