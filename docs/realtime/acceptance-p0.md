# 阶段 0 验收记录

状态：进行中（0.4、0.5 已完成；0.1、0.2、0.3、0.6 需要主人参与，还没做）。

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

## 待做（需要主人）

- 0.1 / 0.2：「终端」开“屏幕与系统录音”和“麦克风”权限后，运行 `tools/realtime/probe_system_audio.command`；Teams 测试通话、微信语音时再录系统声音。
- 0.3：只在上面失败时才做 BlackHole 方案。
- 0.6：Teams 视频通话进行中跑 `bench_live.py`，量会中速度。
