# VoiceNote：Apple Watch 录音 → 转写 + 区分说话人 + 声纹识别

Apple Watch「语音备忘录」录音 → iCloud 同步到 Mac → 按需转写、区分说话人 → 用你标记过的声纹自动认出是谁。

- **3 种转写引擎，可随时切换**：`local`（本地 Whisper + pyannote，免费、录音不出电脑）/ `assemblyai` / `deepgram`
- **声纹识别始终在本地**：不论用哪个引擎，声纹都在你的 Mac 上提取和保存（`~/VoiceNotes/voiceprints.sqlite`）
- **越用越准**：每次标记或确认都会把这个人的声纹加入声纹库；`calibrate` 会根据你的标记自动调整识别阈值

## 1. 安装（macOS，推荐 Apple Silicon）

```bash
brew install ffmpeg python@3.12
cd voicenote && ./install.sh
alias voicenote="$(pwd)/.venv/bin/voicenote"   # 建议写进 ~/.zshrc
```

编辑 `~/.voicenote/config.json`：

| 配置项 | 说明 |
|---|---|
| `hf_token` | **必填**（本地模式和声纹都要用）。在 huggingface.co 注册 → Settings → Access Tokens；然后打开 `pyannote/speaker-diarization-community-1` 页面点击同意条款 |
| `assemblyai_api_key` / `deepgram_api_key` | 用云端时填写，二选一或都填 |
| `backend` | 默认引擎：`local` / `assemblyai` / `deepgram` |
| `language` | `auto`（自动识别，中英混说也能处理）/ `en` / `zh` |

检查环境：`voicenote doctor`

**权限**：系统设置 → 隐私与安全性 → 完全磁盘访问权限 → 打开「终端」（否则读不到语音备忘录）。
**手表端**：iPhone 设置 → Apple ID → iCloud → 打开「语音备忘录」；Mac 上也登录同一 Apple ID。

## 2. 日常使用

```bash
voicenote sync                       # 处理语音备忘录里的新录音，处理完即退出（不常驻）
voicenote sync -b assemblyai         # 用云端引擎
voicenote mine                       # 只看我的发言
voicenote export-audio               # 导出我的发言音频片段
voicenote pronounce                  # 发音评测（预留接口，默认未启用）
voicenote mcp                        # 作为 MCP 服务运行，供 DeepSeek Harness 调用

voicenote transcribe 会议.m4a -n 4 --label     # 手动转写一个文件；-n 告诉它有 4 人，更准
voicenote transcribe a.m4a -b deepgram -l en
```

结果在 `~/VoiceNotes/transcripts/<日期_文件名>/`：`transcript.md`（带说话人和时间戳）、`transcript.txt`、`transcript.json`。

## 3. 标记说话人与声纹训练

```bash
voicenote label            # 交互式标记最近一次录音
```

每个说话人会显示几句话，然后：
- 输入姓名 → 标记（存入声纹库）；标错了，再输一次正确的名字就行（错误的声纹会被移除）
- 直接回车 → 确认自动识别的结果（也会加强声纹库）
- `p` → 播放这个人的一段原声，用来辨认是谁
- `-` → 跳过

```bash
voicenote label last S2 "Priya"      # 非交互方式
voicenote people                     # 查看声纹库
voicenote people rename Klaus "Klaus Weber"
voicenote people merge "Mehmet Y" Mehmet
voicenote calibrate                  # 根据所有标记自动调整阈值（建议标记 5～10 段录音后运行）
voicenote reidentify --all           # 用最新的声纹库重新识别旧录音（不会改动你已确认的）
```

### 识别原理
1. 转写引擎先把录音分成 S1、S2… 这些「匿名说话人」
2. 本地声纹模型（WeSpeaker ResNet34）给每个说话人的多段语音各算一个 256 维的声纹向量
3. 把这些向量和声纹库里每个人的声纹比较相似度，超过阈值就自动标上名字（一个人只会匹配一个说话人）
4. 你每标记一次，这个人在不同场合、不同状态下的声纹就多一份 → 匹配更稳
5. `calibrate` 会对每段已标记的录音做「留一验证」（拿掉这段录音，用其余声纹去识别它），统计同一人和不同人的得分分布，选出最佳阈值

