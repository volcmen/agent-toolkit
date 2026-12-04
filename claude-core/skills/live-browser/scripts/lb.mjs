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

import { spawnSync } from "node:child_process";
import { randomBytes } from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

const PORT = process.env.LIVE_BROWSER_CDP || "9222";
const HTTP = `http://127.0.0.1:${PORT}`;
const MIN_AB = [0, 44, 0]; // `tab keep` arrived in 0.44.0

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

// How to invoke agent-browser on this machine, as an argv prefix.
function abCommand() {
  if (process.env.LIVE_BROWSER_AB) return process.env.LIVE_BROWSER_AB.split(/\s+/).filter(Boolean);
  if (onPath("agent-browser")) return ["agent-browser"];
  if (onPath("bunx")) return ["bunx", "agent-browser"];
  if (onPath("npx")) return ["npx", "-y", "agent-browser"];
  die("agent-browser not found. Install it, or install bun or node so it can be run with bunx or npx.");
}

function ab(args, { timeout = 60000 } = {}) {
  const [bin, ...pre] = abCommand();
  const r = spawnSync(bin, [...pre, ...args], { encoding: "utf8", timeout });
  return { ok: r.status === 0, out: (r.stdout || "").trim(), err: (r.stderr || "").trim() };
}

const sessionArgs = (name) => ["--session", name, "--cdp", PORT, "--pin-tab"];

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

function writePrivate(file, data) {
  fs.mkdirSync(path.dirname(file), { recursive: true, mode: 0o700 });
  fs.writeFileSync(file, JSON.stringify(data), { mode: 0o600 });
}

function stamp() {
  const d = new Date();
  return [d.getHours(), d.getMinutes(), d.getSeconds()].map((n) => String(n).padStart(2, "0")).join("");
}

function shellPrefix(name) {
  return [...abCommand(), ...sessionArgs(name), "--content-boundaries"].join(" ");
}

function abVersion() {
  const m = ab(["--version"]).out.match(/(\d+)\.(\d+)\.(\d+)/);
  return m ? m.slice(1).map(Number) : null;
}

const older = (a, b) => {
  for (let i = 0; i < 3; i++) if (a[i] !== b[i]) return a[i] < b[i];
  return false;
};

// ---------------------------------------------------------------- commands

async function doctor() {
  const v = await version();
  console.log(`runtime:        ${process.versions.bun ? `bun ${process.versions.bun}` : `node ${process.versions.node}`} on ${process.platform}`);
  console.log(`browser:        ${v ? `${v.Browser} on CDP port ${PORT}` : `NOT REACHABLE on CDP port ${PORT}`}`);
  const av = abVersion();
  console.log(`agent-browser:  ${av ? av.join(".") : "NOT FOUND"} (${abCommand().join(" ")})`);
  console.log(`session files:  ${socketDir()}`);
  if (process.env.AGENT_BROWSER_NAMESPACE) console.log("warning: AGENT_BROWSER_NAMESPACE is set; unset it, or `start` will fall back to a foreground tab.");
  if (!v) die("ask David to start the browser with remote debugging on; do not launch one yourself.", 2);
  if (!av) die("agent-browser did not run.");
  if (older(av, MIN_AB)) die(`agent-browser ${av.join(".")} is older than ${MIN_AB.join(".")}; background tabs need \`tab keep\`. Tell David.`);
  console.log("ok");
}

