"use strict";
// VoiceNote 前端：不用任何第三方库。所有来自服务器的文字都用 textContent / createTextNode 写入页面，不拼 HTML。

const $ = (sel, root = document) => root.querySelector(sel);
const enc = encodeURIComponent;
const PALETTE = ["var(--spk-1)", "var(--spk-2)", "var(--spk-3)", "var(--spk-4)", "var(--spk-5)", "var(--spk-6)", "var(--spk-7)", "var(--spk-8)", "var(--spk-9)", "var(--spk-10)"];

function el(tag, props, ...kids) {
  const e = document.createElement(tag);
  if (tag === "button") e.type = "button";   // 在对话框的 <form> 里，默认的“提交”按钮会把对话框关掉
  for (const [k, v] of Object.entries(props || {})) {
    if (k === "class") e.className = v;
    else if (k === "text") e.textContent = v;
    else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else if (v === true) e.setAttribute(k, "");
    else if (v !== false && v != null) e.setAttribute(k, v);
  }
  for (const c of kids.flat()) if (c != null) e.append(c);
  return e;
}

const S = {
  busyDelete: new Set(), recordings: [], transcripts: [], jobs: [], selected: new Set(), cur: null, notes: {}, people: [],
  filterSpk: null, selfName: "", notesLang: "zh", stopAt: null, panels: { summary: null, coach: null }, doneJobs: null, playingIdx: -1, collapsed: false, seekFromRow: false, pending: null, locked: false,
  ops: {}, uploads: 0, exited: false,   // 慢操作按转写稿 id 记录，上传按整批计数
  platform: "", canSyncIcloud: true, hardware: null,   // 平台不同，按钮和提示的文案不同（Windows 没有语音备忘录）
};

// ------------------------------------------------------------------ 工具
async function api(method, url, body, raw) {
  const opt = { method, headers: { "X-Requested-With": "voicenote" } };
  if (raw !== undefined) { opt.body = raw; opt.headers["Content-Type"] = "application/octet-stream"; }
  else if (body !== undefined) { opt.body = JSON.stringify(body); opt.headers["Content-Type"] = "application/json"; }
  const r = await fetch(url, opt);
  const text = await r.text();
  let data = null;
  try { data = JSON.parse(text); } catch (_) { /* 不是 JSON（比如 md 文本） */ }
  if (!r.ok) {
    const err = new Error((data && data.error) || text || r.statusText);
    err.data = data; err.stale = !!(data && data.stale); err.status = r.status;   // 有 status 的报错，服务器已经记进日志了
    throw err;
  }
  return data !== null ? data : text;
}

let toastTimer = null;
// 提示：几秒后自动消失。kind = "warn" 是操作提示（比如“先把光标放到句子中间”），也会自动消失。
// 真正的报错请用 showError：一直显示，直到点 ✕。（为了兼容，toast(msg, true) 也按报错处理）
function toast(msg, kind, action) {
  if (kind === true) { showError(msg); return; }
  const t = $("#toast");
  t.replaceChildren(msg);
  if (action) t.append(" ", el("button", { class: "toast-action", onclick: () => { t.hidden = true; action.fn(); } }, action.label));
  t.className = kind === "warn" ? "warn" : "";
  t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.hidden = true; }, action ? 9000 : kind === "warn" ? 6000 : 3500);
}

// 确认对话框：用页面自己的 <dialog>，不用浏览器原生的 confirm()。
// 原生 confirm 由 WebView / 浏览器画，标题栏会带上页面来源地址；这里完全由应用控制，不会出现任何地址。
// 返回 Promise<boolean>，用法：if (!await confirmBox("确定删除？")) return;
//
// 同一时间只允许一个确认框：界面上只有一个 #dlg-confirm，如果新的确认直接复用并覆盖文案，
// 旧操作注册的按钮监听器还在，点一下「确定」会把两件事一起确认掉（实测：正在确认删除转写稿时
// 点窗口 ✕，删除也被确认了）。所以来新的就先把旧的按「取消」结束，绝不会误确认。
let activeConfirmFinish = null;

function confirmBox(message, okLabel = "继续", cancelLabel = "取消") {
  return new Promise(resolve => {
    if (activeConfirmFinish) activeConfirmFinish(false);   // 旧的算取消，不能被新的点「确定」捎带确认
    const dlg = $("#dlg-confirm");
    const body = $("#confirm-text");
    const ok = $("#confirm-ok"), cancel = $("#confirm-cancel");
    body.textContent = message;
    ok.textContent = okLabel;
    cancel.textContent = cancelLabel;
    let done = false;
    const finish = value => {
      if (done) return;
      done = true;
      if (activeConfirmFinish === finish) activeConfirmFinish = null;
      dlg.removeEventListener("close", onClose);
      ok.removeEventListener("click", onOk);
      cancel.removeEventListener("click", onCancel);
      if (dlg.open) dlg.close();
      resolve(value);
    };
    const onOk = () => finish(true);
    const onCancel = () => finish(false);
    const onClose = () => finish(false);   // Esc / 右上角 ✕ 都算取消
    ok.addEventListener("click", onOk);
    cancel.addEventListener("click", onCancel);
    dlg.addEventListener("close", onClose);
    activeConfirmFinish = finish;
    dlg.showModal();
    ok.focus();
  });
}

// ---- 报错：一直显示，直到点 ✕ 关闭；同样的报错只显示一条（后面标 ×次数）
const nowText = () => new Date().toTimeString().slice(0, 8);
function errHost() {   // 有弹出窗口打开时，报错要放进那个窗口里，否则会被窗口挡住、点不到
  const open = [...document.querySelectorAll("dialog[open]")];
  return open.length ? open[open.length - 1] : document.body;
}
function placeErrors() {
  const box = $("#errors");
  const host = errHost();
  if (box.parentElement !== host) host.append(box);
  renderErrAll();
}
function renderErrAll() {
  const box = $("#errors");
  const items = box.querySelectorAll(".err-box");
  let all = $(".err-all", box);
  if (items.length > 1 && !all) box.append(el("button", { class: "err-all", type: "button", onclick: () => { box.replaceChildren(); } }, "全部关闭"));
  else if (items.length <= 1 && all) all.remove();
}
function showError(err, prefix = "", suffix = "") {
  const raw = err instanceof Error ? err.message : String(err);
  const msg = (prefix ? `${prefix}：` : "") + raw + suffix;
  const box = $("#errors");
  const same = [...box.querySelectorAll(".err-box")].find(b => b.dataset.msg === msg);
  if (same) {
    same.dataset.count = String(+same.dataset.count + 1);
    $(".err-meta", same).textContent = `${nowText()} · 第 ${same.dataset.count} 次`;
    box.prepend(same);
  } else {
    const b = el("div", { class: "err-box", role: "alert", "data-msg": msg, "data-count": "1" },
      el("div", { class: "err-text" }, msg, el("span", { class: "err-meta", text: nowText() })),
      el("button", { class: "err-x", type: "button", title: "关闭这条报错", "aria-label": "关闭", onclick: () => { b.remove(); renderErrAll(); } }, "✕"));
    box.prepend(b);
  }
  placeErrors();
  // 没经过服务器的报错（音频播放不了、连不上服务、界面出错），报给服务器记进日志；服务器返回的报错它自己已经记过了
  if (!(err instanceof Error && err.status)) {
    fetch("/api/activity", { method: "POST", headers: { "X-Requested-With": "voicenote", "Content-Type": "application/json" },
      body: JSON.stringify({ message: msg.slice(0, 600) }) }).catch(() => { /* 服务停了就记不上，没办法 */ });
  }
}

const pad = n => String(n).padStart(2, "0");
function fmtDur(sec) {
  sec = Math.max(0, Math.round(sec || 0));
  const h = Math.floor(sec / 3600), m = Math.floor(sec % 3600 / 60), s = sec % 60;
  return h ? `${h}:${pad(m)}:${pad(s)}` : `${pad(m)}:${pad(s)}`;
}
const fmtSecs = sec => sec >= 60 ? `${Math.floor(sec / 60)} 分 ${Math.round(sec % 60)} 秒` : `${Math.max(1, Math.round(sec))} 秒`;
const fmtDate = iso => (iso || "").slice(0, 16).replace("T", " ");
const fmtSize = b => b > 1048576 ? `${(b / 1048576).toFixed(1)} MB` : `${Math.max(1, Math.round(b / 1024))} KB`;
const spkNum = id => parseInt(String(id).replace(/\D/g, ""), 10) || 0;
const colorOf = id => PALETTE[spkNum(id) % PALETTE.length];
const speakerIds = () => Object.keys(S.cur.speakers).sort((a, b) => spkNum(a) - spkNum(b));

// 页面上看到的和服务器上的对不上（别处改过、AI 核对改过断句……）：重新载入这份转写稿，别硬改
async function reloadCurrent() {
  const res = await api("GET", `/api/transcripts/${enc(S.cur.id)}`);
  S.cur = res.data; S.notes = res.notes;
  rerenderUtterances([]);
}

// 慢事失败了：还在看这一份，按原来的方式处理（页面过期就刷新）；已经切走了，只报错，不动你正在看的录音
async function opFailed(e, title, tid) {
  if (S.cur && S.cur.id === tid) { await fail(e); return; }
  showError(e, `「${title}」`);
}

async function fail(e, typed) {
  if (!e.stale) { showError(e); return; }
  try { await reloadCurrent(); } catch (_) { /* 忽略 */ }
  showError(e, "", typed ? `（你输入的是：「${typed}」，可以复制后重新改）` : "");
}

// 很慢的操作（AI 核对、识别声纹……）进行期间，**这一份**转写稿只读：这期间服务器会改它的句子，边改边存会对不上。
// 只锁正在处理的那一份（S.ops 按转写稿 id 记）：切到别的录音照常校对，切回来又是只读，做完自动放开。
const OP_BUTTONS = { review: "#btn-review", rest: "#btn-rest", reid: "#btn-reid" };
const OP_IDLE = { review: "AI 核对", rest: "识别其余句子", reid: "重新识别声纹" };

function curOp() { return S.cur ? S.ops[S.cur.id] : null; }

function applyLock() {
  const op = curOp();
  const on = !!op;
  S.locked = on;
  $("#viewer").classList.toggle("locked", on);
  $("#lock-banner").textContent = on ? (op.banner || op.msg) : "";
  $("#lock-banner").hidden = !on;
  for (const t of document.querySelectorAll("#utts .txt")) t.contentEditable = on ? "false" : "true";
  if (on && document.activeElement && document.activeElement.isContentEditable && document.activeElement.closest("#utts")) document.activeElement.blur();
  for (const [kind, sel] of Object.entries(OP_BUTTONS)) {   // 同一份稿子一次只做一件慢事；别的稿子的按钮照常可点
    const b = $(sel);
    if (!b) continue;
    b.disabled = on;
    b.textContent = on && op.kind === kind ? (op.label || "处理中…") : OP_IDLE[kind];
  }
  renderDone();
}

// 在转写稿 tid 上做一件慢事。返回 fn 的结果；做完时如果你已经切到别的录音，结果不会覆盖你正在看的内容
async function withLock(kind, msg, label, fn) {
  if (document.activeElement && document.activeElement.isContentEditable) document.activeElement.blur();
  await S.pending;
  const tid = S.cur.id, title = S.cur.title;
  if (S.ops[tid]) throw new Error("这份转写稿正在处理中，请等它做完");
  S.ops[tid] = { kind, msg, label, title };
  applyLock();
  try { return await fn(tid); } finally { delete S.ops[tid]; applyLock(); }
}

// 慢事做完了：还在看这一份，就直接显示结果；已经切到别的录音，就提示一下，点「查看」再打开
async function deliver(tid, title, what, show) {
  if (S.cur && S.cur.id === tid) { show(); return; }
  refreshTranscripts();
  toast(`「${title}」的${what}已经完成`, "", { label: "查看", fn: async () => { await openTranscript(tid); if (S.cur && S.cur.id === tid) show(); } });
}

async function busy(btn, label, fn) {
  const old = btn.textContent;
  btn.disabled = true;
  btn.textContent = label;
  try { return await fn(); } finally { btn.disabled = false; btn.textContent = old; }
}

// ------------------------------------------------------------------ 左侧：录音列表
function renderPending() {
  const items = S.recordings.filter(r => !r.transcript_id);
  $("#pending-count").textContent = items.length ? `(${items.length})` : "";
  const box = $("#pending-list");
  box.replaceChildren();
  if (!items.length) box.append(el("div", { class: "muted small", text: "没有待转录的录音。点上面的“同步”。" }));
  for (const r of items) {
    const ok = r.state === "ready";
    const cb = el("input", { type: "checkbox", disabled: !ok, checked: S.selected.has(r.id) });
    cb.addEventListener("change", () => { cb.checked ? S.selected.add(r.id) : S.selected.delete(r.id); updateTranscribeBtn(); });
    const meta = [fmtDate(r.recorded), r.duration ? fmtDur(r.duration) : "", r.size ? fmtSize(r.size) : ""].filter(Boolean).join(" · ");
    const title = el("div", { class: "t" }, r.title, r.is_new ? el("span", { class: "badge new", text: "新" }) : null);
    const row = el("label", { class: "item" + (ok ? "" : " disabled") }, cb,
      el("div", { class: "body" }, title,
        el("div", { class: "m", text: meta }),
        ok ? null : el("div", { class: "m", text: r.state === "icloud" ? "还在 iCloud 云端，下载后可选" : "正在同步，稍后可选" })));
    box.append(row);
  }
  updateTranscribeBtn();
}

// ------------------------------------------------------------------ 删除、重命名「语音备忘录」里的录音
// 待转录 / 转录进度 / 已转录可以分别整体收起；轮询只更新内容，不覆盖折叠状态。
function setupFolds() {
  for (const [id, key] of [["pending-block", "pending"], ["jobs-block", "jobs"], ["done-block", "done"]]) {
    const block = document.getElementById(id), btn = block.querySelector(".fold");
    const apply = on => {
      block.classList.toggle("folded", on);
      btn.setAttribute("aria-expanded", String(!on));
      const action = on ? "展开" : "收起";
      const label = key === "jobs" ? "转录进度" : key === "pending" ? "待转录" : "已转录";
      btn.title = action;
      btn.setAttribute("aria-label", `${action}${label}`);
    };
    let saved = false;
    try { saved = localStorage.getItem("vn.fold." + key) === "1"; } catch (_) { /* 隐私模式 */ }
    apply(saved);
    const toggle = () => {
      const on = !block.classList.contains("folded");
      apply(on);
      try { localStorage.setItem("vn.fold." + key, on ? "1" : "0"); } catch (_) { /* 记不住就算了 */ }
    };
    block.querySelector("h2").addEventListener("click", toggle);   // 按钮在 h2 里，点按钮也会冒泡到这里（不要再给按钮单独绑定，会开关两次）
  }
}

const TRASH_SVG = '<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 6h18"/><path d="M8 6V4h8v2"/><path d="M6 6l1 14h10l1-14"/><path d="M10 10v6M14 10v6"/></svg>';

