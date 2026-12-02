// 实时转录面板（阶段 1：录音；实时文字在阶段 2）。依赖 app.js 里的 $ / el / api / toast / showError / fmtDur / S / refreshLists / pollJobs。
// 录音由服务器（本机）完成：这里只负责控制和显示。页面刷新、关掉标签都不影响录音。
// 文字一律用 textContent / el()，不用 innerHTML。

const LIVE = { sid: null, state: null, timer: null, failures: 0, devices: null, busy: false, last: null, seq: 0, seen: 0, noted: null, since: 0, textSid: null, stick: true, inflight: null };
const LIVE_KEEP = ["live-mic", "live-sys", "live-lang"];   // 记住上次的选择

function liveRemember() {
  for (const id of LIVE_KEEP) { try { localStorage.setItem("vn." + id, $("#" + id).value); } catch (_) { /* 隐私模式 */ } }
}

function liveRestore() {
  for (const id of LIVE_KEEP) {
    let v = null;
    try { v = localStorage.getItem("vn." + id); } catch (_) { /* 同上 */ }
    const sel = $("#" + id);
    if (v !== null && [...sel.options].some(o => o.value === v)) sel.value = v;
  }
}

const LIVE_ACTIVE = ["recording", "stopping", "finalizing"];

function liveShow(which) {   // setup | run | after
  $("#live-setup").hidden = which !== "setup";
  $("#live-run").hidden = which !== "run";
  $("#live-after").hidden = which !== "after";
}

async function liveLoadDevices() {
  const d = await api("GET", "/api/live/devices");
  const keepMic = $("#live-mic").value, keepSys = $("#live-sys").value;
  LIVE.devices = d;
  const mic = $("#live-mic");
  mic.replaceChildren(el("option", { value: "default", text: "系统默认麦克风" }),
    ...d.mics.map(n => el("option", { value: n, text: n })), el("option", { value: "none", text: "不录麦克风" }));
  const sys = $("#live-sys");
  sys.replaceChildren(el("option", { value: "none", text: "不录电脑声音（只录麦克风）" }),
    ...d.system.map(x => el("option", { value: x.id, text: x.label })));
  sys.value = d.default_system && [...sys.options].some(o => o.value === d.default_system) ? d.default_system : "none";
  liveRestore();
  if (keepMic && [...mic.options].some(o => o.value === keepMic)) mic.value = keepMic;       // 刷新列表不能把你刚选的冲掉
  if (keepSys && [...sys.options].some(o => o.value === keepSys)) sys.value = keepSys;
}

async function liveOpen() {
  $("#welcome").hidden = true;
  $("#viewer").hidden = true;
  $("#live").hidden = false;
  try {
    await liveLoadDevices();      // 每次打开都重新读：中途插拔耳机、开关虚拟声卡
    await livePoll(true);
  } catch (e) { showError(e, "实时转录"); }
  liveSchedule();
}

function liveSchedule() {
  clearTimeout(LIVE.timer);
  const active = LIVE_ACTIVE.includes(LIVE.state);
  const visible = !$("#live").hidden;
  if (!active && !visible) { LIVE.timer = null; return; }   // 没在录、面板也没开：不用轮询
  const base = active ? 1000 : 5000;   // 没在录、只是开着面板：5 秒一次就够（每次请求服务器都要扫目录）
  const wait = LIVE.failures ? Math.min(10000, base * 2 ** LIVE.failures) : base;   // 连不上服务器时放慢，不要每秒报错
  LIVE.timer = setTimeout(() => livePoll(false).finally(liveSchedule), wait);
}

// 同一时刻只有一个轮询在路上：已经有的话（定时的那个、点开面板、结束后刷新……）直接用它的结果，不再发第二个同样的请求
function livePoll() {
  if (!LIVE.inflight) LIVE.inflight = livePollOnce().finally(() => { LIVE.inflight = null; });
  return LIVE.inflight;
}

async function livePollOnce() {
  const mine = ++LIVE.seq;
  // 要文字才带 since：面板开着、而且这个会话正在录。别的时候（面板没打开、没在录）只要状态：每秒一次，不能每次把整份文字发回来。
  // 只有在录音中才用带 sid 的地址；否则用不带 sid 的（那样别的标签页新开的会话也能发现）
  const wantText = !$("#live").hidden && LIVE_ACTIVE.includes(LIVE.state) && LIVE.sid;
  let res;
  try {
    res = await api("GET", wantText ? `/api/live/${LIVE.sid}?since=${LIVE.textSid === LIVE.sid ? LIVE.since : 0}` : "/api/live");
  } catch (e) {
    LIVE.failures++;
    if (LIVE.failures === 1) showLiveMsg("连不上 VoiceNote 服务器，录音在本机继续；稍后会自动重试…", true);
    return;
  }
  if (mine < LIVE.seen) return;   // 一个晚到的旧响应：已经处理过更新的了，别让它把页面改回旧状态
  LIVE.seen = mine;
  if (LIVE.failures) { LIVE.failures = 0; showLiveMsg("", true); }
  liveRender(res.session);
}

