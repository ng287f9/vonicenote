# VoiceNote + DeepSeek Harness 保姆级实施手册

> 版本：v1.0（2026-11-29）　适用：macOS 13+ / Apple Silicon、Apple Watch、DeepSeek Harness（DSH）
> 执行：DSH 子代理 **DeepSeek V4.1 Flash**（执行 / 编写）　审查：**hy4**（逐阶段验收）

---

## 目录

0. 总览：要做成什么样
1. 准备清单
2. Apple Watch 与 iCloud 设置
3. 安装 VoiceNote
4. 配置 VoiceNote（逐项说明）
5. 首次运行与调试
6. 声纹标记与校准（越用越准）
7. 接入 DeepSeek Harness（MCP）
8. DSH 子代理设置（DeepSeek V4.1 Flash 执行 + hy4 审查）
9. 发音 / 口音评测接口（预留）
10. 日常使用流程（SOP）
11. 故障排查大全
12. 隐私与合规
13. 附录：命令速查、MCP 工具表、目录结构、验收清单

---

## 0. 总览：要做成什么样

### 0.1 最终效果

1. 开会时用 Apple Watch「语音备忘录」录音。
2. 录音通过 iCloud 自动同步到 Mac。
3. 在 DSH 里说一句「处理新录音」，DSH 会：
   - 调用 VoiceNote 转写，区分说话人，并按声纹认出是谁；
   - 让子代理整理会议摘要、行动项、你的发言要点；
   - 把你的观点积累进「观点库」；
   - 对你的英语和中文表达给出改进建议；
   - 由 hy4 审查以上输出，确认后保存。

### 0.2 架构

```text
Apple Watch 语音备忘录
        │  iCloud 同步
        ▼
Mac：~/Library/Group Containers/group.com.apple.VoiceMemos.shared/Recordings
        │
        ▼  （按需调用，不常驻）
VoiceNote（Python）
  ├─ 转写引擎：local（Whisper + pyannote）/ AssemblyAI / Deepgram
  ├─ 声纹库（本地 SQLite）：标记 → 记住 → 自动识别
  ├─ 发音评测接口（预留，默认关闭）
  └─ MCP 服务（stdio）：由 DSH 启动和关闭
        │
        ▼
DeepSeek Harness
  ├─ 主代理：调度流程
  ├─ 子代理（DeepSeek V4.1 Flash）：会议整理 / 我的发言 / 观点库 / 语言教练
  └─ 审查子代理（hy4）：逐项验收
        │
        ▼
~/VoiceNotes/insights/  （摘要、行动项、观点库、语言复盘）
```

### 0.3 关于「不常驻」

- VoiceNote **没有后台进程**，不监听文件夹，也不开机启动。
- 处理录音有两种方式：
  - 在终端运行 `voicenote sync`，处理完新录音就退出；
  - 由 DSH 通过 MCP 调用。MCP 服务是 DSH 启动的子进程，DSH 关闭它就退出。没有调用时它只是空闲等待，转写模型只在真正转写时才加载。

### 0.4 时间预估

| 阶段 | 预计时间 |
|---|---|
| 1–4 准备、安装、配置 | 45–90 分钟（主要是下载模型和依赖） |
| 5–6 首次运行、调试、标记 | 30–60 分钟 |
| 7–8 接入 DSH、设置子代理 | 30–60 分钟 |
| 合计 | 约半天 |

---

## 1. 准备清单

### 1.1 硬件和系统

- [ ] Mac：Apple Silicon（M1 或更新），macOS 13 或更新，可用磁盘空间 ≥ 15 GB（模型约 5 GB）
- [ ] Apple Watch，与 iPhone 配对，并和 Mac 登录**同一个 Apple ID**

### 1.2 账号和密钥

| 账号 | 是否必需 | 用途 | 获取方式 |
|---|---|---|---|
| Hugging Face | **必需** | 下载说话人分离模型和声纹模型 | huggingface.co 注册 → Settings → Access Tokens → New token（类型选 Read） |
| AssemblyAI | 可选 | 云端转写 | assemblyai.com 注册 → Dashboard → API Key |
| Deepgram | 可选 | 云端转写 | deepgram.com 注册 → Console → API Keys |
| DeepSeek API / DSH | 必需 | DSH 和 DeepSeek V4.1 Flash | 按 DSH 官方说明 |
| hy4 | 必需 | 审查子代理 | 按你现有的 hy4 接入方式 |

> 建议先只用 `local` 引擎，跑通后再加云端 key。

### 1.3 安装基础软件

打开「终端」（启动台 → 其他 → 终端），逐行执行：

```bash
# 1. 安装 Homebrew（已安装可跳过）
/bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"

# 2. 安装 ffmpeg、Python 3.12、Node.js
brew install ffmpeg python@3.12 node

# 3. 检查版本
ffmpeg -version | head -1
python3.12 --version
node --version
```

**✅ 验收**：三条命令都能输出版本号。

---

## 2. Apple Watch 与 iCloud 设置

### 2.1 打开语音备忘录同步

1. iPhone：**设置 → [你的名字] → iCloud → 显示全部 → 语音备忘录 → 打开**
2. Mac：**系统设置 → [你的名字] → iCloud → 显示全部 → 语音备忘录 → 打开**
3. Mac 上打开一次「语音备忘录」App，让它初始化同步文件夹。

### 2.2 测试同步

1. 在 Apple Watch 上打开「语音备忘录」，录 20 秒，最好两个人对话。
2. 等 1–3 分钟，确认 Mac 的「语音备忘录」App 里出现这条录音。