### 提高准确率的小技巧
- 手表尽量放在桌子中央，离每个人的距离差不多
- 已知人数时加 `-n 人数`
- 每个人至少在 2～3 段不同录音里标记过，效果会明显变好
- 多人同时说话的部分，任何系统都容易出错

## 4. 引擎怎么选

| 场景 | 推荐 |
|---|---|
| 英语会议（英、德、土、印口音） | `assemblyai` 或 `deepgram`；本地 `local` 也可以 |
| 中文 | `assemblyai` 或 `local`（`-l zh`） |
| 中英混说 | `local`（`-l auto`，逐段识别语言）或 `assemblyai` |
| 敏感内容 | `local` |

本地模式默认用 `large-v3-turbo`，在 M 系列芯片上速度和准确率比较均衡；要更准可以把 `whisper_model` 改成 `large-v3`（会更慢）。


完整的安装、配置、调试和 DeepSeek Harness 接入步骤见《VoiceNote + DeepSeek Harness 保姆级实施手册》。

---

## 本地 GUI（附加组件）

`gui_server.py` 是一个**零依赖**（仅 Python 标准库）的本地浏览界面：

```bash
python3 gui_server.py [端口]   # 默认 8778，自动打开浏览器
```

功能：录音库列表（按时间倒序、全文搜索）· 说话人着色 · 发言密度时间条 · 逐句播放音频片段（speakers/*.wav）· insights（summary / my_points / coaching / review）弹层查看。
只读浏览 `~/VoiceNotes/`，仅监听 127.0.0.1。

## 已知兼容性问题（2026-11-30 实测）

**PyAV 19 与 faster-whisper 1.2.1 不兼容**：av 19 移除了 `metadata_errors` 参数，导致转写报错
`TypeError: open() got an unexpected keyword argument 'metadata_errors'`。
修复：在 venv 里固定 `pip install "av==14.2.0"`（install.sh 已加入该约束）。

## 代码审查修复（2026-11-30）

依据 glm-5.4 代码审查报告修复，全部经回归测试（`ALL TESTS PASSED (part 2)`）与针对性实证验证：

- **P0-1** `people rename X X` 自合并不再级联清空声纹（`rename`/`merge` 加同参防呆 + CLI 提示）
- **P0-2** `sync.py` 环境错误改抛 `SyncError`（RuntimeError 子类），MCP 层捕获返回错误字典，不再穿透 `SystemExit` 杀死 MCP 服务进程；CLI 层统一转友好提示
- **P0-3 + P1-1** GUI `do_GET` 整体兜底 try/except（返回 500 而非无响应断连）；`/insight` 严格 `is_file()` + 字符白名单；`clip?i=` 负数/非数字校验
- **P1-2** sync 状态改为真实的 size 变更检测（iCloud 占位文件替换成正式文件后能重新处理）
- **P1-3** 说话人识别改匈牙利最优分配（`scipy.optimize.linear_sum_assignment`），修复贪心漏配；scipy 不可用时回退贪心
- **P1-4** `people` 子命令参数校验，`rename X X` 直接提示无需操作
- **P1-5** 姓名统一 sanitize（`sanitize_name`）后才入路径/入库，堵住 MCP `label_speaker` 的路径注入面
- **P2-1** pyannote 管道与 Whisper 模型同进程缓存，批处理不再重复加载数十秒
- **P2-2** AssemblyAI 轮询加总超时（默认 30 分钟，可配 `assemblyai_max_wait`）
- **P2-3** MCP `last` 按 transcript.json mtime 排序（与 CLI 一致）；注明 mcp 2.x import 分支为实测路径
- **P2-6** GUI 读取 config 的 `output_dir`（不再硬编码）；Host 头校验防 DNS rebinding
- **P2-7** embedder 按 `(embedding_model, device)` 键控缓存，热改配置立即生效
- pyproject 增加 `scipy` 依赖、`mcp` 上限约束（`<3`）

未处理（低优先级）：P2-4 GUI 全量索引（当前库小）、P2-5 out_dir 复用、P3 各项。
