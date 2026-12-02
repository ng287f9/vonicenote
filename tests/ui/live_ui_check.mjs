// 用无头 Edge（CDP）点一遍实时转录页面。用法：node tests/ui/live_ui_check.mjs <端口>
import { spawn } from "node:child_process";
import fs from "node:fs";
const port = process.argv[2];
const edge = spawn("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
  ["--headless=new", "--disable-gpu", "--remote-debugging-port=9340", "--user-data-dir=/tmp/edge-live-ui", "--window-size=1100,900", "about:blank"], { stdio: "ignore" });
const sleep = ms => new Promise(r => setTimeout(r, ms));
let targets; for (let i = 0; i < 40; i++) { try { targets = await (await fetch("http://127.0.0.1:9340/json")).json(); if (targets.find(t => t.type === "page")) break; } catch (e) {} await sleep(250); }
const ws = new WebSocket(targets.find(t => t.type === "page").webSocketDebuggerUrl); await new Promise(r => ws.onopen = r);
let id = 0; const pend = new Map(); const errors = [];
ws.onmessage = e => { const m = JSON.parse(e.data); if (m.id && pend.has(m.id)) { pend.get(m.id)(m); pend.delete(m.id); }
  if (m.method === "Runtime.exceptionThrown") errors.push(m.params.exceptionDetails.text + " " + (m.params.exceptionDetails.exception?.description || ""));
  if (m.method === "Runtime.consoleAPICalled" && m.params.type === "error") errors.push("console.error " + m.params.args.map(a => a.value).join(" ")); };
const send = (method, params = {}) => new Promise(r => { const i = ++id; pend.set(i, r); ws.send(JSON.stringify({ id: i, method, params })); });
const ev = async expr => { const r = (await send("Runtime.evaluate", { expression: expr, returnByValue: true, awaitPromise: true })).result; if (r.exceptionDetails) throw new Error(r.exceptionDetails.exception?.description || r.exceptionDetails.text); return r.result.value; };
const shot = async n => fs.writeFileSync(`/tmp/live_ui_${n}.png`, Buffer.from((await send("Page.captureScreenshot", { format: "png" })).result.data, "base64"));
await send("Page.enable"); await send("Runtime.enable");
const ok = [], bad = [];
const check = (name, cond, extra = "") => (cond ? ok : bad).push(name + (extra ? `（${extra}）` : ""));
const go = async () => { await send("Page.navigate", { url: `http://127.0.0.1:${port}/` }); await sleep(2500); };
await go();

check("侧栏有“实时转录”按钮", await ev(`!document.querySelector('#btn-live').hidden`));
check("面板一开始是隐藏的", await ev(`document.querySelector('#live').hidden`));
await ev(`document.querySelector('#btn-live').click()`); await sleep(1200);
check("点按钮出现面板，欢迎页隐藏", await ev(`!document.querySelector('#live').hidden && document.querySelector('#welcome').hidden`));
check("设置区显示，录音区隐藏", await ev(`!document.querySelector('#live-setup').hidden && document.querySelector('#live-run').hidden`));
const mics = await ev(`[...document.querySelectorAll('#live-mic option')].map(o => o.textContent)`);
check("麦克风选项来自设备列表", mics.includes("MacBook Air麦克风") && mics[0] === "系统默认麦克风", mics.join("|"));
const syss = await ev(`[...document.querySelectorAll('#live-sys option')].map(o => o.value)`);
check("电脑声音选项含 ScreenCaptureKit 和 BlackHole", syss.includes("screencapturekit") && syss.includes("device:BlackHole 2ch"), syss.join("|"));
check("默认的电脑声音是 ScreenCaptureKit", await ev(`document.querySelector('#live-sys').value`) === "screencapturekit");
await shot("setup");