### 2.3 给终端「完全磁盘访问权限」

语音备忘录的文件夹受 macOS 保护，必须授权：

1. **系统设置 → 隐私与安全性 → 完全磁盘访问权限**
2. 点 **+**，添加 **应用程序 → 实用工具 → 终端**（用 iTerm 就添加 iTerm）
3. 第 7 步装好 DSH 后，**同样把 DeepSeek Harness 加进来**
4. 完全退出终端（⌘Q）后重新打开

### 2.4 确认能读到录音

```bash
ls ~/Library/Group\ Containers/group.com.apple.VoiceMemos.shared/Recordings | head
```

**✅ 验收**：能看到 `.m4a`（或 `.qta`）文件。如果提示 `Operation not permitted`，回到 2.3。

---

## 3. 安装 VoiceNote

### 3.1 放置文件

```bash
mkdir -p ~/Apps
cd ~/Apps
unzip ~/Downloads/voicenote.zip
cd voicenote
ls
# 应看到：README.md  config.example.json  install.sh  pyproject.toml  tests  voicenote
```

### 3.2 运行安装脚本

```bash
chmod +x install.sh
./install.sh
```

安装脚本会：
- 在 `~/Apps/voicenote/.venv` 创建独立的 Python 环境，不影响系统；
- 安装 faster-whisper、pyannote.audio、torch、mcp 等依赖（约 5–15 分钟）；
- 生成配置文件 `~/.voicenote/config.json`。

### 3.3 设置命令别名

```bash
echo 'alias voicenote="$HOME/Apps/voicenote/.venv/bin/voicenote"' >> ~/.zshrc
source ~/.zshrc
voicenote --help
```

**✅ 验收**：`voicenote --help` 能列出 `transcribe / sync / label / mine / export-audio / pronounce / reidentify / people / calibrate / mcp / doctor`。

### 3.4 运行离线自检（可选，推荐）

```bash
cd ~/Apps/voicenote
.venv/bin/python tests/test_core.py
```

这个测试不下载模型，用模拟数据验证完整流程：标记 → 声纹库 → 自动识别 → 纠正 → 校准 → 同步 → 提取我的发言 → 导出音频 → 发音接口 → MCP。

**✅ 验收**：最后输出 `ALL TESTS PASSED (part 2)`。

---

## 4. 配置 VoiceNote（逐项说明）

### 4.1 打开配置文件

```bash
open -e ~/.voicenote/config.json
```

### 4.2 字段说明

| 字段 | 默认值 | 说明 |
|---|---|---|
| `backend` | `local` | 默认转写引擎：`local` / `assemblyai` / `deepgram` |
| `language` | `auto` | `auto`（自动识别，中英混说也能处理）/ `en` / `zh`；Deepgram 还支持 `multi`（英语和欧洲语言混说） |
| `assemblyai_api_key` | 空 | AssemblyAI 密钥 |
| `deepgram_api_key` | 空 | Deepgram 密钥 |
| `hf_token` | 空 | **必填**，Hugging Face token（`hf_` 开头） |
| `whisper_model` | `large-v3-turbo` | 本地转写模型。追求速度用 `large-v3-turbo`，追求准确率用 `large-v3`，测试用 `small` |
| `whisper_compute_type` | `int8` | Mac 上保持 `int8` |
| `diarization_model` | `pyannote/speaker-diarization-community-1` | 本地说话人分离模型 |
| `embedding_model` | `pyannote/wespeaker-voxceleb-resnet34-LM` | 声纹模型。**改了以后旧的声纹库会失效** |
| `device` | `cpu` | `cpu` 最稳；可以试 `mps`（Apple GPU），报错就改回 `cpu` |
| `deepgram_model` | `nova-3` | Deepgram 模型 |
| `deepgram_zh_model` | `nova-2` | Deepgram 处理中文时用的模型 |
| `assemblyai_speech_model` | 空 | 留空用 AssemblyAI 默认模型 |
| `match_threshold` | `0.55` | 声纹匹配阈值的初始值；运行 `calibrate` 后会被自动算出的值覆盖 |
| `output_dir` | `~/VoiceNotes/transcripts` | 转写结果目录 |
| `db_path` | `~/VoiceNotes/voiceprints.sqlite` | 声纹库 |
| `watch_dir` | 空 | 留空自动找语音备忘录文件夹 |
| `self_name` | `Glenn` | **你在声纹库里的名字**，「我的发言」功能靠它 |
| `pronunciation_provider` | `none` | 发音评测接口，见第 9 章 |
| `pronunciation` | `{}` | 发音评测服务的参数 |

> 密钥也可以用环境变量提供，环境变量优先：`ASSEMBLYAI_API_KEY`、`DEEPGRAM_API_KEY`、`HF_TOKEN`。

### 4.3 Hugging Face 授权（最容易出错的一步）

1. 登录 huggingface.co
2. 打开 `https://huggingface.co/pyannote/speaker-diarization-community-1`，填写信息并点 **Agree / Access repository**
3. 打开 `https://huggingface.co/pyannote/wespeaker-voxceleb-resnet34-LM`，如果页面要求同意条款，同样同意
4. 如果你把 `diarization_model` 改成了 `pyannote/speaker-diarization-3.1`，还要同意 `pyannote/speaker-diarization-3.1` 和 `pyannote/segmentation-3.0` 的条款
5. 把 token 填进 `hf_token`