// 已转录列表：标题行最右边的红色垃圾桶（固定的图标，没有任何来自录音的内容）。只删转写稿，不动录音
function transcriptTrash(t) {
  const b = el("button", { class: "trash", title: "永久删除这份转写稿（不会动「语音备忘录」里的录音）", "aria-label": `删除「${t.title}」的转写稿` });
  b.innerHTML = TRASH_SVG;
  b.addEventListener("click", ev => { ev.preventDefault(); ev.stopPropagation(); deleteTranscript(t); });
  return b;
}

// 点标题：就地变成输入框。回车 = 确认，Esc 或点别处 = 取消
function startRename(current, nameNode, commit, maxlength = 120) {
  const input = el("input", { type: "text", class: "name-edit", value: current, maxlength: String(maxlength), "aria-label": "名称" });
  let done = false;
  const restore = () => { if (input.isConnected) input.replaceWith(nameNode); };
  input.addEventListener("click", ev => { ev.preventDefault(); ev.stopPropagation(); });
  input.addEventListener("keydown", async ev => {
    ev.stopPropagation();
    if (ev.key === "Escape") { done = true; restore(); }
    else if (ev.key === "Enter" && !ev.isComposing) {   // 输入法选字时的回车不算确认
      ev.preventDefault();
      const title = input.value.replace(/\s+/g, " ").trim();
      done = true;
      if (!title || title === current) { restore(); return; }
      input.disabled = true;
      await commit(title);
    }
  });
  input.addEventListener("blur", () => { if (!done) restore(); });
  nameNode.replaceWith(input);
  input.focus();
  input.select();
}

// 已转录列表里改名：只改转写稿的名称
async function renameTranscript(t, title) {
  try {
    const res = await api("PATCH", `/api/transcripts/${enc(t.id)}/title`, { title });
    if (S.cur && S.cur.id === t.id) { S.cur = res.data; $("#v-title").textContent = S.cur.title; refreshHistory(); }
    toast(`名称已改为「${res.data.title}」`);
  } catch (e) { showError(e, `重命名「${t.title}」`); }
  refreshLists().catch(() => {});
}

// 永久删除转写稿。只删转写稿，录音不动
async function deleteTranscript(t) {
  const info = [`名称：${t.title}`, `时间：${fmtDate(t.recorded)}`, `时长：${fmtDur(t.duration)}`].join("\n");
  if (!await confirmBox(`永久删除这份转写稿？\n\n${info}\n\n文字、校对记录、摘要 / 教练、这份转写稿留下的声纹都会删除，无法恢复。「语音备忘录」里的录音不会动。`)) return;
  S.busyDelete.add(t.id); renderDone();
  try {
    await api("POST", `/api/transcripts/${enc(t.id)}/delete`, { confirm: true });
    if (S.cur && S.cur.id === t.id) { S.cur = null; $("#viewer").hidden = true; $("#welcome").hidden = false; $("#audio").removeAttribute("src"); }
    toast(`已删除「${t.title}」的转写稿`);
  } catch (e) { showError(e, `删除「${t.title}」`); }
  finally { S.busyDelete.delete(t.id); }
  refreshLists().catch(() => {});
}

function updateTranscribeBtn() {
  const n = S.selected.size;
  const b = $("#btn-transcribe");
  b.disabled = n === 0;
  b.textContent = n ? `转录所选（${n}）` : "转录所选";
}

// ------------------------------------------------------------------ 转录进度：已用时间、预计时间（每秒更新）
const FALLBACK_RATIO = 2.3;   // 旧版服务器没有给出预计时：按本机实测的“用时 ≈ 录音时长的 2.3 倍”估
const fmtSpan = sec => {
  sec = Math.max(0, Math.round(sec));
  const h = Math.floor(sec / 3600), m = Math.floor(sec % 3600 / 60), r = sec % 60;
  const mm = String(m).padStart(h ? 2 : 1, "0"), ss = String(r).padStart(2, "0");
  return h ? `${h}:${mm}:${ss}` : `${mm}:${ss}`;
};
const nowSec = () => (Date.now() + (S.clockOffset || 0)) / 1000;   // 用服务器的时间，不受浏览器时钟偏差影响

function jobEstimate(j) {
  if (j.est_secs) return j.est_secs;
  const dur = j.duration || (S.recordings.find(r => r.id === j.rec_id) || {}).duration;
  return dur ? Math.round(dur * FALLBACK_RATIO) : null;
}

// 这一刻这条任务该显示的时间文字和进度（0–1，没法估计时为 null）
function jobTiming(j) {
  const now = nowSec();
  if (j.status === "done" || j.status === "failed") {
    const used = j.started_at && j.finished_at ? j.finished_at - j.started_at : null;
    return { text: used != null ? `用时 ${fmtSpan(used)}` : "", frac: null };
  }
  const est = jobEstimate(j);
  if (j.status === "queued") {
    const wait = j.wait_secs != null ? `，预计 ${fmtSpan(j.wait_secs)} 后开始` : "";
    return { text: `已等待 ${fmtSpan(now - j.queued_at)}${wait}${est ? `；轮到后预计约 ${fmtSpan(est)}` : ""}`, frac: null };
  }
  const used = Math.max(0, now - (j.started_at || now));
  if (!est) return { text: `已用 ${fmtSpan(used)}（不知道录音多长，没法估计剩余时间）`, frac: null };
  const rough = j.est_rough ? "（粗估：还没有这种设置下的历史，按之前的速度估的，仅供参考）" : "";
  if (used <= est) return { text: `已用 ${fmtSpan(used)} · 预计共约 ${fmtSpan(est)} · 还剩约 ${fmtSpan(est - used)}${rough}`, frac: Math.min(0.97, used / est) };
  return { text: `已用 ${fmtSpan(used)} · 已超出预计的 ${fmtSpan(est)}，还没结束（估计的是平均速度，这条比平时慢）`, frac: 0.97, over: true };
}

function renderJobs() {
  const active = S.jobs.filter(j => j.status === "queued" || j.status === "running");
  const finished = S.jobs.filter(j => j.status === "done" || j.status === "failed");
  // 活跃任务全部保留，避免大批转录时前面的排队 / 运行项被最近完成的任务挤掉；历史只展示最近 8 条。
  const jobs = [
    ...active.filter(j => j.status === "running"),
    ...active.filter(j => j.status === "queued"),
    ...finished.slice(-8).reverse(),
  ];
  const block = $("#jobs-block");
  block.hidden = jobs.length === 0;
  const count = { running: 0, queued: 0, done: 0, failed: 0 };
  for (const j of S.jobs) if (Object.prototype.hasOwnProperty.call(count, j.status)) count[j.status]++;
  $("#jobs-count").textContent = active.length
    ? `（运行 ${count.running} · 排队 ${count.queued}）`
    : `（结束 ${finished.length}）`;
  $("#jobs-summary").textContent = active.length
    ? `运行 ${count.running} 条 · 排队 ${count.queued} 条 · 完成 ${count.done} 条 · 失败 ${count.failed} 条；显示全部活跃任务和最近 ${Math.min(8, finished.length)} 条结束记录。`
    : `共 ${finished.length} 条已结束：完成 ${count.done} 条，失败 ${count.failed} 条。`;
  $("#btn-clear-jobs").disabled = finished.length === 0;
  const box = $("#jobs-list");
  const scrollTop = box.scrollTop;
  box.replaceChildren();
  for (const j of jobs) {
    const state = j.status === "done" ? "✔ 完成" : j.status === "failed" ? "✖ 失败" : j.status === "queued" ? "排队中" : j.stage;
    const timing = el("div", { class: "muted small job-time", "data-job": j.id });
    const bar = j.status === "running" ? el("div", { class: "job-bar", "data-job": j.id }, el("div", { class: "job-bar-fill" })) : null;
    box.append(el("div", { class: "job " + j.status },
      el("div", { class: "job-title", text: j.title }),
      el("div", { class: "muted small", text: state }),
      timing, bar,
      j.error ? el("div", { class: "err small", text: j.error }) : null));
  }
  box.scrollTop = scrollTop;
  tickJobs();
}

async function clearFinishedJobs() {
  const button = $("#btn-clear-jobs");
  if (button.disabled) return;
  button.disabled = true;
  try {
    const { cleared } = await api("DELETE", "/api/jobs/completed");
    toast(cleared ? `已清除 ${cleared} 条结束进度记录` : "没有可清除的结束记录");
    await pollJobs();
  } catch (e) {
    showError(e, "清除转录进度");
  } finally {
    button.disabled = !S.jobs.some(j => j.status === "done" || j.status === "failed");
  }
}

// 每秒只改时间文字和进度条宽度，不重画整块（不会打断你在侧栏里的操作）
function tickJobs() {
  for (const node of document.querySelectorAll("#jobs-list .job-time")) {
    const j = S.jobs.find(x => String(x.id) === node.dataset.job);
    if (!j) continue;
    const t = jobTiming(j);
    if (node.textContent !== t.text) node.textContent = t.text;
    node.classList.toggle("warn", !!t.over);
    const bar = document.querySelector(`#jobs-list .job-bar[data-job="${j.id}"]`);
    if (bar) {
      bar.classList.toggle("unknown", t.frac == null);
      bar.firstChild.style.width = t.frac == null ? "100%" : `${Math.round(t.frac * 100)}%`;
    }
  }
}
setInterval(tickJobs, 1000);

function renderDone() {
  const q = $("#search").value.trim().toLowerCase();
  const items = S.transcripts.filter(t => !q || t.title.toLowerCase().includes(q) || t.speakers.some(s => s.toLowerCase().includes(q)));
  $("#done-count").textContent = S.transcripts.length ? `(${S.transcripts.length})` : "";
  const box = $("#done-list");
  box.replaceChildren();
  for (const t of items) {
    const name = el("span", { class: "name editable", text: t.title, title: "点击修改名称（只改转写稿的名称）" });
    name.addEventListener("click", ev => { ev.stopPropagation(); startRename(t.title, name, title => renameTranscript(t, title)); });
    const working = S.busyDelete.has(t.id);
    const row = el("div", { class: "item" + (S.cur && S.cur.id === t.id ? " on" : "") + (working ? " working" : ""), onclick: () => openTranscript(t.id) },
      el("div", { class: "body" },
        el("div", { class: "t" }, name, t.edited ? el("span", { class: "badge edited", text: "已校对" }) : null,
          S.ops[t.id] ? el("span", { class: "badge busy", title: S.ops[t.id].banner || S.ops[t.id].msg, text: S.ops[t.id].label || "处理中…" }) : null,
          working ? el("span", { class: "badge busy", text: "删除中…" }) : null,
          transcriptTrash(t)),
        el("div", { class: "m", text: `${fmtDate(t.recorded)} · ${fmtDur(t.duration)}` }),
        el("div", { class: "m", text: t.speakers.join("、") })));
    box.append(row);
  }
}

async function refreshRecordings(download = false) {
  const res = await api("GET", "/api/recordings" + (download ? "?download=1" : ""));
  S.recordings = res.items;
  S.selected = new Set([...S.selected].filter(id => S.recordings.some(r => r.id === id && !r.transcript_id)));
  renderPending();
  return res;
}
async function refreshTranscripts() {
  S.transcripts = (await api("GET", "/api/transcripts")).items;
  renderDone();
}
const refreshLists = () => Promise.all([refreshRecordings(), refreshTranscripts()]);

async function syncNow() {
  await busy($("#btn-sync"), "同步中…", async () => {
    try {
      const res = await api("POST", "/api/sync");
      S.recordings = res.items;
      renderPending();
      const msg = [`共 ${res.items.length} 条录音，${res.new_count} 条新的、未转录`, ...res.warnings];
      $("#sync-msg").textContent = msg.join("；");
      await refreshTranscripts();
    } catch (e) { showError(e); }
  });
}

async function uploadFiles(files) {
  S.uploads++;
  try {
    for (const f of files) {
      try {
        toast(`上传 ${f.name}…`);
        await api("POST", `/api/upload?name=${enc(f.name)}`, undefined, f);
      } catch (e) { showError(e, f.name); }
    }
    await refreshRecordings();
    toast("上传完成");
  } finally {
    S.uploads--;
  }
}

async function transcribeSelected() {
  const body = { ids: [...S.selected], language: $("#opt-lang").value };
  const n = parseInt($("#opt-n").value, 10);
  if (n) body.num_speakers = n;
  try {
    const res = await api("POST", "/api/transcribe", body);
    const skipped = res.skipped.map(s => s.reason).join("；");
    toast(`已加入队列 ${res.created} 条` + (skipped ? `（跳过：${skipped}）` : ""), res.created === 0 ? "warn" : "");
    S.selected.clear();
    renderPending();
    pollJobs();
  } catch (e) { showError(e); }
}

let pollTimer = null;
async function pollJobs() {
  clearTimeout(pollTimer);
  if (S.exited) return;
  let active = false;
  try {
    const { jobs, now } = await api("GET", "/api/jobs");
    S.jobs = jobs;
    if (now) S.clockOffset = now * 1000 - Date.now();
    renderJobs();
    const finished = jobs.filter(j => j.status === "done" || j.status === "failed").length;
    if (S.doneJobs !== null && finished !== S.doneJobs) await refreshLists();
    S.doneJobs = finished;
    active = jobs.some(j => j.status === "queued" || j.status === "running");
  } catch (_) { /* 服务暂时不可用，稍后重试 */ }
  if (!S.exited) pollTimer = setTimeout(pollJobs, active ? 1500 : 6000);
}

const inWindow = () => !!(window.pywebview && window.pywebview.api && window.pywebview.api.quit);

// 真正执行退出。从「退出按钮」或「窗口右上角 ✕ 的确认框」两条路进来，逻辑只写一遍。
// 退出前一律先请服务端确认（POST /api/quit）：那里会拒绝「有上传 / 保存在进行」和
// 「还有转写任务在跑或排队」，桌面窗口也不能绕过这些检查直接关掉。
async function doQuit() {
  if (S.uploads) { toast("音频正在上传，请完成后再退出", "warn"); return false; }
  const button = $("#btn-quit"), side = $("#side"), main = $("#main");
  button.disabled = true;
  const editor = document.activeElement;
  if (editor?.isContentEditable) editor.blur();
  side.inert = main.inert = true;
  try {
    const pending = S.pending;
    if (await pending === false) {
      if (S.pending === pending) S.pending = null;
      toast("最近一次修改未能保存，请检查后再退出", "warn");
      return false;                      // 没保存成功就不退，窗口继续可用
    }
    await api("POST", "/api/quit", { confirm: true });   // 被拒（409）会抛错，往下走 catch
    if (inWindow()) {
      // 服务端已经答应退出，这时才放行原生关闭；提前放行会让「保存失败后关窗」丢掉未保存的修改
      await window.pywebview.api.confirm_quit();
      await window.pywebview.api.quit();
    } else {
      side.hidden = main.hidden = true;
      const screen = $("#quit-screen");
      screen.hidden = false;
      screen.focus();
    }
    S.exited = true;
    S.cur = null;
    clearTimeout(pollTimer);
    $("#audio").pause();
    return true;
  } catch (e) {
    if (e.status === 409) toast(e.message, "warn");
    else showError(e, "退出 VoiceNote");
    return false;
  } finally {
    side.inert = main.inert = false;
    button.disabled = S.exited;
  }
}

