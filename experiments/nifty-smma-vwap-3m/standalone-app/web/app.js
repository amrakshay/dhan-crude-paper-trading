// The page. It only shows what the app on this computer reports; it never talks to Dhan or Telegram itself.
"use strict";
const $ = (s, r = document) => r.querySelector(s), $$ = (s, r = document) => [...r.querySelectorAll(s)];
const esc = v => String(v ?? "").replace(/[&<>"']/g, c => ({ "&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;" })[c]);
const NAMES = ["NIFTY", "BANKNIFTY", "SENSEX"], DAY = 125;                       // 3-minute candles from 09:15 to 15:30
const pad = n => String(n).padStart(2, 0), tm = i => { const m = 555 + 3 * i; return pad(m / 60 | 0) + ":" + pad(m % 60); };
const idx = t => (+t.slice(0, 2) * 60 + +t.slice(3, 5) - 555) / 3;                // "09:18" -> 1
const f2 = v => v == null ? "–" : v.toLocaleString("en-IN", { minimumFractionDigits:2, maximumFractionDigits:2 });
const MON = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], dm = d => d ? d.slice(8, 10) + " " + MON[+d.slice(5, 7) - 1] : "";
const N = v => v.toLocaleString("en-IN"), dur = s => s >= 3600 ? `${s / 3600 | 0} h ${s % 3600 / 60 | 0} m` : `${s / 60 | 0} m`;
const vol = v => v >= 1e7 ? (v / 1e7).toFixed(2) + " Cr" : v >= 1e5 ? (v / 1e5).toFixed(2) + " L" : N(Math.round(v));

// ---- talking to the app
async function api(path, body) {
  const r = await fetch("/api/" + path, body === undefined ? {} : { method:"POST", headers:{ "Content-Type":"application/json" }, body:JSON.stringify(body) });
  const j = await r.json(); if (!r.ok) throw new Error(j.error || "The app answered with an error."); return j;
}
const why = e => e instanceof TypeError ? "The app did not answer. Is it still running?" : e.message;
async function act(b, note, busy, fn) {                                           // a button that does something: busy text, then the result
  const t = b.textContent; b.disabled = true; b.textContent = busy; if (note) { note.className = "note"; note.textContent = ""; }
  try { const m = await fn(); if (note) { note.className = "note ok"; note.textContent = m || ""; } return true; }
  catch (e) { if (note) { note.className = "note bad"; note.textContent = why(e); } return false; }
  finally { b.disabled = false; b.textContent = t; }
}

// ---- what is known
let S = null, SET = null, page = "live", wizard = false, step = 0, lost = false;   // S = newest /api/state
let shape = "", listed = "", newest = null, known = null, candle = {}, freshAt = {}, waiting = [], waitFrom = 0;
let openChart = null, C = null, hover = null, whole = false, dayView = null, job = null, H = null;
const SRC = { today:new Map(), day:new Map(), replay:new Map() };                 // alerts by key, for the lists and dialogs
const phase = () => S?.phase, live = () => phase() == "watching", board = n => S.boards.find(b => b.index == n);

// ---- words for alerts
const cls = t => t == "CE" ? "call" : "put", sideTag = t => `<span class="tag ${cls(t)}">${t == "CE" ? "Bullish" : "Bearish"}</span>`, badge = (n, t) => `<span class="lv ${cls(t)} l${n}">${n}/3</span>`;
const combo = h => [h.cross && "Cross", h.break && "Break", h.st && (h.late ? `Supertrend ${h.late} candle${h.late > 1 ? "s" : ""} later` : "Supertrend")].filter(Boolean).join(" + ");
const groups = a => { const m = new Map(); [...a.hits].sort((p, q) => q.met - p.met).forEach(h => { const k = combo(h); m.set(k, [...(m.get(k) || []), h]); }); return [...m].map(([k, l]) => ({ k, l, n:l[0].met })); };
const best = a => Math.max(...a.hits.map(h => h.met)), byTime = (p, q) => q.candle.localeCompare(p.candle) || NAMES.indexOf(p.index) - NAMES.indexOf(q.index) || p.side.localeCompare(q.side);
const leadOf = a => groups(a)[0].l.reduce((p, q) => Math.abs(q.strike - a.spot) < Math.abs(p.strike - a.spot) ? q : p);   // strongest strike, nearest the spot
const pc = v => (Math.abs(v) < .05 ? "" : v < 0 ? "−" : "+") + Math.abs(v).toFixed(1) + "%", at = v => 50 + Math.sign(v) * Math.min(1, Math.sqrt(Math.abs(v) / 50)) * 50;
const since = (src, a, h, end) => `<div class="since num" data-m="${src}~${esc(a.key)}~${h.strike}~${end}"></div>`;
function fillSince() {
  $$("[data-m]").forEach(e => { if (!e.offsetParent) return; const [src, k, K, end] = e.dataset.m.split("~"), a = SRC[src].get(k), h = a?.hits.find(h => h.strike == K); if (!h) return;
    if (h.now == null) { e.textContent = "Not recorded"; return; } const p = v => (v / h.price - 1) * 100, [now, hi, lo] = [p(h.now), p(h.high), p(h.low)];
    e.innerHTML = `<span>${h.strike} ${h.typ}</span><span class="rng"><i style="left:${at(lo)}%;right:${100 - at(hi)}%"></i><u style="left:${at(now)}%"></u></span><b>${pc(now)} ${end}</b><span>high ${pc(hi)}</span><span>low ${pc(lo)}</span>`; });
}
const strikes = g => `${g.l.map(h => h.strike).join(", ")} ${g.l[0].typ}`;
const rows = (src, l, tail, end) => l.map(a => `<tr class="go" tabindex="0" data-a="${src}~${esc(a.key)}"><td class="num">${esc(a.candle)}</td><td><b>${esc(a.index)}</b></td><td>${sideTag(a.side)}</td><td>${groups(a).map(g => `<div class="g">${badge(g.n, a.side)}<span class="num">${strikes(g)}</span><span class="dim">${g.k}</span></div>`).join("")}</td><td>${since(src, a, leadOf(a), end)}</td>${tail(a)}</tr>`).join("");
const sentTag = a => a.sent === true ? '<span class="tag ok">Sent</span>' : a.sent === false ? '<span class="tag bad">Not sent</span>' : `<span class="dim">${S.sending ? "Not confirmed" : "Test mode"}</span>`;

// ---- live boards
const pct = c => c.smma == null || c.vwap == null ? null : (c.smma / c.vwap - 1) * 100;
const SHOWS = ["watching", "closed", "stopped", "token", "holiday"];               // times when the last checked candle may be shown
function boards() {
  const show = SHOWS.includes(phase());
  $("#boards").innerHTML = S.boards.map(b => {
    const sig = c => show && b.candle && c.sig, hot = b.cells.filter(sig), top = Math.max(0, ...hot.map(c => c.sig.met)), lead = hot.find(c => c.sig.met == top), cell = new Map(b.cells.map(c => [c.strike + c.typ, c])), fresh = Date.now() - (freshAt[b.index] || 0) < 3200;
    const one = (K, t) => { const c = cell.get(K + t); if (!c) return `<div class="cell ${cls(t)}"><span class="p dim">–</span></div>`; const s = sig(c); return `<button class="cell ${cls(t)} ${s ? "hit l" + s.met : ""} ${s && fresh ? "fresh" : ""}" data-c="${b.index}|${K}|${t}" aria-label="${b.index} ${K} ${t} chart${s ? `, ${s.met} of 3 conditions met: ${combo(s)}` : ""}"><span class="p num"></span><span class="s"></span><span class="beam"><i></i></span></button>`; };
    const ladder = b.strikes.length ? [...b.strikes].reverse().map(K => `<div class="lrow ${K == b.atm ? "atm" : ""}">${one(K, "CE")}<div class="k num">${K}${K == b.atm ? "<small>ATM</small>" : ""}</div>${one(K, "PE")}</div>`).join("") : `<p class="empty">Getting the strikes from Dhan…</p>`;
    return `<article class="board ${lead ? cls(lead.typ) + " b" + top : ""} ${live() ? "" : "frozen"} ${b.width > 3 ? "dense" : ""}" data-x="${b.index}"><div class="bh"><div><h2>${b.index}</h2><span class="dim small">${b.expiry ? `${dm(b.expiry)}, ${b.period || ""}` : ""}</span></div><div class="r"><div class="spot num"></div><span class="small num chg"></span></div></div><svg class="spark" viewBox="0 0 300 40" preserveAspectRatio="none" aria-hidden="true"></svg><div class="near"></div><div class="meter"><div class="ml num"><span>Calls <b class="mc"></b></span><span class="lean"></span><span><b class="mp"></b> Puts</span></div><div class="mb"><i></i></div></div><div class="ladder">${ladder}</div></article>`;
  }).join("") || `<div class="panel empty">No index is switched on. Choose one in Settings.</div>`;
}
function paint() {                                                                 // every second: text and dots only, nothing is rebuilt
  const pre = phase() == "before", show = SHOWS.includes(phase());
  S.boards.forEach(b => {
    const el = $(`.board[data-x="${b.index}"]`); if (!el) return;
    $(".spot", el).textContent = f2(b.spot); const c = $(".chg", el), ch = b.spot != null && b.prev_close ? b.spot - b.prev_close : null;
    c.textContent = pre ? "Opens 09:15" : ch == null ? "" : (ch >= 0 ? "▲ " : "▼ ") + f2(Math.abs(ch)) + ` (${(ch / b.prev_close * 100).toFixed(2)}%)`; c.style.color = pre ? "var(--ink2)" : ch >= 0 ? "var(--ok)" : "var(--bad)";
    const v = [...b.spark.map(p => p[1]), ...(live() && b.spot ? [b.spot] : [])], lo = Math.min(...v), hi = Math.max(...v), pt = v.map((p, j) => (j * 300 / (v.length - 1 || 1)).toFixed(1) + "," + (37 - (p - lo) / (hi - lo || 1) * 34).toFixed(1)).join(" ");
    $(".spark", el).innerHTML = v.length < 2 ? "" : `<polygon points="0,40 ${pt} 300,40" fill="var(--accent)" opacity=".12"/><polyline points="${pt}" fill="none" stroke="var(--accent)" stroke-width="1.6" vector-effect="non-scaling-stroke"/>`;
    const known = b.cells.filter(c => pct(c) != null), n = b.strikes.length, up = t => known.filter(c => c.typ == t && pct(c) > 0).length, U = up("CE"), P = up("PE"), off = !known.length;
    $(".mb", el).className = "mb" + (off ? " off" : ""); $(".mb i", el).style.width = (off || !(U + P) ? 50 : U / (U + P) * 100) + "%"; $(".mc", el).textContent = off ? "" : `${U}/${n}`; $(".mp", el).textContent = off ? "" : `${P}/${n}`; $(".lean", el).textContent = off ? "" : U == P ? "Even" : U > P ? "Bulls lead" : "Bears lead";
    const near = known.filter(c => pct(c) <= 0).sort((p, q) => pct(q) - pct(p))[0], full = show && b.candle ? b.cells.filter(c => c.sig?.met == 3) : [];
    $(".near", el).innerHTML = b.problem && phase() != "token" ? `<span class="prob" title="${esc(b.problem)}">${esc(b.problem)}</span>` : pre ? "First check at 09:18:20" : phase() == "holiday" ? "No trading today" : full.length ? `${badge(3, full[0].typ)} All 3 met: <b class="num">${full.map(c => c.strike + " " + c.typ).join(", ")}</b>` : near ? `Closest to a cross: <b class="num">${near.strike} ${near.typ}</b>, <span class="num">${Math.abs(pct(near)).toFixed(2)}%</span> away` : known.length ? "All strikes are above VWAP" : "Waiting for the first check";
    const sigs = show && b.candle;
    b.cells.forEach(c => { const q = $(`[data-c="${b.index}|${c.strike}|${c.typ}"]`, el); if (!q) return; const P = $(".p", q), d = $("i", q), p = c.price, g = pct(c), was = +P.dataset.v || p, s = sigs && c.sig;
      const txt = p == null ? "–" : p >= 1000 ? p.toLocaleString("en-IN", { minimumFractionDigits:1, maximumFractionDigits:1 }) : f2(p); if (P.textContent && P.textContent != txt) { P.className = "p num " + (p > was ? "up" : "dn"); setTimeout(() => P.className = "p num", 90); } P.textContent = txt; P.dataset.v = p ?? "";
      $(".s", q).innerHTML = s ? [["C", s.cross], ["B", s.break], ["S", s.st]].map(([l, y]) => `<b class="pip ${y ? "y" : ""}">${l}</b>`).join("") : c.st == null ? "" : c.st ? "▲" : "▼";
      d.hidden = g == null; if (g != null) { d.style.left = 50 + Math.sign(g) * Math.min(46, Math.sqrt(Math.abs(g)) * 13) + "%"; d.className = g > 0 ? "over" : g > -.25 ? "close" : ""; } });
  });
}

// ---- header and banners
const secs = () => Math.max(0, Math.round((new Date(S.next_check) - new Date(S.now)) / 1000));
function head() {
  const p = phase(), t = S.token, left = secs(), sent = S.alerts.filter(a => a.sent === true).length, bad = p == "token";
  $("#cd").textContent = { watching:left ? `${left / 60 | 0}:${pad(left % 60)}` : "Now", before:"09:18:20", token:"Paused", stopped:"Stopped", closed:"Closed", holiday:"Holiday" }[p] || "";
  $("#cdl").textContent = { watching:left ? "to next check" : "checking", before:"first check", token:"token problem", stopped:"no checks", closed:"until the next market day", holiday:"no trading today" }[p] || "";
  $("#ring").setAttribute("stroke-dasharray", (p == "watching" ? (180 - Math.min(180, left)) / 1.8 : 0) + " 100");
  const old = p == "watching" && (S.price_age == null || S.price_age > 15); $("#dled").className = "led " + (bad ? "bad" : p == "stopped" ? "off" : old ? "warn" : "beat");
  $("#dchip").innerHTML = bad ? `<b>Dhan</b>${{ expired:"Expired", refused:"Refused", missing:"No token" }[t.state] || "Problem"}` : `<b>Dhan ${p == "watching" ? old ? "prices stopped" : "live" : "ready"}</b><span class="num">${t.hours_left == null ? "" : dur(t.hours_left * 3600 | 0) + " left"}</span>`;
  const fail = S.alerts.some(a => a.sent === false); $("#tled").className = "led " + (!S.sending ? "off" : fail ? "bad" : ""); $("#tchip").textContent = !S.sending ? "Off (test mode)" : fail ? `${S.alerts.filter(a => a.sent === false).length} not sent` : sent ? sent + " sent today" : "Connected";
  $("#power").textContent = p == "stopped" ? "Start" : "Stop"; $("#power").className = "btn" + (p == "stopped" ? "" : " quiet");
  $('[data-p="health"]').classList.toggle("alarm", bad || fail || !!S.problem || S.boards.some(b => b.problem));
  if (page == "settings") live2settings();
}
function banners() {
  const p = phase(), o = [], T = S?.token.state, fix = page != "settings" ? '<button class="btn quiet" data-goto="settings">Update token</button>' : "";
  if (lost) o.push(["bad", "The app is not answering. If its window was closed, start it again; this page reconnects by itself."]);
  else if (S) {
    if (S.problem) o.push(["bad", esc(S.problem)]);
    if (p == "token" && page != "health") o.push(["bad", { expired:"Alerts are paused: the Dhan token has expired. Paste a new one to continue.", refused:"Alerts are paused: Dhan refused the token. Paste a new one to continue.", missing:"Alerts are paused: there is no Dhan token. Paste one to continue." }[T] || "Alerts are paused: Dhan token problem.", fix]);
    if (p == "stopped" && page != "health") o.push(["warn", "Watching is stopped, so no alerts will be sent."]);
    if (!S.sending) o.push(["warn", "Test mode: alerts are shown here but not sent to Telegram."]);
  }
  document.body.classList.toggle("lost", lost); if (lost && S) { $("#cd").textContent = "No answer"; $("#cdl").textContent = "from the app"; }
  const html = o.map(([c, m, b]) => `<div class="banner ${c}"><b>${m}</b>${b || ""}</div>`).join(""); if ($("#banners").dataset.h != html) { $("#banners").innerHTML = html; $("#banners").dataset.h = html; }
}

// ---- lists and the strip of the day
function lists() {
  const l = [...SRC.today.values()].sort(byTime), sent = l.filter(a => a.sent === true).length, miss = l.filter(a => a.sent === false).length;
  $("#feedn").textContent = S.sending ? sent + " sent" + (miss ? `, ${miss} not sent` : "") : l.length + " found";
  $("#feed").innerHTML = l.map(a => `<li class="${newest?.has(a.key) ? "new" : ""}"><button data-a="today~${esc(a.key)}"><div class="row"><span><b>${esc(a.index)}</b> ${sideTag(a.side)}</span><span class="dim num">${esc(a.candle)}</span></div>${groups(a).map(g => `<div class="small g">${badge(g.n, a.side)}<span><span class="num">${strikes(g)}</span><br><span class="dim">${g.k}</span></span></div>`).join("")}${a.sent === false ? '<div class="g"><span class="tag bad">Not sent to Telegram</span></div>' : ""}${since("today", a, leadOf(a), a.final ? "at close" : "now")}</button></li>`).join("") || `<li class="empty">Alerts appear here as they are sent.</li>`;
  timeline(l); table(); fillSince();
}
function table() {
  const today = !dayView, l = [...SRC[today ? "today" : "day"].values()].sort(byTime), f = l.filter(a => (!$("#fi").value || a.index == $("#fi").value) && (!$("#fs").value || a.side == $("#fs").value) && best(a) >= +$("#fc").value);
  $("#an").textContent = f.length + (f.length == 1 ? " alert" : " alerts") + (today && live() ? ", updating live" : "");
  $("#atab").innerHTML = rows(today ? "today" : "day", f, a => `<td>${sentTag(a)}</td>`, today && !l[0]?.final ? "now" : "at close") || `<tr><td colspan="6" class="empty">${l.length ? "No alerts for this choice." : today ? "No alerts yet today." : "No alerts were saved for this day."}</td></tr>`;
}
function timeline(l) {
  const m = new Map(); l.forEach(a => { const k = a.candle + "|" + a.side, o = m.get(k) || { a:[], n:0 }; o.a.push(a); o.n = Math.max(o.n, best(a)); m.set(k, o); });
  const done = Math.max(0, ...S.boards.map(b => b.candle ? idx(b.candle) + 1 : 0));
  $("#tl").innerHTML = `<div class="tr"><div class="done" style="width:${done / DAY * 100}%"></div>${[...m].map(([k, o]) => { const [c, t] = k.split("|"), w = `${c} ${t == "CE" ? "bullish" : "bearish"}: ${o.a.map(a => a.index).join(", ")}, best ${o.n}/3`; return `<button class="${cls(t)} l${o.n}" style="left:${idx(c) / DAY * 100}%;--h:${[0, 34, 62, 92][o.n]}%" data-t="${k}" title="${w}" aria-label="${w}"></button>`; }).join("")}</div>${[0, 15, 35, 55, 75, 95, 115, 125].map(i => `<span class="num" style="left:${i / DAY * 100}%">${tm(i)}</span>`).join("")}`;
}

// ---- new state every second
function take(s) {
  const first = !S; S = s; lost = false;
  const add = s.alerts.filter(a => !SRC.today.has(a.key)); SRC.today = new Map(s.alerts.map(a => [a.key, a]));
  s.boards.forEach(b => { if (!first && candle[b.index] && b.candle && b.candle != candle[b.index]) freshAt[b.index] = Date.now(); candle[b.index] = b.candle; });
  if (!first && add.length) { newest = new Set(add.map(a => a.key)); setTimeout(() => newest = null, 900); if (live()) { if (!waiting.length) waitFrom = Date.now(); waiting.push(...add.filter(a => best(a) == 3)); } }
  if (wizard) return;
  if (s.phase == "setup") return startWizard();
  render();
  // indices are checked a few seconds apart; one card shows them all
  if (waiting.length) { const last = waiting.map(a => a.candle).sort().at(-1); if (S.boards.every(b => b.candle >= last || b.problem) || Date.now() - waitFrom > 20000) { const w = waiting.filter(a => a.candle == last); waiting = []; moment(w); } }
}
function render() {
  $("#boot").hidden = true; $$(".top > *:not(.brand)").forEach(e => e.hidden = wizard || !S);
  $$("[data-page]").forEach(s => s.hidden = !S || s.dataset.page != (wizard ? "setup" : page)); $$("#nav button").forEach(b => b.dataset.p == page ? b.setAttribute("aria-current", "page") : b.removeAttribute("aria-current"));
  banners(); if (wizard || !S) return;
  const sh = JSON.stringify([S.phase, S.boards.map(b => [b.index, b.expiry, b.candle, b.strikes, b.width, b.cells.map(c => [c.typ, c.sig])])]); if (sh != shape) { shape = sh; boards(); }
  const li = JSON.stringify([S.phase, S.sending, S.boards.map(b => b.candle), S.alerts.map(a => [a.key, a.sent, a.final])]); if (li != listed) { listed = li; lists(); } else fillSince();
  if (page == "live") paint(); head();
}
async function beat() {
  try { take(await api("state")); if (openChart && $("#dlg").open) loadChart(); }
  catch (e) { if (e instanceof TypeError || !S) { lost = true; $("#boot").textContent = "The app is not answering. Start it, and this page connects by itself."; banners(); } else console.error(e); }
  setTimeout(beat, 1000);
}
async function slow() {                                                            // pages that need more than the live state
  try { if (S && !wizard) { if (page == "health") health(await api("health")); if (page == "activity") log((await api("log" + ($("#only").checked ? "?problems=1" : ""))).entries); if (page == "replay" && job?.state == "running") replay(await api("replay")); } } catch { /* the banner says so */ }
  clearTimeout(slow.t); slow.t = setTimeout(slow, 1000);
}
function go(p) { page = p; render(); if (p == "settings") loadSettings(); if (p == "replay" && !job) api("replay").then(replay).catch(() => {}); fillSince(); slow(); }

// ---- activity
function log(l) { $("#log").innerHTML = l.map(e => `<span class="${{ error:"e", warning:"w" }[e.level] || ""}">${esc(e.at.slice(0, 10) == S.now.slice(0, 10) ? e.at.slice(11, 19) : e.at.slice(0, 10) + " " + e.at.slice(11, 19))}  ${esc(e.msg)}</span>`).join("\n") || "Nothing here."; }

// ---- settings
async function loadSettings() { try { SET = await api("settings"); settings(); } catch (e) { $("#inote").className = "note bad"; $("#inote").textContent = why(e); } }
const switches = () => SET.indices.map(x => `<input type="checkbox" class="switch" data-on="${x.index}" ${x.on ? "checked" : ""} aria-label="Watch ${x.index}">`);
function settings() {
  const sw = switches();
  $("#itab").innerHTML = SET.indices.map((x, i) => { const b = board(x.index); return `<tr><td>${sw[i]}</td><td><b>${x.index}</b></td><td class="num" data-now="${x.index}">–</td><td data-exp="${x.index}">${b?.expiry ? `${dm(b.expiry)}, ${b.period}` : "–"}</td><td><select data-w="${x.index}" style="width:84px" aria-label="Strikes each side for ${x.index}">${[1, 2, 3, 4, 5].map(w => `<option ${w == x.strikes ? "selected" : ""}>${w}</option>`).join("")}</select></td></tr>`; }).join("");
  const r = SET.indices.filter(x => x.on).reduce((s, x) => s + 1 + 2 * (2 * x.strikes + 1), 0); $("#load").textContent = `${r} charts read per candle, about ${Math.round(r * .29)} s of every 180 s`;
  $("#dend").innerHTML = SET.dhan.ending ? `Access token ending <b>…${esc(SET.dhan.ending)}</b>` : "No access token yet"; $("#renew").checked = SET.dhan.auto_renew;
  $("#tbot").placeholder = SET.telegram.ending ? `Saved, ending …${SET.telegram.ending}` : "Paste the bot token"; if (document.activeElement != $("#tchat")) $("#tchat").value = SET.telegram.chat_id || ""; $("#ttag").innerHTML = SET.telegram.ending && SET.telegram.chat_id ? '<span class="tag ok">Saved</span>' : '<span class="tag bad">Not set up</span>'; live2settings();
}
function live2settings() {
  $$("[data-now]").forEach(e => e.textContent = f2(board(e.dataset.now)?.spot)); const t = S.token; $("#dtag").innerHTML = t.state == "ok" ? '<span class="tag ok">Working</span>' : `<span class="tag bad">${{ expired:"Expired", refused:"Refused", missing:"Missing" }[t.state]}</span>`;
  $("#dexp").textContent = t.expires == null ? "" : t.state == "expired" ? "Expired" : dur(t.hours_left * 3600 | 0) + " left";
}
let saving = Promise.resolve();                                                    // one save at a time, so quick clicks cannot overtake each other
function saveSettings(change) {
  const n = $("#inote"), one = async () => { try { SET = await api("settings", change()); n.className = "note ok"; n.textContent = "Saved. The live page follows within a few seconds."; } catch (e) { n.className = "note bad"; n.textContent = why(e); SET = await api("settings").catch(() => SET); } settings(); };
  return saving = saving.then(one);
}
const saveToken = (b, input, note) => act(b, note, "Checking with Dhan…", async () => { SET = await api("dhan-token", { token:input.value }); input.value = ""; if (!wizard) settings(); return "Dhan accepted the token. Saved."; });
const saveTelegram = (b, bot, chat, note, quiet) => act(b, note, "Checking…", async () => { const j = {}; if (bot.value.trim()) j.bot_token = bot.value; if (chat.value.trim()) j.chat_id = chat.value; SET = await api("telegram", j); bot.value = ""; if (!wizard) settings(); return quiet ? "" : "Saved. Send a test message to be sure it arrives."; });
const testMessage = (b, note) => act(b, note, "Sending…", async () => { await api("telegram/test", {}); return "Sent. Look for it in Telegram."; });
async function findGroup(b, bot, chat, note) {
  let l = []; const pick = g => { chat.value = g.id; note.className = "note ok"; note.textContent = `Using "${g.title || g.id}". Now send a test message.`; };
  if (!await act(b, note, "Looking…", async () => { l = (await api("telegram/groups", bot.value.trim() ? { bot_token:bot.value } : {})).groups; })) return;
  if (l.length == 1) return pick(l[0]);
  if (!l.length) { note.className = "note bad"; note.textContent = "No group found yet. Add the bot to your group, then press this again. If it is already in the group, remove it and add it again."; return; }
  note.className = "note"; note.textContent = "Which one? ";
  l.forEach(g => { const x = document.createElement("button"); x.className = "btn quiet"; x.textContent = g.title || g.id; x.onclick = () => pick(g); note.append(x, " "); });
}

// ---- first-time setup
const WIZ = [["Dhan", "Check and continue"], ["Telegram", "Continue"], ["Indices", "Start watching"]];
async function startWizard() { wizard = true; try { SET = await api("settings"); step = !SET.dhan.ending ? 0 : S.sending && !(SET.telegram.ending && SET.telegram.chat_id) ? 1 : 2; render(); wiz(); } catch { wizard = false; } }
function wiz() {
  const has = [SET.dhan.ending, SET.telegram.ending][step];
  $("#steps").innerHTML = WIZ.map((w, i) => `<span class="${i <= step ? "on" : ""}">${i + 1}. ${w[0]}</span>`).join("");
  $("#wiz").innerHTML = [`<ol><li>Open web.dhan.co, then My Profile, then Access DhanHQ APIs.</li><li>Check that the Data APIs subscription is active.</li><li>Generate an access token and paste it here.</li></ol><div class="form"><label class="f">Access token<input type="password" id="w1" autocomplete="off" placeholder="${has ? `Saved, ending …${esc(has)}` : "Paste the token"}"></label><label class="line"><span>Renew the token automatically<br><span class="dim small">Turn off if another program uses the same token</span></span><input type="checkbox" class="switch" id="wrenew" ${SET.dhan.auto_renew ? "checked" : ""}></label></div>`,
    `<ol><li>In Telegram, message @BotFather, send /newbot and copy the bot token.</li><li>Paste it below.</li><li>In Telegram, add the bot to your alerts group. In a channel, make it an admin.</li><li>Press Find my group, then send a test message.</li></ol><div class="form"><label class="f">Bot token<input type="password" id="w2" autocomplete="off" placeholder="${has ? `Saved, ending …${esc(has)}` : ""}"></label><label class="f">Group or channel id<input type="text" id="w3" autocomplete="off" placeholder="-1001234567890" value="${esc(SET.telegram.chat_id || "")}"></label><div class="acts"><button class="btn quiet" id="wfind">Find my group</button><button class="btn quiet" id="wtest">Save and send test message</button></div></div>`,
    `<p class="dim" style="margin-bottom:10px">You can change this later in Settings. Watching starts by itself each time you open the app.</p>` + SET.indices.map((x, i) => { const b = board(x.index); return `<label class="pick">${switches()[i]}<div><b>${x.index}</b><br><span class="dim small">${b?.expiry ? `${dm(b.expiry)} expiry, ${b.period}` : "Nearest expiry"}</span></div></label>`; }).join("")][step] +
    `<p class="note" id="wnote" role="status" style="margin-top:12px"></p><div class="line">${step ? '<button class="btn quiet" id="back">Back</button>' : "<span></span>"}<button class="btn" id="next">${WIZ[step][1]}</button></div>`;
}
async function next(b) {
  const note = $("#wnote"); let ok = true;
  if (step == 0) { const on = $("#wrenew").checked; if (on != SET.dhan.auto_renew) ok = await act(b, note, "Saving…", async () => { SET = await api("settings", { auto_renew:on }); }); if (ok && ($("#w1").value || !SET.dhan.ending)) ok = await saveToken(b, $("#w1"), note); }   // renewal is set first, so a token shared with another program is never swapped
  if (step == 1 && S.sending && (!$("#w2").value && !SET.telegram.ending || !$("#w3").value)) { note.className = "note bad"; note.textContent = "Both the bot token and the group id are needed."; return; }
  if (step == 1 && ($("#w2").value || $("#w3").value != (SET.telegram.chat_id || "") || S.sending && !SET.telegram.ending)) ok = await saveTelegram(b, $("#w2"), $("#w3"), note, true);
  if (!ok) return; if (step < 2) { step++; return wiz(); }
  if (!SET.indices.some(x => x.on)) { note.className = "note bad"; note.textContent = "Switch on at least one index."; return; }
  if (await act(b, note, "Starting…", async () => { await api("settings", { indices:SET.indices.filter(x => x.on).map(x => x.index) }); await api("watching", { on:true }); S = await api("state"); })) { wizard = false; page = "live"; shape = listed = ""; render(); }
}

// ---- replay
const replayEnd = () => job?.day == S.now.slice(0, 10) && live() ? "now" : "at close";
function replay(j) {
  job = j; const run = j.state == "running", o = $("#rout"); $("#rgo").textContent = run ? "Stop" : "Run replay"; $("#rgo").className = "btn" + (run ? " quiet" : "");
  if (j.state == "idle") return;
  if (run) { o.innerHTML = `<p>Reading charts for ${esc(j.indices.join(", "))}, ${dm(j.day)}: ${j.total ? `${j.done} of ${j.total}` : "starting"}</p><div class="prog"><i style="width:${j.total ? j.done / j.total * 100 : 0}%"></i></div>`; return; }
  if (j.state == "failed") { o.innerHTML = `<p class="note bad">${esc(j.error)}</p>`; return; } if (j.state == "stopped") { o.innerHTML = `<p class="empty">Replay stopped.</p>`; return; }
  const l = j.result.alerts; SRC.replay = new Map(l.map(a => [a.key, a]));
  o.innerHTML = `<p style="margin-bottom:8px"><b>${l.length} alert${l.length == 1 ? "" : "s"}</b> would have been sent for ${esc(j.indices.join(", "))} on ${dm(j.day)}.</p>${j.result.notes.map(n => `<p class="dim small" style="margin-bottom:8px">${esc(n)}</p>`).join("")}${l.length ? `<div class="scroll"><table><thead><tr><th>Candle</th><th>Index</th><th>Side</th><th>Conditions met and strikes</th><th>Since the alert</th></tr></thead><tbody>${rows("replay", [...l].sort(byTime), () => "", replayEnd())}</tbody></table></div>` : ""}`; fillSince();
}

// ---- health
function health(h) {
  H = h; const p = h.phase, T = h.token, bad = p == "token", off = p == "stopped", idle = ["before", "closed", "holiday"].includes(p), on = h.indices.filter(x => x.on), prob = on.find(x => x.problem), c = h.checks, E = h.errors, tot = k => Object.values(E).reduce((q, e) => q + e[k], 0), err = tot("errors"), wrn = tot("warnings"), tg = h.telegram, sy = h.system, old = p == "watching" && (h.price_age == null || h.price_age > 15), fail = tg.last && !tg.last[0];
  const words = { expired:"the Dhan token has expired", refused:"Dhan refused the token", missing:"there is no Dhan token" }[T.state];
  const v = bad ? ["bad", `Alerts are paused: ${words}`] : S.problem ? ["bad", "The settings file has a problem"] : off ? ["off", "Stopped by you. Everything is ready to start"] : fail && h.sending ? ["bad", "Telegram did not accept the last message"] : prob ? ["warn", `${prob.index} is having trouble, trying again`] : old ? ["warn", "Live prices have stopped. Alerts still work"] : p == "before" ? ["beat", "Ready. Waiting for the market to open"] : p == "closed" ? ["beat", "Everything is ready. The market is closed"] : p == "holiday" ? ["beat", "No trading today. Everything is ready"] : ["beat", "Everything is working"];
  $("#hled").className = "led " + v[0]; $("#hv").textContent = v[1]; $("#hat").textContent = "Now " + S.now.slice(11, 19); $("#hfix").hidden = !bad;
  const at0 = on.map(x => x.at).filter(Boolean).sort().at(-1), last = c.times.at(-1), tried = c.done + c.missed, renew = T.hours_left - 20;
  $("#tiles").innerHTML = [
    ["Live prices", bad ? "bad" : off || idle ? "off" : old ? "warn" : "", bad ? "No prices" : off ? "Stopped" : idle ? "Waiting" : h.price_age == null ? "None yet" : `${h.price_age.toFixed(1)} s old`, off || idle || h.price_ms == null ? "Asked once a second when open" : `Dhan answers in ${(h.price_ms / 1000).toFixed(2)} s`],
    ["Candle checks", bad ? "bad" : off || !tried ? "off" : c.missed ? "warn" : "", bad ? "Paused" : tried ? `${c.done} of ${tried} done` : "None yet", last ? `Last ${last[0]} candle (${last[1].toFixed(1)} s)` : p == "before" ? "First at 09:18:20" : "None today"],
    ["Telegram", !h.sending ? "off" : tg.failed || fail ? "bad" : "", !h.sending ? "Off (test mode)" : `${tg.sent} sent, ${tg.failed} failed`, tg.waiting ? `${tg.waiting} waiting` : tg.last ? `Last ${new Date(tg.last[1] * 1000).toTimeString().slice(0, 8)}` : "Nothing sent since the start"],
    ["Dhan token", bad ? "bad" : T.hours_left < 2 ? "warn" : "", bad ? { expired:"Expired", refused:"Refused", missing:"Missing" }[T.state] : T.hours_left == null ? "Working" : dur(T.hours_left * 3600 | 0) + " left", bad ? "Alerts are paused" : !SET || SET.dhan.auto_renew ? renew > 0 ? `Renews itself in ${dur(renew * 3600 | 0)}` : "Renews itself soon" : "Automatic renewal is off"],
    ["Errors today", err ? "bad" : wrn ? "warn" : "", `${err} error${err == 1 ? "" : "s"}, ${wrn} warning${wrn == 1 ? "" : "s"}`, err ? "See the list below" : wrn ? "All solved" : "None"],
    ["This app", h.sleeps.length ? "warn" : "", `Running ${dur(sy.up_seconds)}`, h.sleeps.length ? `Computer slept ${h.sleeps.length} time${h.sleeps.length > 1 ? "s" : ""}, last ${h.sleeps.at(-1).from.slice(11, 16)}` : "Computer has not slept"]
  ].map(([k, l, b, d]) => `<div class="panel tile ${l == "bad" ? "bad" : ""}"><span class="k"><i class="led ${l}"></i>${k}</span><b>${b}</b><span class="dim small">${d}</span></div>`).join("");
  $("#hidx").innerHTML = h.indices.map(x => { const st = !x.on ? ["", "Switched off"] : bad ? ["bad", "Paused"] : off ? ["", "Stopped"] : x.problem ? ["bad", "Trying again"] : idle ? ["", p == "closed" ? "Closed" : "Waiting"] : x.candle ? ["ok", "Working"] : ["", "Starting"], y = x.on && x.candle; return `<tr title="${esc(x.problem)}"><td><b>${x.index}</b></td><td><span class="${st[0] ? "tag " + st[0] : "dim"}">${st[1]}</span></td><td>${y ? x.candle : "–"}</td><td>${y ? `${x.charts} of ${x.expected}` : "–"}</td><td title="${y ? esc(x.missing.join(", ")) : ""}">${y ? x.missing.length : "–"}</td><td>${x.alerts}</td></tr>`; }).join("");
  const top = Math.max(16, ...c.times.map(t => t[1])), long = Math.max(0, ...c.times.map(t => t[1])); $("#hdur").textContent = c.times.length ? `longest ${long.toFixed(1)} s of 180 s` : "";
  $("#hbars").innerHTML = c.times.map(([t, s]) => `<i class="${s > 60 ? "w" : ""}" style="height:${Math.max(2, s / top * 100)}%" title="${t} candle: ${s.toFixed(1)} s"></i>`).join("");
  const L = h.limits, q = L.charts, r = L.prices, bar = (v, m) => `<span class="gauge" style="display:block"><i style="width:${Math.min(100, v / m * 100)}%"></i></span>`;
  $("#hlim").innerHTML = [["Charts, busiest second", bar(q.peak_per_second, q.per_second), `${q.peak_per_second} of ${q.per_second}`], ["Charts, today", bar(q.today, q.per_day), `${N(q.today)} of ${N(q.per_day)}`], ["Live prices, busiest second", bar(r.peak_per_second, r.per_second), `${r.peak_per_second} of ${r.per_second}`], ["Live prices, today", "", `${N(r.today)}, no limit`], ["Refused for going too fast", "", `${q.refused + r.refused} today`]].map(l => l.map(x => `<span>${x}</span>`).join("")).join("");
  $("#herr").innerHTML = [["charts", "Dhan charts"], ["prices", "Dhan prices"], ["telegram", "Telegram"], ["app", "This app"]].map(([k, n]) => { const e = E[k], m = h.latest[k], t = m ? m.at.slice(11, 16) + " " + m.msg : ""; return `<tr><td>${n}</td><td class="${e.errors ? "e" : ""}">${e.errors}</td><td class="${e.warnings ? "w" : ""}">${e.warnings}</td><td class="dim" title="${esc(t)}">${esc(t) || "None"}</td></tr>`; }).join("");
  const read = on.some(x => x.at && !x.problem && new Date(S.now) - new Date(x.at) < 240000), net = h.price_age != null && h.price_age < 90 || read ? "Connected" : h.price_age == null ? "Not checked yet" : idle || off ? "Not in use now" : "No answer from Dhan", skew = Math.abs(h.clock_off ?? 0);
  $("#hsys").innerHTML = [["Internet", net], ["Computer clock", h.clock_off == null ? "Not checked yet" : skew < 5 ? "Correct" : `${Math.round(skew)} s ${h.clock_off > 0 ? "ahead" : "behind"}`], ["Processor", sy.cpu + "%"], ["Memory", sy.memory_mb + " MB"], ["Log file", (sy.log_bytes / 1e6).toFixed(1) + " MB of 5 MB"], ["Contract list", h.contracts ? (h.contracts.slice(0, 10) == S.now.slice(0, 10) ? "Today, " : dm(h.contracts) + ", ") + h.contracts.slice(11, 19) : "Not yet"], ["Version", sy.version]].map(([k, v]) => `<dt>${k}</dt><dd>${esc(v)}</dd>`).join(""); $("#ver").textContent = sy.version;
}

// ---- dialogs
const X = '<button class="btn quiet" data-close>Close</button>', dlg = () => $("#dlg");
function show(html) { dlg().innerHTML = html; if (dlg().open) dlg().close(); dlg().showModal(); }
const ext = (u, name) => u ? `<a class="btn quiet" href="${esc(u)}" target="_blank" rel="noopener noreferrer" aria-label="Open this strike in ${name}, new tab">${name} ↗</a>` : "";
async function loadChart() { const o = openChart; if (!o || loadChart.busy) return; loadChart.busy = true; try { const c = await api(`chart?index=${o[0]}&strike=${o[1]}&typ=${o[2]}${o[3] ? "&expiry=" + o[3] : ""}`); if (o == openChart && dlg().open) { const first = !C; C = c; if (first) frame(); chart(); } } catch (e) { if (o == openChart && !C && $("#chart")) $("#chart").innerHTML = `<p class="empty">${esc(why(e))}</p>`; } finally { loadChart.busy = false; } }
function frame() {
  const [n, K, t] = openChart; $("#ct").innerHTML = `<h1>${n} ${K} ${t}</h1><span class="dim small">${C ? `${dm(C.expiry)} expiry, ${C.label}, 3-minute candles` : "Loading"}</span>`;
  $("#cl").innerHTML = C ? ext(C.links.tradingview, "TradingView") + ext(C.links.dhan, "Dhan") : "";
}
function openStrike(n, K, t, expiry) {
  openChart = [n, K, t, expiry]; C = null; hover = null;
  show(`<div class="head"><div id="ct"></div><div class="acts"><span class="acts" id="cl"></span><div class="seg"><button data-r="0" aria-pressed="${!whole}">Last 30</button><button data-r="1" aria-pressed="${whole}">Whole day</button></div>${X}</div></div><div id="chart"><p class="empty">Loading the chart…</p></div>`); frame(); loadChart();
}
function chart() {
  const all = C.candles, T = all.length; if (!T) { $("#chart").innerHTML = `<p class="empty">This option has no candles yet today.</p>`; return; }
  const from = whole ? 0 : Math.max(0, T - 30), M = T - from, W = 900, HT = 350, R0 = W - 62, PH = 252, VT = 266, VB = 326, bw = R0 / (M + 1), c = all.slice(from), ys = c.flatMap(r => [r.l, r.h, r.smma, r.vwap]).filter(v => v != null);
  const lo = Math.min(...ys), hi = Math.max(...ys), gap = (hi - lo || 1) * .07, X0 = i => (i + .5) * bw, Y = p => 8 + (hi + gap - p) * (PH - 8) / (hi - lo + 2 * gap || 1), mv = Math.max(1, ...c.map(r => r.v)), V = q => (VB - VT) * q / mv, col = r => r.c >= r.o ? "var(--call)" : "var(--put)";
  const line = (k, s) => `<polyline fill="none" stroke="${s}" stroke-width="2" stroke-linejoin="round" points="${c.map((r, i) => r[k] == null ? "" : X0(i).toFixed(1) + "," + Y(r[k]).toFixed(1)).join(" ")}"/>`, w = Math.max(2, bw * .66), end = c[M - 1], hv = hover != null && hover >= from && hover < T ? hover - from : M - 1, r = c[hv], st = Math.max(1, Math.ceil(M / 8)), moving = C.live && end.live;
  const g = [...all].reverse().find(x => x.st != null), stv = r.st ?? g?.st, gp = end.smma && end.vwap ? (end.smma / end.vwap - 1) * 100 : null;
  const bars = c.map((r, i) => { const y1 = Y(Math.max(r.o, r.c)), y2 = Y(Math.min(r.o, r.c)); return `<g fill="${col(r)}" stroke="${col(r)}"><line x1="${X0(i)}" x2="${X0(i)}" y1="${Y(r.h)}" y2="${Y(r.l)}"/><rect x="${X0(i) - w / 2}" y="${y1}" width="${w}" height="${Math.max(1, y2 - y1)}" stroke="none"/><rect x="${X0(i) - w / 2}" y="${VB - V(r.v)}" width="${w}" height="${V(r.v)}" stroke="none" opacity=".55"/></g>`; }).join("");
  const marks = c.map((r, i) => C.alerts.includes(r.t) ? `<path d="M${X0(i)} ${Math.min(PH - 6, Y(r.l) + 7)}l6 10h-12z" fill="#fff"/>` : "").join("");
  $("#chart").innerHTML = `<div class="ohlc num"><b>${r.t}${r.live && hv == M - 1 && moving ? " now forming" : ""}</b><span>O ${f2(r.o)}</span><span>H ${f2(r.h)}</span><span>L ${f2(r.l)}</span><span>C <b style="color:${col(r)}">${f2(r.c)}</b></span><span>Volume ${vol(r.v)}</span></div>
  <svg id="cs" viewBox="0 0 ${W} ${HT}" data-from="${from}" data-bw="${bw}" role="img" aria-label="3-minute candles with volume, 17 SMMA and VWAP">
  ${[0, 1, 2, 3, 4].map(q => { const p = hi - (hi - lo) * q / 4; return `<line x1="0" x2="${R0}" y1="${Y(p)}" y2="${Y(p)}" stroke="var(--line)"/>${Math.abs(Y(p) - Y(end.c)) > 15 ? `<text x="${R0 + 6}" y="${Y(p) + 4}">${p.toFixed(1)}</text>` : ""}`; }).join("")}<line x1="0" x2="${R0}" y1="${VB}" y2="${VB}" stroke="var(--line2)"/><text x="${R0 + 6}" y="${VT + 8}">${vol(mv)}</text>
  ${c.map((r, i) => i % st ? "" : `<text x="${Math.max(16, X0(i))}" y="${HT - 8}" text-anchor="middle">${r.t}</text>`).join("")}
  ${moving ? `<rect x="${X0(M - 1) - bw / 2}" y="4" width="${bw}" height="${VB - 4}" fill="#fff" opacity=".06"/>` : ""}${bars}${line("vwap", "var(--warn)")}${line("smma", "var(--accent)")}${marks}
  <line x1="0" x2="${R0}" y1="${Y(end.c)}" y2="${Y(end.c)}" stroke="${col(end)}" stroke-dasharray="3 3"/><rect x="${R0 + 1}" y="${Y(end.c) - 9}" width="60" height="18" rx="4" fill="${col(end)}"/><text x="${R0 + 6}" y="${Y(end.c) + 4}" style="fill:#08110d;font-weight:700">${end.c.toFixed(1)}</text>
  ${hover != null && hv == hover - from ? `<line x1="${X0(hv)}" x2="${X0(hv)}" y1="4" y2="${VB}" stroke="var(--ink2)" stroke-dasharray="2 3"/>` : ""}</svg>
  <div class="keys num"><span><i style="color:var(--accent)"></i>17 SMMA ${f2(r.smma)}</span><span><i style="color:var(--warn)"></i>VWAP ${f2(r.vwap)}</span><span>△ Alert</span>${stv == null ? "" : `<span>Supertrend ${stv ? "▲ positive" : "▼ negative"}</span>`}<span style="margin-left:auto">${live() ? `Candle closes in <b>${closes()}</b>` : "Not updating"}</span></div>
  <p class="dim small" style="margin-top:6px">${gp == null ? "" : gp > 0 ? "SMMA is above VWAP. " : `SMMA is ${Math.abs(gp).toFixed(2)}% below VWAP. `}${moving ? "The last candle moves with every price. Alerts are decided only when it closes." : C.live || !live() ? "" : "This strike is no longer on the board, so its chart is refreshed once per candle."}</p>`;
}
const closes = () => { const d = new Date(S.now), s = 180 - ((d.getHours() * 3600 + d.getMinutes() * 60 + d.getSeconds()) - 33300) % 180; return `${s / 60 | 0}:${pad(s % 60)}`; };
document.addEventListener("pointermove", e => { const g = e.target.closest?.("#cs"); if (!openChart || !C || !dlg().open) return; let h = null; if (g) { const m = g.getScreenCTM(), i = Math.floor((e.clientX - m.e) / m.a / +g.dataset.bw) + +g.dataset.from; if (i >= +g.dataset.from && i < C.candles.length) h = i; } if (h != hover) { hover = h; chart(); } });
function showMsg(src, key) {
  const a = SRC[src].get(key); if (!a) return; openChart = null; const end = src == "today" && !a.final || src == "replay" && replayEnd() == "now" ? "now" : "at close", today = src == "today";
  show(`<div class="head"><h1>${esc(a.index)}, ${esc(a.candle)} candle</h1>${X}</div><p class="dim" style="margin-bottom:6px">Since the alert</p>${a.hits.map(h => since(src, a, h, end)).join("")}<p class="dim small" style="margin:6px 0 14px">Option price against its price when the alert was sent. Not profit: it leaves out charges and when you would have sold.</p>${today ? `<div class="acts" style="margin-bottom:14px">${a.hits.map(h => `<button class="btn quiet" data-c="${esc(a.index)}|${h.strike}|${h.typ}|${esc(a.expiry)}">${h.strike} ${h.typ} chart</button>`).join("")}</div>` : ""}<p class="dim" style="margin-bottom:8px">${src == "replay" ? "Message that would have been sent" : a.sent === true ? "Message on Telegram" : "Message (not confirmed on Telegram)"}</p><pre class="msg">${esc(a.text)}</pre>`); fillSince();
}
function showCandle(c, t) { const l = [...SRC.today.values()].filter(a => a.candle == c && a.side == t).sort(byTime); if (l.length == 1) return showMsg("today", l[0].key); openChart = null; show(`<div class="head"><h1>${esc(c)} candle, ${t == "CE" ? "bullish" : "bearish"}</h1>${X}</div><div class="scroll"><table><tbody>${rows("today", l, () => "", l[0]?.final ? "at close" : "now")}</tbody></table></div>`); fillSince(); }
const HOW = [["Dot on a strike", "The dot is the 17 SMMA and the centre line is VWAP. When the dot moves to the right of the line, that is a cross. A white dot means a cross is close."], ["▲ ▼", "Supertrend is positive or negative."], ["C B S", "Lit letters show what was met on the last closed candle: Cross, Break, Supertrend. Outline = 1, dark fill = 2, solid colour = all 3."], ["Bar above the strikes", "How many calls and puts have the 17 SMMA above VWAP right now. It is a summary, not a signal."], ["Strip at the bottom", "The day from 09:15 to 15:30. Marks above the line are bullish alerts, below are bearish. Taller means more conditions met. Click one to open it."], ["Since the alert", "How far the option has moved from its price at the alert: now, highest and lowest. In the small bar, the centre line is the alert price and the dot is now."], ["When alerts are sent", "Only when a 3-minute candle closes. Everything that moves in between is still forming."]];
// ---- signal moment: plays when a candle closes and a strike met all 3 conditions
let mT = []; const mo = $("#moment");
function endMoment() { mT.forEach(clearTimeout); mT = []; if (mo.matches(":popover-open")) mo.hidePopover(); $$(".hush").forEach(b => b.classList.remove("hush")); }
function moment(l) {                                                                // l = alerts of one candle that hold a 3 of 3
  endMoment(); const F = l.map(a => ({ a, n:a.index, t:a.side, cs:a.hits.filter(h => h.met == 3).sort((p, q) => Math.abs(p.strike - a.spot) - Math.abs(q.strike - a.spot)) })).filter(f => f.cs.length); if (!F.length) return;
  const bd = f => $(`.board[data-x="${f.n}"]`), cellOf = (f, c) => $(`.cell[data-c="${f.n}|${c.strike}|${f.t}"]`), full = page == "live" && !dlg().open && innerWidth > 900 && F.every(f => bd(f) && f.cs.every(c => cellOf(f, c))), one = F.length == 1, side = F.every(f => f.t == F[0].t) ? cls(F[0].t) : "mix";
  const box = (r, g = 0) => `left:${r.left - g}px;top:${r.top - g}px;width:${r.width + 2 * g}px;height:${r.height + 2 * g}px`, cw = Math.min(380, innerWidth - 24); let pos = "right:12px;bottom:12px", fx = "";
  if (full) {
    fx = F.map(f => { const b = bd(f).getBoundingClientRect(); return `<div class="${cls(f.t)}"><div class="ring" style="${box(b)}"></div><div class="sweep" style="${box(b)}"></div>${f.cs.map(c => `<div class="lock" style="${box(cellOf(f, c).getBoundingClientRect(), 3)}"></div>`).join("")}</div>`; }).join("");
    const b = bd(F[0]).getBoundingClientRect(), free = $$(".board").find(e => !F.some(f => f.n == e.dataset.x))?.getBoundingClientRect(), q = cellOf(F[0], F[0].cs[0]).getBoundingClientRect();
    const cl = one ? (b.right + 14 + cw < innerWidth ? b.right + 14 : b.left - 14 - cw) : free ? free.left + free.width / 2 - cw / 2 : innerWidth / 2 - cw / 2, h = 150 + 64 * F.length;
    pos = `left:${Math.max(12, Math.min(innerWidth - cw - 12, cl))}px;top:${Math.max(90, Math.min(innerHeight - h - 12, one ? q.top + q.height / 2 - 110 : innerHeight * .3))}px`; $$(".board").forEach(e => e.classList.toggle("hush", !F.some(f => f.n == e.dataset.x)));
  }
  mo.innerHTML = `${fx}<div class="card num ${side} ${one ? "" : "many"}" style="${pos}"><div class="t"><span>All 3 conditions met, ${esc(F[0].a.candle)}</span><button data-end>Close</button></div>${F.map(f => `<div class="hitrow ${cls(f.t)}"><span class="tag">${f.t == "CE" ? "Bullish" : "Bearish"}</span> <span class="dim small">${dm(f.a.expiry)} expiry</span><div class="names">${f.cs.map((c, j) => `<button data-c="${f.n}|${c.strike}|${f.t}|${esc(f.a.expiry)}">${j ? "" : f.n + " "}${c.strike} ${f.t}</button>`).join("")}</div></div>`).join("")}<div class="three"><span>Cross</span><span>Break</span><span>Supertrend</span></div><span class="dim small">Click a strike for its chart</span><i class="bar"></i></div>`;
  mo.showPopover(); mT = [setTimeout(() => $$(".hush").forEach(e => e.classList.remove("hush")), 3200), setTimeout(() => $$(".card,.lock", mo).forEach(e => e.classList.add("out")), 7300), setTimeout(endMoment, 7700)];
}
addEventListener("resize", endMoment); document.addEventListener("click", e => { if (e.target.closest("button,tr.go")) endMoment(); }, true);

// ---- events
const report = () => JSON.stringify({ report:"Option Alerts", at:S.now, ...H }, null, 1);
const CLICK = {
  how:() => { openChart = null; show(`<div class="head"><h1>How to read this</h1>${X}</div><dl class="how">${HOW.map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`).join("")}</dl>`); }, how2:() => CLICK.how(),
  elog:() => { $("#only").checked = true; go("activity"); }, power:b => act(b, null, "…", async () => { await api("watching", { on:phase() == "stopped" }); take(await api("state")); }),
  dsave:b => saveToken(b, $("#dtok"), $("#dnote")), tsave:b => saveTelegram(b, $("#tbot"), $("#tchat"), $("#tnote")), ttest:b => testMessage(b, $("#tnote")),
  tfind:b => findGroup(b, $("#tbot"), $("#tchat"), $("#tnote")), wfind:b => findGroup(b, $("#w2"), $("#w3"), $("#wnote")),
  back:() => { step--; wiz(); }, next:b => next(b), wtest:async b => { if (($("#w2").value || $("#w3").value != (SET.telegram.chat_id || "")) && !await saveTelegram(b, $("#w2"), $("#w3"), $("#wnote"), true)) return; testMessage(b, $("#wnote")); },
  rgo:async b => { if (job?.state == "running") { await api("replay/stop", {}).catch(() => {}); return; } try { replay(await api("replay", { day:$("#rd").value, index:$("#ri").value })); slow(); } catch (e) { $("#rout").innerHTML = `<p class="note bad">${esc(why(e))}</p>`; } },
  hcopy:b => say(b, async () => { await navigator.clipboard.writeText(report()); return "Copied. Tokens are left out"; }),
  hcheck:b => say(b, async () => { const r = await api("check", {}), bad = [["Dhan", r.dhan], ["Telegram", r.telegram]].filter(x => !x[1].ok); return bad.length ? bad.map(([n, x]) => `${n}: ${x.why}`).join(". ").slice(0, 80) : "Dhan and Telegram answer"; })
};
async function say(b, fn) { const t = b.textContent; b.disabled = true; b.textContent = "…"; try { b.textContent = await fn(); } catch (e) { b.textContent = why(e); } setTimeout(() => { b.textContent = t; b.disabled = false; }, 2600); }
document.addEventListener("click", e => {
  if (e.target.id == "dlg") return dlg().close(); const b = e.target.closest("button,tr.go"); if (!b || b.disabled) return; const d = b.dataset;
  if (d.p || d.goto) go(d.p || d.goto); else if (d.c) { const [n, K, t, x] = d.c.split("|"); openStrike(n, K, t, x); } else if (d.t) showCandle(...d.t.split("|"));
  else if (d.a) { const i = d.a.indexOf("~"); showMsg(d.a.slice(0, i), d.a.slice(i + 1)); } else if (d.r) { whole = d.r == "1"; $$("[data-r]").forEach(q => q.setAttribute("aria-pressed", q == b)); if (C) chart(); }
  else if ("close" in d) dlg().close(); else CLICK[b.id]?.(b);
});
$("#dlg").addEventListener("close", () => { if (!dlg().open) openChart = null; });
document.addEventListener("keydown", e => { if (e.key == "Enter" && e.target.matches("tr.go")) e.target.click(); else if (e.key == "Enter" && e.target.id == "w1") $("#next").click(); else if (e.key == "Enter" && e.target.id == "dtok") $("#dsave").click(); });
document.addEventListener("change", async e => {
  const t = e.target, d = t.dataset;
  if (d.on) { const set = () => { SET.indices.find(x => x.index == d.on).on = on; return { indices:SET.indices.filter(x => x.on).map(x => x.index) }; }, on = t.checked; wizard ? set() : saveSettings(set); }
  else if (d.w) { const w = +t.value; saveSettings(() => ({ strikes:{ [d.w]:w } })); } else if (t.id == "renew") { const on = t.checked; saveSettings(() => ({ auto_renew:on })); }
  else if (["fi", "fs", "fc"].includes(t.id)) { table(); fillSince(); } else if (t.id == "only") slow();
  else if (t.id == "fd") { const today = S.now.slice(0, 10); if (!t.value) t.value = today; dayView = t.value == today ? null : t.value; if (dayView) try { const r = await api("alerts?day=" + dayView); SRC.day = new Map(r.alerts.map(a => [a.key, a])); } catch (x) { SRC.day = new Map(); } table(); fillSince(); }
});
(async () => {
  $("#fi").innerHTML = `<option value="">All</option>` + NAMES.map(n => `<option>${n}</option>`).join(""); $("#ri").innerHTML = NAMES.map(n => `<option>${n}</option>`).join("");
  await beat(); const set = () => { if (!S) return setTimeout(set, 500); const t = S.now.slice(0, 10), d = new Date(t + "T12:00:00Z"); do d.setUTCDate(d.getUTCDate() - 1); while (d.getUTCDay() % 6 == 0); $("#fd").value = $("#fd").max = $("#rd").max = t; $("#rd").value = d.toISOString().slice(0, 10); api("settings").then(s => SET ??= s).catch(() => {}); }; set(); slow();
})();
