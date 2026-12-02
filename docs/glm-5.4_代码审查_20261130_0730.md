# VoiceNote 代码审查报告

- **审查对象**：`gui_server.py`（347 行）、`voicenote-extract/voicenote/`（核心包 12 个模块 + tests + 安装配置，约 2200 行）、`voicenote-mcp-bundle/`（DSH 接线配置）
- **审查日期**：2026-11-30
- **审查方法**：全量人工走读 + `python -m py_compile` 编译验证 + 6 组针对性运行时实证脚本（关键结论均有复现记录，见附录 A）
- **环境限制**：本机仅有 Python 3.9 + numpy，未安装 `mcp` / `faster_whisper` / `pyannote.audio` / `ffmpeg`，`tests/test_core.py` 无法完整运行；涉及 MCP/转写后端的结论标注为「走读推断」。项目不在 git 仓库中，行号为当前快照。

---

## 一、总体结论

代码整体质量**中上**：分层清晰（config / audio / backends / pipeline / voiceprint / transcript / speech / cli / mcp_server），CLI 与 MCP 复用同一核心，声纹「标记 → 入库 → 自动识别 → 纠正 → 校准」的设计闭环正确，测试覆盖了端到端主流程。

但存在 **1 个已实证的数据丢失 Bug（P0-1）**、**2 个服务中断路径（P0-2 / P0-3）**，以及若干正确性与健壮性问题。P0 三项都可用很小的改动修复，建议优先处理。

| 级别 | 数量 | 定义 |
|---|---|---|
| P0 | 3 | 数据丢失 / 进程或服务中断 |
| P1 | 5 | 功能正确性问题（会产出错误结果或误导用户） |
| P2 | 7 | 健壮性 / 性能 / 并发隐患 |
| P3 | 9 | 代码质量与可维护性 |

---

## 二、P0 — 数据丢失 / 服务中断

### P0-1 `VoiceDB.rename("X","X")` 自合并会清空该人全部声纹（已实证）

- **位置**：`voicenote-extract/voicenote/voicenote/voiceprint.py:178`（`rename`）、`:184`（`merge`）
- **机理**：`rename(old, new)` 发现 `new` 已存在就走 `merge(old, new)`；当 `old == new` 时 `sid == did`，`UPDATE embeddings SET person_id=did WHERE person_id=sid` 是空操作，紧接着 `DELETE FROM people WHERE id=sid` 把人删掉，而建库时执行了 `PRAGMA foreign_keys=ON` + `ON DELETE CASCADE`，**该人的全部 embeddings 级联删除**。
- **触发路径**：CLI `voicenote people rename Glenn Glenn`（手滑重名即可触发，无任何确认）。
- **实证**（见附录 A-4）：rename 前 6 条声纹、people 列表 `[('X', 6, 2)]`；执行后 rows=0、people=[]。
- **修复建议**：`rename()` 开头加 `if old == new: return`；`merge()` 开头加 `if sid == did: return`（双保险）。顺带给 `people rename/merge/delete` 加交互确认。

### P0-2 `sync` 路径里的 `SystemExit` 会穿透 MCP 工具层，可能杀死 MCP 服务器（走读推断）

- **位置**：`voicenote-extract/voicenote/voicenote/sync.py:31`、`:48`（`raise SystemExit(...)`）；调用链 `mcp_server.sync_new_recordings` → `sync.sync` → `pending`
- **机理**：`SystemExit` 继承自 `BaseException` 而非 `Exception`。MCP SDK 的工具调用错误处理普遍只捕获 `Exception`，把异常转成工具错误返回；`SystemExit` 会穿透工具调用层向上传播，轻则该请求异常中断，重则 stdio 服务器进程直接退出（DSH 端表现为 MCP 连接崩溃，且 `failOnStartupError: true` 不覆盖运行期退出）。对 CLI 而言 `SystemExit` 是合理用法，问题出在**同一函数被 MCP 复用**。
- **同类位置**：`sync.py` 的 `pending()`/`find_memo_dir()`/`list_audio()` 中所有 `SystemExit`。
- **修复建议**：`sync.py` 改为抛普通异常（如 `RuntimeError`），在 CLI 入口统一转 `SystemExit` 打印；或 MCP 工具内 `try/except BaseException` 包装。`cli.py` 的 `cmd_doctor`、`cmd_sync` 已有各自的用户提示路径，改动量很小。

### P0-3 `gui_server` 若干 GET 请求会让 handler 线程崩溃、连接无响应（已实证）