// 左下角「退出 VoiceNote」按钮（窗口模式下这个按钮会被隐藏，见 init）
async function quitVoiceNote() {
  if (!await confirmBox("确定退出 VoiceNote 吗？", "退出", "取消")) return;
  await doQuit();
}

// 窗口右上角 ✕：Python 的 closing 事件只负责取消关闭并置标志，页面这里轮询到后弹应用内确认框。
// （closing 回调里调 evaluate_js 有 WebView2 的 COM 线程限制，不可靠，所以改成页面主动轮询。）
// 点「退出」→ 交给 doQuit()：等保存完成、服务端同意后才放行原生关闭；点「取消」→ 什么都不做。
let closeAskBusy = false;
async function pollCloseRequest() {
  if (!inWindow() || S.exited) return;
  let requested = false;
  try { requested = await window.pywebview.api.consume_close_request(); } catch (_) { return; }
  if (!requested || closeAskBusy) return;
  if (S.uploads) { toast("音频正在上传，请完成后再退出", "warn"); return; }
  closeAskBusy = true;
  try { await window.pywebview.api.report_ui_state("confirm_open"); } catch (_) {}
  const yes = await confirmBox("确定退出 VoiceNote 吗？", "退出", "取消");
  closeAskBusy = false;
  if (!yes) {                                // 取消：窗口保持打开
    try { await window.pywebview.api.report_ui_state("confirm_cancel"); } catch (_) {}
    return;
  }
  await doQuit();                             // 检查都过了它才会调 confirm_quit() + quit() 关窗口
}

// ------------------------------------------------------------------ 右侧：转写稿
async function openTranscript(id) {
  try {
    const res = await api("GET", `/api/transcripts/${enc(id)}`);
    S.cur = res.data; S.notes = res.notes; S.people = res.people; S.selfName = res.self_name;
    S.panels = { summary: null, coach: null }; S.stopAt = null; S.playingIdx = -1; S.collapsed = false; S.filterSpk = null;
    $("#notes-lang").value = res.notes_language;
    S.notesLang = res.notes_language;
    renderViewer();
    renderDone();
    $("#main").scrollTo(0, 0);
  } catch (e) { showError(e); }
}

function renderViewer() {
  const d = S.cur;
  $("#welcome").hidden = true;
  $("#viewer").hidden = false;
  $("#v-title").textContent = d.title;
  const audio = $("#audio");
  audio.hidden = !d.has_audio;
  $("#v-noaudio").hidden = d.has_audio;
  if (d.has_audio) audio.src = `/api/transcripts/${enc(d.id)}/audio`; else audio.removeAttribute("src");
  renderChips();
  renderUtterances();
  renderMe();
  renderNoteButtons();
  applyLock();   // 这一份正在做 AI 核对等慢事：只读；没有：可以编辑
  for (const kind of KINDS) panelEl(kind).hidden = true;
  setUttsCollapsed(false);
}

function setUttsCollapsed(on) {
  S.collapsed = on;
  $("#viewer").classList.toggle("collapsed", on);
  refreshToggles();
}

async function saveTitle(node) {
  const orig = node.dataset.orig ?? S.cur.title;
  const title = node.textContent.replace(/\s+/g, " ").trim();
  if (title === orig) { node.textContent = orig; return; }
  if (!title) { node.textContent = orig; toast("录音名称不能为空", "warn"); return false; }
  try {
    const res = await api("PATCH", `/api/transcripts/${enc(S.cur.id)}/title`, { title });
    S.cur = res.data;
    node.textContent = S.cur.title;
    refreshHistory();
    toast("录音名称已修改");
    refreshTranscripts();
  } catch (e) { node.textContent = orig; showError(e); return false; }
}

function renderChips() {
  const box = $("#v-speakers");
  box.replaceChildren();
  if (S.filterSpk && !S.cur.speakers[S.filterSpk]) S.filterSpk = null;   // 改名 / 合并之后这个编号可能没了
  const count = {};
  for (const u of S.cur.utterances) count[u.speaker] = (count[u.speaker] || 0) + 1;
  for (const id of speakerIds()) {
    const s = S.cur.speakers[id];
    const label = s.display + (s.confirmed ? "" : s.name ? "（自动）" : "（未命名）");
    const on = S.filterSpk === id;
    const edit = el("button", { class: "chip-edit", title: "修改这位说话人的名字", "aria-label": `修改「${s.display}」的名字` }, "✎");
    edit.addEventListener("click", ev => { ev.stopPropagation(); openPopover(ev.currentTarget.parentElement, { speaker: id }); });
    box.append(el("span", {
      class: "chip" + (on ? " on" : ""), role: "button", tabindex: "0", "aria-pressed": String(on),
      title: on ? "再点一次，显示全部句子" : `只看「${s.display}」的 ${count[id] || 0} 句`,
      onclick: () => toggleSpeakerFilter(id),
      onkeydown: ev => { if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); toggleSpeakerFilter(id); } },
    }, el("span", { class: "dot", style: `background:${colorOf(id)}` }), label, el("span", { class: "chip-n", text: String(count[id] || 0) }), edit));
  }
}

// 点上面的发言人：下面只显示他的句子；再点一次（或点“显示全部”）恢复。只是隐藏，句子编号、播放、编辑都照旧
function toggleSpeakerFilter(id) {
  S.filterSpk = S.filterSpk === id ? null : id;
  renderChips();
  applyFilter();
  $("#main").scrollTo({ top: 0 });
}

function applyFilter() {
  const id = S.filterSpk;
  let shown = 0;
  S.cur.utterances.forEach((u, i) => {
    const row = $(`#u${i}`);
    if (!row) return;
    const hide = !!id && u.speaker !== id;
    row.hidden = hide;
    if (!hide) shown++;
    const prev = row.querySelector(".row-actions .mini");   // 第一个小按钮是“并入上一句”
    if (prev) {
      prev.disabled = i === 0 || !!id;   // 筛选时上一句多半是别人的、看不见：先取消筛选再合并
      prev.title = id ? "先点“显示全部”再合并（现在只显示一位说话人，上一句可能被隐藏了）" : "并入上一句（合成一句）";
    }
  });
  const bar = $("#filter-bar");
  if (bar) {
    bar.hidden = !id;
    if (id) {
      const s = S.cur.speakers[id];
      bar.querySelector(".fb-text").textContent = `只显示「${s.display}」的 ${shown} 句（共 ${S.cur.utterances.length} 句）`;
      bar.querySelector(".fb-dot").style.background = colorOf(id);
    }
  }
}

function renderUtterances() {
  const box = $("#utts");
  box.replaceChildren(el("div", { class: "hint", text: "点句子左边的说话人名字改人名；点上方的发言人只看他的句子；点文字直接改（回车保存）；光标放在句子中间，点 ✂ 或按 Ctrl+Enter 拆成两句；点 ⤴ 并入上一句；点 ✕ 删掉这一句（只有“嗯”“呃”之类的碎片）。" }));
  const bar = el("div", { id: "filter-bar", class: "filter-bar", hidden: true },
    el("span", { class: "fb-dot dot" }), el("span", { class: "fb-text" }),
    el("button", { class: "mini", type: "button", onclick: () => toggleSpeakerFilter(S.filterSpk) }, "显示全部"));
  box.append(bar);
  const frag = document.createDocumentFragment();
  S.cur.utterances.forEach((u, i) => frag.append(utterRow(u, i)));
  box.append(frag);
  applyFilter();
}

// 合并 / 拆分之后句子的位置会变：整页重画，保持滚动位置，并让相关的句子闪一下
function rerenderUtterances(flash) {
  const y = $("#main").scrollTop;
  S.playingIdx = -1;
  renderChips(); renderUtterances(); renderMe(); updateNoteStale(); refreshToggles();
  $("#main").scrollTop = y;
  for (const i of flash) { const row = $(`#u${i}`); if (row) { row.classList.add("flash"); setTimeout(() => row.classList.remove("flash"), 1200); } }
  refreshTranscripts();
}

function caretOffset(node) {
  const sel = window.getSelection();
  if (!sel.rangeCount || !node.contains(sel.anchorNode)) return null;
  const r = sel.getRangeAt(0).cloneRange();
  r.selectNodeContents(node);
  r.setEnd(sel.anchorNode, sel.anchorOffset);
  return r.toString().length;
}

async function splitAt(i, node) {
  const text = node.textContent;
  const pos = caretOffset(node);
  if (pos === null) { toast("先点一下文字，把光标放在要断开的地方", "warn"); return; }
  const left = text.slice(0, pos).trim(), right = text.slice(pos).trim();
  if (!left || !right) { toast("光标在句首或句尾，没法拆分；请放在句子中间", "warn"); return; }
  node.dataset.skip = "1";   // 页面马上重画，这个输入框不要再触发“保存”
  try {
    const res = await api("POST", `/api/transcripts/${enc(S.cur.id)}/utterance/${S.cur.utterances[i].id}/split`,
      { left, right, expect: node.dataset.orig ?? S.cur.utterances[i].text });
    S.cur = res.data;
    rerenderUtterances([i, i + 1]);
    toast("已拆成两句（断点的时间是估算的，可点播放核对）");
  } catch (e) { node.dataset.skip = ""; await fail(e); }
}

async function deleteUtt(i, node) {
  if (document.activeElement !== node) await saveFocusedEdit();   // 正在改别的句子：先存，再删这一句
  node.dataset.skip = "1";
  try {
    const res = await api("POST", `/api/transcripts/${enc(S.cur.id)}/utterance/${S.cur.utterances[i].id}/delete`);
    S.cur = res.data;
    rerenderUtterances([Math.max(0, res.index - 1)]);
    toast("已删除这一句", false, { label: "撤销", fn: () => stepHistory("undo") });
  } catch (e) { node.dataset.skip = ""; await fail(e); }
}

// 点 ⤴ ✕ 这些按钮时，光标还留在某一句里（按钮不抢焦点），那一句刚改的字还没保存。
// 先把它存好，再合并 / 删除，否则页面重画，刚改的字（比如刚加的标点）就丢了。
async function saveFocusedEdit() {
  const a = document.activeElement;
  if (a && a.matches && a.matches("#utts .txt") && !a.dataset.skip) await saveText(+a.dataset.i, a);
  await S.pending;
}

async function mergePrev(i, node) {
  const us = S.cur.utterances;
  if (i < 1) return;
  if (us[i - 1].speaker !== us[i].speaker &&
      !await confirmBox(`这两句不是同一个说话人。合并后算作上一句的说话人“${S.cur.speakers[us[i - 1].speaker].display}”。继续吗？`)) return;
  await saveFocusedEdit();   // 光标在上一句、这一句或别的句子里都一样：先存
  const typed = node.textContent.replace(/\s+/g, " ").trim();
  if (typed && typed !== (node.dataset.orig ?? us[i].text)) await saveText(i, node);   // 这一句没聚焦但改过（少见）
  node.dataset.skip = "1";
  try {
    const res = await api("POST", `/api/transcripts/${enc(S.cur.id)}/utterance/${S.cur.utterances[i].id}/merge`, { prev: S.cur.utterances[i - 1].id });
    S.cur = res.data;
    rerenderUtterances([res.index]);
    toast("已并入上一句");
  } catch (e) { node.dataset.skip = ""; await fail(e); }
}

// 一句话可以同时有几个标签：已校对（人工点过 / 改过）、AI 核对（大模型核对或整理过）、已自动修正（按你以前的修改自动改的）
function markNodes(u) {
  const out = [];
  if (u.proofread || u.edited) out.push(el("span", { class: "tag human", title: u.asr ? `原识别：${u.asr}` : "人工看过这一句", text: "已校对" }));
  if (u.llm_fixed || u.llm_tidy) {
    const lines = [];
    if (u.asr) lines.push(`原识别：${u.asr}`);
    if (u.llm_fixed) lines.push(`核对：${u.llm_fixed.reason || "按学习记录修正"}`);
    if (u.llm_tidy) lines.push(u.asr ? "整理：去掉了语气词、停顿和重复，加了标点并断句" : "由上一句拆分出来的（AI 整理时按标点断开）");
    lines.push("不对的话直接改回去，它会记住不再这样改");
    out.push(el("span", { class: "tag ai", title: lines.join("\n"), text: "AI 核对" }));
  }
  if (u.auto_fixed) out.push(el("span", { class: "tag rule", title: `原识别：${u.asr || ""}（按你之前的修改自动改的）`, text: "已自动修正" }));
  return out;
}

function smarkNode(u) {
  if (u.spk_auto) return el("span", { class: "smark auto", title: `按声纹判定的（相似度 ${u.spk_auto.score}），原来是 ${S.cur.speakers[u.spk_auto.from]?.display || u.spk_auto.from}。对的话，选一下这个名字就算确认`, text: `≈${u.spk_auto.score}` });
  if (u.spk_locked) return el("span", { class: "smark", title: "发言人已校对，会作为声纹参照", text: "✓" });
  return el("span", { class: "smark" });
}

function utterRow(u, i) {
  const s = S.cur.speakers[u.speaker] || { display: u.speaker };
  const txt = el("div", { class: "txt", contenteditable: curOp() ? "false" : "true", spellcheck: "false", "data-i": i, text: u.text });
  txt.addEventListener("focus", () => {
    txt.dataset.orig = txt.textContent;
    markProofread(i);   // 人工点了这句文字：不管改不改，都算校对过
  });
  txt.addEventListener("keydown", ev => {
    if (ev.key === "Enter" && (ev.ctrlKey || ev.metaKey)) { ev.preventDefault(); splitAt(i, txt); }
    else if (ev.key === "Enter" && !ev.shiftKey) { ev.preventDefault(); txt.blur(); }
    else if (ev.key === "Escape") { txt.textContent = txt.dataset.orig; txt.blur(); }
  });
  // 用鼠标点进一句话要修改时，只从这句开头播放一次、播完就停；之后在这句话里点来点去（移动光标、选字）不会重播。
  // 想再听一遍：点这一行的 ▶（它不会抢走光标，文字仍可继续编辑）
  txt.addEventListener("mousedown", () => { if (document.activeElement !== txt) playUtt(i); });
  txt.addEventListener("paste", ev => {
    ev.preventDefault();
    const t = (ev.clipboardData || window.clipboardData).getData("text").replace(/\s*\n\s*/g, " ");
    document.execCommand("insertText", false, t);
  });
  txt.addEventListener("blur", () => { if (!txt.dataset.skip) S.pending = saveText(i, txt); });
  const row = el("div", { class: "utt", id: `u${i}` },
    el("span", { class: "no", title: "第几句（删除、合并、拆分之后会自动重新编号）", text: String(i + 1) }),
    (() => {
      const b = el("button", { class: "play", title: S.cur.has_audio ? "重新播放这一句（不影响正在编辑的文字）" : "没有可播放的音频", disabled: !S.cur.has_audio, onclick: () => playUtt(i) }, "▶");
      b.addEventListener("mousedown", ev => ev.preventDefault());   // 不让按钮抢走文字框的焦点
      return b;
    })(),
    el("button", { class: "who", style: `color:${colorOf(u.speaker)}`, title: "点击修改说话人", onclick: ev => openPopover(ev.currentTarget, { speaker: u.speaker, index: i }) }, s.display),
    el("span", { class: "ts", text: fmtDur(u.start) }),
    smarkNode(u),
    txt,
    el("span", { class: "mark" }, ...markNodes(u)),
    el("span", { class: "row-actions" }, ...[
      el("button", { class: "mini", title: "并入上一句（合成一句）", disabled: i === 0, onclick: () => mergePrev(i, txt) }, "⤴"),
      el("button", { class: "mini", title: "在光标处拆成两句（Ctrl+Enter）", onclick: () => splitAt(i, txt) }, "✂"),
      el("button", { class: "mini", title: "删除这一句", onclick: () => deleteUtt(i, txt) }, "✕"),
    ].map(b => { b.addEventListener("mousedown", ev => ev.preventDefault()); return b; })));
  // 点一句话（空白处或文字）：播放进度条跳到这句话的开头，不改变播放/暂停状态
  // 点一句话的空白处、序号、时间：播放条跳到这句话的开头（不播放）。点文字本身见上面：只在进入这句话时播放一次
  row.addEventListener("click", ev => { if (!ev.target.closest("button, .txt")) seekToUtt(i); });
  return row;
}