// 标题里带 HTML：必须按文字显示，不能变成元素
await ev(`document.querySelector('#live-title').value = '<img src=x onerror=window.__xss=1>会议'`);
await ev(`document.querySelector('#live-start').click()`); await sleep(2500);
check("开始后显示录音区", await ev(`!document.querySelector('#live-run').hidden && document.querySelector('#live-setup').hidden`));
check("两路音源各一行", await ev(`document.querySelectorAll('#live-sources .live-src').length`) === 2);
const t1 = await ev(`document.querySelector('#live-elapsed').textContent`);
await sleep(2500);
const t2 = await ev(`document.querySelector('#live-elapsed').textContent`);
check("计时在走", t1 !== t2, `${t1} → ${t2}`);
check("音量条有宽度", await ev(`parseInt(document.querySelector('#live-sources i').style.width) > 0`));
check("每路显示已录时长", await ev(`document.querySelector('#live-sources .live-secs').textContent`) !== "00:00");
check("标题里的 HTML 没有变成元素", await ev(`!document.querySelector('#live img') && !window.__xss && !document.querySelector('#btn-live img')`));
check("侧栏按钮变成“录音中”", (await ev(`document.querySelector('#btn-live').textContent`)).includes("录音中"));
// ---- 实时文字
await sleep(5500);
const lines = await ev(`[...document.querySelectorAll('#live-text .live-line')].map(r => ({tm: r.querySelector('.tm').textContent, tx: r.querySelector('.tx').textContent, skipped: r.classList.contains('skipped')}))`);
check("实时文字出现了几行", lines.length >= 2, `${lines.length} 行`);
check("第一行是第 1 句，时间 00:01", lines[0] && lines[0].tx.startsWith("第 1 句") && lines[0].tm === "00:01", JSON.stringify(lines[0]));
check("文字里的 HTML 按文字显示，没有变成加粗", await ev(`!document.querySelector('#live-text b') && document.querySelector('#live-text .tx').textContent.includes('<b>这不是加粗</b>')`));
const before = await ev(`document.querySelectorAll('#live-text .live-line').length`);
await sleep(4500);
check("新的文字会追加，旧的不重复", (await ev(`document.querySelectorAll('#live-text .live-line').length`)) > before);
const idx = await ev(`[...document.querySelectorAll('#live-text .tx')].map(e => e.textContent.slice(0, 5))`);
check("没有重复的行", new Set(idx.filter(t => t.startsWith("第"))).size === idx.filter(t => t.startsWith("第")).length, idx.join("|"));
await shot("running");
// 往上翻：不再自动滚到底，出现“回到最新”
await ev(`(() => { const b = document.querySelector('#live-text'); b.style.height = '60px'; b.scrollTop = 0; b.dispatchEvent(new Event('scroll')); })()`);
await sleep(300);
check("往上翻时出现“回到最新”", await ev(`!document.querySelector('#live-tolatest').hidden`));
const topBefore = await ev(`document.querySelector('#live-text').scrollTop`);
await sleep(4500);
check("往上翻之后新文字来了不会把你拉回底部", (await ev(`document.querySelector('#live-text').scrollTop`)) <= topBefore + 2);
await ev(`document.querySelector('#live-tolatest').click()`);
await sleep(300);
check("点“回到最新”回到底部", await ev(`(() => { const b = document.querySelector('#live-text'); return b.scrollHeight - b.scrollTop - b.clientHeight < 40; })()`));
await ev(`document.querySelector('#live-text').style.height = ''`);
// ---- 审查必须改 5：两个请求用同一个 since 同时在途，文字不能重复
await ev(`window.__dupBefore = document.querySelectorAll('#live-text .live-line').length`);
for (let k = 0; k < 20; k++) { await ev(`Promise.all([livePoll(true), livePoll(true), livePoll(true)]).then(() => null)`); }
await sleep(600);
const texts = await ev(`[...document.querySelectorAll('#live-text .live-line')].map(r => r.querySelector('.tm').textContent + '|' + r.querySelector('.tx').textContent)`);
check("并发的轮询不会让同一行出现两次", new Set(texts).size === texts.length, `${texts.length} 行，去重后 ${new Set(texts).size}`);
// ---- 审查必须改 6：面板没打开时，轮询不带整份文字
await ev(`document.querySelector('#welcome').hidden = false; document.querySelector('#live').hidden = true`);
await ev(`window.__sizes = []; const f = window.fetch; window.__f0 = f; window.fetch = (u, o) => f(u, o).then(r => { if (String(u).includes('/api/live')) r.clone().text().then(t => window.__sizes.push([String(u), t.length])); return r; })`);
await sleep(4500);
const sizes = await ev(`window.__sizes`);
check("面板没打开时请求的是不带文字的 /api/live", sizes.length >= 3 && sizes.every(([u]) => !u.includes('since=')), JSON.stringify(sizes.slice(0, 3)));
check("面板没打开时每次响应都很小（没有带整份文字）", sizes.every(([, n]) => n < 1500), JSON.stringify(sizes.map(s => s[1])));
await ev(`window.fetch = window.__f0`);
await ev(`document.querySelector('#btn-live').click()`); await sleep(2500);
const afterOpen = await ev(`document.querySelectorAll('#live-text .live-line').length`);
check("重新打开面板后，文字补齐，没有丢也没有重复", afterOpen >= texts.length && new Set(await ev(`[...document.querySelectorAll('#live-text .live-line')].map(r => r.querySelector('.tm').textContent + '|' + r.querySelector('.tx').textContent)`)).size === afterOpen, `${texts.length} → ${afterOpen}`);