- **位置**：`gui_server.py:315`（`/insight/` 路由）、`:300`（`/audio/.../clip` 的 `int()` 解析）
- **实证**（见附录 A-3/A-5/A-6）：
  - `GET /insight/rec1/..` 与 `GET /insight/rec1/%2e%2e`：正则 `[^/]+` 允许纯 `..` 作文件名 → `f.exists()` 为 True（目录本身）→ `read_bytes()` 抛 `IsADirectoryError` 未捕获 → **连接无任何响应即断开**（socket 层实测 "(no response, handler crashed)"）。
  - `GET /audio/xx/clip?i=abc`：`int()` 抛 `ValueError` 未捕获，同样连接中断 + 每次在终端打印整段 traceback。
- **影响**：`ThreadingTCPServer` + `daemon_threads` 使崩溃不波及整个服务，但前端表现为「点了没反应」，且日志噪音大。**这不是路径穿越**：`..%2F` 变体经 `unquote` 后含 `/`，被 `[^/]+` 正则拒绝（实测返回 404），穿越实际被挡住了——见「亮点」。
- **修复建议**：`do_GET` 整体包 `try/except Exception` 返回 500；`/insight` 路由要求 `f.is_file()`；`clip` 的 `i` 用 `try/int` + 范围校验（见 P1-1）。

---

## 三、P1 — 功能正确性

### P1-1 `/audio/<tid>/clip` 的负索引取到错误片段

- **位置**：`gui_server.py:303` —— 边界检查只有 `i >= len(t["utterances"])`，没有 `i < 0`。
- **现象**：`?i=-1` 会播放**最后一句**（属于别的说话人）而非报 404。走读确认（实测因目标录音不存在只验证到 404 分支）。
- **修复**：`if not t or not (0 <= i < len(t["utterances"]))`。

### P1-2 sync 状态存了文件大小却从不比较，录音更新永远不重转（已实证）

- **位置**：`voicenote-extract/voicenote/voicenote/sync.py:52`（首次把 size 存进 state）、`:58`（判重只看 `str(p) in state`）、`:78`（处理后写 size）。
- **实证**（附录 A-3）：已处理文件从 100 字节变为 500 字节后，`pending()` 仍返回 `([], [])`。
- **影响**：iCloud 低清占位替换为正式文件、或同名录音被覆盖时，系统认为已处理。若这是有意设计（只处理新文件），state 里的 size 值就是**误导性死数据**——维护者会以为有变更检测。
- **修复建议**：要么真比较（`state[str(p)] != st.st_size` 时重新处理），要么把 value 改成简单的时间戳标记并在注释说明语义。

### P1-3 `identify()` 贪心一对一分配可能漏配说话人（已实证）

- **位置**：`voicenote-extract/voicenote/voicenote/voiceprint.py:118`（`identify`）
- **机理**：候选按相似度降序贪心选取（先到先得 + 双向去重）。当 A 对两人都高、B 只对其中一人高时，贪心可能让 B 落空。
- **实证**（附录 A-5）：构造 A~P=0.999、A~Q=0.742、B~P=0.932、B~Q=0.403（阈值 0.5），贪心结果 `{'A': ('P', 0.999)}`——B 未匹配；而最优分配是 A→Q(0.742) + B→P(0.932)，两人都能识别。第一组随机数据里贪心恰好等于最优解（A-1），说明这是**条件触发的静默漏配**，日常不易察觉。
- **影响**：会议里某位已入库的人偶尔「识别不出来」，用户只能手动标注。
- **修复建议**：改用 `scipy.optimize.linear_sum_assignment`（pyannote 依赖链已含 scipy）做阈值内的一对一最优分配；高于阈值但落选的仍走 `suggestion` 通道。

### P1-4 `people` 子命令参数不校验，直接 traceback；`delete` 行为与 `rename` 不一致

- **位置**：`voicenote-extract/voicenote/voicenote/cli.py:126`（`a.args[0], a.args[1]`）、`:136`
- **现象**：`voicenote people rename Alice`（漏第二个参数）→ `IndexError` traceback；`merge` 目标不存在 → `KeyError` traceback。且 `rename/merge` 会同步修改所有旧转写稿里的名字（cmd_people 里的循环），`delete` 却不清理转写稿中的名字——同库不同策略，转写稿会显示已删除的人名。
- **修复建议**：argparse 用 `nargs=2` 或手动 `len(a.args)` 校验；`delete` 同步清理（或至少文档说明差异）。

### P1-5 说话人「姓名」直接拼进文件路径，未做 sanitize