function updateMark(i) {
  const row = $(`#u${i}`);
  if (row) $(".mark", row).replaceChildren(...markNodes(S.cur.utterances[i]));
}

function markProofread(i) {
  const u = S.cur.utterances[i];
  if (!u || u.proofread || u.edited) return;
  u.proofread = true;
  updateMark(i);
  api("POST", `/api/transcripts/${enc(S.cur.id)}/utterance/${u.id}/proofread`, {}).catch(() => { /* 只是个标记，失败了下次点还会再记 */ });
}

async function saveText(i, node) {
  const uid = S.cur.utterances[i].id;      // 按句子编号定位，不按第几句（页面过期时按位置会改到别的句子）
  const orig = node.dataset.orig ?? S.cur.utterances[i].text;
  const text = node.textContent.replace(/\s+/g, " ").trim();
  if (text === orig) { node.textContent = orig; return; }
  if (!text) { node.textContent = orig; toast("文字不能为空", "warn"); return false; }
  try {
    const res = await api("PATCH", `/api/transcripts/${enc(S.cur.id)}/utterance/${uid}`, { text, expect: orig });
    S.cur = res.data;
    node.dataset.orig = text;
    node.textContent = text;
    node.classList.add("saved");
    setTimeout(() => node.classList.remove("saved"), 1000);
    updateMark(i);
    updateNoteStale();
    toast(res.rejected_fix ? "已保存。记下了：大模型这样改不对，以后不再这样改" : res.learned.length ? "已保存，已记住：" + res.learned.join("；") : "已保存");
    refreshTranscripts();
  } catch (e) { node.textContent = orig; await fail(e, text); return false; }
}

// ------------------------------------------------------------------ 修改说话人
function closePopover() { $("#popover").hidden = true; }

function openPopover(anchor, ctx) {
  const pop = $("#popover");
  pop.replaceChildren();
  const cur = S.cur.speakers[ctx.speaker];
  const names = [...new Set([...speakerIds().map(id => S.cur.speakers[id]).filter(s => s.name).map(s => s.display), ...S.people])];
  const input = el("input", { type: "text", list: "names", maxlength: "60", placeholder: "输入或选择名字", value: ctx.index === undefined ? (cur.name || "") : "" });
  const scopeAll = el("input", { type: "radio", name: "scope", value: "all" });
  const scopeOne = el("input", { type: "radio", name: "scope", value: "one", checked: true });   // 默认只改这一句，免得误改所有
  const submit = async (merge = false) => {
    const name = input.value.trim();
    if (!name) { input.focus(); return; }
    const one = ctx.index !== undefined && scopeOne.checked;
    try {
      const res = one
        ? await api("PATCH", `/api/transcripts/${enc(S.cur.id)}/utterance/${S.cur.utterances[ctx.index].id}`, { speaker_name: name })
        : await api("PATCH", `/api/transcripts/${enc(S.cur.id)}/speaker`, { speaker: ctx.speaker, name, merge });
      S.cur = res.data;
      closePopover();
      const y = $("#main").scrollTop;
      renderChips(); renderUtterances(); renderMe(); updateNoteStale();
      $("#main").scrollTop = y;
      toast(one ? `这一句已改为 ${name}`
        : `已改为 ${res.data.speakers[res.merged_into || ctx.speaker].display}` + (res.merged_into ? "（并入了同名的说话人）" : "") + (res.voiceprint_saved ? "，声纹已存入声纹库" : ""));
      refreshTranscripts();
    } catch (e) {
      if (e.data && e.data.conflict) askMerge(anchor, ctx, name, e.data.conflict, submit);
      else showError(e);
    }
  };
  input.addEventListener("keydown", ev => { if (ev.key === "Enter") submit(); else if (ev.key === "Escape") closePopover(); });
  pop.append(
    el("div", { class: "small muted", text: ctx.index === undefined ? `修改“${cur.display}”` : `这句话是谁说的？（现在：${cur.display}）` }),
    input,
    el("datalist", { id: "names" }, names.map(n => el("option", { value: n }))),
    ctx.index === undefined ? null : el("div", {},
      el("label", { class: "radio" }, scopeOne, " 只改这一句（对的话，选原来的名字就是确认）"),
      el("label", { class: "radio" }, scopeAll, ` 改“${cur.display}”的所有发言`)),
    el("div", { class: "row" },
      el("button", { class: "ghost", onclick: closePopover }, "取消"),
      el("button", { class: "primary", onclick: () => submit() }, "确定")));
  pop.hidden = false;
  const r = anchor.getBoundingClientRect();
  const h = pop.offsetHeight;
  pop.style.left = `${Math.max(8, Math.min(r.left, window.innerWidth - 300))}px`;
  pop.style.top = `${r.bottom + 6 + h > window.innerHeight ? Math.max(8, r.top - h - 6) : r.bottom + 6}px`;
  input.focus();
  input.select();
}

// 新名字已经是本稿里的另一位说话人：合并后两个人的发言再也分不开，所以先问清楚，默认不合并
function askMerge(anchor, ctx, name, c, submit) {
  const pop = $("#popover");
  const cur = S.cur.speakers[ctx.speaker];
  pop.replaceChildren(
    el("div", { text: `本稿里已经有「${c.name}」（${c.confirmed ? "已确认" : "只是自动识别"}）。` }),
    el("p", { class: "small muted", text: `合并后，「${cur.display}」的所有发言会归到「${c.name}」名下，而且以后分不开了。` +
      (c.confirmed ? "" : `如果是点错了名字，请换一个名字；如果只是某一句说错了人，请用“只改这一句”。`) }),
    el("div", { class: "row" },
      el("button", { class: "ghost", onclick: () => openPopover(anchor, ctx) }, "改用其他名字"),
      el("button", { class: "primary", onclick: () => submit(true) }, "合并成一个人")));
}

document.addEventListener("mousedown", ev => {
  const pop = $("#popover");
  if (!pop.hidden && !pop.contains(ev.target) && !ev.target.closest(".who, .chip")) closePopover();
});

// ------------------------------------------------------------------ 播放与进度同步
function seekToUtt(i) {
  if (!S.cur.has_audio) return;
  const audio = $("#audio");
  S.seekFromRow = true;      // 这次跳转是从转录发起的，不需要再把转录滚到中间
  S.stopAt = null;
  audio.currentTime = S.cur.utterances[i].start;
  setPlaying(i, false);
}

function playUtt(i) {
  if (!S.cur.has_audio) return;
  const audio = $("#audio");
  seekToUtt(i);
  S.stopAt = S.cur.utterances[i].end;
  audio.play().catch(e => showError(e, "无法播放"));
}

function seekToTime(sec, play) {
  const audio = $("#audio");
  S.stopAt = null;
  audio.currentTime = sec;
  if (play) audio.play().catch(e => showError(e, "无法播放"));
}

// 时间 t 对应的句子：最后一个开头不晚于 t 的句子（句子之间的空隙算前一句）
function utteranceAt(t) {
  const us = S.cur.utterances;
  let idx = 0;
  for (let k = 0; k < us.length; k++) { if (us[k].start <= t + 0.05) idx = k; else break; }
  return idx;
}

function setPlaying(idx, scroll) {
  if (idx === S.playingIdx && !scroll) return;
  if (S.playingIdx >= 0) $(`#u${S.playingIdx}`)?.classList.remove("playing");
  S.playingIdx = idx;
  const row = idx >= 0 ? $(`#u${idx}`) : null;
  row?.classList.add("playing");
  if (scroll) row?.scrollIntoView({ block: "center", behavior: "smooth" });
}

function initPlayer() {
  const audio = $("#audio");
  audio.addEventListener("pause", () => { S.stopAt = null; });
  audio.addEventListener("timeupdate", () => {
    if (!S.cur || !S.cur.utterances.length) return;
    const t = audio.currentTime;
    if (S.stopAt !== null && t >= S.stopAt) { audio.pause(); S.stopAt = null; }
    const idx = utteranceAt(t);
    if (idx !== S.playingIdx) setPlaying(idx, !audio.paused);  // 播放时转录跟着走
  });
  // 在进度条上点一下或拖动：转录跳到对应位置
  audio.addEventListener("seeked", () => {
    if (!S.cur || !S.cur.utterances.length) return;
    const fromRow = S.seekFromRow;
    S.seekFromRow = false;
    setPlaying(utteranceAt(audio.currentTime), !fromRow);
  });
}

// ------------------------------------------------------------------ 会议摘要 / 教练
const KIND_LABEL = { summary: "会议摘要", coach: "教练" };

function renderMe() {
  const sel = $("#me");
  const prev = sel.value;
  sel.replaceChildren();
  const names = [...new Set(speakerIds().map(id => S.cur.speakers[id].display))];
  sel.append(el("option", { value: "", text: "请选择…" }));
  for (const n of names) sel.append(el("option", { value: n, text: n }));
  // 默认只分析“我”（设置里的“我的名字”）；录音里没有这个人，就让你自己选，不去猜
  sel.value = names.includes(prev) ? prev : names.includes(S.selfName) ? S.selfName : "";
}

const noteKey = (kind, lang) => kind === "coach" ? "coach" : `summary.${lang}`;

function renderNoteButtons() {
  const lang = $("#notes-lang").value;
  $("#btn-summary").textContent = "会议摘要" + (S.notes[noteKey("summary", lang)] ? " ✓" : "");
  $("#btn-coach").textContent = "教练" + (S.notes.coach ? " ✓" : "");
}

function noteStale(key) {
  const m = S.notes[key];
  return !!m && Number(m.rev) !== Number(S.cur.rev || 0);
}

const KINDS = ["summary", "coach"];
const panelEl = kind => $(`#panel-${kind}`);
const panelKey = kind => { const p = S.panels[kind]; return p ? noteKey(kind, p.lang) : null; };

function updateNoteStale() {
  for (const k of Object.keys(S.notes)) S.notes[k].stale = noteStale(k);
  for (const kind of KINDS) {
    const key = panelKey(kind);
    $(".note-stale", panelEl(kind)).hidden = !(key && noteStale(key));
  }
  refreshToggles();
}

// 页面顶部那排按钮：转录校对 / 会议摘要 / 教练。随时可见，点一下收起或展开
function refreshHistory() {
  const h = S.cur && S.cur.history;
  const set = (id, text, label) => {
    const b = $(id);
    b.disabled = !label;
    b.title = label ? `${text}：${label}` : `没有可以${text}的操作`;
  };
  set("#btn-undo", "撤销", h && h.undo_label);
  set("#btn-redo", "重做", h && h.redo_label);
}

async function stepHistory(kind) {
  const active = document.activeElement;
  if (active && active.isContentEditable) active.blur();      // 先把正在输入的文字存好（它自己会记一步）
  await S.pending;
  try {
    const res = await api("POST", `/api/transcripts/${enc(S.cur.id)}/${kind}`, {});
    S.cur = res.data;
    $("#v-title").textContent = S.cur.title;
    rerenderUtterances([]);
    toast(`${kind === "undo" ? "已撤销" : "已重做"}：${res.label}`);
  } catch (e) { showError(e); }
}

// AI 核对：先按学习记录核对术语和缩写，再整理口语（去语气词、停顿和重复，加标点并断句）。人工校对过的句子也在范围内
async function llmReview() {
  if (!await confirmBox("AI 核对会依次做两件事（做完再由你人工校对）：\n\n1. 整理口语：去掉语气词（嗯、呃、那个……）、停顿和思考时的重复，加标点，并按标点把长句断开\n2. 按你以前的修改记录（术语、英文缩写、改过的例子）核对识别错误\n\n· 两步都只做很小的改动，程序会检查：整理只删不改，改字的结果不采用\n· 你人工校对过的句子也会参与\n· 会改变断句；断开后每句的起止时间按字数比例估算\n· 改过的句子标“AI 核对”，不对就改回去，它会记住\n· 可以点“撤销”整批退回\n\n会调用你配置的大模型，需要几十秒，继续吗？")) return;
  const active = document.activeElement;
  if (active && active.isContentEditable) active.blur();
  await S.pending;
  const title = S.cur.title, tid0 = S.cur.id;
  try {
    const res = await withLock("review", "AI 核对进行中，这份录音暂时不能编辑（做完会自动放开；可以先去校对别的录音）", "AI 核对中…", async tid => {
      // 每 1.5 秒看一下进度：做到第几块、用了多久（带思考的模型每块要几十秒，没有进度会以为卡住了）
      const timer = setInterval(async () => {
        try {
          const p = await api("GET", `/api/transcripts/${enc(tid)}/llm-review/progress`);
          const op = S.ops[tid];
          if (!p.running || !op) return;
          const pct = p.total ? `，${Math.round(p.done / p.total * 100)}%` : "";
          const left = p.total && p.done ? `，预计还要 ${fmtSecs(p.elapsed / p.done * (p.total - p.done))}` : "";
          op.banner = `AI 核对进行中（${p.model}）：${p.msg}${pct}，已用 ${fmtSecs(p.elapsed)}${left}。这份录音暂时不能编辑，做完会自动放开；可以先去校对别的录音`;
          op.label = p.total ? `AI 核对中 ${p.done}/${p.total}…` : "AI 核对中…";
          if (S.cur && S.cur.id === tid) applyLock(); else renderDone();
        } catch (_) { /* 只是进度，读不到就算了 */ }
      }, 1500);
      try { return { tid, data: await api("POST", `/api/transcripts/${enc(tid)}/llm-review`, {}) }; } finally { clearInterval(timer); }
    });
    await deliver(res.tid, title, "AI 核对", () => showReviewResult(res.data));
  } catch (e) { await opFailed(e, title, tid0); }
}

