// 点发言人筛选句子的页面检查。用法：先起一个带多位说话人转写稿的服务（端口见 PORT，默认 8779），再 node tests/ui/speaker_filter_check.mjs
// 需要本机的 Microsoft Edge（无头模式）。只读：不修改任何转写稿。
import { spawn } from "node:child_process";
import fs from "node:fs";
const edge = spawn("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
  ["--headless=new","--disable-gpu","--remote-debugging-port=9339","--user-data-dir=/tmp/edge-prof8","--window-size=1280,900","about:blank"], {stdio:"ignore"});
const sleep = ms => new Promise(r => setTimeout(r, ms));
let targets; for (let i=0;i<40;i++){ try { targets = await (await fetch("http://127.0.0.1:9339/json")).json(); if (targets.find(t=>t.type==="page")) break; } catch(e){} await sleep(250); }
const ws = new WebSocket(targets.find(t=>t.type==="page").webSocketDebuggerUrl); await new Promise(r => ws.onopen = r);
let id=0; const pend = new Map(); ws.onmessage = e => { const m = JSON.parse(e.data); if (m.id && pend.has(m.id)) { pend.get(m.id)(m); pend.delete(m.id); } };
const send = (method, params={}) => new Promise(r => { const i=++id; pend.set(i, r); ws.send(JSON.stringify({id:i, method, params})); });
const ev = async expr => { const r = (await send("Runtime.evaluate", {expression: expr, returnByValue: true, awaitPromise: true})).result; if (r.exceptionDetails) throw new Error(JSON.stringify(r.exceptionDetails).slice(0,300)); return r.result.value; };
const shot = async n => { const r = await send("Page.captureScreenshot", {format:"png"}); fs.writeFileSync(`/tmp/${n}.png`, Buffer.from(r.result.data, "base64")); };
await send("Page.enable"); await send("Page.navigate", {url: "http://127.0.0.1:" + (process.env.PORT || "8779") + "/"}); await sleep(3500);
// 打开 12 位说话人的会议
await ev(`[...document.querySelectorAll('#done-list .item')].find(r => r.textContent.includes('DE-Team')).click()`); await sleep(2500);
const state = () => ev(`(() => {
  const rows = [...document.querySelectorAll('#utts .utt')];
  const vis = rows.filter(r => !r.hidden);
  const who = [...new Set(vis.map(r => r.querySelector('.who').textContent))];
  const bar = document.getElementById('filter-bar');
  return {total: rows.length, visible: vis.length, whoVisible: who, bar: bar && !bar.hidden ? bar.querySelector('.fb-text').textContent : null,
          chipsOn: [...document.querySelectorAll('#v-speakers .chip.on')].map(c => c.firstChild.nextSibling.textContent), nums: vis.slice(0,3).map(r => r.querySelector('.no').textContent)};
})()`);
const out = {};
out.chips = await ev(`[...document.querySelectorAll('#v-speakers .chip')].map(c => c.textContent.replace('✎','').trim())`);
out.before = await state();
// 点第 3 个发言人
await ev(`document.querySelectorAll('#v-speakers .chip')[2].click()`); await sleep(300);
out.afterClick = await state();
await shot("filter_on");
// 再点同一个：恢复
await ev(`document.querySelector('#v-speakers .chip.on').click()`); await sleep(300);
out.afterToggleOff = await state();
// 点 A 再点 B：只显示 B
await ev(`document.querySelectorAll('#v-speakers .chip')[0].click()`); await sleep(200);
await ev(`document.querySelectorAll('#v-speakers .chip')[1].click()`); await sleep(300);
out.AthenB = await state();
// “并入上一句”在筛选时被禁用
out.mergeDisabledWhileFiltered = await ev(`[...document.querySelectorAll('#utts .utt:not([hidden]) .row-actions .mini:first-child')].every(b => b.disabled)`);
// “显示全部”按钮
await ev(`document.querySelector('#filter-bar button').click()`); await sleep(300);
out.afterShowAll = await state();
out.mergeEnabledAfter = await ev(`[...document.querySelectorAll('#utts .utt .row-actions .mini:first-child')].slice(1).every(b => !b.disabled)`);
// 铅笔：打开改名气泡，不触发筛选
await ev(`document.querySelectorAll('#v-speakers .chip-edit')[0].click()`); await sleep(300);
out.pencil = await ev(`({popoverOpen: !document.getElementById('popover').hidden, filtered: !!document.querySelector('#v-speakers .chip.on')})`);
await send("Input.dispatchKeyEvent", {type:"keyDown", key:"Escape", code:"Escape", windowsVirtualKeyCode:27}); await sleep(200);
// 键盘：Tab 到 chip 按 Enter
await ev(`document.querySelectorAll('#v-speakers .chip')[3].focus()`);
await send("Input.dispatchKeyEvent", {type:"keyDown", key:"Enter", code:"Enter", windowsVirtualKeyCode:13}); await sleep(300);
out.keyboardEnter = (await state()).chipsOn;
// 换一份转写稿：筛选重置。要用两份稿都有的发言人编号（S1）来筛选，否则“编号不存在就自动取消”会掩盖“没有重置”的问题
await ev(`(() => { const chips = [...document.querySelectorAll('#v-speakers .chip')]; const on = chips.find(c => c.classList.contains('on')); if (on) on.click(); })()`); await sleep(200);
await ev(`document.querySelectorAll('#v-speakers .chip')[0].click()`); await sleep(300);   // 第一位 = S1（按编号排序）
out.s1Filtered = await state();
await ev(`[...document.querySelectorAll('#done-list .item')].find(r => r.textContent.includes('MSC')).click()`); await sleep(2000);
out.afterSwitch = await state();
const fails = [];
const check = (name, ok) => { console.log((ok ? "通过  " : "失败  ") + name); if (!ok) fails.push(name); };
const allWho = out.before.whoVisible.length;
check("开始时显示全部句子，没有筛选提示条", out.before.visible === out.before.total && out.before.bar === null && out.before.chipsOn.length === 0);
check("点一位发言人：只显示他一个人的句子", out.afterClick.whoVisible.length === 1 && out.afterClick.visible < out.afterClick.total);
check("显示的句数和提示条、chip 上的数字一致", out.afterClick.bar.includes(String(out.afterClick.visible)) && out.chips.some(c => c.endsWith(String(out.afterClick.visible))));
check("句子编号保持原来的，不重新编号", out.afterClick.nums[0] !== "1");
check("再点同一位：恢复全部", out.afterToggleOff.visible === out.before.total && out.afterToggleOff.bar === null);
check("先点 A 再点 B：只显示 B，不是叠加", out.AthenB.whoVisible.length === 1 && out.AthenB.chipsOn.length === 1);
check("筛选时「并入上一句」被禁用", out.mergeDisabledWhileFiltered === true);
check("点“显示全部”恢复，并入上一句重新可用", out.afterShowAll.visible === out.before.total && out.mergeEnabledAfter === true);
check("点 ✎ 只打开改名气泡，不触发筛选", out.pencil.popoverOpen === true && out.pencil.filtered === false);
check("键盘回车也能筛选", out.keyboardEnter.length === 1);
check("换之前确实在筛选 S1", out.s1Filtered.visible < out.s1Filtered.total);
check("换一份也有 S1 的转写稿：筛选自动取消", out.afterSwitch.visible === out.afterSwitch.total && out.afterSwitch.bar === null && out.afterSwitch.chipsOn.length === 0);
ws.close(); edge.kill();
if (fails.length) { console.log(`\n${fails.length} 项失败`); process.exit(1); } else console.log("\n全部通过");
