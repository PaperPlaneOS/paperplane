// SPDX-License-Identifier: GPL-3.0-or-later
// The page in a real browser (tests/behaviour/test_xfer.py class Browser): headless Chrome driven over its
// DevTools protocol, through tests/behaviour/xfer/host_proxy.py.
//   node browser.mjs PORT USER PASS DIR    (CHROME: the browser's path)
// ONE_MB: one.gba's size in MiB (3). TOKEN: open the QR code's address (/?k=TOKEN) first, as a
// phone that scanned it: no password is ever asked for, and the token leaves the address bar.
import { spawn } from "node:child_process";
import { writeFileSync, mkdtempSync, readFileSync } from "node:fs";
const [port, user, pass, dir] = process.argv.slice(2);
const base = `http://127.0.0.1:${port}`;
const prof = mkdtempSync(dir + "/prof-");
// Its DevTools port: one Chrome picks for itself (written in its profile), never a fixed one, where a Chrome of the
// run before, still ending, answered instead and the run waited on it to its limit.
const chrome = spawn(process.env.CHROME || "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
  ["--headless=new", "--remote-debugging-port=0", `--user-data-dir=${prof}`, "--no-first-run",
   "--no-default-browser-check", "about:blank"], { stdio: "ignore" });
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
let ws, id = 0;
const pending = new Map(), dialogs = [], problems = [];
const oneMB = Number(process.env.ONE_MB || 3);
const token = process.env.TOKEN || "";
let authAsked = 0;
// The waits below end as soon as the browser or the page answers; their limits only catch a hang (Chrome's start and
// a 24 MB upload took over 10 s and 15 s on a loaded host).
let devtools = "";
for (let i = 0; i < 600 && !devtools; i++) {
  try { devtools = readFileSync(prof + "/DevToolsActivePort", "utf8").split("\n")[0].trim(); } catch {}
  if (!devtools) await sleep(200);
}
for (let i = 0; i < 600; i++) {
  try {
    const list = await (await fetch(`http://127.0.0.1:${devtools}/json/list`)).json();
    const pg = list.find((t) => t.type === "page");
    if (pg) { ws = new WebSocket(pg.webSocketDebuggerUrl); break; }
  } catch {}
  await sleep(200);
}
await new Promise((r) => (ws.onopen = r));
const send = (method, params = {}) => new Promise((res, rej) => {
  const n = ++id; pending.set(n, { res, rej }); ws.send(JSON.stringify({ id: n, method, params }));
});
ws.onmessage = async (ev) => {
  const m = JSON.parse(ev.data);
  if (m.id && pending.has(m.id)) { const p = pending.get(m.id); pending.delete(m.id); m.error ? p.rej(new Error(JSON.stringify(m.error))) : p.res(m.result); return; }
  if (m.method === "Fetch.requestPaused") send("Fetch.continueRequest", { requestId: m.params.requestId });
  if (m.method === "Fetch.authRequired") authAsked++;
  if (m.method === "Fetch.authRequired")
    send("Fetch.continueWithAuth", { requestId: m.params.requestId, authChallengeResponse: { response: "ProvideCredentials", username: user, password: pass } });
  if (m.method === "Page.javascriptDialogOpening") {
    const a = dialogs.shift() ?? { accept: false };
    console.log("dialog:", m.params.type, JSON.stringify(m.params.message), "->", JSON.stringify(a));
    send("Page.handleJavaScriptDialog", a);
  }
  if (m.method === "Runtime.exceptionThrown") problems.push("exception " + JSON.stringify(m.params.exceptionDetails.text));
  if (m.method === "Log.entryAdded" && m.params.entry.level === "error" && !/^Failed to load resource: the server responded with a status of (412|405|400) /.test(m.params.entry.text)) problems.push("log " + m.params.entry.text);
  if (m.method === "Runtime.consoleAPICalled" && m.params.type === "error") problems.push("console " + JSON.stringify(m.params.args));
};
await send("Fetch.enable", { handleAuthRequests: true, patterns: [{ urlPattern: "*" }] });
await send("Page.enable"); await send("Runtime.enable"); await send("Log.enable"); await send("DOM.enable");
const js = async (expr) => (await send("Runtime.evaluate", { expression: expr, returnByValue: true, awaitPromise: true })).result.value;
const until = async (expr, what, ms = 120000) => {
  const end = Date.now() + ms;
  while (Date.now() < end) { const v = await js(expr); if (v) return v; await sleep(100); }
  throw new Error("timed out: " + what + " msg=" + (await js("document.getElementById('msg').textContent")));
};
const names = () => js("Array.from(document.querySelectorAll('#list tbody td.name a')).map(a=>a.textContent).join('|')");
const msg = () => js("document.getElementById('msg').textContent");
const clear = () => js("document.getElementById('msg').textContent = ''");
const setFiles = async (sel, files) => {
  const { root } = await send("DOM.getDocument", { depth: -1 });
  const { nodeId } = await send("DOM.querySelector", { nodeId: root.nodeId, selector: sel });
  await send("DOM.setFileInputFiles", { nodeId, files });
};
const tick = (name) => js(`(()=>{for (const tr of document.querySelectorAll('#list tbody tr')) if (tr.querySelector('td.name a').textContent===${JSON.stringify(name)}) { const b=tr.querySelector('input'); b.click(); return b.checked; } return false;})()`);
const results = [];
const check = (ok, what) => { results.push((ok ? "PASS " : "FAIL ") + what); console.log((ok ? "PASS " : "FAIL ") + what); };
try {
  await send("Page.navigate", { url: base + (token ? "/?k=" + token : "/") });
  await until("document.querySelectorAll('#list tbody tr').length > 0", "first listing");
  if (token) {
    check((await js("location.href")) === base + "/", "the token left the address: " + (await js("location.href")));
    check(authAsked === 0, "no password asked for after the QR code's address");
  }
  check((await names()).includes("Roms"), "listing at GAMES: " + (await names()));
  check((await js("document.getElementById('free').textContent")).endsWith(" free"), "free space shown");
  // Upload one file
  writeFileSync(dir + "/one.gba", Buffer.alloc(oneMB << 20, 7));
  await clear();
  // The bar's width at every frame: it must never go back for the file.
  await js("window.__w = []; (function f(){ const s = document.getElementById('pfill').style.width; if (s && window.__w[window.__w.length-1] !== s) window.__w.push(s); requestAnimationFrame(f); })(); true");
  await setFiles("#pick", [dir + "/one.gba"]);
  await until("document.getElementById('msg').textContent === '1 uploaded'", "upload one", 240000);
  const widths = (await js("window.__w.map(w => parseInt(w)).join(',')")).split(",").map(Number);
  console.log("widths " + widths.join(","));
  check(widths.every((w, i) => i === 0 || w >= widths[i - 1]), "progress never goes back");
  check((await names()).includes("one.gba"), "one.gba listed");
  // New folder
    await clear();
dialogs.push({ accept: true, promptText: "Tests" });
  await js("document.getElementById('b-mkdir').click()");
  await until("document.getElementById('msg').textContent === 'Folder created'", "mkdir");
  check((await names()).includes("Tests"), "folder Tests listed");
  // Into it
  await js("[...document.querySelectorAll('#list tbody td.name a')].find(a=>a.textContent==='Tests').click()");
  await until("location.pathname === '/Tests/' && document.getElementById('empty').hidden === false", "into Tests");
  writeFileSync(dir + "/a.sav", "aaa"); writeFileSync(dir + "/b.sav", "bbb");
    await clear();
await setFiles("#pick", [dir + "/a.sav"]);
  await until("document.getElementById('msg').textContent === '1 uploaded'", "upload a");
  // a.sav again with b.sav: Replace? Cancel = skip it
  await clear();
  dialogs.push({ accept: false });
  await setFiles("#pick", [dir + "/a.sav", dir + "/b.sav"]);
  await until("document.getElementById('msg').textContent.startsWith('1 uploaded')", "upload with a clash");
  check((await msg()) === "1 uploaded. Skipped: 1 (Name taken)", "skipped clash message: " + (await msg()));
  // Replace on OK
  await clear();
  dialogs.push({ accept: true });
  await setFiles("#pick", [dir + "/a.sav"]);
  await until("document.getElementById('msg').textContent === '1 uploaded'", "replace a");
  await until("document.querySelectorAll('#list tbody tr').length === 2", "two files listed");
  check(true, "replace accepted");
  // Rename b.sav
  await tick("b.sav");
  check((await js("document.getElementById('sel').textContent")) === "1 selected", "1 selected");
  await clear();
  dialogs.push({ accept: true, promptText: "c.sav" });
  await js("document.getElementById('b-rename').click()");
  await until("document.getElementById('msg').textContent === 'Renamed'", "rename");
  check((await names()) === "a.sav|c.sav", "after rename: " + (await names()));
  // Rename onto a taken name
  await tick("c.sav");
  await clear();
  dialogs.push({ accept: true, promptText: "A.SAV" });
  await js("document.getElementById('b-rename').click()");
  await until("document.getElementById('msg').textContent === 'Name already in use'", "rename onto taken");
  check(true, "rename onto a taken name refused");
  // Bad name
  await clear();
  dialogs.push({ accept: true, promptText: "bad:name" });
  await js("document.getElementById('b-mkdir').click()");
  await until("document.getElementById('msg').textContent.startsWith(\"Can't contain\")", "bad name");
  check(true, "bad folder name: " + (await msg()));
  // Delete both
  await clear();
  await js("document.getElementById('all').click()");
  dialogs.push({ accept: true });
  await js("document.getElementById('b-delete').click()");
  await until("document.getElementById('msg').textContent === '2 deleted'", "delete 2");
  check((await names()) === "", "folder empty after delete");
  // Up by the crumb, then PaperPlane: read-only
  await js("document.querySelector('#crumbs a').click()");
  await until("location.pathname === '/'", "back to GAMES");
  await js("[...document.querySelectorAll('#list tbody td.name a')].find(a=>a.textContent==='PaperPlane').click()");
  await until("location.pathname === '/PaperPlane/'", "into PaperPlane");
  check((await js("document.getElementById('crumbs').textContent")).includes("(Read-only)"), "PaperPlane read-only");
  check(await js("document.getElementById('b-upload').disabled && document.getElementById('b-mkdir').disabled"), "upload and new folder greyed");
  check(!(await names()).includes("wifi") && !(await names()).includes("accounts"), "private folders hidden: " + (await names()));
  // Download link
  check((await js("[...document.querySelectorAll('#list tbody td.name a')].map(a=>a.getAttribute('href')).join(' ')")).includes("/PaperPlane/logs/"), "folder links");
  await js("history.back()");
  await until("location.pathname === '/' && [...document.querySelectorAll('#list tbody td.name a')].some(a=>a.textContent==='one.gba')", "history back");
  const href = await js("[...document.querySelectorAll('#list tbody td.name a')].find(a=>a.textContent==='one.gba').getAttribute('href')");
  const dl = await js(`fetch(${JSON.stringify(href)}).then(r=>r.status+' '+r.headers.get('content-disposition')+' '+r.headers.get('content-length'))`);
  check(dl === "200 attachment; filename=\"one.gba\"; filename*=UTF-8''one.gba " + (oneMB << 20), "download: " + dl);
} catch (e) {
  check(false, String(e));
}
check(problems.length === 0, "no console errors or CSP violations: " + JSON.stringify(problems));
if (token) check(authAsked === 0, "no password asked for in the whole visit: " + authAsked);
await send("Page.captureScreenshot", { format: "png" }).then((r) => writeFileSync(dir + "/page.png", Buffer.from(r.data, "base64")));
ws.close(); chrome.kill();
await new Promise((r) => { chrome.on("exit", r); setTimeout(r, 30000); }); // its end, before the next run's Chrome
console.log(results.filter((r) => r.startsWith("FAIL")).length ? "SOME FAILED" : "ALL PASSED");
process.exit(0);