- **位置**：`voicenote-extract/voicenote/voicenote/speech.py:44`（`target = out_dir / "speakers" / name`）；`gui_server.py:309` 附近（`/audio/<tid>/clip` 用 `speakers[name]["name"]` 拼 `all.wav` 路径）；`cli.py`/`mcp_server.label_speaker` 是入口。
- **现象**：姓名含 `/`、`..` 时，`export_speaker_audio` 会在 `out_dir` 之外建目录；GUI 端对应 404。本工具是单用户本机使用、姓名由用户自己输入，实际风险低，但 MCP 的 `label_speaker` 把 `name` 暴露给了模型侧调用，等于给了模型一个路径注入面。
- **修复建议**：入库/导出统一 `re.sub(r'[^\w\u4e00-\u9fff-]+', '_', name)`，或 `name in (p.name for p in out_dir/"speakers".iterdir())` 白名单校验。

---

## 四、P2 — 健壮性 / 性能 / 并发

### P2-1 本地转写每处理一个文件都重新加载模型（性能）

- **位置**：`voicenote-extract/voicenote/voicenote/backends.py:89`（`load_diarization_pipeline` 每次调用都 `Pipeline.from_pretrained`）、`transcribe_local` 每次新建 `WhisperModel`；对比 `pipeline.py:14` 只全局缓存了 `_EMBEDDER`。
- **影响**：`voicenote transcribe a.m4a b.m4a c.m4a` 或 `sync` 批处理 N 条时，pyannote 管道 + whisper 模型加载 N 次（每次数十秒到分钟级）。「按需启动、处理完退出」的设计对单次调用成立，但批处理浪费明显。
- **建议**：照 `_EMBEDDER` 模式缓存 pipeline/whisper（同进程内）；注意 cfg 变化时失效（见 P2-7）。

### P2-2 AssemblyAI 轮询无总超时（健壮性）

- **位置**：`backends.py:48` —— `while True` + `sleep(3)`，无最大等待时间。服务端持续 `processing` 时 CLI 永久挂起（MCP 侧有 30 分钟 `toolCallTimeoutMs` 兜底，但那是杀调用，不是优雅退出）。
- **建议**：加 `max_wait`（如 30 分钟）超时后抛错，让 sync 的 per-file `except` 接住记入 `failed`。

### P2-3 MCP 层三处隐患（走读推断）

- `mcp_server.py:8`：`from mcp.server.mcpserver import MCPServer`（注释称 mcp 2.x）——主流 mcp SDK（1.x 与 2.x）的公开入口都是 `mcp.server.fastmcp.FastMCP`，`mcp.server.mcpserver` 这个路径未在常见版本中见到。目前靠 `ImportError` 兜底落到 FastMCP 才没出事；若某版本真有该模块但接口不同（有无 `.tool()`/`.run()` 未验证），会静默走错分支。**建议统一 import FastMCP 并在 pyproject 固定 `mcp>=x,<y`**。
- `mcp_server.py:27`：`_quiet()` 用 `contextlib.redirect_stdout`——这是**进程全局**操作，非线程安全。FastMCP 的同步工具在线程池执行，两个工具并发时（如 `sync_new_recordings` 跑长任务 + `list_transcripts`）stdout 重定向会交叉，极端情况下模型进度输出可能漏进 stdio 协议流。建议改为 logging 到 stderr，或工具内收集 buffer 最后统一写 stderr。
- `mcp_server.py:40`：`transcript_id in d.name` 子串匹配，短 id（如日期、`0`）命中多个会抛 ValueError（有兜底，可接受）；`:35` 用**目录名字典序**实现 `last`——目录名以 `YYYY-MM-DD_HHMM` 开头所以目前恰好等于时间序，属于脆弱的隐式契约（一旦 out_dir_for 改名格式就静默错序）。建议显式按 `transcript.json` mtime 排序（`cli._dirs` 就是这么做的，两处行为还不一致：CLI 用 mtime、MCP 用名字序）。

### P2-4 `gui_server` 每次请求全量重建索引（性能）

- **位置**：`gui_server.py:31`（`list_transcripts` 读所有 `transcript.json`）、`render_index` 把**全部 utterances 文本**嵌进 HTML。
- **影响**：转写库到几百条后，每次刷新 `/` 都是 O(全库文本) 的 IO + 传输；`/audio/.../clip` 每次播放也要全量 `list_transcripts()` 找目标。
- **建议**：索引页只带元数据 + 按需 `/api/transcript/<id>`；clip 直接按目录定位不扫全库。

### P2-5 `out_dir_for` 用 mtime 命名，重处理产生残留（数据卫生）

