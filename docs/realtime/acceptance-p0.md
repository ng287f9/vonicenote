# 阶段 0 验收记录

状态：**完成**（2026-12-02）。0.6（会中负载测速）主人当时不方便，按方案推迟到阶段 2 的真机验收。

## 0.4 安装 mlx-whisper（已完成，2026-12-02）

- `pyproject.toml` 加可选依赖 `live`（只在 Apple Silicon 的 Mac 上）；`install.sh` 在 Apple Silicon 上装 `.[local,live]`。
- 试运行（`uv pip install --dry-run`）和实际安装，前后 `pip freeze` 对比：**只新增 8 个包**（mlx 0.32.5、mlx-metal 0.32.5、mlx-whisper 0.4.3、numba 0.68.1、llvmlite 0.50.0、tiktoken 0.14.0、regex 2026.11.30、more-itertools 11.2.1），没有降级或替换已有的包。
- 装完后：243 个现有测试在 Python 3.12 和 3.10 都通过；`voicenote doctor` 无新错误；`mlx_whisper / faster_whisper / pyannote.audio / torch` 都能同时导入。

## 0.5 测速脚本（已完成，2026-12-02）

`tools/realtime/bench_live.py`（纯函数部分有 10 个单元测试，变异验证 3 处都被抓住：中文按词、替换代价、选范围不要求完整落在里面）。
空闲时（系统负载约 2）用项目 venv 实跑，每段 VAD 切开后单独识别：

| 录音（片段） | 模型 | 每段平均 / 最慢 | 处理速度 | 错误率 |
|---|---|---|---|---|
| MSC One Token，中文（130–174s） | large-v3-turbo | 2.28s / 2.47s | 3.8x 实时 | 9% |
| 同上 | small | 0.59s / 0.76s | 14.4x | 15% |
| DE-Team Weekly，英语夹德语（125–178s） | large-v3-turbo | 2.23s / 2.32s | 3.1x | 40% |
| 同上 | small | 0.57s / 0.77s | 12.1x | 44% |

和方案第 4.2 节（2.1–2.6x，7% / 40%）相比：速度更快（片段不同、机器更空闲），错误率相近。结论不变：实时识别用 mlx-whisper large-v3-turbo。
英文错误率高主要是参考稿经过校对和大模型整理、录音是远场，只用于横向比较。

## 0.1 系统声音与麦克风（已通过，2026-12-02）

主人在 系统设置 → 隐私与安全性 里给「终端」开了“屏幕与系统录音”和“麦克风”。用 `open -a Terminal tools/realtime/probe_system_audio.command` 启动（从 DSH 的 bash 直接运行会被 TCC 拒绝，见方案 4.4）：

- ScreenCaptureKit 系统声音：录 7.4 秒，峰值 0.671，录到了测试语音 → ✅
- 麦克风（ffmpeg avfoundation 默认设备）：录 3.6 秒，峰值 0.049 → ✅（峰值低是测试时说话轻，不是故障）
- 之前失败的原因就是「终端」没有这个权限；给了之后不需要改代码。

## 0.2 Teams 和微信（已通过，2026-12-02）

用 `vn-syscapture` 的原型（`probe_system_audio.swift`）录 25 秒系统声音：

| 场景 | 录到的时长 | 峰值 | 有声音的半秒数 | 结果 |
|---|---|---|---|---|
| Teams 测试通话（播放中） | 26.4 秒 | 0.660 | 39 / 53 | ✅ |
| 微信语音（播放中） | 26.5 秒 | 0.286 | 40 / 53 | ✅ |

注意：实际录了比要求的 25 秒多约 1.4 秒（`startCapture` 之后到结束之间的收尾）。阶段 1 的混音对齐要用“第一帧到达时间”和实际样本数，不能假设时长等于请求的秒数。
没有测：Teams 的扬声器设成非默认设备时的行为；外放时的回声（阶段 1 真机验收里测）。

## 0.3 BlackHole 备选（不需要）

0.1 / 0.2 通过，系统声音用 ScreenCaptureKit。BlackHole 2ch 仍然装着，方案里保留它作为设置里的备选来源（`device:BlackHole 2ch`），阶段 1 只做接口和命令的支持，不做真机验收。

## 0.6 会中负载测速（推迟）

主人当时不方便开 Teams 视频通话。**推迟到阶段 2 真机验收**（方案第 14 节第 2 条）。在那之前，默认模型保持 large-v3-turbo；如果阶段 2 在 Teams 视频通话里量出处理速度 < 1.3x，默认改成 small。

## 结论

- 实时引擎：mlx-whisper large-v3-turbo（空闲时 3.1–3.8x 实时）；small 作为可选快速档。
- 系统声音：ScreenCaptureKit（已验证 Teams、微信都能录到）。
- 权限：给「终端」开“屏幕与系统录音”和“麦克风”；VoiceNote 必须从「终端」启动（`启动VoiceNote.command` 就是这样）。