// 提示放在面板顶部（setup 隐藏时也看得到）；net=true 的是连接状态，恢复后自动清掉
function showLiveMsg(text, net) {
  $("#live-msg").textContent = net ? "" : (text || "");
  const bar = $("#live-net");
  bar.hidden = !(net && text);
  bar.textContent = net ? (text || "") : bar.textContent;
}

function liveNotify(prev, s) {
  if (!s || prev === s.state) return;
  const was = LIVE_ACTIVE.includes(prev);
  if (was && s.state === "done") toast(`录音「${s.title}」已自动保存${s.result && s.result.job_id ? "，已加入转录队列" : ""}`);
  else if (was && s.state === "failed") showError(new Error(s.error || "没能保存"), `录音「${s.title}」`);
  else if (!prev && s.state === "interrupted" && LIVE.noted !== s.sid) { LIVE.noted = s.sid; toast(`有一段中断的录音「${s.title}」：点侧栏的“实时转录”保存或放弃`); }
  if (was && s.state === "done") { refreshLists().catch(() => {}); pollJobs(); }
}

function liveRender(s) {
  liveNotify(LIVE.state, s);
  LIVE.last = s;
  LIVE.sid = s ? s.sid : null;
  LIVE.state = s ? s.state : null;
  const btn = $("#btn-live");
  const active = !!s && LIVE_ACTIVE.includes(s.state);
  btn.classList.toggle("on", active);
  const attention = !!s && ["interrupted", "failed"].includes(s.state);
  btn.classList.toggle("warn", attention);
  btn.textContent = active ? `● 录音中 ${fmtDur(s.elapsed)}` : attention ? "● 有一段录音要处理" : "● 实时转录";
  if (!$("#live").hidden) {
    if (active) renderRun(s);
    else if (s && ["interrupted", "failed"].includes(s.state)) renderAfter(s);
    else if (s && s.state === "done" && LIVE.justDone === s.sid) renderAfter(s);
    else liveShow("setup");
  }
}

const fmtClock = sec => { sec = Math.max(0, Math.round(sec)); return `${String(Math.floor(sec / 60)).padStart(2, "0")}:${String(sec % 60).padStart(2, "0")}`; };

// 实时文字：增量追加。新的会话（sid 变了）清空重来；用户往上翻了就不再自动滚到底，出现“回到最新”
function renderText(s) {
  const box = $("#live-text");
  if (LIVE.textSid !== s.sid) {
    LIVE.textSid = s.sid; LIVE.since = 0; LIVE.stick = true;
    box.replaceChildren();
  }
  const note = $("#live-text-note");
  const w = s.worker;
  if (!w) note.textContent = "实时文字没有开启（在 ~/.voicenote/config.json 里把 live_text 设为 true，需要安装 mlx-whisper：pip install -e \".[live]\"）";
  else if (w.gave_up) note.textContent = "实时文字已停止，录音继续";
  else note.textContent = s.lag >= 3 ? `落后约 ${Math.round(s.lag)} 秒` : "";
  const empty = box.querySelector(".live-empty");
  // 响应里的段是从第 s.from 段开始的；页面已经显示到第 LIVE.since 段。只追加还没显示的（两个请求同时在路上时，后到的那个不会让同一行出现两次）
  const fresh = (s.segments || []).slice(Math.max(0, LIVE.since - (s.from || 0)));
  if (fresh.length) {
    if (empty) empty.remove();
    for (const x of fresh) {
      const row = el("div", { class: "live-line" + (x.skipped ? " skipped" : "") }, el("span", { class: "tm", text: fmtClock(x.start) }),
        el("span", { class: "tx", text: x.skipped ? `这里跳过了约 ${Math.max(1, Math.round(x.end - x.start))} 秒（完整转写里会有）` : x.text }));
      box.append(row);
    }
    LIVE.since = (s.from || 0) + s.segments.length;
    if (LIVE.stick) box.scrollTop = box.scrollHeight;
  }
  if (!box.children.length) box.append(el("div", { class: "live-empty", text: w && !w.gave_up ? "说话后几秒内，文字会出现在这里……" : "" }));
  $("#live-tolatest").hidden = LIVE.stick;
}

function renderRun(s) {
  liveShow("run");
  renderText(s);
  $("#live-elapsed").textContent = fmtDur(s.elapsed);
  $("#live-run-title").textContent = s.title;
  const box = $("#live-sources");
  const names = Object.keys(s.sources);
  if (box.children.length !== names.length) {
    box.replaceChildren(...names.map(n => el("div", { class: "live-src", "data-src": n },
      el("span", { class: "live-label" }), el("div", { class: "live-bar" }, el("i")), el("span", { class: "live-secs muted" }))));
  }
  for (const row of box.children) {
    const src = s.sources[row.dataset.src];
    row.classList.toggle("dead", !src.alive);
    row.querySelector(".live-label").textContent = src.label;
    row.querySelector("i").style.width = Math.min(100, Math.round(Math.sqrt(src.level) * 100)) + "%";   // 开方：小声也看得见
    row.querySelector(".live-secs").textContent = fmtDur(src.seconds);
  }
  const warn = $("#live-warn");
  warn.hidden = !s.warnings.length;
  warn.replaceChildren(...s.warnings.map(w => el("div", { text: "⚠ " + w })));
  const finishing = s.state !== "recording";
  $("#live-stop").disabled = finishing;
  $("#live-discard").disabled = finishing;
  $("#live-stop").textContent = finishing ? "正在保存…" : "结束并转写";
}