### 4.4 推荐配置方案

**方案 A：完全本地（最注重隐私）**
```json
{ "backend": "local", "language": "auto", "hf_token": "hf_xxx", "whisper_model": "large-v3-turbo", "self_name": "Glenn" }
```

**方案 B：英语会议用云端（最快、最准）**
```json
{ "backend": "assemblyai", "language": "en", "assemblyai_api_key": "xxx", "hf_token": "hf_xxx", "self_name": "Glenn" }
```

**方案 C：本地为主，偶尔用云端**：默认 `local`，需要时在命令或 DSH 里临时指定 `-b assemblyai`。

> 注意：即使用云端转写，`hf_token` 也要填，因为声纹始终在本地提取。

### 4.5 检查配置

```bash
voicenote doctor
```

预期输出（示例）：
```text
配置文件：/Users/glenn/.voicenote/config.json ✅
ffmpeg：✅
faster_whisper：✅
pyannote.audio：✅
torch：✅
HF token：✅   AssemblyAI key：✅   Deepgram key：❌
语音备忘录文件夹：/Users/glenn/Library/Group Containers/... ✅
默认后端：local   语言：auto   我的名字：Glenn
...
mcp：✅

DSH 配置 MCP 时使用的命令：
  /Users/glenn/Apps/voicenote/.venv/bin/python -m voicenote.mcp_server
```

**✅ 验收**：除了你不用的云端 key，其余都是 ✅。**把最后一行命令复制下来，第 7 章要用。**

---

## 5. 首次运行与调试

### 5.1 用一条测试录音跑通

先在 Finder 里把 2.2 录的测试音频复制到桌面，比如 `~/Desktop/test.m4a`。

```bash
voicenote transcribe ~/Desktop/test.m4a -n 2
```

- `-n 2` 表示有 2 个人说话，能明显提高区分准确率。
- **第一次运行会下载模型**：Whisper 约 1.6 GB，pyannote 约几百 MB。网络慢的话要等一会。

预期输出：
```text
▶ test.m4a  [local]
  · 本地转写（large-v3-turbo）…
  · 本地说话人分离（pyannote）…
  · 提取声纹…
✔ 完成：/Users/glenn/VoiceNotes/transcripts/2026-11-29_1530_test_a1b2c3
  说话人 2 位；自动识别：无
```

查看结果：
```bash
open ~/VoiceNotes/transcripts/*test*/transcript.md
```

### 5.2 对比各个引擎（有 key 时）

```bash
voicenote transcribe ~/Desktop/test.m4a -n 2 -b assemblyai
voicenote transcribe ~/Desktop/test.m4a -n 2 -b deepgram -l en
```

> 同一个文件对应同一个输出目录，后一次会覆盖前一次。想保留对比结果，先把前一次的 `transcript.md` 另存一份。

**建议用你的真实会议录音测试**：包含英式、德国、土耳其、印度口音的英语，再加一段中文。对比准确率后决定默认引擎。

### 5.3 处理语音备忘录里的新录音

```bash
voicenote sync --dry-run          # 只列出待处理的录音，不处理
voicenote sync                    # 处理所有新录音，完成后退出
voicenote sync --limit 1          # 只处理 1 条（调试用）
voicenote sync --label            # 处理完立即标记说话人
```

**首次运行 `sync` 的规则**：已有的旧录音会全部标记为「已处理」，以后只处理新录音。如果想处理旧录音：
```bash
rm ~/.voicenote/processed.json
voicenote sync --include-existing --limit 3
```

> 刚同步过来、60 秒内还在变化的文件会被跳过（显示「仍在同步」），稍后再运行即可。

### 5.4 调试技巧

| 想做的事 | 方法 |
|---|---|
| 检查整体环境 | `voicenote doctor` |
| 重新处理某条录音 | `voicenote transcribe <文件路径>`（直接指定文件，不受 processed.json 影响） |
| 让 sync 重新处理某条 | 编辑 `~/.voicenote/processed.json`，删掉那一行 |
| 加快调试 | 临时把 `whisper_model` 改成 `small`，或者用云端引擎 |
| 查看完整结构化结果 | `open ~/VoiceNotes/transcripts/<目录>/transcript.json` |
| 查看完整报错 | 直接在终端运行，Python 会打印完整的错误堆栈 |
| 声纹库出问题，想从头来 | `mv ~/VoiceNotes/voiceprints.sqlite ~/VoiceNotes/voiceprints.bak`（先备份，不要直接删） |
| 测试 MCP 服务能否启动 | `~/Apps/voicenote/.venv/bin/python -m voicenote.mcp_server`，没有报错、一直等待输入就说明正常，按 Ctrl+C 退出 |
| 代码改动后回归测试 | `.venv/bin/python tests/test_core.py` |

---

## 6. 声纹标记与校准（越用越准）

### 6.1 原理（一分钟版）

1. 转写引擎先把录音分成 S1、S2… 这些「匿名说话人」。
2. VoiceNote 给每个说话人的多段语音各算一个声纹向量。
3. 声纹和库里每个人比较相似度，超过阈值就自动标上名字；一个人只匹配一个说话人。
4. **你每标记一次，就多一份这个人的声纹** → 以后识别更准。
5. `calibrate` 用你的全部标记做验证，自动算出最佳阈值。

### 6.2 交互式标记

```bash
voicenote label                   # 标记最近一次录音
voicenote label <目录名的一部分>   # 标记指定录音
```

