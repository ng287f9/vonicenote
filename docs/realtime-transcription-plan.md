# 实时转录：历史方案与执行手册

> 实时会议功能已撤回，含网页录音与会中字幕。以下保留原方案供查阅。阶段 3 停止执行。Teams 通话测速及回退原因见 [阶段 2 验收记录](realtime/acceptance-p2.md#teams-视频通话补测)。

分支：`feat/realtime-transcription`（本文所在）。写给执行的模型（Sonnet 5.5）和审查者。
本文分两部分：**第一部分是方案**（做什么、为什么这样做、已经测过什么）；**第二部分是执行手册**（按阶段、按步骤做，每一步怎么测、怎么审查、什么算过）。

执行前必读：`README.md`、`.kiro/steering/workflow.md`、`voicenote/gui.py`（路由和防护）、`voicenote/jobs.py`、`voicenote/library.py`、`voicenote/pipeline.py`、`tests/helpers.py`。

---

# 第一部分：方案

## 1. 已经定下来的需求（仓库主人 2026-12-02 确认）

| 问题 | 决定 |
|---|---|
| 场景 | 线下会议（Mac 麦克风）和线上会议都要；线上主要是 **Teams** 和 **微信** |
| 引擎 | **只用本地**，录音不出电脑 |
| 说话人 | 会中**不需要**区分说话人；会后完整转写再出 |
| 结束后 | 自动加入完整转写；原始音频（PCM）转成 m4a 后删除 |

## 2. 目标

在 VoiceNote 网页里点「实时转录」：

1. 程序在本机录音：麦克风，以及（线上会议时）电脑播放出来的声音（Teams / 微信里对方说话）。
2. 会中页面上滚动显示文字草稿：一句话说完、停顿后几秒内出现。
3. 点「结束」后，录音保存成一条普通录音，自动交给现有的完整转写（Whisper + 说话人分离 + 声纹 + 大模型整理），得到和现在同样质量、可以校对、出摘要的转写稿。

**录音优先于文字**：实时文字只是草稿，跟不上、出错、崩溃都只影响草稿；录音本身不能丢。

## 3. 不做（第一版）

- 会中区分说话人（已决定不要）。
- 会中“灰色的、还在变的”半句文字。每一段只在说完后识别一次，出来就不再变（见第 6 节）。
- 暂停 / 继续。
- 回声消除。线上会议**建议戴耳机**；用外放时麦克风也会录到对方的声音，最终录音里对方会有轻微回声，一般不影响转写（见第 9 节风险）。
- 实时翻译、实时摘要、实时大模型整理。
- 浏览器录音。录音全部在服务器（本机）进行，浏览器只负责控制和显示（理由见第 5 节）。

## 4. 已经实测的事实（2026-12-02，本机）

### 4.1 机器和环境

- Apple M4，16 GB 内存，macOS 27.2.1。Xcode 命令行工具在（`swiftc` 6.4.2）。ffmpeg 9.0.2（Homebrew）。
- 项目 venv：Python 3.12，faster-whisper 1.2.1、ctranslate2 4.9.1（有实验性 MPS）、pyannote.audio 4.1.1、torch 2.15、numpy 2.5.5。**没有** mlx-whisper。
- 往项目 venv 装 `mlx-whisper` 的试运行（`uv pip install --dry-run`）：只新增 8 个包（mlx 0.32.5、mlx-metal、mlx-whisper 0.4.3、numba 0.68.1、llvmlite、tiktoken、regex、more-itertools），**不降级、不替换任何已装的包**。
- Hugging Face 缓存里已经下载好：`mlx-community/whisper-large-v3-turbo`、`mlx-community/whisper-small-mlx`（测速时下载的）、faster-whisper large-v3-turbo / tiny、pyannote 两个模型。
- 已有的输入设备（ffmpeg avfoundation 列出）：`“glenn_chou17”的麦克风`（iPhone 连续互通）、`BlackHole 2ch`（**已安装**的虚拟声卡）、`MacBook Air麦克风`、`Microsoft Teams Audio`（Teams 自己的虚拟设备）。
- `ffmpeg -f avfoundation -i ":default"` 能录默认麦克风（从本机工具进程测过，1 秒得到约 0.87 秒数据）。
- CI（GitHub Actions，ubuntu，Python 3.10 / 3.12）**什么都不装**，只跑标准库测试和 `node --check`。所以被 `gui.py` 导入的新模块，顶层只能用标准库；numpy / mlx / faster-whisper 只能在函数里懒加载。

### 4.2 本地识别速度和错误率

测法：从两份已经人工校对过的转写稿各取约 1 分钟原音（MSC One Token：中文；DE-Team Weekly：英语为主夹德语，远场会议录音），用 silero VAD（faster-whisper 自带）按停顿切成段（停顿 ≥0.5 秒或满 15 秒就切），每段单独识别一次，拼起来和校对稿比。错误率：中文按字、英文按词的编辑距离。机器空闲（平均负载约 2–3）。

| 引擎 / 模型 / 设备 | 每段耗时（平均 / 最慢） | 处理速度（中 / 英） | 错误率（中 / 英） |
|---|---|---|---|
| **mlx-whisper large-v3-turbo（Apple GPU）** | 3.3 / 3.7 秒 | **2.6x / 2.1x 实时** | **7% / 40%** |
| mlx-whisper small | 0.7 / 0.9 秒 | 12.5x / 10.6x | 13% / 44% |
| faster-whisper large-v3-turbo，MPS float16 | 4.5–5.3 / 7.0 秒 | 2.0x / 1.3x | 7% / 38% |
| faster-whisper large-v3-turbo，CPU int8 | 15.6–17.7 / 19.4 秒 | 0.5x / 0.4x | 7% / 37% |
| faster-whisper tiny，CPU int8（整段） | — | 55x / 72x | 13% / 75% |

说明：

- 英文错误率高，主要因为参考是**人工校对 + 大模型整理过**的稿子（去掉了语气词、重复，改了术语），而且是远场录音；它只用来**横向比较**，不是绝对准确率。
- Whisper 每次识别都按 30 秒补齐，所以 **5 秒和 20 秒的段耗时差不多**。这意味着“对同一段音频反复识别、等结果稳定”（LocalAgreement）的做法在本机太贵，只能每段识别一次。
- 机器忙的时候慢很多：上午负载 44–98 时，faster-whisper MPS 只有约 0.4–1.0x 实时。开 Teams 视频会议时 GPU 也会被占用一部分，**实际会中速度要在阶段 0 用真实会议再测**。
- 结论：**实时引擎用 mlx-whisper large-v3-turbo**；跟不上时用第 6 节的“跳过”规则保住延迟；`small` 作为可选的快速档。最终转写仍用现有的 faster-whisper 流程，不变。

### 4.3 录系统声音

- 用 ScreenCaptureKit 写了一个 Swift 小程序（已放进仓库：`tools/realtime/probe_system_audio.swift` 和 `probe_system_audio.command`），能编译。
- 一开始从本工具进程和「终端」运行都失败（`SCStreamErrorDomain -3801`）：「终端」没有“屏幕与系统录音”权限，也不会弹请求。**主人手动打开后已验证通过**（阶段 0，见 `docs/realtime/acceptance-p0.md`）：系统声音、麦克风、Teams 测试通话、微信语音都能录到。
- 备选：**BlackHole 2ch 已经装好**。在“音频 MIDI 设置”里建一个“多输出设备”（耳机 / 扬声器 + BlackHole），把 Teams / 微信（或系统）的输出设为它，VoiceNote 就能把 BlackHole 当成一个输入设备来录。缺点：每次开会要切输出设备；多输出设备不能用音量键调音量。

**选择**：首选 ScreenCaptureKit（不用改输出设备，音量键照常用，能录到所有程序的声音）；它不行，或者某个程序的声音录不到，就用 BlackHole。两种都实现成“系统声音来源”的两个选项，设置里可以选。

### 4.4 权限算在谁头上

macOS 的麦克风、屏幕与系统录音权限，算在**启动 VoiceNote 的那个程序**头上。平时用 `启动VoiceNote.command` 从「终端」启动，所以要给「终端」开这两个权限。

**执行者注意**：在 DSH 的 bash 里直接 `nohup voicenote gui` 启动的服务器，权限算在 DeepSeek Harness 头上，**不能代表真实使用**。凡是要录真实麦克风 / 系统声音的验收，都用 `open -a Terminal <脚本>.command`（或请仓库主人在「终端」里运行）来启动。`osascript` 让「终端」执行命令会超时（实测 -1712），不要用。

## 5. 架构

### 5.1 为什么录音放在服务器而不是浏览器

- 仓库主人用 **Firefox**。Firefox 的 `getDisplayMedia` 不提供系统声音；浏览器拿不到 Teams / 微信的声音。
- VoiceNote 服务器本来就在本机，可以直接录。录音不经过浏览器，页面刷新、关掉标签都不影响录音，也不需要“分块上传、补块”这一套。
- 浏览器只做三件事：开始 / 结束、选来源和语言、每秒问一次状态并显示文字。

### 5.2 组成

```
网页（控制、显示）
  │  POST /api/live/start、/stop、/discard；GET /api/live/<sid>（每秒一次）
  ▼
VoiceNote 服务器（gui.py → live.py：会话管理，标准库）
  ├─ 录音进程 1：ffmpeg avfoundation 录麦克风 → <会话目录>/mic.pcm（16 kHz 单声道 16 位，边录边写）
  ├─ 录音进程 2（线上会议时）：
  │     ScreenCaptureKit 小程序 vn-syscapture → system.pcm
  │     或 ffmpeg 录 BlackHole → system.pcm
  ├─ caffeinate -d -i -w <服务器 pid>：录音期间不让显示器休眠、不让 Mac 空闲睡眠（实测显示器休眠时 ScreenCaptureKit 看不到显示器，系统声音录不了）
  └─ 识别进程：python -m voicenote.live_worker <会话目录>
        读 mic.pcm / system.pcm 的新数据 → 对齐、混成一路 → VAD 切段 → mlx-whisper 识别
        → 追加写 text.jsonl；心跳和落后秒数写 worker.json
结束：停录音进程 → 混音编码成 m4a（ffmpeg）→ 放进上传文件夹 → 校验时长 → 删 PCM → 提交现有转录队列
```

要点：

- **每个录音来源一个独立进程、一个文件**。一个出问题不影响另一个；服务器每隔几秒检查进程是否还活着、文件是否在长。
- **识别在单独的进程里**：mlx 计算时间长，放在服务器线程里会拖慢网页；单独进程崩溃不影响服务器和录音；结束时进程退出，显存 / 内存自然释放。
- 进程之间只通过会话目录里的文件交流，不用管道，便于崩溃后恢复。
- 所有子进程都用参数列表启动（不经过 shell）；设备名只能是“设备列表”接口返回过的名字之一。

### 5.3 会话目录

`live_dir`（新配置项，默认 `~/VoiceNotes/live`）下，每次一个目录 `<sid>/`，`sid` 形如 `20261202-103000-ab12`（时间 + 4 位随机），只允许 `[0-9a-z-]`。

| 文件 | 内容 |
|---|---|
| `meta.json` | 状态、标题、开始时间（墙上时间 ISO + 单调时钟）、语言、人数、来源配置、各进程 pid 和启动命令、每个来源第一帧到达的时间、结束原因 |
| `mic.pcm` / `system.pcm` | 原始音频（16 kHz、单声道、s16le），只追加 |
| `text.jsonl` | 每段识别结果一行：`{"i", "start", "end", "text", "lang"}`；跳过的段写 `{"i", "start", "end", "skipped": true}` |
| `worker.json` | 识别进程心跳、已处理到第几秒、落后秒数、用的模型、错误 |
| `capture.log` | 录音进程的 stderr（排查用，限制大小） |

状态：`recording → stopping → finalizing → done`；另有 `failed`、`interrupted`（服务器意外退出时还在录）、`discarded`。

同一时间**只允许一个**会话处于 `recording / stopping / finalizing`。

### 5.4 两路声音怎么对齐、怎么混

> **阶段 1 真机验收后的补充**：麦克风的 ffmpeg 命令**必须带 `-af aresample=async=1000`**。实测 avfoundation 的时间戳比采样钟慢，不补的话 30 秒只写出 26.2 秒（87%），一小时少 7 分钟，两路混音会错位；加了之后是 99.6%。所以阶段 2 的识别进程可以把文件时长直接当时间轴，不用再按墙钟校正。详见 `docs/realtime/acceptance-p1.md`。

- 两个录音进程各自写自己的文件，开始时间不同（相差几十到几百毫秒）。`meta.json` 里记录每个来源**第一帧数据到达**时的单调时钟时间；混音时把晚开始的那一路前面补静音对齐。
- 两块“声卡”的时钟有微小差异，一小时可能漂几百毫秒。对转写影响很小（两路本来就是不同的人在说话），第一版不处理，阶段 1 验收时量一下实际漂移并记录。
- 实时识别：识别进程把两路按上面的偏移对齐后**相加混成一路**（防溢出：相加后限幅），再切段识别。
- 结束时：ffmpeg 用 `adelay` + `amix=normalize=0` + `alimiter` 混成一个 m4a（AAC，单声道 16 kHz，约 64 kbps，一小时约 30 MB）。只有一路时直接编码。

### 5.5 实时识别怎么切段

> **阶段 2 实现和实测后的补充**：强制切的上限定为 **10 秒**（`live_max_segment`），不是下面写的 15 秒：同一段 50 秒不停顿的合成语音上，15 / 10 / 6 秒的最慢出字是 16 / 4 / 4 秒，错误率 14% / 13% / 11%（没有变差）。强制切不硬切在第 N 秒，而是在最近 3 秒里**概率最低的地方**切（硬切会把词劈开，审查用真实模型复现了“事宜→适宜”和丢字）。识别进程被重启后**接着做**（编号、音频位置、半行都处理），不重放。结束时先把会话状态写成 `stopping` 让它自己收尾，最多等 3 秒再发信号（`WORKER_GRACE_S`，想要“结束”更快就改成 0）。幻觉过滤只做保守的几条（空文本、没人说话且信心低、重复循环、信心低到离谱、很短的一段里只有一串数字），实测 mlx 在静音上仍会编出 “Thank you.”，这类过滤不掉，会偶尔出现在草稿里。

- 每次读进来新的 0.5 秒音频，在“上次切完之后的缓冲”上跑 silero VAD。
- 一段话结束的条件：说话后停顿 ≥0.5 秒；或者这一段已经 ≥15 秒（强制切）。不足 0.3 秒的语音丢掉。
- 段落一结束就识别一次（mlx-whisper，`condition_on_previous_text=False`，`language` 按会话设置，`auto` 时每段自己判断；`initial_prompt` = 学到的术语和人名，中文时前面加“以下是普通话的句子。”，和 `backends.transcribe_local` 一致）。
- **延迟目标**：一句话说完后约 3–5 秒内显示（停顿 0.5 秒 + 识别约 3.3 秒）。
- **跟不上时**：等待识别的语音累计超过 `live_max_lag`（默认 30 秒）就丢掉最早的待识别段，在 `text.jsonl` 写一条 `skipped`，页面显示“这里跳过了 N 秒（完整转写里会有）”。保证文字不会越落越远。
- 识别出的文字原样显示，不做大模型整理；但套用学到的词条（`learning.apply_to_utterances` 里的规则替换），让常见术语写对。

### 5.6 和现有功能的衔接

- **转录队列**（`jobs.JobManager`）：加 `hold()` / `release()`。录音期间不开始新的转录任务（已经在转的那条继续，页面提示“有一条录音正在转录，实时文字可能变慢”），会话结束后恢复。
- **结束后的录音**：放进 `upload_dir`，文件名 `实时 2026-12-02 10-30.m4a`（或用户填的标题，用 `T.sanitize_name` 清理，重名加序号），用 `os.utime` 把修改时间设成**开始录音的时间**（`library.scan` 用修改时间当上传录音的录音时间）。然后按会话的语言 / 人数调用现有的 `JOBS.submit`，标题用会话标题。
- **草稿保留**：`text.jsonl` 和 `meta.json` 留在会话目录（很小），PCM 删除。不自动清理会话目录。
- **数据目录**：`live_dir` 加进 `config.PATH_KEYS`（展开 `~`），加进“数据目录不能在程序目录里面”的检查。**不**加进升级备份（备份只收“改了就找不回”的数据，不收音频）——执行者先读 `datastore.py` 确认 `DATA_KEYS` 的用途再决定怎么加。
- **日志**：开始、结束（时长、各来源时长、文字段数、跳过秒数）、放弃、失败、恢复，都写 `activity.log / activity.error`。

## 6. 接口

全部沿用现有防护（Host 校验；写操作要 `X-Requested-With: voicenote`；带 Origin 时必须是本机）。

| 接口 | 作用 |
|---|---|
| `GET /api/live/devices` | 麦克风列表（ffmpeg avfoundation 列出的音频输入名）；系统声音可用的方式：`screencapturekit`（小程序能编译、能启动）、`device:<名称>`（比如 BlackHole 2ch） |
| `GET /api/live` | 当前或最近一次会话的状态（页面打开时用来恢复显示 / 提示有中断的会话） |
| `POST /api/live/start` | 请求体：`{title?, mic: 设备名或 "default" 或 null, system: "screencapturekit" / "device:<名称>" / null, language, num_speakers?}`。两路不能都为空。已有会话在进行中时返回 409 |
| `GET /api/live/<sid>?since=N` | `{state, elapsed, sources: {mic: {seconds, level, alive}, system: {...}}, segments: [第 N 段以后], lag, skipped_seconds, warnings, worker: {model, alive}}` |
| `POST /api/live/<sid>/stop` | 结束：停录音、混音、入队。返回 `{rec_id, job_id, path}`。对 `interrupted` 状态的会话也可以调用（保存已录的部分） |
| `POST /api/live/<sid>/discard` | 放弃，请求体必须有 `confirm: true`。删除会话的 PCM，状态改成 `discarded` |

`level` 是最近 0.5 秒的音量（0–1，服务器读 PCM 文件末尾计算），给页面画音量条，也用来提示“麦克风一直没有声音”。

## 7. 页面

- 侧栏「同步 iCloud 新录音」下面加 **实时转录** 按钮；录音中按钮变成「● 录音中 12:34」，点它回到实时页面。
- 主区域新增实时面板（和现在的欢迎页 / 转写稿页同级，互相切换；切走不影响录音）：
  - **开始前**：标题（可选）；麦克风（下拉，默认“系统默认”，可以选“不录”）；电脑声音（不录 / 系统声音 / 某个设备，默认按上次选择）；语言、人数（和转录选项一致）；「开始」。下方一行小字说明需要的权限和“线上会议建议戴耳机”。
  - **录音中**：计时；每路一个音量条和“已录 N 秒”；文字区（每段一行：时间 + 文字；跳过的段显示灰色提示；自动滚到底，手动往上翻时暂停自动滚动，出现“回到最新”按钮）；警告条（麦克风 10 秒以上没声音、某一路录音进程停了、实时文字落后、有转录任务在跑）；「结束并转写」「放弃」（放弃要确认）。
  - **结束后**：显示“已保存，正在排队转写”，链接到侧栏的转录进度。
  - **有中断的会话**（服务器重启前还在录）：页面打开时提示，按钮「保存已录的部分并转写」「放弃」。
- 文字一律用 `textContent`，不用 `innerHTML`。
- 必须在 **Firefox** 上能用（仓库主人用 Firefox）；Safari / Chrome / Edge 做基本检查。

## 8. 设置项（`config.DEFAULTS`，设置页可改的用 ★）

| 键 | 默认 | 说明 |
|---|---|---|
| `live_dir` | `~/VoiceNotes/live` | 会话目录 |
| ★ `live_model` | `mlx-community/whisper-large-v3-turbo` | 实时识别模型；可选 `mlx-community/whisper-small-mlx`（快 4 倍，错误率高约一倍） |
| ★ `live_system_audio` | `screencapturekit` | 系统声音来源：`screencapturekit` / `device:<名称>` / `none` |
| `live_max_lag` | 30 | 实时文字最多落后多少秒，超过就跳过 |
| `live_max_hours` | 6 | 单次最长录多久，到了自动结束并保存 |
| `live_min_free_gb` | 1.0 | 磁盘剩余空间低于这个值时不让开始；录音中低于 0.3 GB 自动结束并保存 |
| ★ `live_auto_transcribe` | true | 结束后自动加入完整转写 |

## 9. 风险和对策

| 风险 | 对策 |
|---|---|
| 系统声音的权限拿不到 / 某个程序的声音录不到 | 阶段 0 先测；BlackHole 作为备选；页面上明确提示“电脑声音一直没有声音” |
| 开会时机器忙，识别跟不上 | 跳过规则保延迟；页面显示跳过了多少秒；可以换 small 模型；录音和最终转写不受影响 |
| 外放时回声（麦克风录到对方的声音） | 建议戴耳机；最终录音里对方会有轻微回声，阶段 1 验收时用外放试一次并记录对转写的影响 |
| Mac 睡眠、合盖 | `caffeinate -d -i` 防显示器和空闲睡眠；合盖仍会停，页面提示“录音中断”，已录部分保留 |
| 服务器意外退出 | 子进程 pid 和命令行记在 `meta.json`；重启时找到 `recording` 状态的会话，确认 pid 的命令行确实是我们启动的录音进程后才结束它们，会话标为 `interrupted`，等用户保存或放弃 |
| 磁盘写满 | 开始前检查剩余空间；录音中每分钟检查；PCM 每小时每路约 115 MB |
| 两路时钟漂移 | 第一版不修正，阶段 1 量出实际数值写进记录 |
| 内存（16 GB） | 实时期间暂停转录队列，避免和完整转写的大模型同时在内存里；阶段 2 验收时记录内存峰值 |

---

# 第二部分：执行手册

> 进度：阶段 0 已完成（2026-12-02），见 `docs/realtime/acceptance-p0.md`。0.6（会中负载测速）推迟到阶段 2 的真机验收。阶段 1 已合并（`review-p1.md`、`acceptance-p1.md`；60 分钟长录音、真实会议还没做）。阶段 2 代码和审查已做（`review-p2.md`），真机验收进行中。

## 10. 总规则（每个阶段都适用）

1. **一次只做一个阶段**。一个阶段的所有步骤、测试、审查、验收都通过并合并后，才开始下一个阶段。阶段内也按步骤顺序做，每一步做完就测、就提交。
2. **分支**：每个阶段从最新的 `main` 拉新分支 `feat/realtime-p<N>-<名字>`。本方案所在的 `feat/realtime-transcription` 在阶段 0 合并进 `main`。
3. **每一步的循环**：
   1. 先写这一步的测试（或验收方法），再写代码；
   2. 本地跑：`.venv/bin/python -m unittest discover -s tests -p "test_app_*.py"`，以及 `uv run --no-project --python 3.10 python -m unittest discover -s tests -p "test_app_*.py"`（CI 用 3.10 和 3.12，两个都要过），`node --check voicenote/static/app.js`；
   3. 提交（小步，提交说明写清楚这一步做了什么、测了什么、什么没测）。
4. **审查**：每个阶段代码写完后，开一个**新的子代理**做审查（不带执行过程的上下文，只给它：本方案、这个阶段的 diff、第 11 节的检查表），审查意见写进 `docs/realtime/review-p<N>.md`，分“必须改 / 建议 / 疑问”。“必须改”全部改完，再让审查者复查一次，才能进入验收。
5. **验收**：每个阶段有自动验收和 Mac 真机验收。真机验收里需要仓库主人动手的（给权限、开 Teams 测试通话、真实开会），**先告诉主人要做什么、大概多久，等主人确认后再做**。验收结果（原始输出、数字、截图路径）写进 `docs/realtime/acceptance-p<N>.md`。
6. **合并**：按 `.kiro/steering/workflow.md`。现在没有配置 GitHub API 令牌，开不了 PR。在主人配好令牌之前，按上一次的做法：本地 3.10 / 3.12 测试通过 + 审查通过 + 验收通过后，`git merge --no-ff` 进 `main` 并推送，再用公开接口确认 CI 结果：
   `curl -s "https://api.github.com/repos/ng287f9/vonicenote/actions/runs?per_page=5"`（按提交号筛选会查不到，要看最新几条的 `head_sha`）。CI 失败就立刻修。汇报时写明“没有走 PR”。
7. **推送**：仓库远端是 `git@ssh.github.com`，用 SSH 密钥。22 端口超时时用 443：`GIT_SSH_COMMAND="ssh -p 443" git push`。不要改主人的 git 全局配置。提交邮箱用 `18738987+ng287f9@users.noreply.github.com`（`git -c user.email=...`），否则 GitHub 会因为邮箱隐私拒绝推送。
8. **诚实汇报**：分“已验证（附证据）/ 没有验证 / 靠推断”三栏。没在 Mac 上用真实设备跑过的，不说“已测试”。
9. **不要**：改动语音备忘录里的录音；删除用户已有的转写稿和上传的音频；用 shell 拼接命令；在被 `gui.py` 导入的模块顶层导入 numpy / mlx / faster-whisper；为了让测试通过而放宽保护。
10. 服务器重启：改完 Python 代码要重启 VoiceNote 服务器才生效（`pkill -f "voicenote gui"` 后用 `启动VoiceNote.command` 的方式重新启动）。**重启前先用 `GET /api/jobs` 和 `GET /api/live` 确认没有正在转录 / 录音的任务**。

## 11. 审查检查表（每个阶段都用，按阶段勾选适用项）

**录音安全**
- [ ] 任何错误路径（识别进程崩溃、编码失败、磁盘满、接口报错、服务器退出）都不会删除或截断已录的 PCM。
- [ ] 只有在 m4a 写完、`ffprobe` 读出的时长和 PCM 推算的时长相差 ≤1 秒之后才删 PCM；先写 `.part` 再改名。
- [ ] 放弃（discard）必须 `confirm: true`，且只删这个会话目录里的 PCM。
- [ ] 不会碰 `upload_dir` 里别的文件、转写稿目录、语音备忘录目录。

**进程和资源**
- [ ] 所有子进程用参数列表启动，没有 `shell=True`，没有拼字符串。设备名只接受设备列表里出现过的。
- [ ] 结束、放弃、出错、服务器退出时，录音进程、识别进程、caffeinate 都会结束；没有遗留进程（验收时用 `pgrep -fl` 检查）。
- [ ] 重启后清理遗留进程前，先核对 pid 的命令行确实是我们启动的那个（防止 pid 被系统复用后误杀别的进程）。
- [ ] 同一时间只有一个会话；并发的 start 请求只有一个成功。

**输入和路径**
- [ ] `sid` 严格校验格式；会话目录解析后必须在 `live_dir` 里面（防路径穿越、符号链接）。
- [ ] 标题经过 `T.sanitize_name`，有长度上限；语言用现有的 `LANG_RE` 校验；人数是 1–20 的整数。
- [ ] 请求体大小沿用 `MAX_JSON`。

**前端**
- [ ] 所有来自服务器的文字用 `textContent`；没有新的 `innerHTML`（固定图标除外）。
- [ ] 轮询在面板关闭 / 会话结束后停止；网络出错时退避，不会每秒弹报错。
- [ ] Firefox 可用。

**兼容和测试**
- [ ] 被 `gui.py` 导入的模块顶层只用标准库；CI（不装任何包）能跑过。
- [ ] 新功能的关键保护都有测试，并且做了**变异验证**：把保护去掉，对应测试会失败（每个阶段至少 3 处，记录在审查文件里）。
- [ ] 日志：开始、结束、放弃、失败、恢复都有记录，失败带原因。

## 12. 阶段 0：环境确认与选型（需要主人参与，约 30 分钟）

分支：直接在 `feat/realtime-transcription` 上做，做完合并进 `main`。

| 步骤 | 做什么 | 怎么算过 |
|---|---|---|
| 0.1 | 请主人在 系统设置 → 隐私与安全性 → **屏幕与系统录音** 里打开「终端」，**麦克风** 里也打开「终端」。然后在「终端」里运行 `tools/realtime/probe_system_audio.command` | 输出里系统声音一项显示“✅ 录到了系统声音”，麦克风一项“✅ 录到了麦克风”。不行就记录错误，转 0.3 的 BlackHole 方案 |
| 0.2 | 线上会议的声音：请主人打开 Teams 的“测试通话”（设置 → 设备 → 进行测试通话）或任意通话，同时运行探测脚本的系统声音部分（把录音时长参数改成 20 秒）；微信同样用一条语音消息或语音通话 | Teams 和微信的声音都能录到（峰值 > 0.02）；记录 Teams 的扬声器设置（默认设备 / 指定设备）对结果有没有影响 |
| 0.3 | 只在 0.1 / 0.2 失败时做：BlackHole 方案。请主人在“音频 MIDI 设置”里建多输出设备（耳机 + BlackHole 2ch），把 Teams / 微信的扬声器设成它；用 `ffmpeg -f avfoundation -i ":BlackHole 2ch"` 录 20 秒 | 能录到；把设置步骤写成给主人看的说明 |
| 0.4 | 在项目 venv 安装 `mlx-whisper`（`pyproject.toml` 加可选依赖 `live = ["mlx-whisper>=0.4.3; sys_platform == 'darwin' and platform_machine == 'arm64'"]`，`install.sh` 在 Apple Silicon 上装 `.[local,live]`）。装之前再跑一次 `--dry-run`，确认不降级已有的包 | 装完后全部现有测试通过；`voicenote doctor` 不报新错误 |
| 0.5 | 写 `tools/realtime/bench_live.py`：输入一份转写稿 id 和起止时间，取原音，silero VAD 切段，逐段用指定模型识别，输出每段耗时、处理速度、和校对稿比的错误率（方法同第 4.2 节）。在空闲时重跑第 4.2 节两个片段，确认数字一致（±30%） | 数字和第 4.2 节相近，写进 `docs/realtime/acceptance-p0.md` |
| 0.6 | 会中负载：请主人开一个 Teams 视频通话（可以是测试通话），同时跑 0.5 的测速 | 记录 large-v3-turbo 的处理速度。≥1.3x 实时：默认 large-v3-turbo；<1.3x：默认改成 small，并告诉主人 |
| 0.7 | 把 0.1–0.6 的结论写进 `docs/realtime/acceptance-p0.md`，需要时更新本方案第 4、8 节，合并进 `main` | 主人看过结论 |

阶段 0 不写功能代码，只有探测、测速脚本和依赖。

## 13. 阶段 1：录音（还没有实时文字）

分支：`feat/realtime-p1-capture`。这一阶段做完，主人就能在电脑上直接录线下 / 线上会议，结束后自动转写；即使阶段 2 做不成也有用。

### 新文件

- `voicenote/live.py`：会话管理（开始、状态、结束、放弃、恢复、锁），只用标准库。
- `voicenote/live_capture.py`：设备列表、录音进程的命令、启动 / 监控 / 停止、读 PCM 末尾算音量、混音编码。只用标准库（外部程序：ffmpeg、ffprobe、caffeinate、vn-syscapture）。**命令的构造和进程的启动要可以注入**，测试里换成假的。
- `voicenote/native/syscapture.swift`：由 `tools/realtime/probe_system_audio.swift` 改成正式的录音小程序：把 16 kHz 单声道 16 位 PCM 持续写到指定文件（每收到一块就写、定期 `synchronize`），收到 SIGTERM / SIGINT 时停止并退出 0；出错时把原因写 stderr 并退出非 0；参数只接受输出路径。编译：第一次使用时 `swiftc -O` 编到 `~/.voicenote/bin/vn-syscapture`（源码比二进制新时重新编译）；`pyproject.toml` 的 package-data 加上 `native/*.swift`。
- `tests/test_app_live.py`。

### 步骤

| 步骤 | 内容 | 测试（先写） |
|---|---|---|
| 1.1 | 配置项（第 8 节，阶段 1 用到的）、`live_dir` 进 `PATH_KEYS`、`sid` 生成与校验、会话目录解析（必须在 `live_dir` 里） | 路径穿越、符号链接指向外面、非法 sid 都被拒绝；`~` 被展开 |
| 1.2 | `live_capture`：设备列表（解析 ffmpeg `-list_devices` 输出，结果缓存几秒）；各来源的命令：麦克风 `ffmpeg -nostdin -loglevel error -f avfoundation -i ":<设备>" -ac 1 -ar 16000 -f s16le -flush_packets 1 <文件>`，BlackHole 同理，系统声音用 vn-syscapture | 用录下来的 ffmpeg 输出样本测解析（含中文设备名、引号）；命令是列表、设备名不在列表里就拒绝；不会出现 shell |
| 1.3 | 进程监控：启动、记录 pid 和命令行到 `meta.json`、记录第一帧到达时间（文件第一次变大）、每 2 秒检查进程存活和文件增长、停止（先 SIGINT 等 5 秒，再 SIGTERM，再 SIGKILL）；caffeinate | 用假的录音进程（`sys.executable -c` 写已知 PCM，可以加速写）测：正常停止、进程自己退出、进程卡住要 SIGKILL、文件不增长时报警 |
| 1.4 | `live.py` 会话状态机和锁；`start` 检查磁盘空间、`live_max_hours`；转录队列 `hold / release` | 并发两个 start 只成功一个；状态转换非法时报错；`JOBS` 在会话期间不开始新任务、结束后恢复（用假的 `_run`） |
| 1.5 | 结束：停进程 → 混音编码（单路 / 两路，带 `adelay`）→ `.part` → 改名进 `upload_dir` → `ffprobe` 校验时长 → `os.utime` 设成开始时间 → 删 PCM → `JOBS.submit`；放弃；任何一步失败都保留 PCM，状态 `failed`，可以再点“结束”重试 | 用 1 秒、两路（偏移 300 毫秒）的假 PCM 测混音结果时长；编码失败、校验失败时 PCM 还在；放弃必须 confirm；重名加序号；录音时间 = 开始时间。需要 ffmpeg 的测试在没有 ffmpeg 时跳过（CI 不保证有 ffmpeg），**核心逻辑用假的编码器测，不依赖 ffmpeg** |
| 1.6 | 恢复：服务器启动时扫描 `recording / stopping / finalizing` 的会话，核对 pid 命令行后结束遗留进程，标 `interrupted` | 假 pid（命令行对不上）不会被杀；对得上的会被结束；状态正确 |
| 1.7 | 接口（第 6 节，除了 segments）、日志 | 走 `gui.make_server` 的接口测试：防护（缺请求头 403）、409、400、正常流程 |
| 1.8 | 页面：实时面板（开始前 / 录音中 / 结束后 / 中断），音量条、警告条；侧栏按钮状态 | 无头浏览器（本机 Microsoft Edge `--headless=new` + CDP，见之前的做法）+ 假录音进程：开始、看到计时和音量在动、结束后列表里出现新录音、刷新页面后仍显示录音中、放弃需要确认。**再用 Firefox 手动看一遍**（请主人或用 Firefox 的无头模式截图） |
| 1.9 | `voicenote doctor` 增加：ffmpeg avfoundation 可用、swiftc 可用、vn-syscapture 能编译 | 在本机运行看输出 |

### 阶段 1 验收

自动：
- 全部单元测试（3.10 / 3.12）通过；变异验证 ≥3 处（建议：去掉“校验时长后才删 PCM”、去掉“pid 命令行核对”、去掉“单会话锁”）。

Mac 真机（通过「终端」启动的服务器；先告诉主人）：
1. **线下**：麦克风录 3 分钟（可以用外放播放一段已有录音给麦克风听），结束后自动转写成功，转写稿时长和录音时长一致。
2. **线上**：Teams 测试通话 + 微信语音，系统声音 + 麦克风两路一起录 3 分钟，戴耳机一次、外放一次。最终录音里两边的声音都在；记录外放时的回声对完整转写的影响。
3. **对齐和漂移**：开始和结束时各用外放播放一声“哔”（`afplay /System/Library/Sounds/Ping.aiff`），麦克风和系统声音都会录到；算两路里这两声的时间差，得到起始偏移和一小时（或尽量长）的漂移，写进记录。
4. **中断恢复**：录音中 `kill` 服务器进程 → 重新启动 → 页面提示中断 → 保存已录部分并转写成功；`pgrep -fl "ffmpeg|vn-syscapture|caffeinate"` 没有遗留进程。
5. **长时间**：连续录 60 分钟（可以放长录音给系统声音听），检查磁盘占用、CPU 占用（ffmpeg 应该很低）、结束后转写正常。
6. 主人自己用一次真实会议（线下或线上），确认可用。

## 14. 阶段 2：实时文字

分支：`feat/realtime-p2-live-text`。

### 新文件

- `voicenote/live_worker.py`：识别进程入口 `python -m voicenote.live_worker <会话目录>`。顶层只用标准库；numpy / mlx_whisper / faster_whisper.vad 在 `main()` 里导入。结构分三层，便于测试：
  - `Reader`：从两个 PCM 文件读新数据，按 `meta.json` 的起始偏移对齐、相加、限幅，产出 0.5 秒一块的 float32；
  - `Segmenter`：输入“每一小块是不是语音”（VAD 概率），输出切好的段（起止时间）；纯逻辑，不依赖模型；
  - `Recognizer`：接口 `transcribe(audio, language, prompt) -> (text, lang)`；真实实现用 mlx-whisper，测试里用假的。
  - 主循环：读 → VAD → 切段 → 排队 → 识别 → 写 `text.jsonl`（一行一段，写完 flush）；每秒写 `worker.json` 心跳；按 `live_max_lag` 跳过；会话状态变成 `stopping` 后，处理完已经切好的段就退出（最多再等 20 秒）。
- 在 `live.py` 里：开始会话时启动识别进程（和录音进程一样监控）；识别进程挂掉时自动重启一次，再挂就只录音，页面提示“实时文字已停止，录音继续”。

### 步骤

| 步骤 | 内容 | 测试（先写） |
|---|---|---|
| 2.1 | `Segmenter` | 合成的语音概率序列：停顿 ≥0.5 秒切段、满 10 秒强制切（切在最近 3 秒里最安静的地方，不硬切）、<0.3 秒丢弃、开头结尾的静音 |
| 2.2 | `Reader` | 两个假 PCM 文件，偏移 300 毫秒、长度不同、边写边读（文件在增长）；混音限幅；只有一路 |
| 2.3 | 主循环、跳过规则、心跳、退出条件 | 假 Recognizer（每段返回“段 N”，可以设成很慢）：慢的时候会跳过、`skipped` 记录正确、确定的段不会再变、停止后在时限内退出 |
| 2.4 | 真实 Recognizer（mlx-whisper）+ silero VAD；学到的词条替换；initial_prompt | 本机集成测试（没有 mlx 时跳过）：用第 4.2 节的两个片段，按实时速度“放”进假 PCM 文件，检查出字延迟和错误率与第 4.2 节相近 |
| 2.5 | `live.py` 启动 / 监控 / 重启识别进程；接口 `segments`、`lag`、`skipped_seconds`、`worker` | 接口测试（假识别进程）；识别进程崩溃不影响录音进程和会话状态 |
| 2.6 | 页面文字区、跳过提示、自动滚动 / 回到最新、落后警告 | 无头浏览器：假识别进程不断产出段，页面按顺序显示、往上翻时不自动滚、出现“回到最新” |
| 2.7 | 开发用的“文件来源”：`voicenote live-sim <音频文件>`（命令行），把一个音频按实时速度写进会话的 PCM 文件，走完整的实时流程。只在命令行提供，网页不显示 | 用它跑 2.4 的验收 |

### 阶段 2 验收

自动：单元测试通过；变异验证 ≥3 处（建议：去掉跳过规则、去掉“识别进程崩溃只影响文字”、去掉 `textContent`）。

Mac 真机：
1. 用 `live-sim` 放 MSC One Token（中文）和 DE-Team Weekly（英德）各 10 分钟：记录出字延迟（从一段话结束到页面出现）的中位数和 90% 分位、跳过秒数、错误率（和校对稿比）、内存峰值。目标：中位数 ≤6 秒，空闲时不跳过。
2. Teams 视频通话时重复第 1 条的中文部分，记录同样的数字。
3. 主人用一次真实会议，评价文字是否“够用来跟会议”。
4. 实时文字和最终完整转写对照一遍，确认最终转写不受影响（时长、句数与直接上传同一录音转写的结果一致）。

## 15. 阶段 3：收尾

分支：`feat/realtime-p3-polish`。

| 步骤 | 内容 | 验收 |
|---|---|---|
| 3.1 | 设置页加第 8 节带 ★ 的项；改了立即生效（下次会话） | 接口测试 + 无头浏览器 |
| 3.2 | README 加一节“实时转录”：怎么用、需要哪些权限（终端的麦克风、屏幕与系统录音）、线上会议建议戴耳机、录音存在哪、结束后发生什么、不支持什么、BlackHole 备选怎么设 | 主人看过 |
| 3.3 | `docs/realtime-transcription-plan.md` 更新成“已实现”的说明，删掉过时的部分；把阶段 0–2 的验收记录链接进来 | — |
| 3.4 | 清理：删除 `tools/realtime/` 里不再需要的探测脚本（或注明用途）；确认没有遗留的调试代码 | 审查 |
| 3.5 | 全流程回归：一次线下、一次线上，从开始到转写稿出摘要 | 主人确认 |

## 16. 以后可以考虑（不在本次范围）

- 回声消除（用 macOS 的 Voice Processing，需要把麦克风也改成 Swift 小程序来录）。
- 两路分开识别，在实时文字里标“对方 / 我方”。
- 会中用声纹提示“可能是谁”（已决定第一版不要）。
- 时钟漂移修正。
