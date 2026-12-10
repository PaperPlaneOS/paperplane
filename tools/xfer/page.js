// SPDX-License-Identifier: GPL-3.0-or-later
/* PaperPlane file transfer page (ppxferd).
 * Lists a folder (GET <folder>/?pp=ls), and uploads (PUT), makes folders (MKCOL), renames
 * (MOVE), deletes (DELETE) through the same WebDAV the server offers. One upload at a time. */
"use strict";
(function () {
  var MAX = 4294967295; /* FAT32: 4 GiB less a byte */
  var cur = "", items = [], ro = false, free = 0, sel = {}, busy = false, xhr = null, stop = false;
  var $ = function (id) { return document.getElementById(id); };

  function url(path, dir) {
    if (!path) return "/";
    return "/" + path.split("/").map(encodeURIComponent).join("/") + (dir ? "/" : "");
  }
  function join(a, b) { return a ? a + "/" + b : b; }
  function size(n) {
    var u = ["bytes", "KB", "MB", "GB", "TB"], i = 0;
    if (n < 1024) return n + (n === 1 ? " byte" : " bytes");
    while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
    return n.toFixed(1) + " " + u[i];
  }
  function date(s) {
    var d = new Date(s * 1000), p = function (x) { return (x < 10 ? "0" : "") + x; };
    return d.getFullYear() + "-" + p(d.getMonth() + 1) + "-" + p(d.getDate()) + " " + p(d.getHours()) + ":" + p(d.getMinutes());
  }
  function say(text) { $("msg").textContent = text || ""; }
  function pathFromLocation() {
    var p = decodeURIComponent(location.pathname).replace(/^\/+|\/+$/g, "");
    return p;
  }
  function reasonOf(x) { return (x.getResponseHeader && x.getResponseHeader("X-PP-Reason")) || ""; }
  function textOf(x) { return ((x.responseText || "").split("\n")[0]) || ""; }
  function skipped(n, reasons) {
    var r = Object.keys(reasons);
    return "Skipped: " + n + (r.length === 1 && r[0] ? " (" + r[0] + ")" : "");
  }

  function load(path, push) {
    return fetch(url(path, true) + "?pp=ls", { cache: "no-store", credentials: "same-origin" }).then(function (r) {
      if (!r.ok) return r.text().then(function (t) { throw new Error(t.split("\n")[0] || "Can't open folder"); });
      return r.json();
    }).then(function (j) {
      cur = j.path; items = j.items; ro = !!j.ro; free = j.free; sel = {};
      if (push) history.pushState(null, "", url(cur, true));
      render();
    }).catch(function (e) {
      say(e && e.message && e.message !== "Failed to fetch" ? e.message : "Connection lost");
    });
  }

  function crumbs() {
    var nav = $("crumbs"), parts = cur ? cur.split("/") : [], at = "";
    nav.textContent = "";
    var add = function (label, path) {
      var a = document.createElement("a");
      a.textContent = label;
      a.onclick = function () { if (!busy) load(path, true); };
      nav.appendChild(a);
    };
    add("GAMES", "");
    parts.forEach(function (p) {
      at = join(at, p);
      nav.appendChild(document.createTextNode(" / "));
      add(p, at);
    });
    if (ro) {
      var s = document.createElement("span");
      s.className = "ro";
      s.textContent = "(Read-only)";
      nav.appendChild(s);
    }
  }

  function visible() { return items.filter(function (it) { return it[0].charAt(0) !== "."; }); }

  function render() {
    crumbs();
    var tb = document.querySelector("#list tbody");
    tb.textContent = "";
    var vis = visible();
    vis.forEach(function (it) {
      var name = it[0], dir = it[1], tr = document.createElement("tr");
      var cb = document.createElement("input");
      cb.type = "checkbox";
      cb.disabled = it[4] !== 0;
      cb.setAttribute("aria-label", name);
      cb.checked = !!sel[name];
      cb.onchange = function () { if (cb.checked) sel[name] = true; else delete sel[name]; update(); };
      var td0 = document.createElement("td"); td0.className = "c"; td0.appendChild(cb);
      var td1 = document.createElement("td"); td1.className = "name";
      var a = document.createElement("a");
      a.textContent = name;
      if (dir) {
        a.className = "dir";
        a.href = url(join(cur, name), true);
        a.onclick = function (e) { e.preventDefault(); if (!busy) load(join(cur, name), true); };
      } else {
        a.href = url(join(cur, name), false);
        a.setAttribute("download", name);
      }
      td1.appendChild(a);
      if (it[4]) {
        var t = document.createElement("span"); t.className = "tag"; t.textContent = it[4] === 1 ? "Protected" : "Read-only";
        td1.appendChild(t);
      }
      var td2 = document.createElement("td"); td2.className = "n"; td2.textContent = dir ? "" : size(it[2]);
      var td3 = document.createElement("td"); td3.className = "n m"; td3.textContent = date(it[3]);
      tr.appendChild(td0); tr.appendChild(td1); tr.appendChild(td2); tr.appendChild(td3);
      if (sel[name]) tr.className = "on";
      tb.appendChild(tr);
    });
    $("empty").hidden = vis.length !== 0;
    $("hint").hidden = ro;
    $("free").textContent = size(free) + " free";
    update();
  }

  function selected() { return Object.keys(sel); }

  function update() {
    var n = selected().length;
    $("sel").textContent = n ? n + " selected" : "";
    $("b-upload").disabled = busy || ro;
    $("b-folder").disabled = busy || ro;
    $("b-mkdir").disabled = busy || ro;
    $("b-rename").disabled = busy || n !== 1;
    $("b-delete").disabled = busy || n === 0;
    var boxes = document.querySelectorAll("#list tbody input");
    var any = false;
    Array.prototype.forEach.call(boxes, function (b) {
      if (!b.disabled) any = true;
      b.closest("tr").className = b.checked ? "on" : "";
    });
    $("all").disabled = busy || !any;
    $("all").checked = any && n > 0 && n === Array.prototype.filter.call(boxes, function (b) { return !b.disabled; }).length;
  }

  /* ---- requests ---- */

  function send(method, path, opts) {
    opts = opts || {};
    return new Promise(function (done) {
      var x = new XMLHttpRequest();
      xhr = x;
      x.open(method, path);
      Object.keys(opts.headers || {}).forEach(function (k) { x.setRequestHeader(k, opts.headers[k]); });
      if (opts.progress) x.upload.onprogress = function (e) { opts.progress(e.loaded); };
      x.onloadend = function () { xhr = null; done(x); };
      x.send(opts.body === undefined ? null : opts.body);
    });
  }

  function lowerNames() {
    var m = {};
    items.forEach(function (it) { m[it[0].toLowerCase()] = it; });
    return m;
  }

  /* ---- uploads ---- */

  function showProgress(on) { $("prog").hidden = !on; }

  function upload(files, dirs) {
    /* files: [{path, file}] relative to the folder shown; dirs: relative folder paths. */
    if (!files.length && !dirs.length) return;
    if (ro) { say("Read-only folder"); return; }
    var total = 0, reasons = {}, skip = 0, big = [];
    files = files.filter(function (f) {
      if (f.file.size > MAX) { big.push(f); return false; }
      total += f.file.size;
      return true;
    });
    if (big.length) { skip += big.length; reasons["Too large"] = 1; }
    if (total > free) { say("Not enough space"); return; }
    var have = lowerNames(), clash = [];
    /* What is there already at the top: a file of the same name, or a folder (merged into, its
       files of the same names replaced or skipped as the answer says). */
    files.concat(dirs.map(function (d) { return { path: d, dir: true }; })).forEach(function (f) {
      var top = f.path.split("/")[0];
      var it = have[top.toLowerCase()];
      var same = it && (f.path === top ? !!it[1] === !!f.dir : it[1]);
      if (same && clash.indexOf(top) < 0) clash.push(top);
    });
    var replace = true;
    if (clash.length) replace = confirm(clash.length === 1 ? "Replace " + clash[0] + "?" : "Replace " + clash.length + " items?");
    busy = true; stop = false; update();
    var base = cur, done = 0, bytes = 0, i = 0, n = files.length, failedDirs = {};
    dirs.sort(function (a, b) { return a.split("/").length - b.split("/").length; });
    showProgress(true);
    var end = function (why) {
      busy = false; showProgress(false);
      var t;
      if (why === "cancel") t = "Cancelled. " + done + " of " + n + " uploaded";
      else if (why) t = (done ? done + " of " + n + " uploaded. " : "") + why;
      else t = done + " uploaded" + (skip ? ". " + skipped(skip, reasons) : "");
      if (!why && !done && skip) t = skipped(skip, reasons);
      load(base, false).then(function () { say(t); });
    };
    var mk = function (k) {
      if (k >= dirs.length) return next();
      $("ptext").textContent = "Creating folders\u2026";
      send("MKCOL", url(join(base, dirs[k]), true)).then(function (x) {
        if (x.status !== 201 && x.status !== 405) { failedDirs[dirs[k]] = 1; }
        if (x.status === 0) return end("Connection lost");
        mk(k + 1);
      });
    };
    var next = function () {
      if (stop) return end("cancel");
      if (i >= files.length) return end("");
      var f = files[i++], parent = f.path.split("/").slice(0, -1).join("/");
      if (parent && failedDirs[parent]) { skip++; reasons["Not found"] = 1; return next(); }
      var name = f.path.split("/").pop();
      $("ptext").textContent = "Uploading " + i + " of " + n + ": " + name;
      var hdr = replace ? {} : { "If-None-Match": "*" };
      var best = 0;
      var show = function (sent) {
        /* Never back for one file, even if the browser sends its body again. */
        best = Math.min(Math.max(best, sent), f.file.size);
        sent = best;
        var all = total ? (bytes + sent) / total : 1;
        $("pfill").style.width = Math.min(100, Math.round(all * 100)) + "%";
        $("pbytes").textContent = size(bytes + sent) + " of " + size(total);
      };
      show(0);
      send("PUT", url(join(base, f.path), false), { body: f.file, headers: hdr, progress: show }).then(function (x) {
        if (stop || x.status === 0) return end(stop ? "cancel" : "Connection lost");
        bytes += f.file.size;
        if (x.status === 201 || x.status === 204) { done++; return next(); }
        if (x.status === 507) return end(textOf(x) || "Not enough space");
        skip++;
        reasons[reasonOf(x) || (x.status === 412 ? "Name taken" : "Error")] = 1;
        next();
      });
    };
    /* A small request first: a new login, if one is needed, comes before any file is sent. */
    fetch(url(base, true) + "?pp=ls", { cache: "no-store", credentials: "same-origin" }).then(function () { mk(0); },
      function () { end("Connection lost"); });
  }

  function fromList(list) {
    var files = [], dirs = {};
    Array.prototype.forEach.call(list, function (file) {
      var p = file.webkitRelativePath || file.name;
      files.push({ path: p, file: file });
      var parts = p.split("/");
      for (var k = 1; k < parts.length; k++) dirs[parts.slice(0, k).join("/")] = 1;
    });
    return { files: files, dirs: Object.keys(dirs) };
  }

  /* Dropped items: files, and folders read through the entries API. */
  function fromDrop(dt, cb) {
    var files = [], dirs = [], pending = 0;
    var finish = function () { if (--pending === 0) cb({ files: files, dirs: dirs }); };
    var walk = function (entry, path) {
      pending++;
      if (entry.isFile) {
        entry.file(function (f) { files.push({ path: path, file: f }); finish(); }, finish);
      } else if (entry.isDirectory) {
        dirs.push(path);
        var reader = entry.createReader();
        var more = function () {
          reader.readEntries(function (list) {
            if (!list.length) return finish();
            list.forEach(function (e) { walk(e, path + "/" + e.name); });
            more();
          }, finish);
        };
        more();
      } else {
        finish();
      }
    };
    var entries = [];
    if (dt.items && dt.items.length && dt.items[0].webkitGetAsEntry) {
      Array.prototype.forEach.call(dt.items, function (it) { var e = it.webkitGetAsEntry(); if (e) entries.push(e); });
    }
    if (!entries.length) { cb(fromList(dt.files)); return; }
    pending++;
    entries.forEach(function (e) { walk(e, e.name); });
    finish();
  }

  /* ---- the other actions ---- */

  function mkdir() {
    var name = prompt("New folder", "");
    if (!name) return;
    busy = true; update();
    send("MKCOL", url(join(cur, name), true)).then(function (x) {
      busy = false;
      if (x.status === 201) load(cur, false).then(function () { say("Folder created"); });
      else { update(); say(x.status ? textOf(x) : "Connection lost"); }
    });
  }

  function rename() {
    var old = selected()[0];
    var name = prompt("Rename", old);
    if (!name || name === old) return;
    busy = true; update();
    var dir = items.some(function (it) { return it[0] === old && it[1]; });
    send("MOVE", url(join(cur, old), dir), {
      headers: { Destination: location.origin + url(join(cur, name), dir), Overwrite: "F" }
    }).then(function (x) {
      busy = false;
      if (x.status === 201 || x.status === 204) load(cur, false).then(function () { say("Renamed"); });
      else { update(); say(x.status ? textOf(x) : "Connection lost"); }
    });
  }

  function remove() {
    var names = selected();
    if (!names.length) return;
    if (!confirm(names.length === 1 ? "Delete " + names[0] + "?" : "Delete " + names.length + " items?")) return;
    busy = true; update();
    var k = 0, done = 0, skip = 0, reasons = {};
    var dirOf = {};
    items.forEach(function (it) { dirOf[it[0]] = it[1]; });
    var next = function () {
      if (k >= names.length) {
        busy = false;
        var t = names.length === 1 && done === 1 ? "Deleted" : done + " deleted";
        if (skip) t = (done ? t + ". " : "") + skipped(skip, reasons);
        return load(cur, false).then(function () { say(t); });
      }
      var name = names[k++];
      $("msg").textContent = "Deleting\u2026";
      send("DELETE", url(join(cur, name), !!dirOf[name])).then(function (x) {
        if (x.status === 0) { busy = false; update(); return say("Connection lost"); }
        if (x.status === 204 || x.status === 200) done++;
        else { skip++; reasons[reasonOf(x) || "Error"] = 1; }
        next();
      });
    };
    next();
  }

  /* ---- wiring ---- */

  document.addEventListener("DOMContentLoaded", function () {
    if (!("webkitdirectory" in document.createElement("input")) || /iPhone|iPad|Android/.test(navigator.userAgent))
      $("b-folder").hidden = true;
    $("b-upload").onclick = function () { $("pick").value = ""; $("pick").click(); };
    $("b-folder").onclick = function () { $("pickdir").value = ""; $("pickdir").click(); };
    $("pick").onchange = function () { var u = fromList(this.files); upload(u.files, u.dirs); };
    $("pickdir").onchange = function () { var u = fromList(this.files); upload(u.files, u.dirs); };
    $("b-mkdir").onclick = mkdir;
    $("b-rename").onclick = rename;
    $("b-delete").onclick = remove;
    $("b-cancel").onclick = function () { stop = true; if (xhr) xhr.abort(); };
    $("all").onchange = function () {
      var on = this.checked;
      sel = {};
      visible().forEach(function (it) { if (on && it[4] === 0) sel[it[0]] = true; });
      Array.prototype.forEach.call(document.querySelectorAll("#list tbody input"), function (b) {
        if (!b.disabled) b.checked = on;
      });
      update();
    };
    var drop = $("drop");
    drop.addEventListener("dragover", function (e) {
      e.preventDefault();
      if (!busy && !ro) drop.className = "over";
    });
    drop.addEventListener("dragleave", function () { drop.className = ""; });
    drop.addEventListener("drop", function (e) {
      e.preventDefault();
      drop.className = "";
      if (busy) return;
      if (ro) { say("Read-only folder"); return; }
      fromDrop(e.dataTransfer, function (u) { upload(u.files, u.dirs); });
    });
    window.addEventListener("popstate", function () { if (!busy) load(pathFromLocation(), false); });
    window.addEventListener("beforeunload", function (e) { if (busy) { e.preventDefault(); e.returnValue = ""; } });
    load(pathFromLocation(), false);
  });
})();