界面示例：
```text
=== 标记说话人：2026-11-29_1530_test_a1b2c3
声纹库已有：Glenn、Priya
操作：输入姓名=标记/纠正 · 回车=确认自动结果(或跳过) · p=播放片段 · -=跳过 · q=保存并退出

[S1] Glenn（自动识别，相似度 0.78），共发言 95 秒
    [00:01:12] I think we should push the release to next week...
  >                      ← 直接回车：确认（声纹库加强）
[S2] 说话人 2（未识别（可能是 Mehmet，0.41）），共发言 60 秒
    [00:00:05] The supplier confirmed the delivery date...
  > p                    ← 播放这个人的原声
  > Mehmet               ← 输入姓名：标记并存入声纹库
```

**命名规则（重要）**：同一个人**永远用同一个写法**，比如统一用 `Priya`，不要有时写 `Priya S.`。写错了可以合并：
```bash
voicenote people                          # 查看
voicenote people merge "Priya S." Priya   # 合并
voicenote people rename Klaus "Klaus Weber"
voicenote people delete 测试人员
```

**纠正识别错误**：直接给那个说话人输入正确的名字。错误的声纹会被移除，再写入正确的人名下。

**非交互方式**（也是 DSH 调用的方式）：
```bash
voicenote label last S2 Priya
```

### 6.3 首先标记你自己

`self_name` 依赖声纹库里有你。**前 3 段录音务必把你自己标记为 `Glenn`**（和 `self_name` 完全一致）。

### 6.4 校准阈值

标记 5–10 段录音后：
```bash
voicenote calibrate --dry-run     # 先看建议
voicenote calibrate               # 保存
voicenote reidentify --all        # 用新阈值重新识别旧录音（不会改动已确认的）
```

示例输出：
```text
同一人得分：24 次，平均 0.712，最低 0.583
不同人得分：96 次，平均 0.121，最高 0.402
建议阈值：0.49（平衡准确率 100.0%）
```

**怎么看**：「同一人最低分」要明显高于「不同人最高分」。如果两者重叠：
- 某个人的标记可能有错 → 检查后重新标记；
- 有人只在一段录音里出现过 → 多积累几段；
- 录音质量差（距离远、噪音大）→ 把手表放在桌子中间。

### 6.5 提高准确率的要点

1. 手表放在桌子中间，离每个人的距离差不多。
2. 已知人数时加 `-n`（DSH 里调用 `transcribe_file` 时传 `speakers`）。
3. 每个人至少在 2–3 段**不同**录音里标记过。
4. 多人同时说话的部分，任何系统都容易出错。
5. 每月运行一次 `calibrate`。

**✅ 第 5–6 章验收**：
- [ ] 至少一条真实会议录音转写成功，说话人数量正确
- [ ] 你自己被标记为 `Glenn`，并在第二段录音中**被自动识别**
- [ ] `voicenote mine` 能只列出你的发言

---

## 7. 接入 DeepSeek Harness（MCP）

### 7.1 安装 DSH

二选一：
- **桌面版**：在 DeepSeek 官网下载 macOS 版（Apple Silicon），拖进「应用程序」。
- **Web 版**：`npx @deepseek-ai/dsh web`，默认打开 `http://127.0.0.1:3080`。

装好后，**按 2.3 把 DeepSeek Harness 加入「完全磁盘访问权限」**（Web 版要授权给运行 npx 的终端）。

> DSH 目前是开发者预览版，界面和配置格式可能会变。下面的步骤以写手册时的版本为准；如有出入，以 DSH 官方文档为准。

### 7.2 添加 VoiceNote MCP 服务

**方法一：图形界面（推荐）**

1. DSH → **插件管理 → 连接器 → 添加自定义 MCP 服务器**
2. 填写：
   - 名称（serverName）：`voicenote`
   - 传输方式：`stdio`
   - 命令：`/Users/<你的用户名>/Apps/voicenote/.venv/bin/python`（用 `voicenote doctor` 最后一行显示的路径）
   - 参数：`-m voicenote.mcp_server`
   - 超时：**1800000 毫秒（30 分钟）**，如果界面有这一项
3. 点 **测试**，应显示 9 个工具。

**方法二：配置文件**

编辑 `~/.dsh/profiles/web/cordis.patch.yml`（桌面版的 profile 名称可能不同），加入：

```yaml
- insert:
  - id: mcp-voicenote
    name: '@deepseek-ai/dsh-mcp-client'
    config:
      serverName: voicenote
      transport: stdio
      command: /Users/<你的用户名>/Apps/voicenote/.venv/bin/python
      args: ['-m', 'voicenote.mcp_server']
      toolCallTimeoutMs: 1800000
      failOnStartupError: true
```

保存后重启 DSH。

> ⚠️ **超时一定要调大**。DSH 单次工具调用默认 60 秒超时，转写一小时录音要几分钟（本地模式更久）。不调大的话，`sync_new_recordings` 会超时失败。
> `failOnStartupError: true` 让启动失败时直接报错，方便调试；稳定后可以改回 `false`。

### 7.3 验证

在 DSH 新会话里输入：

```text
列出 voicenote 的所有工具，然后调用 list_transcripts 显示最近 5 条转写稿。
```

**✅ 验收**：
- [ ] 能看到 `mcp__voicenote__` 开头的 9 个工具：`sync_new_recordings`、`transcribe_file`、`list_transcripts`、`get_transcript`、`get_my_speech`、`label_speaker`、`list_people`、`export_speaker_audio`、`assess_pronunciation`
- [ ] `list_transcripts` 返回你在第 5 章生成的转写稿