async function start(slug) {
  if (!slug || !/^[\p{L}\p{N}_-]+$/u.test(slug)) die("usage: lb start <agent>-<task-slug>   (letters, digits, - and _ only)");
  const v = await needBrowser();
  const name = `${slug}-${stamp()}`;
  if (fs.existsSync(targetPath(name)) || fs.existsSync(statePath(name))) die(`session ${name} already exists; run start again.`);

  const conn = await cdp(v.webSocketDebuggerUrl);
  const before = new Set((await pages(conn)).map((t) => t.id));
  const marker = `about:blank#lb-${randomBytes(6).toString("hex")}`;
  const { targetId } = await conn.send("Target.createTarget", { url: marker, background: true });

  // Hand the tab to the session before its daemon first starts.
  writePrivate(targetPath(name), { targetId, url: marker, pinned: true });
  const state = { name, port: PORT, created: new Date().toISOString(), tabs: [targetId], mode: "background" };
  writePrivate(statePath(name), state);

  const got = ab([...sessionArgs(name), "get", "url"]);
  const bound = got.ok && got.out.split("\n").pop().trim() === marker;

  if (!bound) {
    // The binding file was not honoured: the session opened its own tab in front.
    const own = readJson(targetPath(name))?.targetId;
    await conn.send("Target.closeTarget", { targetId }).catch(() => {});
    state.mode = "foreground";
    state.tabs = own && own !== targetId ? [own] : [];
    // Blank tabs the CLI left behind while attaching. Tabs made by other
    // helpers carry an #lb- marker, so they are never matched here.
    for (const t of await pages(conn)) {
      if (!before.has(t.id) && t.id !== own && t.url === "about:blank") {
        await conn.send("Target.closeTarget", { targetId: t.id }).catch(() => {});
      }
    }
    writePrivate(statePath(name), state);
    if (!state.tabs.length) {
      conn.close();
      ab(["--session", name, "close"]);
      fs.rmSync(statePath(name), { force: true });
      die(`could not start a session: ${got.err || got.out || "agent-browser gave no output"}`);
    }
  }

  const live = ab([...sessionArgs(name), "tab", "keep", "live"]);
  conn.close();

  console.log(`session: ${name}`);
  console.log(`tab:     ${state.tabs[0]} (${state.mode}${live.ok ? ", live" : ", throttled"})`);
  console.log(`S='${shellPrefix(name)}'`);
  if (!bound) console.log("warning: fell back to a foreground tab; this agent-browser ignored the binding file. The session works, but it took the front once. Tell David.");
  if (!live.ok) console.log(`warning: \`tab keep live\` failed (${live.err || live.out}). A hidden tab may ignore clicks and stall screenshots.`);
}

// Tabs the session owns: the ones recorded at start, its currently bound tab,
// and every tab opened from one of those (popups, target=_blank links).
async function ownedTabs(conn, name, state) {
  const owned = new Set(state?.tabs || []);
  const boundNow = readJson(targetPath(name));
  if (state && boundNow?.targetId) owned.add(boundNow.targetId);
  const all = await pages(conn);
  for (let grew = true; grew; ) {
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
  if (!name) die("usage: lb stop <session> [--keep-tab]");
  const state = readJson(statePath(name));
  if (!state) die(`no session ${name} was started by this helper. Run \`lb list\`.`);
  const keep = flags.includes("--keep-tab");
  const v = await version();
  let closed = 0;
  let kept = [];
  if (v) {
    const conn = await cdp(v.webSocketDebuggerUrl);
    const tabs = await ownedTabs(conn, name, state);
    ab(["--session", name, "close"]); // ends the daemon and its focus emulation
    if (keep) kept = tabs;
    else {
      for (const targetId of tabs) {
        await conn.send("Target.closeTarget", { targetId }).then(() => closed++, () => {});
      }
    }
    conn.close();
  } else {
    ab(["--session", name, "close"]);
  }
  for (const ext of ["target", "lock"]) fs.rmSync(path.join(socketDir(), `${name}.${ext}`), { force: true });
  fs.rmSync(statePath(name), { force: true });
  console.log(`stopped ${name}: closed ${closed} tab(s)${kept.length ? `, kept ${kept.join(", ")} open for David` : ""}${v ? "" : " (browser not reachable, nothing to close)"}`);
}

async function show(name) {
  const state = readJson(statePath(name));
  if (!state) die(`no session ${name} was started by this helper.`);
  const v = await needBrowser();
  const targetId = readJson(targetPath(name))?.targetId || state.tabs[0];
  const conn = await cdp(v.webSocketDebuggerUrl);
  await conn.send("Target.activateTarget", { targetId }).catch((e) => die(`could not show the tab: ${e.message}`));
  conn.close();
  console.log(`tab ${targetId} is now in front`);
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
    console.log(`${s.name}  ${s.mode}  ${alive}  started ${s.created}`);
  }
}

const [cmd, ...rest] = process.argv.slice(2);
const args = rest.filter((a) => !a.startsWith("--"));
const flags = rest.filter((a) => a.startsWith("--"));
const commands = { doctor, start: () => start(args[0]), stop: () => stop(args[0], flags), show: () => show(args[0]), list };
if (!commands[cmd]) {
  console.log(`usage: lb <command>
  doctor                     check the browser, agent-browser and this runtime
  start <agent>-<task-slug>  open a background tab, bind a new pinned session to it, print the command prefix
  show <session>             bring the session's tab to the front (human handoff only)
  stop <session> [--keep-tab]  end the session and close its tabs (or keep them for David)
  list                       sessions started by this helper

environment: LIVE_BROWSER_CDP (port, default 9222), LIVE_BROWSER_AB (agent-browser command)`);
  process.exit(cmd ? 1 : 0);
}
try {
  await commands[cmd]();
} catch (e) {
  die(e.message);
}