- **位置**：`pipeline.py:25`。同一录音 iCloud 重新同步（mtime 变）→ 生成新目录；旧目录的 embeddings 因 `source` 路径不同**不会被 `db.add` 的 `remove_source_speaker` 清掉**，同人在库里留多份（受 `MAX_PER_PERSON=400` 上限约束，不至于无限膨胀）。
- **建议**：`out_dir_for` 先按内容 hash 找已存在的同源目录复用。

### P2-6 GUI 不读配置 + 无 Host 校验（一致性/低危安全）

- `gui_server.py:19-25`：`TRANSCRIPTS_DIR`/`INSIGHTS_DIR` 硬编码 `~/VoiceNotes`，无视 config 的 `output_dir`——用户改配置后 GUI 静默失联。
- 无 Host 头校验：绑定 127.0.0.1 挡住了远程直连，但 DNS rebinding 场景下恶意网页可借 `attacker.com → 127.0.0.1:8778` 读取转写内容（GET-only，无写接口，风险低）。加一行 `if self.headers.get("Host") not in (f"127.0.0.1:{port}", f"localhost:{port}")` 即可。

### P2-7 全局单例 `_EMBEDDER` 不随配置失效

- `pipeline.py:14`：同一进程内先用 `embedding_model=A` 转写、再改配置用 B（例如 MCP 服务长驻时改 config.json——`mcp_server._cfg()` 每次重读配置正是为这个场景），但 `get_embedder` 只认第一次的模型，后续 embeddings 仍用 A 提取、却按 B 的模型名入库存放比较。建议 key 缓存 `(model_name, device)`。

---

## 五、P3 — 代码质量（摘要）