### 7.4 MCP 常见问题

| 现象 | 处理 |
|---|---|
| 完全看不到工具 | 命令路径写错了，或者没有用 `.venv` 里的 python；在终端运行同样的命令测试 |
| `sync_new_recordings` 提示没有权限 | DSH 没有「完全磁盘访问权限」，见 2.3 |
| 调用超时 | 调大 `toolCallTimeoutMs`；或者先在终端运行 `voicenote sync`，DSH 只负责读取结果 |
| 改了 config.json 之后 | 不用重启，每次调用都会重新读取配置 |
| 改了 VoiceNote 代码之后 | 重启 DSH，或者在连接器里重新连接 |

---

## 8. DSH 子代理设置（DeepSeek V4.1 Flash 执行 + hy4 审查）

### 8.1 分工

| 子代理 | 模型 | 职责 | 输入（MCP 工具） | 输出文件 |
|---|---|---|---|---|
| 会议整理 `meeting-summarizer` | DeepSeek V4.1 Flash | 摘要、决定事项、行动项 | `get_transcript` | `summary.md` |
| 我的发言 `my-speech` | DeepSeek V4.1 Flash | 把 Glenn 的发言整理成要点 | `get_my_speech` | `my_points.md` |
| 观点库 `viewpoints` | DeepSeek V4.1 Flash | 提取观点，更新长期观点库 | `get_my_speech` + `viewpoints.md` | `viewpoints.md`（累积） |
| 语言教练 `language-coach` | DeepSeek V4.1 Flash | 英语和中文用词、语法、地道表达；有发音数据时一起分析 | `get_my_speech`、`assess_pronunciation` | `coaching.md` + `language_log.md`（累积） |
| 审查 `reviewer` | **hy4** | 对照原文逐项核查，退回或通过 | 以上全部 + `get_transcript` | `review.md` |

输出目录：`~/VoiceNotes/insights/<transcript_id>/`；累积文件放在 `~/VoiceNotes/insights/` 根目录。

### 8.2 模型配置

1. 在 DSH 的模型设置里添加 **DeepSeek V4.1 Flash** 和 **hy4**（按你现有的接入方式）。
2. 主代理用 DeepSeek V4.1 Flash。
3. 创建子代理时指定模型；审查子代理指定 hy4。
4. 用 `toolFilter` 限制工具：整理类子代理只开放 voicenote 的只读工具和文件写入；**只有主代理可以调用 `label_speaker`**。

> 子代理默认看不到主会话的历史。派发任务时必须带上 `transcript_id` 和完整要求，下面的提示词都已经写好了。

### 8.3 子代理提示词（直接复制）

#### ① 会议整理 `meeting-summarizer`

```text
你是会议整理助手。用 mcp__voicenote__get_transcript 读取 transcript_id={ID} 的完整转写稿（markdown）。
输出语言：会议主要用英语就写英文，否则写中文；专有名词保留原文。
请输出到 ~/VoiceNotes/insights/{ID}/summary.md，格式：

# {标题} 会议纪要
- 日期 / 时长 / 参会人（用转写稿里的名字；"说话人 N" 表示未识别）
## 一句话总结
## 讨论要点（按议题分组，每条注明主要发言人）
## 决定事项
## 行动项
| 负责人 | 事项 | 截止时间 | 依据（时间戳） |
## 未决问题 / 风险

要求：
1. 只写转写稿里有依据的内容，每个决定和行动项都要附时间戳；
2. 截止时间没说就写"未明确"，不要猜；
3. 转写稿明显识别错的词，按上下文推断，并标注（疑似：xxx）。
```

#### ② 我的发言 `my-speech`

```text
你是 Glenn 的发言整理助手。用 mcp__voicenote__get_my_speech 读取 transcript_id={ID}（name 留空即为 Glenn）。
如果返回的 note 提示还没标记，就停下来报告，不要猜哪个说话人是 Glenn。
输出到 ~/VoiceNotes/insights/{ID}/my_points.md：

# Glenn 的发言要点
## 核心观点（3–7 条，每条一句话，附时间戳）
## 我做出的承诺 / 认领的任务
## 我提出的问题
## 可以表达得更有力的地方（简短，详细建议交给语言教练）

要求：用 Glenn 的口吻和立场，不要添加他没说过的观点。
```

#### ③ 观点库 `viewpoints`

```text
你负责维护 Glenn 的长期观点库 ~/VoiceNotes/insights/viewpoints.md。
1. 读取现有的 viewpoints.md（不存在就新建）；
2. 用 mcp__voicenote__get_my_speech 读取 transcript_id={ID}；
3. 提取 Glenn 表达的观点、立场、判断原则、偏好，按主题归类（例如：项目管理 / 技术选型 / 团队协作 / 客户 / 行业判断）；
4. 合并进观点库：
   - 新观点 → 加到对应主题下，格式：- 观点内容（来源：{ID} 时间戳，日期）
   - 已有观点被再次表达 → 在原条目后追加来源，不要重复
   - 与旧观点矛盾 → 两条都保留，并标注 ⚠️观点变化，写明前后差异
5. 文件开头维护一段不超过 200 字的「Glenn 的思考方式概要」，随观点积累更新。

要求：只记录 Glenn 本人的观点，不要记录别人的，也不要推测。
```

#### ④ 语言教练 `language-coach`