function showReviewResult(res) {
    S.cur = res.data;
    rerenderUtterances([]);
    $("#reid-title").textContent = "AI 核对的结果";
    const box = $("#reid-body");
    box.replaceChildren();
    const st = res.stats;
    box.append(el("p", { text: `整理口语：整理了 ${st.changed} 句，多断出 ${st.split} 句，整句删掉 ${st.removed} 句；核对术语和缩写：改了 ${res.fixes.length} 句。` +
      (st.punct_only ? `其中 ${st.punct_only} 句模型还顺手改了字，字没有采用，只加了它的标点和断句。` : "") +
      (res.already ? `（${res.already} 句上次已经整理过、之后没改，这次跳过）` : "") }));
    if (res.examples.length) {
      box.append(el("h3", { text: "整理口语" }));
      for (const x of res.examples.slice(0, 30)) box.append(el("div", { class: "recent", text: `${x.before}\n→ ${x.after}` }));
    }
    if (res.fixes.length) {
      box.append(el("h3", { text: "核对（术语、缩写）" }));
      for (const c of res.fixes.slice(0, 30)) box.append(el("div", { class: "recent", text: `${c.before}\n→ ${c.after}${c.reason ? `（${c.reason}）` : ""}` }));
    }
    if (res.skipped) {   // 大模型接口中途出错：做成的已经保存，没做成的告诉用户（报错一直显示，直到点 ✕）
      const sk = res.skipped;
      const msg = `AI 核对没有全部完成：${sk.tidy} 句没整理、${sk.proofread} 句没核对，其余的已经保存。可以再点一次「AI 核对」补上（已经整理过的句子一般不会再变；不满意可以撤销）。原因：${sk.reason}`;
      box.prepend(el("p", { class: "warn", text: msg }));
      const e = new Error(msg); e.status = 200;   // 服务器已经记进日志
      showError(e);
    }
    if (!res.fixes.length && !res.examples.length && !res.skipped) box.append(el("p", { class: "muted", text: "没有发现需要改的地方。" }));
    else box.append(el("p", { class: "small muted", text: "改过的句子标「AI 核对」。不对的就改回去，它会记住；不放心可以点右上角“撤销”整批退回。" }));
    $("#dlg-reid").showModal();
}

// 手工校对前面几句的发言人，再用它们的声纹逐句判断其余句子是谁说的
function openRest() {
  const us = S.cur.utterances;
  let lead = 0;
  while (lead < us.length && us[lead].spk_locked) lead++;
  $("#rest-total").textContent = us.length;
  $("#rest-upto").max = us.length;
  $("#rest-upto").value = lead || Math.min(20, us.length);
  $("#dlg-rest").showModal();
}

async function identifyRest(ev) {
  ev.preventDefault();
  const upto = parseInt($("#rest-upto").value, 10);
  if (!(upto >= 1)) { toast("请填写已校对到第几句", "warn"); return; }
  $("#dlg-rest").close();
  const active = document.activeElement;
  if (active && active.isContentEditable) active.blur();
  await S.pending;
  const title = S.cur.title, tid0 = S.cur.id;
  try {
    const out = await withLock("rest", "正在逐句识别发言人，这份录音暂时不能编辑（做完会自动放开；可以先去校对别的录音）", "识别中，请稍候…",
      async tid => ({ tid, data: await api("POST", `/api/transcripts/${enc(tid)}/identify-rest`, { upto }) }));
    await deliver(out.tid, title, "识别其余句子", () => showRestResult(out.data));
  } catch (e) { await opFailed(e, title, tid0); }
}

function showRestResult(res) {
    S.cur = res.data;
    rerenderUtterances(res.changes.map(c => c.index));
    $("#reid-title").textContent = "识别结果";
    const box = $("#reid-body");
    box.replaceChildren();
    const refs = Object.entries(res.refs_by_speaker).map(([n, k]) => `${n} ${k} 句`).join("、");
    box.append(el("p", { text: `参照：${res.references} 句已校对的句子（${refs}）。` }));
    box.append(el("p", { text: `检查了 ${res.checked} 句：改了 ${res.changes.length} 句，${res.same} 句和原来一致，${res.uncertain} 句拿不准没有动` + (res.short ? `；另有 ${res.short} 句太短，没法判断。` : "。") }));
    if (res.changes.length) {
      box.append(el("h3", { text: "改动" }));
      for (const c of res.changes.slice(0, 40)) box.append(el("div", { class: "recent", text: `第 ${c.index + 1} 句「${c.text}」：${c.from_name} → ${c.to_name}（相似度 ${c.score}）` }));
      if (res.changes.length > 40) box.append(el("div", { class: "recent", text: `……还有 ${res.changes.length - 40} 句` }));
      box.append(el("p", { class: "small muted", text: "改过的句子旁边标着 ≈相似度。不放心就点右上角“撤销”，整批退回；对的句子，选一下它的名字就算确认。" }));
    }
    $("#dlg-reid").showModal();
}

// 用现在校对好的句子重新提取声纹、重新识别说话人：文字和断句不变，已确认的名字不动，可以撤销
async function reidentify() {
  if (!await confirmBox("用现在校对好的句子重新识别说话人。\n\n· 文字、时间、断句、谁说了哪一句都不会变\n· 你已经确认的名字不会变，只会用现在的句子刷新它们的声纹\n· 只有“自动识别”的结果可能变化\n· 做完可以点“撤销”回到原样\n\n需要几十秒，继续吗？")) return;
  const active = document.activeElement;
  if (active && active.isContentEditable) active.blur();
  await S.pending;
  const title = S.cur.title, tid0 = S.cur.id;
  try {
    const out = await withLock("reid", "正在重新识别声纹，这份录音暂时不能编辑（做完会自动放开；可以先去校对别的录音）", "识别中…",
      async tid => ({ tid, data: await api("POST", `/api/transcripts/${enc(tid)}/reidentify`, {}) }));
    await deliver(out.tid, title, "重新识别声纹", () => showReidResult(out.data));
  } catch (e) { await opFailed(e, title, tid0); }
}

function showReidResult(res) {
    S.cur = res.data;
    rerenderUtterances([]);
    const box = $("#reid-body");
    box.replaceChildren();
    const label = n => (S.cur.speakers[n] ? S.cur.speakers[n].display : n);
    if (res.changes.length) {
      box.append(el("h3", { text: "自动识别结果有变化" }));
      for (const c of res.changes) {
        const was = c.from || "未识别", now = c.to ? c.to : (c.suggestion ? `未识别（可能是 ${c.suggestion}）` : "未识别");
        box.append(el("div", { class: "recent", text: `${S.cur.speakers[c.speaker] ? "说话人 " + c.speaker.slice(1) : c.speaker}：${was} → ${now}${c.score != null ? `（相似度 ${c.score}）` : ""}` }));
      }
    } else box.append(el("p", { class: "muted", text: "自动识别的结果没有变化。" }));
    const weak = res.warnings.filter(w => !w.ok);
    box.append(el("h3", { text: "已确认的名字，和声纹库对一下" }));
    if (!res.warnings.length) box.append(el("p", { class: "muted small", text: "声纹库里还没有这些人在别的录音里的声纹，没法对照。" }));
    for (const w of res.warnings) box.append(el("div", { class: "recent", text: `${w.ok ? "✔" : "⚠"} ${label(w.speaker)}：与声纹库里的“${w.name}”相似度 ${w.score}${w.ok ? "" : "，偏低，请确认这位说话人的名字对不对、句子有没有分错人"}` }));
    if (weak.length) toast(`有 ${weak.length} 位已确认的名字和声纹对不上，详见弹窗`, "warn");
    $("#reid-title").textContent = "重新识别声纹";
    $("#dlg-reid").showModal();
}

function refreshToggles() {
  if (!S.cur) return;
  refreshHistory();
  $("#tg-utts").textContent = `${S.collapsed ? "▸" : "▾"} 转录校对（${S.cur.utterances.length} 句）`;
  for (const kind of KINDS) {
    const p = S.panels[kind];
    const exists = kind === "summary" ? Object.keys(S.notes).some(k => k.startsWith("summary.")) : !!S.notes.coach;
    const btn = $(`#tg-${kind}`);
    btn.hidden = !(exists || p);
    const stale = p && noteStale(panelKey(kind));
    btn.textContent = `${p && !p.collapsed ? "▾" : "▸"} ${KIND_LABEL[kind]}${stale ? " ⚠" : ""}`;
    btn.title = stale ? "转写稿在生成之后又改过" : `收起 / 展开${KIND_LABEL[kind]}`;
  }
}

function setPanelCollapsed(kind, on) {
  const p = S.panels[kind];
  if (!p) return;
  p.collapsed = on;
  panelEl(kind).classList.toggle("collapsed", on);
  $(".note-fold", panelEl(kind)).textContent = on ? "展开" : "收起";
  refreshToggles();
}

function scrollToBlock(node) { node.scrollIntoView({ block: "start", behavior: "smooth" }); }

function onToggle(kind) {
  if (kind === "utts") {
    setUttsCollapsed(!S.collapsed);
    if (!S.collapsed) scrollToBlock($("#utts"));
    return;
  }
  const p = S.panels[kind];
  if (!p) {   // 以前生成过、这次还没打开：读出来显示（不动转录的收起状态）
    if (kind === "summary") {
      const lang = $("#notes-lang").value;
      const have = S.notes[noteKey("summary", lang)] ? lang : Object.keys(S.notes).find(k => k.startsWith("summary."))?.slice(8);
      if (have) $("#notes-lang").value = have;
    }
    showNote(kind, false, { autoCollapse: false });
    return;
  }
  setPanelCollapsed(kind, !p.collapsed);
  if (!p.collapsed) scrollToBlock(panelEl(kind));
}

function renderPanel(kind) {
  const p = S.panels[kind];
  const box = panelEl(kind);
  box.hidden = false;
  $(".note-name", box).textContent = kind === "summary" ? `会议摘要 · ${p.lang === "zh" ? "中文" : "English"}` : `教练 · ${p.me}`;
  $("#reftip").hidden = true;
  $(".note-view", box).replaceChildren(renderMd(p.md, p.refs));
  $(".note-download", box).href = `/api/transcripts/${enc(S.cur.id)}/note/${kind}${kind === "summary" ? "/" + p.lang : ""}?download=1`;
  setPanelCollapsed(kind, false);
  updateNoteStale();
  renderNoteButtons();
}

async function showNote(kind, force, opts = { autoCollapse: true }) {
  const lang = $("#notes-lang").value;
  const key = noteKey(kind, lang);
  const btn = $(`#btn-${kind}`);
  const tid = S.cur.id, title = S.cur.title;
  const base = `/api/transcripts/${enc(tid)}`;
  const me = $("#me").value;
  if (kind === "coach" && !me && (force || !S.notes.coach)) { toast("请先在“分析谁的发言”里选择一位说话人", "warn"); return; }
  try {
    let note;
    if (!force && S.notes[key]) {
      note = await api("GET", `${base}/note/${kind}${kind === "summary" ? "/" + lang : ""}`);
    } else {
      const body = kind === "summary" ? { language: lang } : { me };
      note = await busy(btn, "生成中，请稍候…", async () => {
        const res = await api("POST", `${base}/${kind}`, body);
        if (S.cur && S.cur.id === tid) S.notes = res.notes;
        if (kind === "coach") S.selfName = me;
        return res;
      });
    }
    if (!S.cur || S.cur.id !== tid) {   // 生成期间切到了别的录音：不要把结果放到正在看的这一份里
      const what = kind === "summary" ? "会议摘要" : "教练";
      toast(`「${title}」的${what}已经生成`, "", { label: "查看", fn: async () => { await openTranscript(tid); if (S.cur && S.cur.id === tid) showNote(kind, false); } });
      return;
    }
    S.panels[kind] = { lang, me: kind === "coach" ? (S.notes.coach?.speaker || me) : "", md: note.markdown, refs: note.refs || {}, collapsed: false };
    renderPanel(kind);
    if (opts.autoCollapse) setUttsCollapsed(true);   // 从下面的按钮生成 / 打开时，转录校对自动收起，腾出页面
    scrollToBlock(panelEl(kind));
  } catch (e) { showError(e, S.cur && S.cur.id === tid ? "" : `「${title}」`); }
}

// ---- 圆圈数字（引用）：①–⑳ ㉑–㉟ ㊱–㊿，更大的写成 ⟨51⟩
function refNumber(ch) {
  const c = ch.codePointAt(0);
  if (c >= 0x2460 && c <= 0x2473) return c - 0x245F;
  if (c >= 0x3251 && c <= 0x325F) return c - 0x3251 + 21;
  if (c >= 0x32B1 && c <= 0x32BF) return c - 0x32B1 + 36;
  const m = ch.match(/^⟨(\d+)⟩$/);
  return m ? parseInt(m[1], 10) : 0;
}

function refNode(ch, refs) {
  const n = refNumber(ch);
  const uid = refs[String(n)];
  const node = el("span", { class: "ref", "data-n": n, tabindex: "0", text: String(n || ch) });
  if (uid === undefined) node.classList.add("dead");
  else node.dataset.uid = uid;
  return node;
}

function inline(text, refs) {
  const out = [];
  const re = /(\*\*[^*]+\*\*|`[^`]+`|[\u2460-\u2473\u3251-\u325F\u32B1-\u32BF]|⟨\d+⟩)/g;
  let last = 0, m;
  while ((m = re.exec(text))) {
    if (m.index > last) out.push(text.slice(last, m.index));
    const t = m[0];
    if (t.startsWith("**")) out.push(el("strong", { text: t.slice(2, -2) }));
    else if (t.startsWith("`")) {
      const inner = t.slice(1, -1);
      const tm = inner.match(/^\[(\d\d):(\d\d):(\d\d)\]$/);   // 教练里的时间：点一下跳到那一刻
      out.push(tm ? el("a", { class: "time", href: "#", "data-sec": +tm[1] * 3600 + +tm[2] * 60 + +tm[3], text: inner }) : el("code", { text: inner }));
    } else out.push(refNode(t, refs));
    last = m.index + t.length;
  }
  if (last < text.length) out.push(text.slice(last));
  return out;
}

const SECTION_CLASS = ["s1", "s2", "s3", "s4", "s5"];