// 刷新页面：录音在服务器上继续
await go();
check("刷新后按钮仍显示录音中", (await ev(`document.querySelector('#btn-live').textContent`)).includes("录音中"));
await ev(`document.querySelector('#btn-live').click()`); await sleep(1500);
check("刷新后点按钮回到录音区", await ev(`!document.querySelector('#live-run').hidden`));

// 切到别的页面再回来
await ev(`document.querySelector('#welcome').hidden = false; document.querySelector('#live').hidden = true`);
await sleep(1500);
check("面板隐藏时轮询继续，按钮计时还在更新", (await ev(`document.querySelector('#btn-live').textContent`)).includes("录音中"));

// 放弃：取消确认框时什么都不发生
await ev(`document.querySelector('#btn-live').click()`); await sleep(800);
await ev(`window.confirm = () => false; document.querySelector('#live-discard').click()`); await sleep(800);
check("放弃时点取消：录音继续", await ev(`!document.querySelector('#live-run').hidden`));
await ev(`window.confirm = () => true; document.querySelector('#live-discard').click()`); await sleep(2000);
check("确认放弃后回到设置区", await ev(`!document.querySelector('#live-setup').hidden`));
check("按钮不再是录音中", !(await ev(`document.querySelector('#btn-live').textContent`)).includes("录音中"));

// 再录一段，结束并保存
await ev(`document.querySelector('#live-sys').value = 'none'; document.querySelector('#live-title').value = '周会'`);
await ev(`document.querySelector('#live-start').click()`); await sleep(2500);
check("只录麦克风时只有一行音源", await ev(`document.querySelectorAll('#live-sources .live-src').length`) === 1);
await ev(`document.querySelector('#live-stop').click()`);
// 结束要等识别进程收尾（最多 3 秒宽限）再混音保存，所以不能固定睡一会儿，要等到出现“已保存”（最多 15 秒）
for (let i = 0; i < 30 && !(await ev(`document.querySelector('#live-after-text').textContent`)).includes("已保存"); i++) await sleep(500);
check("结束后显示已保存", (await ev(`document.querySelector('#live-after-text').textContent`)).includes("已保存「周会」"), await ev(`document.querySelector('#live-after-text').textContent`));
check("显示“再录一段”", await ev(`!document.querySelector('#live-again').hidden`));
await shot("done");
await ev(`document.querySelector('#live-again').click()`);
check("再录一段回到设置区", await ev(`!document.querySelector('#live-setup').hidden`));

// ---- 审查补充：连不上服务器时，录音区里也要看到提示；恢复后自动清掉
await ev(`document.querySelector('#live-start').click()`); await sleep(2500);
await ev(`window.__realFetch = window.fetch; window.fetch = () => Promise.reject(new TypeError('网络断了'))`);
await sleep(6000);
check("断网时在面板顶部提示（录音区可见时也看得到）", await ev(`!document.querySelector('#live-net').hidden && document.querySelector('#live-net').textContent.includes('连不上')`));
check("断网时录音区还在（不会被清掉）", await ev(`!document.querySelector('#live-run').hidden`));
await ev(`window.fetch = window.__realFetch`);
await sleep(12000);
check("恢复连接后提示自动消失", await ev(`document.querySelector('#live-net').hidden`));
// ---- 乱序响应：一个晚到的旧响应不能把页面改回旧状态
await ev(`window.__calls = 0; window.fetch = (u, o) => { if (String(u).endsWith('/api/live') && (!o || !o.method || o.method === 'GET')) { const n = ++window.__calls; if (n === 1) return new Promise(r => setTimeout(() => r(new Response(JSON.stringify({session: {sid: 'x', title: '旧的', state: 'recording', elapsed: 1, sources: {}, warnings: []}}), {status: 200})), 1500)); } return window.__realFetch(u, o); }`);
await ev(`livePoll(); null`); await sleep(200);
await ev(`livePoll(); null`); await sleep(2500);
check("晚到的旧响应被丢弃", await ev(`LIVE.last && LIVE.last.title !== '旧的'`), await ev(`LIVE.last && LIVE.last.title`));
await ev(`window.fetch = window.__realFetch`);
await ev(`document.querySelector('#live-stop').click()`); await sleep(2500);

check("页面没有 JS 报错", errors.length === 0, errors.join(" | "));
console.log(JSON.stringify({ 通过: ok.length, 失败: bad, 报错: errors }, null, 1));
ws.close(); edge.kill();
process.exit(bad.length ? 1 : 0);