function renderAfter(s) {
  liveShow("after");
  const text = $("#live-after-text");
  const save = $("#live-after-save"), disc = $("#live-after-discard"), again = $("#live-again");
  save.hidden = disc.hidden = again.hidden = true;
  if (s.state === "done") {
    const r = s.result || {};
    text.replaceChildren(el("div", { text: `已保存「${s.title}」（${fmtDur(r.duration || s.elapsed)}）。` }),
      el("div", { class: "muted", text: r.job_id ? "已加入转录队列，进度在侧栏；转完后出现在“已转录”里。" : (r.note || "没有自动转写：在侧栏的待转录里勾选它再转录。") }));
    again.hidden = false;
  } else {
    text.replaceChildren(el("div", { text: `「${s.title}」${s.state === "interrupted" ? "上次没有正常结束" : "没能保存"}。` }),
      el("div", { class: "muted", text: s.error || "" }),
      el("div", { class: "muted", text: "已经录下的声音还在，不会丢。" }));
    save.hidden = disc.hidden = false;
    save.textContent = s.state === "failed" ? "重试保存并转写" : "保存已录的部分并转写";
  }
}

async function liveStart() {
  if (LIVE.busy) return;
  LIVE.busy = true;
  const btn = $("#live-start");
  btn.disabled = true;
  showLiveMsg("正在启动录音…（第一次使用时要编译录系统声音的小程序，约 1 秒）");
  try {
    const mic = $("#live-mic").value, sys = $("#live-sys").value;
    const body = { mic: mic === "none" ? null : mic, system: sys === "none" ? null : sys, title: $("#live-title").value.trim() };
    if ($("#live-lang").value) body.language = $("#live-lang").value;
    const n = parseInt($("#live-n").value, 10);
    if (n) body.num_speakers = n;
    liveRemember();
    const res = await api("POST", "/api/live/start", body);
    LIVE.justDone = null;
    showLiveMsg("");
    liveRender(res.session);
    liveSchedule();
  } catch (e) {
    showLiveMsg("");
    showError(e, "开始录音");
  } finally {
    LIVE.busy = false;
    btn.disabled = false;
  }
}

async function liveStop() {
  if (LIVE.busy || !LIVE.sid) return;
  LIVE.busy = true;
  const sid = LIVE.sid;
  $("#live-stop").disabled = true;
  $("#live-discard").disabled = true;
  $("#live-stop").textContent = "正在保存…";
  try {
    await api("POST", `/api/live/${sid}/stop`, {});
    LIVE.justDone = sid;
    await livePoll(true);
    toast("录音已保存，已加入转录队列");
    refreshLists().catch(() => {});
    pollJobs();
  } catch (e) {
    showError(e, "保存录音");
    await livePoll(true);
  } finally {
    LIVE.busy = false;
    liveSchedule();
  }
}

async function liveDiscard(sid) {
  sid = sid || LIVE.sid;
  if (LIVE.busy || !sid) return;
  if (!confirm("放弃这段录音？\n\n已经录下的声音会被删除，无法恢复。")) return;
  LIVE.busy = true;
  try {
    await api("POST", `/api/live/${sid}/discard`, { confirm: true });
    LIVE.justDone = null;
    toast("已放弃这段录音");
    await livePoll(true);
  } catch (e) { showError(e, "放弃录音"); }
  finally { LIVE.busy = false; liveSchedule(); }
}

async function liveInit() {
  let st = {};
  try { st = await api("GET", "/api/state"); } catch (_) { /* 连不上就别显示按钮 */ }
  if (!st.live_supported) return;           // 只有 macOS 才有麦克风和系统声音的录制
  $("#btn-live").hidden = false;
  $("#btn-live").addEventListener("click", liveOpen);
  $("#live-start").addEventListener("click", liveStart);
  const tb = $("#live-text");
  tb.addEventListener("scroll", () => {      // 用户往上翻：停止自动滚动；滚回底部：恢复
    LIVE.stick = tb.scrollHeight - tb.scrollTop - tb.clientHeight < 40;
    $("#live-tolatest").hidden = LIVE.stick;
  });
  $("#live-tolatest").addEventListener("click", () => { LIVE.stick = true; tb.scrollTop = tb.scrollHeight; $("#live-tolatest").hidden = true; });
  $("#live-stop").addEventListener("click", liveStop);
  $("#live-discard").addEventListener("click", () => liveDiscard());
  $("#live-after-save").addEventListener("click", liveStop);
  $("#live-after-discard").addEventListener("click", () => liveDiscard());
  $("#live-again").addEventListener("click", () => { LIVE.justDone = null; liveShow("setup"); });
  try { await livePoll(true); } catch (_) { /* 状态拿不到就算了 */ }
  liveSchedule();
}

document.addEventListener("DOMContentLoaded", liveInit);