```text
你是 Glenn 的英语和中文表达教练。Glenn 的工作语言以英语为主，同事有英国、德国、土耳其、印度背景；也有中文场景。
1. 用 mcp__voicenote__get_my_speech 读取 transcript_id={ID}（含上下文）；
2. 调用 mcp__voicenote__assess_pronunciation；如果 enabled=false，就跳过发音部分，并注明"发音评测未启用"；
3. 输出到 ~/VoiceNotes/insights/{ID}/coaching.md：

# 表达复盘
## 总评（3 句话以内：优点 + 最需要改进的 1–2 点）
## 用词和语法（最多 10 条）
| 原句（时间戳） | 问题 | 建议说法 | 说明 |
## 更地道 / 更专业的表达（商务场景，英式和美式都能接受的说法）
## 中文表达（有中文发言时：口语化、啰嗦、逻辑连接词等）
## 发音（仅在评测启用时：最常读错的词、各项分数、练习建议）
## 本次练习：3 个句型，每个配 2 个例句

4. 把本次的主要问题追加到 ~/VoiceNotes/insights/language_log.md（格式：日期 | 类别 | 问题 | 建议），用于每周复盘。

注意：
- 转写稿是机器识别的，有些"错误"可能是识别错误而不是 Glenn 说错。拿不准的标注"可能是识别误差"；
- 只根据文字稿，不要评价口音；口音和发音只根据发音评测数据评价；
- 建议要具体、可以直接照着用，不要泛泛而谈。
```

#### ⑤ 审查 `reviewer`（hy4）

```text
你是审查员。逐项审查 ~/VoiceNotes/insights/{ID}/ 下的 summary.md、my_points.md、coaching.md，以及 viewpoints.md 本次新增的内容。
用 mcp__voicenote__get_transcript 读取原文核对。检查：
1. 事实：每个要点、决定、行动项在原文里都有依据，时间戳对得上；
2. 归属：发言人没有张冠李戴；Glenn 的观点确实是 Glenn 说的；
3. 遗漏：原文里明确的行动项、决定有没有漏掉；
4. 语言建议：建议本身正确、地道；没有把识别误差当成 Glenn 的错误；
5. 观点库：没有重复、没有臆测、矛盾已标注。

输出 ~/VoiceNotes/insights/{ID}/review.md：
- 结论：通过 / 需修改
- 问题清单：| 文件 | 位置 | 问题 | 修改建议 | 严重程度（高/中/低） |
有"高"级别问题就判为"需修改"。
```

### 8.4 主入口流程（保存为 DSH 的 Skill 或工作流）

把下面这段保存为 Skill，名称「处理新录音」：

```text
按以下步骤处理新录音：
1. 调用 mcp__voicenote__sync_new_recordings（limit=5）。如果 still_syncing 不为空，告诉我稍后再处理这些。
2. 对每条处理过的录音调用 list_transcripts，检查 unconfirmed_speakers：
   - 每个未确认的说话人，给我看他的 2–3 句发言，问我是谁；
   - 我回答后调用 label_speaker；我说"跳过"就跳过；
   - 自动识别的结果也列出来让我确认（确认也要调用 label_speaker，用来加强声纹库）。
3. 标记完成后，并行启动 4 个子代理（DeepSeek V4.1 Flash）：meeting-summarizer、my-speech、viewpoints、language-coach，每个都传入 transcript_id。
4. 全部完成后，启动 reviewer 子代理（hy4）审查。
5. 如果审查结论是"需修改"，把问题清单交给对应的子代理修改，然后再审查一次（最多 2 轮）。
6. 最后给我一个汇总：会议一句话总结、我的行动项、本次 3 条最重要的语言建议，以及输出文件的位置。
```

### 8.5 其他常用指令

```text
本周语言复盘：读取 ~/VoiceNotes/insights/language_log.md 里最近 7 天的记录，找出我反复出现的 3 个问题，给出练习计划。
```

```text
我的观点：根据 viewpoints.md，总结我对「{主题}」的看法和变化过程。
```

```text
行动项汇总：汇总最近 14 天所有 summary.md 里分配给 Glenn 的行动项，按截止时间排序。
```

**✅ 第 8 章验收**：
- [ ] 一条真实录音走完 8.4 的全流程，生成 5 个文件
- [ ] hy4 至少发现过一个问题，并且修改后通过（说明审查确实起作用了）
- [ ] viewpoints.md 和 language_log.md 在第二次处理录音后正确累积，没有重复

---

## 9. 发音 / 口音评测接口（预留）

### 9.1 当前状态

- 默认 `pronunciation_provider: "none"`：**接口已经就位，但不会调用任何服务**。
- CLI `voicenote pronounce` 和 MCP 工具 `assess_pronunciation` 会返回「未启用」，语言教练子代理会自动跳过发音部分。
- 导出音频已经可以用：`voicenote export-audio` 或 MCP 工具 `export_speaker_audio`，会把你的每句话导出成 wav，并附文本和时间。

### 9.2 接口约定

代码位置：`voicenote/pronunciation.py`

```python
class PronunciationAssessor:
    name = "xxx"
    def __init__(self, options: dict): ...          # options 来自 config.json 的 "pronunciation"
    def assess_segment(self, audio_path, reference_text, language) -> dict:
        # 返回 {"scores": {...}, "words": [...]}
```

VoiceNote 会自动完成：导出 Glenn 的每句话 → 逐句调用 `assess_segment` → 汇总整体分数和最常读错的词 → 保存 `pronunciation.json`。

