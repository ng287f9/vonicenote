import json
import os
from pathlib import Path

CONFIG_PATH = Path(os.environ.get("VOICENOTE_CONFIG", Path.home() / ".voicenote" / "config.json"))

DEFAULTS = {
    "backend": "local",            # local | assemblyai | deepgram
    "language": "auto",            # auto | en | zh | ...
    "assemblyai_api_key": "",
    "deepgram_api_key": "",
    "hf_token": "",
    "whisper_model": "large-v3-turbo",
    "whisper_compute_type": "int8",
    "diarization_model": "pyannote/speaker-diarization-community-1",
    "embedding_model": "pyannote/wespeaker-voxceleb-resnet34-LM",
    "device": "cpu",               # cpu | mps
    "deepgram_model": "nova-3",
    "deepgram_zh_model": "nova-2",
    "assemblyai_speech_model": "",
    "match_threshold": 0.55,
    "output_dir": "~/VoiceNotes/transcripts",
    "db_path": "~/VoiceNotes/voiceprints.sqlite",
    "learning_dir": "~/VoiceNotes/learning",   # 你的修改记录与学到的词条
    "upload_dir": "~/VoiceNotes/uploads",      # 在网页里上传的音频
    "log_dir": "~/VoiceNotes/logs",            # 操作日志（界面里的「日志」）
    "live_dir": "~/VoiceNotes/live",           # 实时转录的会话（录音的原始数据、实时文字草稿）
    "backup_dir": "~/VoiceNotes/backups",      # 程序升级前自动备份数据的位置（不会自动删除）
    "watch_dir": "",               # 留空 = 自动查找 macOS 语音备忘录文件夹
    "self_name": "周瑜",          # 你在转写稿里的名字，“教练”按这个人的发言给建议
    "pronunciation_provider": "none",  # 发音评测接口：none（未启用）；以后可接 azure 等
    "pronunciation": {},           # 发音评测服务的参数（key、region 等）
    # 会议摘要 / 教练使用的大模型
    "llm_provider": "anthropic",   # anthropic | openai（openai 兼容接口，填 llm_base_url 可接 DeepSeek、Ollama 等）
    "llm_model": "claude-sonnet-4-5",
    "llm_api_key": "",
    "llm_base_url": "",            # 留空 = 各家官方地址
    "llm_max_input_chars": 60000,  # 单次发给模型的转写稿字数上限，超出时分段处理
    "llm_max_output_tokens": 32768,  # 带“思考”的模型把输出额度用完时，max_tokens 最多自动调到多大
    "llm_review_model": "",        # AI 核对 / 转写后自动整理用的模型；留空 = 和摘要同一个。机械的活，用不带思考的快模型更合适
    "llm_concurrency": 4,          # 同时向大模型发几个请求（AI 核对分块时）
    "llm_extra_body": "",          # 附加请求参数（JSON），比如关掉思考：{"thinking": {"type": "disabled"}}
    "notes_language": "zh",        # 摘要 / 教练的默认语言：zh | en
    "sentence_match_threshold": 0.5,  # 逐句判断说话人：相似度至少多高才改
    "sentence_match_margin": 0.05,    # 逐句判断说话人：最像的和第二像的至少差多少
    "llm_tidy": True,              # 转写后，用大模型去掉语气词、停顿和重复，加标点并断句
    "llm_proofread": True,         # 转写后，用大模型按你以前的修改记录核对一遍（需要配置大模型，且已有学习记录）
    "smooth_fragments": True,     # 转写后把少数几个词单独成句的碎片并回去
    "auto_apply_min_count": 2,     # 同一处改动出现几次后，自动应用到新的转写稿
    "gui_port": 8778,
    # 实时转录（见 docs/realtime-transcription-plan.md）
    "live_system_audio": "screencapturekit",   # 电脑声音的来源：screencapturekit | device:<设备名，比如 BlackHole 2ch> | none
    "live_text": True,                         # 录音时在页面上滚动显示实时文字（草稿，最终结果以完整转写为准）；需要装 mlx-whisper
    "live_model": "mlx-community/whisper-large-v3-turbo",   # 实时识别用的模型；跟不上时可以换 mlx-community/whisper-small-mlx（快 4 倍，错误率高一倍）
    "live_max_segment": 10,                    # 一段话最长切多少秒（不停顿地说很久时靠它强制切）。实测 15→10 秒：最慢出字 16s→4s，错误率没有变差；再短每段缺少上下文
    "live_max_lag": 30,                        # 实时文字最多落后多少秒，超过就跳过最早的（完整转写里不会少）
    "live_auto_transcribe": True,              # 结束录音后自动加入完整转写
    "live_max_hours": 6,                       # 单次最长录多久，到了自动结束并保存
    "live_keep_pcm": False,                    # 调试用：保存成功后也留着原始 PCM（测两路对齐 / 漂移）
    "live_min_free_gb": 1.0,                   # 磁盘剩余空间低于这个值时不让开始录音
}

ENV_KEYS = {
    "assemblyai_api_key": "ASSEMBLYAI_API_KEY",
    "deepgram_api_key": "DEEPGRAM_API_KEY",
    "hf_token": "HF_TOKEN",
    "llm_api_key": "LLM_API_KEY",
}
# llm_api_key 没填时，按 provider 回退到各家常用的环境变量
LLM_ENV_FALLBACK = {"anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY"}

SECRET_KEYS = ("assemblyai_api_key", "deepgram_api_key", "hf_token", "llm_api_key")
PATH_KEYS = ("output_dir", "db_path", "learning_dir", "upload_dir", "watch_dir", "log_dir", "backup_dir", "live_dir")


def load_config() -> dict:
    cfg = dict(DEFAULTS)
    if CONFIG_PATH.exists():
        cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
    for key, env in ENV_KEYS.items():
        if os.environ.get(env):
            cfg[key] = os.environ[env]
    if not cfg.get("llm_api_key"):
        fallback = LLM_ENV_FALLBACK.get(cfg.get("llm_provider", ""))
        if fallback and os.environ.get(fallback):
            cfg["llm_api_key"] = os.environ[fallback]
    for key in PATH_KEYS:
        if cfg.get(key):
            cfg[key] = str(Path(cfg[key]).expanduser())
    return cfg


def save_config(updates: dict) -> None:
    """把修改合并写进配置文件（只写用户改过的键；文件权限 600，因为里面有 API key）"""
    from .transcript import file_lock
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(CONFIG_PATH.with_name(CONFIG_PATH.name + ".lock")):   # 读—改—写期间，别的进程不能同时改
        current = {}
        if CONFIG_PATH.exists():
            current = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        current.update(updates)
        tmp = CONFIG_PATH.with_name(CONFIG_PATH.name + ".tmp")
        tmp.write_text(json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, CONFIG_PATH)