1. `gui_server.py:214`：`let bars = ...` 第一段是死代码（含 `(u.start/(total))* (100-...) * 0 + 0` 这种无意义表达式），下一行立即被重写，应删除。
2. `gui_server.py:200`：选中卡片用 `c.textContent.includes(cur.title)` 匹配——标题重复/含特殊字符时高亮错卡；应 `data-id` 匹配。j/k 键在搜索过滤视图里跳的是未过滤 `DATA` 的索引，行为错位。
3. `gui_server.py` 色板 `S1` 与 `S11` 同色（`i % 10`），JS 端 `color()` 同；>10 人时图例混淆。
4. `pronunciation.py:71`：用 `assessor.assess_segment("", "", "")` 强行触发 `NotConfigured`——依赖 `NoneAssessor` 的实现细节；`get_assessor()` 本身已能抛 `NotConfigured`，先 `get_assessor` 再 `isinstance` 判断即可，无需调用空参方法。
5. `transcript.py:84`：`int(s[1:])` 假设 speaker key 恒为 `S<数字>`（当前由 `normalize_speakers` 保证），但 `mcp_server.label_speaker` 接受外部传入的 speaker 串只做 `S` 前缀规整，防御面薄弱。
6. `sync.py:13`：`STATE` 硬编码 `~/.voicenote/processed.json` 不随 config（测试只能 monkeypatch `S.STATE`）；应进 cfg。
7. `config.py:37`：`load_config` 不校验键类型/未知键，坏配置在深处以难懂的 traceback 崩溃。
8. `audio.py:49`：`notify` 只把 `"` 换成 `'`；消息以 `\` 结尾时会拼出 AppleScript 语法错误（是报错不是注入，风险低）。`play_clip` 非 macOS 分支写固定共享临时文件名，并发会互相覆盖。
9. `backends.py`：`language="multi"` 直传 Deepgram `language` 参数的用法未在文档中找到依据（Deepgram 无 `multi` 语言代码），建议核实；zh 走 nova-2 的降级逻辑本身合理。

**工程化缺口**：项目**不在版本控制中**（无 .git），`tests/test_core.py` 是脚本式（import 即执行、全局改 `builtins.input`、依赖真实 ffmpeg 和 mcp SDK），不可在 pytest 下按用例选择性运行，CI 不可复现（本机即因依赖缺失无法复跑）。建议 `git init` + 用 pytest 重构测试 + 把 ffmpeg 依赖 mock 掉跑核心逻辑。

---

## 六、值得肯定的设计

1. **路径穿越实际被挡住了**：`/insight/([^/]+)/([^/]+)` 的 `[^/]+` 在 `unquote` 之后拒绝含 `/` 的段，`..%2F..%2F` 变体实测 404（附录 A-6）。虽然 `..` 单独成段会崩（P0-3），但穿越本身不成立。
2. **声纹防自泄漏**：`apply_identification` 用 `exclude_source` 排除当前录音的声纹（推理版「留一」）；`db.add` 先 `remove_source_speaker` 再写入，纠正错误标记不会污染库——测试专门验证了这一点。
3. **阈值校准**：`calibrate` 的「留一录音」验证 + 取等准确率平台的中点（而非边界），实测行为合理（A-1）。
4. **数据完整性**：SQLite 外键 + `PRAGMA foreign_keys=ON` + `MAX_PER_PERSON` 上限（讽刺的是 P0-1 正是 CASCADE 被自合并误触发——机制本身没错）。
5. **XSS 防护面**：前端 `esc()` 转义 + 注入 JSON 时 `</` → `<\/` 防 `</script>` 逃逸，文本上下文足够。
6. **MCP 意识**：`_quiet()` 把 stdout 重定向到 stderr 防止污染 stdio 协议、每次调用重读 config 支持热改配置、进度写 stderr——方向正确（线程安全是后话）。
7. `merge_adjacent` 不原地修改调用方数据（实证 A-1）；`_dirs` 按 mtime 取「最近一次」符合直觉。

---

## 七、修复优先级建议

| 顺序 | 事项 | 工作量 |
|---|---|---|
| 1 | P0-1 rename/merge 自合并防呆（两行） | 分钟级 |
| 2 | P0-3 gui do_GET 兜底 try/except + `is_file()` + i 范围校验（连带修 P1-1） | 半小时内 |
| 3 | P0-2 sync 的 SystemExit 换普通异常（或 MCP 层包装） | 半小时内 |
| 4 | P1-3 identify 换 linear_sum_assignment | 1-2 小时（含测试） |
| 5 | P1-2 sync size 语义、P1-4 people 参数校验 | 1 小时 |
| 6 | P2-1 模型缓存、P2-3 MCP 三项 | 半天 |
| 7 | git init + 测试 pytest 化 | 半天 |

---

## 附录 A — 实证验证记录

环境：macOS / Python 3.9.6 / numpy 2.0.2；`python -m py_compile` 全部 12 个源文件通过；无零宽字符。以下脚本在 `/tmp` 独立运行，不依赖被审代码之外的包。

**A-1 核心纯函数行为**（`transcript` / `voiceprint`）：
- `merge_adjacent` 不修改入参 dict（复制语义正确）；
- `cluster_segments` 长片段正确切 10s 块、上限 20 块；
- `calibrate` 在不对称样本上返回完美分离平台的中点 0.547（balanced_accuracy 1.0，合理）；
- `score` 的 `k` 会自动收敛到样本数；`fmt_ts(-1)` 输出 `-1:59:59`（理论瑕疵，无实际触发路径）。

**A-2 GUI 参数健壮性**（真实起服务 + 原始 socket）：
- `GET /` → 200；
- `GET /audio/nope/clip?i=abc` → **ValueError 未捕获，连接无响应断开**（P0-3 实证）；
- `?i=999...（超 int 范围前的溢出值）`、`?i=-1`（目标不存在时）→ 404。

**A-3 sync 状态语义**：
- 首次运行把旧文件标为已处理（正确）；
- 已处理文件 100B → 500B 后 `pending()` 仍 `([], [])`（P1-2 实证）。

**A-4 rename 自合并**：
- add 2 段录音各 3 条声纹 → `people: [('X', 6, 2)]`；`db.rename("X","X")` 后 `rows=0, people=[]`（P0-1 实证）。

**A-5 identify 贪心 vs 最优**：
- 随机构造第一组：贪心 = 最优（两说话人都匹配）；
- 定向构造 A~P=0.999 / A~Q=0.742 / B~P=0.932 / B~Q=0.403，阈值 0.5：贪心 `{'A': ('P', 0.999)}`，B 落空；最优 A→Q + B→P 双匹配（P1-3 实证）。

**A-6 GUI /insight 路由**（正确目录布局下）：
- `GET /insight/rec1/summary.md` → 200；
- `GET /insight/rec1/..%2F..%2F..%2Fsecret.txt` → **404（穿越被 `[^/]+` 挡住，安全）**；
- `GET /insight/rec1/..` 与 `GET /insight/rec1/%2e%2e` → **无响应（IsADirectoryError 未捕获，handler 崩溃）**（P0-3 实证）。

**未能运行时验证、仅走读**：mcp SDK 导入路径与工具异常语义（P0-2、P2-3）、faster-whisper/pyannote 加载与 API 兼容（P2-1、P2-3 第一条）、Deepgram `language=multi`（P3-9）、`tests/test_core.py` 全量用例。