function renderMd(md, refs = {}) {
  const root = document.createDocumentFragment();
  let box = root, stack = [], secs = 0, afterH1 = false;
  const add = node => { box.append(node); };
  // 列表项按缩进（每两个空格一层）嵌套：更深的一层放进上一项里面
  const item = (level, cls, ...kids) => {
    while (stack.length && stack[stack.length - 1].level > level) stack.pop();
    if (!stack.length || stack[stack.length - 1].level < level) {
      const ul = el("ul", { class: level ? "sub" : "" });
      const parent = stack.length ? stack[stack.length - 1].ul.lastElementChild : null;
      (parent || box).append(ul);
      stack.push({ level, ul });
    }
    const li = el("li", { class: cls }, ...kids);
    stack[stack.length - 1].ul.append(li);
    return li;
  };
  const lines = md.split("\n");
  for (let n = 0; n < lines.length; n++) {
    const line = lines[n].replace(/\s+$/, "");
    let m;
    if (!line.trim()) { stack = []; continue; }
    if ((m = line.match(/^(#{1,3})\s+(.*)$/))) {
      stack = [];
      const level = m[1].length;
      if (level === 2) {
        if (/^(引用原文|Sources)$/.test(m[2].trim())) break;   // 原文清单在文件里；界面里用鼠标悬停看
        box = el("section", { class: "sec " + SECTION_CLASS[secs++ % SECTION_CLASS.length] });
        root.append(box);
      }
      add(el("h" + level, {}, inline(m[2], refs)));
      afterH1 = level === 1;
    }
    else if (/^---+$/.test(line)) { stack = []; box = root; add(el("hr")); }
    else if ((m = line.match(/^>\s?(.*)$/))) {
      stack = [];
      add(el("blockquote", { class: afterH1 ? "meta" : "callout" }, inline(m[1], refs)));
      afterH1 = false;
    }
    else if ((m = line.match(/^(\s*)- \[( |x)\]\s+(.*)$/))) {
      const done = m[2] === "x";
      const box_ = el("input", { type: "checkbox", class: "task-check", "data-line": n, checked: done, title: "标记完成 / 取消" });
      const li = item(Math.floor(m[1].length / 2), "task" + (done ? " done" : ""), box_, el("span", { class: "task-text" }, ...inline(m[3], refs)));
      if (done) li.dataset.done = "1";
    }
    else if ((m = line.match(/^(\s*)[-*]\s+(.*)$/))) item(Math.floor(m[1].length / 2), "", ...inline(m[2], refs));
    else if ((m = line.match(/^\*\*(.+)\*\*$/))) { stack = []; add(el("h4", {}, inline(m[1], refs))); }
    else if ((m = line.match(/^_(.+)_$/))) { stack = []; box = root; add(el("p", { class: "muted small", text: m[1] })); }
    else { stack = []; add(el("p", {}, inline(line, refs))); }
  }
  return root;
}

// 引用的是句子的 id（合并、拆分后位置会变，id 不变）
function indexOfId(uid) {
  return S.cur.utterances.findIndex(u => u.id === uid || (u.aliases || []).includes(uid));
}

// 圆圈数字：鼠标放上去显示对应的转写原话；点一下播放那一句
function initRefs() {
  const tip = $("#reftip");
  const find = ev => ev.target.closest(".ref");
  for (const view of document.querySelectorAll(".note-view")) {
    view.addEventListener("mouseover", ev => {
      const r = find(ev);
      if (!r || !S.cur) return;
      const i = r.dataset.uid !== undefined ? indexOfId(+r.dataset.uid) : -1;
      const u = i >= 0 ? S.cur.utterances[i] : null;
      tip.replaceChildren();
      if (!u) tip.append(el("div", { class: "muted", text: "找不到对应的原话" }));
      else tip.append(
        el("div", { class: "tip-head" }, el("strong", { style: `color:${colorOf(u.speaker)}`, text: S.cur.speakers[u.speaker]?.display || u.speaker }), el("span", { class: "muted", text: `  ${fmtDur(u.start)}` })),
        el("div", { text: u.text }));
      tip.hidden = false;
      const b = r.getBoundingClientRect();
      const h = tip.offsetHeight;
      tip.style.left = `${Math.max(8, Math.min(b.left, window.innerWidth - tip.offsetWidth - 8))}px`;
      tip.style.top = `${b.bottom + 8 + h > window.innerHeight ? Math.max(8, b.top - h - 8) : b.bottom + 8}px`;
    });
    view.addEventListener("mouseout", ev => { if (find(ev)) tip.hidden = true; });
    view.addEventListener("change", ev => { if (ev.target.matches("input.task-check")) toggleTask(ev.target); });
    view.addEventListener("click", ev => {
      const r = find(ev);
      if (r && r.dataset.uid !== undefined && S.cur.has_audio) {
        const i = indexOfId(+r.dataset.uid);
        if (i >= 0) playUtt(i);
        return;
      }
      const t = ev.target.closest("a.time");
      if (t) { ev.preventDefault(); if (S.cur.has_audio) seekToTime(+t.dataset.sec, true); }
    });
  }
}

// 行动项的勾选框：状态直接写进摘要文件（刷新、复制、下载都带着）。失败就还原，不让界面和文件对不上
async function toggleTask(box) {
  const p = S.panels.summary;
  if (!p) return;
  const line = +box.dataset.line, checked = box.checked;
  const li = box.closest("li");
  li.classList.toggle("done", checked);
  box.disabled = true;
  try {
    const res = await api("POST", `/api/transcripts/${enc(S.cur.id)}/note/summary/${p.lang}/check`,
      { line, checked, expect: p.md.split("\n")[line] });
    p.md = res.markdown;
  } catch (e) {
    box.checked = !checked;
    li.classList.toggle("done", !checked);
    showError(e);
  } finally { box.disabled = false; }
}

// ---- 转录文字：复制为 Markdown / 下载 .md（导出的是服务器上现在保存着的内容，所以先把正在输入的字存好）
const exportUrl = (tid, download) => `/api/transcripts/${enc(tid)}/export?${download ? "download=1&" : ""}timestamps=${$("#export-ts").checked ? 1 : 0}`;

async function settleEdits() {
  const a = document.activeElement;
  if (a && a.isContentEditable && a.closest("#utts")) a.blur();   // 正在改的那一句，失去焦点时会自动保存
  await S.pending;
}

async function copyTranscript() {
  await settleEdits();
  const tid = S.cur.id;
  try {
    const text = await api("GET", exportUrl(tid, false));
    await navigator.clipboard.writeText(text);
    toast(`已复制转录文字（Markdown，${S.cur.utterances.length} 句）`);
  } catch (e) {
    if (e instanceof Error && e.status) showError(e);
    else toast("无法复制到剪贴板，请用“下载 .md”", "warn");
  }
}

async function saveTranscript() {
  await settleEdits();
  const a = el("a", { href: exportUrl(S.cur.id, true), download: "" });
  document.body.append(a);
  a.click();
  a.remove();
}

async function copyNote(kind) {
  const p = S.panels[kind];
  if (!p) return;
  try { await navigator.clipboard.writeText(p.md); toast("已复制"); }
  catch (_) { toast("无法复制到剪贴板，请用“下载 .md”", "warn"); }
}

// ------------------------------------------------------------------ 设置
const SETTINGS_UI = [
  ["library_dir", "text", "共享资料库文件夹", "Windows 和 macOS 分别填写各自 OneDrive 中 voicenote_database 的本地路径。转写稿、上传音频、学习记录、声纹库、日志和备份都按同一套相对结构放在这里，两边只需改这一个路径。请两台电脑轮流使用：退出程序并等 OneDrive 同步完成后再换另一台，不要同时打开或同时编辑同一份稿件"],
  ["watch_dir", "text", "录音文件夹", () => (S.canSyncIcloud
    ? "留空 = 自动使用 macOS 语音备忘录文件夹"
    : "留空 = 只用「上传音频」。填一个放着录音的文件夹也能直接列出来转录")],
  ["backend", "local|assemblyai|deepgram", "默认转写引擎", "local 在本机转写，录音不出电脑"],
  ["language", "text", "默认转写语言", "auto（自动）/ zh / en"],
  ["device", "auto|cuda|cpu|mps", "计算设备", "auto（默认）：有 NVIDIA 显卡就用 GPU，没有就用 CPU。cuda = 强制用显卡"],
  ["whisper_model", "text", "本地转写模型", "默认 large-v3-turbo。显存紧可以换 small / medium：快，但准确率下降"],
  ["whisper_batch_size", "int", "批处理大小", "0 = 不用批处理（默认，更准）。实测批处理在中文夹英文的录音上会整句漏掉一种语言，而且并不更快；确实很长的单语言录音可以填 8–16 试试"],
  ["whisper_cpu_threads", "int", "CPU 线程数", "0 = 自动（最多 16）。只在用 CPU 转写时生效"],
  ["diarization", "auto|on|off", "说话人分离", "auto：模型不可用时退化为不区分说话人，文字照常转；on：必须用，失败就报错；off：不区分，只出文字"],
  ["self_name", "text", "我的名字", "“教练”默认分析这个人的发言"],
  ["notes_language", "zh|en", "摘要的默认语言", ""],
  ["llm_provider", "anthropic|openai", "大模型接口", "openai 表示 OpenAI 兼容接口（DeepSeek、Ollama 等也用它）"],
  ["llm_model", "text", "大模型名称", ""],
  ["llm_base_url", "text", "接口地址（可选）", "例如 https://api.deepseek.com/v1；留空用官方地址"],
  ["llm_api_key", "secret", "大模型 API key", ""],
  ["llm_review_model", "text", "AI 核对用的模型（可选）", "AI 核对、转写后的自动整理用这个模型；留空就和摘要用同一个。这是机械的活（删语气词、加标点、核对术语），不带“思考”的快模型更合适，快很多"],
  ["llm_concurrency", "int", "同时请求数", "AI 核对时同时向大模型发几个请求（1–16，默认 4）。网关报 429（太频繁）时调小"],
  ["llm_extra_body", "text", "附加请求参数（可选，JSON）", "原样加进每个请求，比如关掉思考：{\"thinking\": {\"type\": \"disabled\"}}，或 {\"enable_thinking\": false}，或 {\"reasoning_effort\": \"low\"}（看服务商支持哪种；不支持的可能报 400，用「测试连接」试）"],
  ["llm_max_output_tokens", "int", "最大输出额度（token）", "带“思考”的模型（如 DeepSeek 推理模型）可能把输出额度全用在思考上、没有回答。遇到时会自动从 4096 调大，最多到这个数；接口不接受这么大时会自动退到它允许的上限"],
  ["llm_tidy", "bool", "转写后整理口语", "去掉语气词、停顿和思考时的重复，加标点并断句（只删语气词和重复，不改别的）；需要上面的大模型已配置。注意：配置了大模型后默认开启，转写完成就会把这份转写稿的文字发给大模型服务；不想自动发送就关掉"],
  ["llm_proofread", "bool", "转写后用大模型核对", "按你以前的修改记录（术语、英文缩写）核对新转写；需要上面的大模型已配置，且已有学习记录。同样会把转写稿文字和你的修改记录发给大模型服务；不想自动发送就关掉"],
  ["assemblyai_api_key", "secret", "AssemblyAI key", "只在选 assemblyai 时需要"],
  ["deepgram_api_key", "secret", "Deepgram key", "只在选 deepgram 时需要"],
  ["hf_token", "secret", "Hugging Face token", "本地转写和声纹识别需要"],
];

// 数字项的输入范围：[最小, 最大, 步长]
const INT_RANGE = {
  llm_concurrency: [1, 16, 1],
  whisper_batch_size: [0, 64, 1],
  whisper_cpu_threads: [0, 64, 1],
  llm_max_output_tokens: [256, 200000, 1024],
};

async function openSettings() {
  try {
    const cur = await api("GET", "/api/settings");
    const box = $("#settings-fields");
    box.replaceChildren();
    for (const [key, kind, label, hint] of SETTINGS_UI) {
      let input;
      if (kind === "bool") input = el("input", { type: "checkbox", checked: !!cur[key] });
      else if (kind === "text") input = el("input", { type: "text", value: cur[key] ?? "" });
      else if (kind === "int") {
        const [lo, hi, step] = INT_RANGE[key] || [0, 100000, 1];
        input = el("input", { type: "number", min: String(lo), max: String(hi), step: String(step), value: cur[key] ?? "" });
      }
      else if (kind === "secret") input = el("input", { type: "password", autocomplete: "off", placeholder: cur[key].set ? "已设置（留空表示不修改）" : "未设置" });
      else input = el("select", {}, kind.split("|").map(o => el("option", { value: o, text: o, selected: cur[key] === o })));
      input.dataset.key = key;
      const hintText = typeof hint === "function" ? hint() : hint;
      box.append(el("div", { class: "field" }, el("label", { text: label }), input, hintText ? el("div", { class: "hint", text: hintText }) : null));
      if (key === "llm_api_key") box.append(llmTestRow());
    }
    box.append(hardwareRow());
    $("#dlg-settings").showModal();
  } catch (e) { showError(e); }
}

// 设置里显示这台机器会怎么算（哪张卡、什么精度、批多大），可以重新探测
function hardwareRow() {
  const out = el("div", { class: "hint", role: "status" });
  const show = hw => {
    if (!hw) return;
    const bits = [];
    bits.push(`设备 ${hw.device || "?"}`);
    if (hw.gpu) bits.push(`${hw.gpu}${hw.vram_mb ? `（${Math.round(hw.vram_mb / 1024)} GB）` : ""}`);
    if (hw.compute_type) bits.push(`精度 ${hw.compute_type}`);
    if (hw.batch_size) bits.push(`批 ${hw.batch_size}`);
    if (hw.cpu_threads) bits.push(`CPU ${hw.cpu_threads} 线程`);
    bits.push(hw.diarization ? "说话人分离：开" : "说话人分离：关");
    out.textContent = "这台机器：" + bits.join("｜") + (hw.probed ? "" : "（还没探测，点「重新探测」）");
  };
  show(S.hardware);
  const btn = el("button", { type: "button", class: "ghost small-btn" }, "重新探测");
  btn.addEventListener("click", async () => {
    btn.disabled = true;
    const old = btn.textContent;
    btn.textContent = "探测中…";
    try {
      const res = await api("GET", "/api/hardware?refresh=1");
      if (res.ok) { S.hardware = res.hardware; show(res.hardware); toast("已重新探测"); }
      else { const e = new Error(res.error || "探测失败"); e.status = 200; showError(e, "探测硬件"); }
    } catch (e) { showError(e, "探测硬件"); }
    finally { btn.disabled = false; btn.textContent = old; }
  });
  return el("div", { class: "field" }, el("label", { text: "这台机器" }), el("div", {}, btn), out);
}


// 设置里“测试连接”：用表单里现在填的大模型接口、名称、地址、key（还没保存也行；key 留空 = 用已保存的）发一句很短的话
function llmTestRow() {
  const out = el("div", { class: "llm-test-result", role: "status" });
  const btn = el("button", { type: "button", class: "ghost small-btn", id: "llm-test" }, "测试连接");
  btn.addEventListener("click", async () => {
    const body = {};
    for (const k of ["llm_provider", "llm_model", "llm_base_url", "llm_api_key", "llm_extra_body"]) {
      const input = $(`#settings-fields [data-key="${k}"]`);
      if (input) body[k] = input.value;
    }
    btn.disabled = true;
    out.className = "llm-test-result busy";
    out.replaceChildren("正在连接…（最多等 30 秒）");
    try {
      const r = await api("POST", "/api/llm/test", body);
      out.className = "llm-test-result " + (r.ok ? "ok" : "bad");
      out.replaceChildren(...[
        el("strong", { text: r.ok ? "✓ 连接正常" : "✗ 连接失败" }),
        el("span", { class: "muted", text: `  ${r.ms} 毫秒` }),
        el("div", { class: "small", text: r.ok ? (r.reply ? `模型回复：${r.reply}` : r.message) : r.message }),
        r.hint ? el("div", { class: "small", text: `建议：${r.hint}` }) : null,
        el("div", { class: "small muted", text: `${r.provider} · ${r.model || "（未填模型）"} · ${r.url} · 用的是${r.key_source} key` }),
        el("div", { class: "small muted", text: "测试不会保存设置；改过的话，没问题再点「保存」。" })].filter(Boolean));
    } catch (e) {   // 填的值本身不合格（比如地址不是 http 开头）：直接显示在这里
      out.className = "llm-test-result bad";
      out.replaceChildren(el("strong", { text: "✗ " }), e.message);
    } finally {
      btn.disabled = false;
      out.scrollIntoView({ block: "nearest" });   // 结果可能在窗口可见范围以下：滚过去，不用自己拖
    }
  });
  return el("div", { class: "field" }, el("label", { text: "" }), el("div", { class: "llm-test" }, btn, out));
}

async function saveSettings(ev) {
  ev.preventDefault();
  const body = {};
  for (const input of $("#settings-fields").querySelectorAll("[data-key]")) {
    if (input.type === "password" && !input.value.trim()) continue;
    body[input.dataset.key] = input.type === "checkbox" ? input.checked : input.value;
  }
  try {
    await api("PUT", "/api/settings", body);
    $("#dlg-settings").close();
    toast("设置已保存");
    loadState();
  } catch (e) { showError(e); }
}

// ------------------------------------------------------------------ 日志
let logTimer = null;
const fmtLogTime = ts => (ts || "").slice(5, 19).replace("T", " ");
async function loadLog() {
  try {
    const res = await api("GET", `/api/activity?limit=300${$("#log-errors").checked ? "&errors=1" : ""}`);
    $("#log-path").textContent = `保存在 ${res.path}`;
    $("#log-path").title = res.path;
    const body = $("#log-body");
    if (!res.items.length) { body.replaceChildren(el("div", { class: "log-empty", text: $("#log-errors").checked ? "没有报错" : "还没有记录" })); return; }
    body.replaceChildren(el("div", { class: "log-list" }, ...res.items.map(e => el("div", { class: "log-row" + (e.level === "error" ? " error" : "") },
      el("span", { class: "when", text: fmtLogTime(e.ts) }),
      el("span", { class: "op", text: e.op || "" }),
      el("span", { class: "msg" },
        e.target ? el("span", { class: "target", text: `「${e.target}」 ` }) : null,
        e.msg || "",
        e.secs !== undefined && e.secs >= 1 ? el("span", { class: "secs", text: `用时 ${e.secs >= 60 ? `${Math.floor(e.secs / 60)} 分 ${Math.round(e.secs % 60)} 秒` : `${e.secs} 秒`}` }) : null)))));
  } catch (e) { showError(e); }
}
async function openLog() {
  await loadLog();
  const dlg = $("#dlg-log");
  if (!dlg.open) dlg.showModal();
  clearInterval(logTimer);
  logTimer = setInterval(() => { if (dlg.open) loadLog(); }, 4000);   // 开着的时候自动刷新（比如看转录进度、报错）
}

// ------------------------------------------------------------------ 学习
async function openLearn() {
  try { renderLearn(await api("GET", "/api/learning")); $("#dlg-learn").showModal(); }
  catch (e) { showError(e); }
}

async function ruleAction(body) {
  try { renderLearn(await api("POST", "/api/learning/rules", body)); }
  catch (e) { showError(e); }
}

function renderLearn(L) {
  const box = $("#learn-body");
  box.replaceChildren();
  box.append(el("p", { class: "muted small", text:
    `累计记住：改文字 ${L.stats.text_edit || 0} 次，改说话人 ${L.stats.speaker_rename || 0} 次，单句改人 ${L.stats.speaker_reassign || 0} 次。` +
    `同一处改动出现 ${L.min_count} 次后，会自动套用到新的转录；术语和人名会提示给转录模型和摘要模型；说话人的声纹存入声纹库。` }));

  box.append(el("h3", { text: "词条（错误写法 → 正确写法）" }));
  const tbody = el("tbody");
  for (const r of L.rules) {
    const status = r.manual ? "手动添加" : r.reverted ? "已被你改回，已停用" : !r.enabled ? "已关闭" : r.active ? "生效中" : `再出现 ${Math.max(1, L.min_count - r.count)} 次后生效`;
    tbody.append(el("tr", {},
      el("td", { text: r.wrong }), el("td", { text: "→ " + r.right }), el("td", { text: `${r.count} 次` }), el("td", { class: "muted", text: status }),
      el("td", {},
        el("button", { class: "ghost", onclick: () => ruleAction({ action: "toggle", wrong: r.wrong, right: r.right, enabled: !r.enabled }) }, r.enabled ? "关闭" : "开启"),
        el("button", { class: "ghost", onclick: () => ruleAction({ action: "delete", wrong: r.wrong, right: r.right }) }, "删除"))));
  }
  box.append(L.rules.length ? el("table", { class: "rules" }, tbody) : el("p", { class: "muted small", text: "还没有。改几处转录文字后，这里会出现。" }));

  const w = el("input", { type: "text", placeholder: "错误写法" });
  const r = el("input", { type: "text", placeholder: "正确写法" });
  box.append(el("div", { class: "add-rule" }, w, r,
    el("button", { class: "ghost", onclick: () => ruleAction({ action: "add", wrong: w.value, right: r.value }) }, "手动添加")));

  if (L.deleted && L.deleted.length) box.append(el("h3", { text: "你常删掉的词（整理口语时当作语气词参考）" }),
    el("div", { class: "chips" }, L.deleted.map(([w, n]) => el("span", { class: "chip", text: `${w} ×${n}` }))));
  box.append(el("h3", { text: "术语和英文缩写（转写时提示给模型；大模型核对时按它们举一反三）" }));
  const term = el("input", { type: "text", placeholder: "术语，如 DSG" });
  const heard = el("input", { type: "text", placeholder: "曾被听成什么（可选），如 迪斯G" });
  box.append(el("div", { class: "add-rule" }, term, heard,
    el("button", { class: "ghost", onclick: () => ruleAction({ action: "term", right: term.value, wrong: heard.value }) }, "添加术语")));
  if (L.terms.length) box.append(el("div", { class: "chips" }, L.terms.map(([t, n, v]) =>
    el("span", { class: "chip", title: v && v.length ? `曾被听成：${v.join("、")}` : "" }, `${t} ×${n}${v && v.length ? `（${v.slice(0, 2).join("、")}${v.length > 2 ? "…" : ""}）` : ""} `,
      el("a", { href: "#", title: "删除这个术语", onclick: ev => { ev.preventDefault(); ruleAction({ action: "term_delete", right: t }); } }, "✕")))));
  if (L.people.length) box.append(el("h3", { text: "常出现的人名" }), el("div", { class: "chips" }, L.people.map(([t, n]) => el("span", { class: "chip", text: `${t} ×${n}` }))));

  if (L.recent.length) {
    box.append(el("h3", { text: "最近的修改" }));
    const cut = s => (s || "").length > 50 ? s.slice(0, 50) + "…" : s;
    for (const ev of L.recent.slice(0, 12)) {
      const text = ev.type === "text_edit" ? `改文字：${cut(ev.before)} → ${cut(ev.after)}`
        : ev.type === "speaker_rename" ? `改说话人：${ev.from} → ${ev.to}`
        : ev.type === "utterance_merge" ? `合并句子：${cut(ev.text)}`
        : ev.type === "utterance_delete" ? `删除句子：${cut(ev.text)}`
        : ev.type === "sentence_identify" ? `按声纹识别其余句子：参照 ${ev.references} 句，改了 ${ev.changed} 句`
        : ev.type === "llm_review" ? `AI 核对：整理 ${ev.changed} 句，多断出 ${ev.split} 句，删掉 ${ev.removed} 句；核对 ${ev.fixed} 句`
        : ev.type === "llm_tidy" ? `整理口语：${ev.changed} 句，多断出 ${ev.split} 句，删掉 ${ev.removed} 句`
        : ev.type === "llm_proofread" ? `大模型核对：改了 ${ev.changed} 句`
        : ev.type === "llm_fix_rejected" ? `否决大模型的改法：${cut(ev.corrected)} → ${cut(ev.original)}`
        : ev.type === "undo" ? `撤销：${ev.label}`
        : ev.type === "redo" ? `重做：${ev.label}`
        : ev.type === "utterance_split" ? `拆分句子：${cut(ev.left)} | ${cut(ev.right)}`
        : `单句改人：${ev.from} → ${ev.to}`;
      box.append(el("div", { class: "recent", text: `${(ev.ts || "").replace("T", " ")}　${text}` }));
    }
  }
}

// ------------------------------------------------------------------ 安全校核工具
const REVIEW = { selected: new Set(), anchor: null, plan: null, rate: 1, refreshing: false };

function reviewDialog(id, title) {
  const dlg = el("dialog", { id, class: "dlg-wide" },
    el("div", { class: "dlg" },
      el("header", { class: "dlg-head" }, el("h2", { text: title }),
        el("button", { class: "dlg-x", type: "button", "aria-label": "关闭", title: "关闭（Esc）", text: "✕" })),
      el("div", { class: "dlg-body" }), el("div", { class: "dlg-actions" })));
  document.body.append(dlg);
  return dlg;
}

async function reviewSave() {
  const node = document.activeElement;
  if (node?.matches("#utts .txt")) {
    if (await saveText(+node.dataset.i, node) === false) return false;
    node.blur();
  }
  return await S.pending !== false;
}

function reviewSelectionUI() {
  if (!S.cur) return;
  const valid = new Set(S.cur.utterances.map(u => u.id));
  REVIEW.selected = new Set([...REVIEW.selected].filter(id => valid.has(id)));
  if (!valid.has(REVIEW.anchor)) REVIEW.anchor = null;
  $("#review-selection-count").textContent = `已选 ${REVIEW.selected.size} 句`;
  for (const cb of document.querySelectorAll(".utt-select")) cb.checked = REVIEW.selected.has(+cb.dataset.uid);
  const locked = !!curOp();
  for (const b of document.querySelectorAll("#review-tools button, .row-retranscribe, .utt-select")) b.disabled = locked;
  $("#review-delete").disabled = locked || !REVIEW.selected.size;
  $("#review-selected-asr").disabled = locked || !REVIEW.selected.size || !S.cur.has_audio;
  $("#review-whole-asr").disabled = locked || !S.cur.has_audio;
  const speed = $("#review-speed-label");
  if (speed) speed.hidden = !S.cur.has_audio;
}

async function reviewHide(ids) {
  if (!ids.length) return;
  if (!await confirmBox(`从待转录清单中清除 ${ids.length} 条录音？\n\n只隐藏清单，不删除源音频、不取消转录任务。可用“恢复已隐藏”找回。`, "清除清单")) return;
  try {
    await api("POST", "/api/recordings/hide", { ids, confirm: true });
    for (const id of ids) S.selected.delete(id);
    await refreshRecordings();
    toast("已从清单隐藏，音频未删除");
  } catch (e) { await fail(e); }
}

function reviewShowPlan(plan, tid) {
  REVIEW.plan = { ...plan, tid };
  const dlg = $("#dlg-edit-preview"), body = $(".dlg-body", dlg);
  body.replaceChildren(el("p", { text: `${plan.label}：原 ${plan.old_count} 句，应用后 ${plan.new_count} 句。共 ${plan.changes.length} 处预览。确认前不修改原稿；应用后可以撤销。` }));
  if (plan.original) {
    body.append(el("p", { class: "warn small", text: plan.original.length
      ? "新分段按时间重叠沿用原稿说话人，请核对分界。" : "原稿没有句子，使用本次识别的说话人。" }));
    const original = el("details", {}, el("summary", { text: `原稿全文（${plan.original.length} 句）` }));
    for (const u of plan.original) original.append(el("p", { text: `${fmtDur(u.start)}–${fmtDur(u.end)}  ${u.text}` }));
    body.append(original);
  }
  for (const c of plan.changes) body.append(el("section", { style: "margin:12px 0;padding:10px;border:1px solid var(--line);border-radius:8px" },
    el("strong", { text: c.start === undefined ? `第 ${c.index} 句` : `第 ${c.index} 句 · ${fmtDur(c.start)}–${fmtDur(c.end)}` }),
    c.before === undefined ? null : el("p", { text: `原：${c.before}` }), el("p", { text: `新：${c.after}` })));
  $("#review-apply").disabled = !plan.changes.length;
  dlg.showModal();
}

async function reviewRetranscribe(ids = null) {
  if (!S.cur || curOp()) return;
  const tid = S.cur.id, title = S.cur.title;
  if (!await reviewSave() || S.cur?.id !== tid) return;
  const scope = ids === null ? "整条录音" : `所选 ${ids.length} 句`;
  if (!await confirmBox(`重新转录${scope}？\n\n使用当前转录引擎与术语记录；若设置为云端引擎，会发送音频并可能产生费用。先展示预览，不直接覆盖。保留现有说话人，单句重录保留其时间范围。`, "生成重录预览")) return;
  try {
    await withLock("retranscribe", `正在重新转录${scope}，原稿尚未改动…`, "重新转录中…", async id => {
      if (id !== tid) return;
      const plan = await api("POST", `/api/transcripts/${enc(tid)}/retranscribe-preview`, { ids });
      await deliver(tid, title, "重录预览", () => reviewShowPlan(plan, tid));
    });
  } catch (e) { await opFailed(e, title, tid); }
}

async function undoReview(tid, seq) {
  if (!await reviewSave()) return;
  try {
    const res = await api("POST", `/api/transcripts/${enc(tid)}/undo`, { expected_seq: seq });
    if (S.cur?.id === tid) {
      S.cur = res.data;
      $("#v-title").textContent = S.cur.title;
      rerenderUtterances([]);
    } else await refreshTranscripts();
    toast(`已撤销：${res.label}`);
  } catch (e) { showError(e); }
}

async function reviewDeleteSelected() {
  const tid = S.cur?.id;
  if (!tid || curOp() || !REVIEW.selected.size || !await reviewSave() || S.cur?.id !== tid) return;
  const ids = [...REVIEW.selected], rev = S.cur.rev || 0;
  if (!await confirmBox(`删除所选 ${ids.length} 句文字？\n\n不会删除音频；整批操作可用一次撤销找回。`, "删除所选句子")) return;
  if (S.cur?.id !== tid) return;
  try {
    const res = await api("POST", `/api/transcripts/${enc(tid)}/delete-selected`, { ids, rev, confirm: true });
    if (S.cur?.id === tid) {
      S.cur = res.data;
      REVIEW.selected.clear();
      rerenderUtterances([]);
    } else refreshTranscripts().catch(showError);
    toast(`已删除 ${res.deleted} 句`, "", { label: "撤销", fn: () => undoReview(tid, res.undo_seq) });
  } catch (e) { if (S.cur?.id === tid) await fail(e); else showError(e); }
}

function installReviewTools() {
  const pendingHead = $("#pending-block .block-title");
  pendingHead.append(el("button", { class: "ghost small-btn", id: "review-clear-pending", text: "全部清除",
    onclick: () => reviewHide(S.recordings.filter(r => !r.transcript_id).map(r => r.id)) }));
  $("#pending-block").append(el("button", { class: "ghost small-btn", text: "恢复已隐藏", onclick: async () => {
    if (!await confirmBox("恢复此前隐藏的待转录录音？", "恢复")) return;
    try { await api("POST", "/api/recordings/hide", { restore: true, confirm: true }); await refreshRecordings(); }
    catch (e) { showError(e); }
  }}));
  const originalPending = renderPending;
  renderPending = function () {
    originalPending();
    const pending = S.recordings.filter(r => !r.transcript_id);
    $("#review-clear-pending").disabled = !pending.length;
    document.querySelectorAll("#pending-list .item").forEach((row, i) => {
      const item = pending[i];
      if (!item) return;
      row.append(el("button", { class: "ghost small-btn clear-recording", text: "清除", "aria-label": `隐藏${item.title}`,
        onclick: ev => { ev.preventDefault(); ev.stopPropagation(); reviewHide([item.id]); } }));
    });
  };
  const tools = el("div", { id: "review-tools", style: "display:flex;gap:8px;flex-wrap:wrap;align-items:center;padding:10px 0" },
    el("span", { id: "review-selection-count", class: "small", text: "已选 0 句" }),
    el("button", { class: "toggle", text: "全选可见句子", onclick: () => {
      const visible = S.cur.utterances.filter(u => !S.filterSpk || u.speaker === S.filterSpk);
      const all = visible.every(u => REVIEW.selected.has(u.id));
      for (const u of visible) all ? REVIEW.selected.delete(u.id) : REVIEW.selected.add(u.id);
      reviewSelectionUI();
    }}),
    el("button", { class: "toggle", text: "取消选择", onclick: () => { REVIEW.selected.clear(); reviewSelectionUI(); } }),
    el("button", { id: "review-delete", class: "toggle", text: "批量删除", onclick: reviewDeleteSelected }),
    el("button", { id: "review-selected-asr", class: "toggle", text: "重录所选句子", onclick: () => reviewRetranscribe([...REVIEW.selected]) }),
    el("button", { id: "review-whole-asr", class: "toggle", text: "重新转录此录音", onclick: () => reviewRetranscribe() }),
    el("button", { class: "toggle", text: "全文查找替换", onclick: async () => {
      if (await reviewSave()) $("#dlg-text-replace").showModal();
    }}));
  $(".viewer-head").append(tools);
  const rates = el("select", { id: "review-speed", "aria-label": "播放倍速" },
    ...[0.75, 1, 1.25, 1.5, 1.75, 2].map(x => el("option", { value: String(x), text: `${x}x` })));
  try { REVIEW.rate = +localStorage.getItem("vn.review.speed") || 1; } catch (_) {}
  if (![0.75, 1, 1.25, 1.5, 1.75, 2].includes(REVIEW.rate)) REVIEW.rate = 1;
  rates.value = String(REVIEW.rate);
  $("#audio").after(el("label", { class: "small", id: "review-speed-label", text: "播放倍速 " }, rates));
  const setRate = () => { $("#audio").playbackRate = REVIEW.rate; $("#audio").defaultPlaybackRate = REVIEW.rate; };
  rates.addEventListener("change", () => {
    REVIEW.rate = +rates.value; setRate();
    try { localStorage.setItem("vn.review.speed", String(REVIEW.rate)); } catch (_) {}
  });
  $("#audio").addEventListener("loadedmetadata", setRate);
  setRate();
  const originalRow = utterRow;
  utterRow = function (u, i) {
    const row = originalRow(u, i);
    const cb = el("input", { class: "utt-select", type: "checkbox", "data-uid": u.id,
      "aria-label": `选择第 ${i + 1} 句`, checked: REVIEW.selected.has(u.id) });
    cb.addEventListener("click", ev => {
      ev.stopPropagation();
      const on = cb.checked;
      const anchor = ev.shiftKey ? S.cur.utterances.findIndex(x => x.id === REVIEW.anchor) : -1;
      if (anchor >= 0) {
        const lo = Math.min(anchor, i), hi = Math.max(anchor, i);
        S.cur.utterances.slice(lo, hi + 1).filter(x => !S.filterSpk || x.speaker === S.filterSpk)
          .forEach(x => on ? REVIEW.selected.add(x.id) : REVIEW.selected.delete(x.id));
      } else on ? REVIEW.selected.add(u.id) : REVIEW.selected.delete(u.id);
      REVIEW.anchor = u.id; reviewSelectionUI();
    });
    const no = $(".no", row);
    no.replaceChildren(cb, el("span", { text: String(i + 1) }));
    no.classList.add("with-select");
    $(".ts", row).textContent = `${fmtDur(u.start)}–${fmtDur(u.end)}`;
    $(".ts", row).title = `开始 ${u.start.toFixed(2)} 秒，结束 ${u.end.toFixed(2)} 秒`;
    $(".ts", row).style.whiteSpace = "normal";
    $(".row-actions", row).append(el("button", { class: "mini row-retranscribe", text: "重录", title: "只重新识别这一句的音频",
      onclick: ev => { ev.stopPropagation(); reviewRetranscribe([u.id]); } }));
    return row;
  };
  const originalRender = renderUtterances;
  renderUtterances = function () { originalRender(); reviewSelectionUI(); };
  const originalOpen = openTranscript;
  openTranscript = async function (id) { REVIEW.selected.clear(); REVIEW.anchor = null; await originalOpen(id); };
  const originalRerender = rerenderUtterances;
  rerenderUtterances = function (flash) { $("#audio").pause(); S.stopAt = null; originalRerender(flash); };
  const originalLock = applyLock;
  applyLock = function () { originalLock(); reviewSelectionUI(); };

  const replaceDlg = reviewDialog("dlg-text-replace", "全文查找替换（当前录音的全部句子）");
  const find = el("input", { type: "text", placeholder: "查找文字（按原文匹配，不使用正则）", maxlength: "1000", "aria-label": "查找文字" });
  const replacement = el("input", { type: "text", placeholder: "替换为", maxlength: "10000", "aria-label": "替换为" });
  const matchCase = el("input", { type: "checkbox" });
  $(".dlg-body", replaceDlg).append(find, replacement, el("label", { class: "small" }, matchCase, " 区分大小写"));
  $(".dlg-actions", replaceDlg).append(el("button", { class: "primary", text: "预览替换", onclick: async ev => {
    const tid = S.cur?.id;
    if (!tid || curOp()) return;
    try {
      await busy(ev.currentTarget, "预览中…", async () => {
        const plan = await api("POST", `/api/transcripts/${enc(tid)}/replace-preview`,
          { find: find.value, replacement: replacement.value, match_case: matchCase.checked });
        replaceDlg.close(); reviewShowPlan(plan, tid);
      });
    } catch (e) { showError(e); }
  }}));
  const preview = reviewDialog("dlg-edit-preview", "确认修改预览");
  $(".dlg-actions", preview).append(el("button", { class: "ghost", text: "取消", onclick: () => preview.close() }),
    el("button", { id: "review-apply", class: "primary", text: "应用全部修改（可撤销）", onclick: async ev => {
      const plan = REVIEW.plan;
      if (!plan || S.cur?.id !== plan.tid) { toast("请先打开对应的录音", "warn"); return; }
      try {
        await busy(ev.currentTarget, "保存中…", async () => {
          const res = await api("POST", `/api/transcripts/${enc(plan.tid)}/apply-preview`, { token: plan.token, confirm: true });
          if (S.cur?.id === plan.tid) { S.cur = res.data; REVIEW.selected.clear(); rerenderUtterances([]); }
          preview.close(); REVIEW.plan = null;
          toast("修改已保存，旧稿可用撤销恢复", "", { label: "撤销", fn: () => undoReview(plan.tid, res.undo_seq) });
        });
      } catch (e) { showError(e); }
    }}));
  // 自动扫描本机语音备忘录目录（macOS）/上传目录（其他系统），不删除或更名源文件。
  setInterval(async () => {
    if (S.exited || document.hidden || REVIEW.refreshing) return;
    REVIEW.refreshing = true;
    try { await refreshRecordings(true); } catch (_) {} finally { REVIEW.refreshing = false; }
  }, 30000);
}

// ------------------------------------------------------------------ 启动
// Windows / Linux 上没有「语音备忘录」可以同步：按钮就是重新扫一遍（上传目录、设置里的录音文件夹）
function applyPlatformUI() {
  const btn = $("#btn-sync");
  if (!btn) return;
  if (S.canSyncIcloud) {
    btn.textContent = "同步 iCloud 新录音";
    btn.title = "同步 iCloud 语音备忘录，列出新录音";
  } else {
    btn.textContent = "刷新录音列表";
    btn.title = "重新扫描上传的音频和设置里指定的录音文件夹";
  }
  // exe 原生窗口：没有「标签页要关」这回事，左下角的退出按钮不显示；
  // 退出走窗口右上角 ✕（或标题栏），由 closing 事件弹应用内确认框。
  applyWindowUI();
}

function applyWindowUI() {
  const embedded = !!(window.pywebview && window.pywebview.api && window.pywebview.api.quit);
  const btn = $("#btn-quit");
  if (!btn) return;
  btn.hidden = embedded;
  const footer = btn.closest("footer");
  if (footer) footer.hidden = embedded;
}

async function loadState() {
  try {
    const st = await api("GET", "/api/state");
    S.platform = st.platform || "";
    S.canSyncIcloud = st.can_sync_icloud !== false;
    S.hardware = st.hardware || null;
    applyPlatformUI();
    $("#welcome-hint").textContent = st.llm_configured ? "" : "提示：还没有配置大模型 API key。生成会议摘要和教练前，请先在“设置”里填写。";
    if (!S.warned) {   // 启动时发现的数据问题（数据放在了程序目录里、升级前备份失败……）：一直显示，直到你关掉
      S.warned = true;
      for (const w of st.warnings || []) { const e = new Error(w); e.status = 200; showError(e, "数据"); }
    }
  } catch (_) { /* 忽略 */ }
}

function init() {
  installReviewTools();
  $("#btn-sync").addEventListener("click", syncNow);
  $("#btn-transcribe").addEventListener("click", transcribeSelected);
  $("#btn-clear-jobs").addEventListener("click", clearFinishedJobs);
  $("#btn-settings").addEventListener("click", openSettings);
  $("#btn-quit").addEventListener("click", quitVoiceNote);
  $("#btn-learn").addEventListener("click", openLearn);
  $("#btn-log").addEventListener("click", openLog);
  $("#log-refresh").addEventListener("click", loadLog);
  $("#log-errors").addEventListener("change", loadLog);
  // 弹出窗口打开后，已有的报错也挪进去（模态窗口外面的东西点不到）
  const showModal = HTMLDialogElement.prototype.showModal;
  HTMLDialogElement.prototype.showModal = function () { showModal.call(this); placeErrors(); };
  // 所有弹出窗口：右上角 ✕ 关闭；关闭后报错挪回页面上（或下一个还开着的窗口里）
  for (const dlg of document.querySelectorAll("dialog")) {
    $(".dlg-x", dlg)?.addEventListener("click", () => dlg.close("cancel"));
    dlg.addEventListener("close", () => { if (dlg.id === "dlg-log") clearInterval(logTimer); placeErrors(); });
  }
  // 界面自己的程序错误也显示出来、记进日志（不然出了问题只能看浏览器控制台）
  window.addEventListener("error", ev => { if (ev.message) showError(`界面出错：${ev.message}`); });
  window.addEventListener("unhandledrejection", ev => {
    const r = ev.reason;
    if (r instanceof Error && r.status) return;   // 服务器返回的报错，调用的地方会显示
    showError(`界面出错：${r && r.message ? r.message : r}`);
  });
  $("#settings-save").addEventListener("click", saveSettings);
  $("#search").addEventListener("input", renderDone);
  $("#file-upload").addEventListener("change", ev => { uploadFiles([...ev.target.files]); ev.target.value = ""; });
  $("#select-all").addEventListener("click", ev => {
    ev.preventDefault();
    const ready = S.recordings.filter(r => !r.transcript_id && r.state === "ready");
    const all = ready.length > 0 && ready.every(r => S.selected.has(r.id));
    S.selected = new Set(all ? [] : ready.map(r => r.id));
    renderPending();
  });
  $("#btn-summary").addEventListener("click", () => showNote("summary", false));
  $("#btn-coach").addEventListener("click", () => showNote("coach", false));
  $("#btn-copy-md").addEventListener("click", copyTranscript);
  $("#btn-save-md").addEventListener("click", saveTranscript);
  $("#export-ts").checked = localStorage.getItem("voicenote.export.ts") !== "0";
  $("#export-ts").addEventListener("change", () => localStorage.setItem("voicenote.export.ts", $("#export-ts").checked ? "1" : "0"));
  $("#notes-lang").addEventListener("change", renderNoteButtons);
  $("#tg-utts").addEventListener("click", () => onToggle("utts"));
  $("#btn-reid").addEventListener("click", reidentify);
  $("#btn-rest").addEventListener("click", openRest);
  $("#btn-review").addEventListener("click", llmReview);
  $("#rest-go").addEventListener("click", identifyRest);
  $("#btn-undo").addEventListener("click", () => stepHistory("undo"));
  $("#btn-redo").addEventListener("click", () => stepHistory("redo"));
  document.addEventListener("keydown", ev => {
    const a = document.activeElement;
    if ($("#main").inert || !S.cur || (a && (a.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName)))) return;   // 正在输入文字时，用浏览器自己的撤销
    if (!(ev.ctrlKey || ev.metaKey) || document.querySelector("dialog[open]")) return;
    const k = ev.key.toLowerCase();
    if (k === "z" && !ev.shiftKey) { ev.preventDefault(); stepHistory("undo"); }
    else if ((k === "z" && ev.shiftKey) || k === "y") { ev.preventDefault(); stepHistory("redo"); }
  });
  for (const kind of KINDS) {
    $(`#tg-${kind}`).addEventListener("click", () => onToggle(kind));
    const box = panelEl(kind);
    $(".note-fold", box).addEventListener("click", () => setPanelCollapsed(kind, !S.panels[kind].collapsed));
    $(".note-copy", box).addEventListener("click", () => copyNote(kind));
    $(".note-regen", box).addEventListener("click", async () => {
      const p = S.panels[kind];
      if (kind === "summary" && /^\s*- \[x\]/m.test(p.md) && !await confirmBox("重新生成会得到一份新的摘要，已经勾选“完成”的行动项会丢失。继续吗？")) return;
      if (kind === "summary") $("#notes-lang").value = p.lang;
      else if (p.me) $("#me").value = p.me;
      showNote(kind, true, { autoCollapse: false });
    });
  }
  // 顶部固定栏的高度：跳转到某一块时，不要被它挡住
  new ResizeObserver(() => document.documentElement.style.setProperty("--head-h", `${$(".viewer-head").offsetHeight}px`)).observe($(".viewer-head"));
  const title = $("#v-title");
  title.addEventListener("focus", () => { title.dataset.orig = title.textContent; });
  title.addEventListener("keydown", ev => {
    if (ev.key === "Enter") { ev.preventDefault(); title.blur(); }
    else if (ev.key === "Escape") { title.textContent = title.dataset.orig; title.blur(); }
  });
  title.addEventListener("blur", () => { S.pending = saveTitle(title); });
  initRefs();
  initPlayer();
  // 原生窗口模式：隐藏左下角退出按钮；pywebview 的 api 注入时机不定，ready 事件后再确认一次
  applyWindowUI();
  window.addEventListener("pywebviewready", applyWindowUI);
  // 窗口右上角 ✕ → Python 的 closing 事件置标志 → 这里轮询到就弹应用内退出确认框
  setInterval(pollCloseRequest, 250);
  loadState();
  setupFolds();
  refreshLists().catch(e => showError(e));
  pollJobs();
}

init();