### 9.3 统一输出格式（`pronunciation.json`）

```json
{
  "provider": "azure", "language": "en-GB", "speaker": "Glenn",
  "overall": {"pronunciation": 82.5, "accuracy": 80.1, "fluency": 88.0, "prosody": 75.2, "completeness": 97.0},
  "segments": [
    {"start": 72.1, "end": 80.4, "text": "I think we should push the release...",
     "scores": {"pronunciation": 81, "accuracy": 78, "fluency": 90},
     "words": [{"word": "release", "accuracy": 45, "error_type": "Mispronunciation",
                "phonemes": [{"phoneme": "iː", "accuracy": 30}]}]}
  ],
  "issues": [{"word": "release", "count": 3, "avg_accuracy": 47.0}]
}
```

### 9.4 以后启用的步骤（以 Azure 发音评测为例）

1. 在 Azure 创建 Speech 资源，拿到 key 和 region。
2. 在 `pronunciation.py` 里新建 `AzureAssessor(PronunciationAssessor)`，在 `assess_segment` 里调用 Azure 的发音评测，把结果映射成 9.3 的格式。
3. 在 `PROVIDERS` 里注册：`PROVIDERS["azure"] = AzureAssessor`。
4. 修改 config.json：
   ```json
   "pronunciation_provider": "azure",
   "pronunciation": {"key": "xxx", "region": "westeurope", "language_en": "en-GB", "language_zh": "zh-CN"}
   ```
5. 运行 `voicenote pronounce` 测试；DSH 和子代理的提示词都不用改。

> 这个实现任务可以交给 DSH 的 DeepSeek V4.1 Flash 子代理完成，再由 hy4 审查；完成后用 `tests/test_core.py` 回归测试，测试里已经有一个模拟评测服务的例子。

---

## 10. 日常使用流程（SOP）

| 时间 | 做什么 |
|---|---|
| 开会时 | Apple Watch → 语音备忘录 → 录音；手表放在桌子中间 |
| 会后 | Mac 上打开 DSH → 运行「处理新录音」→ 回答谁是谁 → 等待汇总 |
| 每周五 | DSH：「本周语言复盘」「行动项汇总」 |
| 每月 | 终端：`voicenote calibrate` → `voicenote reidentify --all` |
| 每季度 | 备份 `~/VoiceNotes/` 整个文件夹（声纹库和观点库是长期资产） |

**不用 DSH 时的纯命令行流程**：
```bash
voicenote sync --label     # 处理新录音并标记
voicenote mine             # 看我的发言
open ~/VoiceNotes/transcripts/   # 打开结果
```

---

## 11. 故障排查大全

### 11.1 安装

| 现象 | 原因 | 处理 |
|---|---|---|
| `ffmpeg: command not found` | 没装 ffmpeg | `brew install ffmpeg` |
| pip 安装 torch 失败 | Python 版本太新或太旧 | 用 Python 3.12：`brew install python@3.12`，删掉 `.venv` 后重新运行 `./install.sh` |
| `voicenote: command not found` | 没设别名 | 按 3.3 操作，或者使用完整路径 `~/Apps/voicenote/.venv/bin/voicenote` |

### 11.2 转写

| 现象 | 原因 | 处理 |
|---|---|---|
| `无法加载 pyannote/...` / 401 / 403 | token 错误或没同意条款 | 按 4.3 逐个打开模型页面同意条款，并检查 `hf_token` |
| 下载模型很慢或失败 | 网络 | 换网络后重试；可以设置 `HF_ENDPOINT` 环境变量使用镜像 |
| MPS 相关报错 | Apple GPU 不支持某些运算 | 把 `device` 改成 `cpu` |
| 本地转写太慢 | 模型太大 | 改用 `large-v3-turbo`；或者改用云端引擎 |
| 说话人数量不对 | 自动估计出错 | 加 `-n 人数`，或者 `--min-speakers / --max-speakers` |
| 中英混说时，某种语言识别成乱码 | 语言设置不对 | 本地用 `-l auto`；Deepgram 处理中文时用 `-l zh` |
| AssemblyAI 401 | key 错误 | 检查 key 或环境变量 |
| Deepgram 400 | 模型和语言组合不支持 | 中文用 `-l zh`（会自动切换到 `deepgram_zh_model`）；英语用 `-l en` |
| `声纹提取失败（不影响转写）` | 声纹模型加载失败 | 检查 HF token；转写结果仍然可用，只是不能自动识别人 |

### 11.3 声纹

| 现象 | 处理 |
|---|---|
| 总是认不出某人 | 他在库里的录音太少 → 多标记几段；运行 `calibrate` |
| 把 A 认成 B | 在 label 里给他输入正确的名字（自动纠正声纹库）；然后运行 `calibrate` |
| 同一个人出现两个名字 | `voicenote people merge 旧名 新名` |
| 说话太短，无法存入声纹库 | 正常现象：发言总长太短提取不了声纹，只修改名字 |
| 换了 `embedding_model` | 旧声纹失效，需要重新标记（不同模型的声纹不能互相比较） |

### 11.4 同步

| 现象 | 处理 |
|---|---|
| `没有权限读取语音备忘录文件夹` | 2.3：给终端或 DSH 授权，然后**完全退出**再重新打开 |
| 新录音一直「仍在同步」 | iCloud 还在下载；先打开 Mac 上的语音备忘录 App 触发下载 |
| sync 显示 0 条 | 首次运行时旧录音被标记为已处理；用 `--include-existing` 或 `voicenote transcribe <文件>` |
| 找不到语音备忘录文件夹 | 在 config.json 设置 `watch_dir` 为实际路径 |

