# VoiceNote

独立运行的录音转写应用，带网页界面（只在你自己的电脑上运行，浏览器访问 `127.0.0.1`）。

- **同步 iCloud 录音**：读取 Mac 上「语音备忘录」同步下来的录音，列出新的，由你勾选要转录哪几条
- **转写 + 区分说话人 + 声纹识别**：本地（Whisper + pyannote）或云端（AssemblyAI / Deepgram）
- **直接修改**：点说话人名字改人名（整个说话人，或只改某一句），点文字直接改；改一处，别处自动对
- **会学习**：每次修改都被记录，提炼成词条、术语、人名和声纹，用在之后的转写和摘要里
- **会议摘要**：生成 Markdown，含 Summary / Decisions / Action Items / Open Questions，版式参照 Notion 会议纪要；摘要语言可选中文或英文；每一条后面带圆圈数字 ①②，鼠标放上去显示对应的转写原话
- **教练**：只分析你自己（默认「周瑜」）的发言：先给总体评价和建议，再逐句从通顺连贯、用词准确、是否得体、语法、简洁结构几方面点评，并说明原因；点评用的语言跟着你说的话走

## 安装（macOS，推荐 Apple Silicon）

```bash
brew install ffmpeg python@3.12
cd vonicenote && ./install.sh
alias voicenote="$(pwd)/.venv/bin/voicenote"   # 建议写进 ~/.zshrc
voicenote doctor                                # 检查环境
voicenote                                       # 打开网页界面（等同 voicenote gui）
```

首次使用在界面右上角「设置」里填写（也可以直接编辑 `~/.voicenote/config.json`）：

| 配置 | 说明 |
|---|---|
| Hugging Face token | 本地转写和声纹识别必填。在 huggingface.co 创建 token，并在 `pyannote/speaker-diarization-community-1` 页面同意条款 |
| 大模型 API key | 会议摘要、教练必填。`llm_provider` 选 `anthropic`，或选 `openai`（OpenAI 兼容接口，配合 `llm_base_url` 可接 DeepSeek 等） |
| AssemblyAI / Deepgram key | 只在选云端转写时需要 |
| 我的名字 | 「教练」默认分析这个人的发言，默认是 `周瑜`。如果你的 `~/.voicenote/config.json` 是旧版生成的，请在「设置」里改成 `周瑜` |

环境变量 `ANTHROPIC_API_KEY`、`OPENAI_API_KEY`、`HF_TOKEN` 等也会被读取。配置文件权限自动设为 600。

**权限**：系统设置 → 隐私与安全性 → 完全磁盘访问权限 → 打开运行 voicenote 的「终端」，否则读不到语音备忘录文件夹。
**手表录音**：iPhone 里打开 iCloud 的「语音备忘录」，Mac 上登录同一个 Apple ID，并打开过语音备忘录 App 让它同步。

## 使用流程

1. 点 **同步 iCloud 新录音**：列出所有录音，上次同步之后出现的标「新」；没下载到本机的 iCloud 录音会请求下载。也可以点「上传音频文件」。
2. 勾选要转录的录音（可选：语言、说话人数），点 **转录所选**，侧栏显示进度。一次转一条，其余排队。
3. 转录完成后点开录音：
   - 点说话人名字 → 输入或选择名字。默认改这位说话人的全部发言（并存入声纹库）；也可选「只改这一句」。名字和本稿里另一位相同时会合并成一个人。
   - 点文字直接改，回车保存，Esc 取消。
   - 点录音上方的名字可以直接改录音名称（只改显示名，不动 iCloud 里的原文件）。
   - 点任意一句话，上方播放条跳到这句话的开头；在播放条上点击或拖动，下面的转录跟着跳到对应位置。▶ 只播放这一句。
4. 录音下方：**会议摘要** 和 **教练** 两个按钮。点击后转录校对窗口自动收起，整页留给结果；点「展开转录校对」可以回去。
   - 摘要旁的「摘要语言」只影响摘要。教练没有语言选项，旁边的「分析谁的发言」默认是你自己。
   - 圆圈数字：同一个数字永远指同一句话；一条结论有几条依据就列几个。点圆圈会播放那句原话。行动项后面不放时间戳。
   - 生成的 `.md` 可以复制或下载，文件末尾带「引用原文」清单。转写稿之后又改过，会提示「建议重新生成」。

## 多语言

录音可以是中文、英文、中英混合，偶尔夹德语。**自动识别**这件事分两层：

- 转写：语言选「自动识别」时，本地引擎（Whisper）按段识别语言，混说也能处理；选中文时会加简体中文提示，避免输出繁体。AssemblyAI 和 Deepgram 的自动识别只能判断整段录音的一种主要语言，**中英德混说请用本地引擎**。
- 摘要和教练：程序按文字统计中、英、德的比例交给大模型，模型逐句判断语言；人名、术语、引用保持原语言。

## 数据保存在哪里

| 位置 | 内容 |
|---|---|
| `~/VoiceNotes/transcripts/<录音>/` | `transcript.json`（含你的修改）、`.md`、`.txt`、`audio.m4a`（播放副本）、`summary.zh.md`、`coach.md` 等 |
| `~/VoiceNotes/learning/corrections.jsonl` | 每次修改一行，只追加：改前、改后、哪段录音、谁说的 |
| `~/VoiceNotes/learning/glossary.json` | 从修改里提炼的词条、术语、人名 |
| `~/VoiceNotes/voiceprints.sqlite` | 声纹库 |
| `~/VoiceNotes/uploads/` | 网页里上传的音频 |

## 它从你的修改里学什么

- **说话人**：改名时该说话人的声纹存入声纹库，下次同一个人自动识别；`voicenote calibrate` 根据已标记的数据调识别阈值。
- **文字**：比较改前改后，提炼「错误写法 → 正确写法」。同一处改动出现 2 次（`auto_apply_min_count`）后，自动用到新的转写稿，被改过的句子会标「已自动修正」。
  - 只改了一个词时，会连同相邻一个词一起记（`Cloud Code → Claude Code`），避免把普通词全局替换。
  - `the → a` 这类依赖上下文的改动不会学成词条。
  - 你把自动修正的结果又改回去，那条词条自动停用。
  - 所有词条在界面右上角「学习」里可以查看、关闭、删除，也可以手动添加。
- **术语和人名**：作为 `initial_prompt` 交给本地 Whisper；写进摘要和教练的提示词，让大模型拼写一致。云端引擎（AssemblyAI / Deepgram）目前只受词条替换影响，不接收术语提示。

## 命令行（可选）

```bash
voicenote                  # 打开网页界面
voicenote sync             # 同步并列出未转录的录音
voicenote sync --transcribe --limit 5
voicenote transcribe 会议.m4a -n 4
voicenote label / people / calibrate / reidentify / mine / export-audio / doctor
```

## 安全说明

界面只监听 `127.0.0.1`，并校验 Host 与自定义请求头，别的网页无法借你的浏览器改文件或调用你的 API key。API key 不会发送给浏览器。转写稿文字在界面里按纯文本显示。

## 已知限制

- 摘要和教练的质量取决于你选的大模型；转写稿很长时会分段处理再合并。
- 读取语音备忘录自带标题用的是其内部数据库（`CloudRecordings.db`）的结构，已用模拟数据验证；读不到时回退为文件名。
- `av` 需固定为 14.2.0（av 19 与 faster-whisper 1.2.1 不兼容，`install.sh` 已处理）。
- 单人使用，不做账号和多用户。