---

## 12. 隐私与合规

1. **录音前告知参会人并取得同意**；德国等欧盟国家对录音有严格要求（GDPR、刑法相关条款）。
2. 声纹属于**生物识别数据**，在 GDPR 下是敏感个人数据：只保存在本地，不要上传；同事要求删除时，用 `voicenote people delete 姓名`。
3. 使用云端转写（AssemblyAI / Deepgram）或云端大模型（DeepSeek、hy4）时，录音或文字稿会离开你的电脑。处理公司内容前，确认公司政策是否允许；敏感会议用 `local` 引擎，并且不交给云端模型处理。
4. 定期备份并加密 `~/VoiceNotes/`（建议开启 FileVault）。

---

## 13. 附录

### 13.1 命令速查

| 命令 | 作用 |
|---|---|
| `voicenote doctor` | 检查环境，并显示 MCP 启动命令 |
| `voicenote sync [--dry-run] [--limit N] [--label] [-b 引擎] [-l 语言]` | 处理新录音，完成后退出 |
| `voicenote transcribe 文件 [-n 人数] [-b 引擎] [-l 语言] [--label]` | 转写指定文件 |
| `voicenote label [目录] [S2 姓名]` | 标记或纠正说话人 |
| `voicenote mine [目录] [--name 姓名]` | 只看某人的发言（默认是自己） |
| `voicenote export-audio [目录] [--name 姓名]` | 导出某人的发言音频 |
| `voicenote pronounce [目录]` | 发音评测（预留） |
| `voicenote people [rename/merge/delete ...]` | 管理声纹库 |
| `voicenote calibrate [--dry-run]` | 根据标记自动调整阈值 |
| `voicenote reidentify [目录 / --all]` | 用最新声纹库重新识别 |
| `voicenote mcp` | 以 MCP 服务方式运行 |

### 13.2 MCP 工具

| 工具 | 参数 | 说明 |
|---|---|---|
| `sync_new_recordings` | backend, language, limit | 处理新录音 |
| `transcribe_file` | path, backend, language, speakers | 转写指定文件 |
| `list_transcripts` | limit | 最近的转写稿，含未确认的说话人 |
| `get_transcript` | transcript_id, format | 完整转写稿（markdown / json） |
| `get_my_speech` | transcript_id, name, with_context | 只取某人的发言，附对方上一句作为上下文 |
| `label_speaker` | transcript_id, speaker, name | 标记或纠正说话人，并存入声纹库 |
| `list_people` | — | 声纹库里的人 |
| `export_speaker_audio` | transcript_id, name | 导出某人的音频片段 |
| `assess_pronunciation` | transcript_id, name, language | 发音评测（未启用时返回 enabled=false） |

`transcript_id` 用 `list_transcripts` 返回的 id；`last` 表示最近一条。

### 13.3 目录结构

```text
~/Apps/voicenote/                 程序（含 .venv）
~/.voicenote/config.json          配置
~/.voicenote/processed.json       已处理的录音
~/VoiceNotes/voiceprints.sqlite   声纹库（重要，需要备份）
~/VoiceNotes/transcripts/<id>/
    transcript.md / .txt / .json  转写结果
    embeddings.npz                本次录音的声纹
    speakers/<姓名>/               导出的音频片段
    pronunciation.json            发音评测（启用后才有）
~/VoiceNotes/insights/<id>/       DSH 输出：summary / my_points / coaching / review
~/VoiceNotes/insights/viewpoints.md     观点库（累积）
~/VoiceNotes/insights/language_log.md   语言问题记录（累积）
```

### 13.4 hy4 分阶段验收清单

| 阶段 | 验收标准 | 证据 |
|---|---|---|
| 1 准备 | ffmpeg、Python 3.12、Node 版本正确 | 终端输出截图 |
| 2 iCloud | Mac 能列出手表录的文件 | `ls` 输出 |
| 3 安装 | `tests/test_core.py` 全部通过 | 最后两行输出 |
| 4 配置 | `voicenote doctor` 必需项都是 ✅ | doctor 输出 |
| 5 首次运行 | 真实录音转写成功，说话人数正确 | transcript.md |
| 6 声纹 | Glenn 在新录音中被自动识别；calibrate 平衡准确率 ≥ 90% | label / calibrate 输出 |
| 7 MCP | DSH 中可以看到 9 个工具，list_transcripts 正常 | DSH 截图 |
| 8 子代理 | 全流程生成 5 个文件，hy4 审查有效 | insights 目录 |
| 9 发音接口 | `assess_pronunciation` 返回 enabled=false 且不报错 | 工具返回值 |

### 13.5 交给 DSH 子代理的实施任务（可选）

如果让 DSH 按本手册协助实施，可以这样派发：

```text
【执行者：DeepSeek V4.1 Flash】
按《VoiceNote + DeepSeek Harness 保姆级实施手册》第 {N} 章逐步执行。
每完成一步，记录：执行的命令、输出（关键部分）、是否符合手册中的预期。
遇到报错先查第 11 章；查不到就停下来报告，不要自行修改系统设置或删除文件。
需要我操作的步骤（系统设置授权、填写密钥、Apple 设备操作）明确提示我来做。

【审查者：hy4】
对照手册第 13.4 节的验收清单审查执行记录，逐项给出 通过 / 不通过 / 证据不足，并说明原因。
```
