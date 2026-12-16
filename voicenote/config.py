import json
import os
import tempfile
from pathlib import Path

CONFIG_PATH = Path(os.environ.get("VOICENOTE_CONFIG", Path.home() / ".voicenote" / "config.json"))

DEFAULTS = {
    "backend": "local",            # local | assemblyai | deepgram
    "language": "auto",            # auto | en | zh | ...
    "assemblyai_api_key": "",
    "deepgram_api_key": "",
    "hf_token": "",
    "whisper_model": "large-v3-turbo",
    "whisper_compute_type": "auto",   # auto：GPU 用 float16、CPU 用 int8（也可以写死 int8 / int8_float16 / float16）
    "whisper_batch_size": 0,          # 0 = 不用批处理（默认，更准）；填 8~16 才启用 BatchedInferencePipeline
    "whisper_cpu_threads": 0,         # 0 = 自动（最多 16 个线程）
    "diarization": "auto",            # auto：模型不可用时退化为不区分说话人；on：必须用；off：不区分
    "diarization_model": "pyannote/speaker-diarization-community-1",
    "embedding_model": "pyannote/wespeaker-voxceleb-resnet34-LM",
    "device": "auto",                 # auto | cuda | cpu | mps；auto = 有 NVIDIA 卡就用，否则 CPU
    "deepgram_model": "nova-3",
    "deepgram_zh_model": "nova-2",
    "assemblyai_speech_model": "",
    "match_threshold": 0.55,
    "library_dir": "",                 # OneDrive 共享资料库根；每台电脑本地设置自己的挂载路径
    "output_dir": "~/VoiceNotes/transcripts",
    "db_path": "~/VoiceNotes/voiceprints.sqlite",
    "learning_dir": "~/VoiceNotes/learning",   # 你的修改记录与学到的词条
    "upload_dir": "~/VoiceNotes/uploads",      # 在网页里上传的音频
    "log_dir": "~/VoiceNotes/logs",            # 操作日志（界面里的「日志」）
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
PATH_KEYS = ("library_dir", "output_dir", "db_path", "learning_dir", "upload_dir", "watch_dir", "log_dir", "backup_dir")


def load_config() -> dict:
    cfg = dict(DEFAULTS)
    if CONFIG_PATH.exists():
        cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig")))
    for key, env in ENV_KEYS.items():
        if os.environ.get(env):
            cfg[key] = os.environ[env]
    if not cfg.get("llm_api_key"):
        fallback = LLM_ENV_FALLBACK.get(cfg.get("llm_provider", ""))
        if fallback and os.environ.get(fallback):
            cfg["llm_api_key"] = os.environ[fallback]
    for key in (*PATH_KEYS, "live_dir"):   # 旧配置里的历史会话目录仍用于检查数据位置
        if cfg.get(key):
            cfg[key] = str(Path(cfg[key]).expanduser())
    if cfg.get("library_dir"):
        root = Path(cfg["library_dir"]).resolve()
        cfg["library_dir"] = str(root)
        # 共享资料目录统一按资料库根派生；相同相对结构可在 Windows 与 macOS 间复用。
        cfg["output_dir"] = str(root / "transcripts")
        cfg["upload_dir"] = str(root / "uploads")
        cfg["learning_dir"] = str(root / "learning")
    return cfg


def save_config(updates: dict) -> None:
    """把修改合并写进配置文件（只写用户改过的键；文件权限收紧，因为里面有 API key）"""
    from .transcript import file_lock, replace_atomic
    from .permissions import restrict
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(CONFIG_PATH.with_name(CONFIG_PATH.name + ".lock")):   # 读—改—写期间，别的进程不能同时改
        current = {}
        if CONFIG_PATH.exists():
            current = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
        current.update(updates)
        with tempfile.NamedTemporaryFile(dir=CONFIG_PATH.parent, prefix=CONFIG_PATH.name + ".", suffix=".tmp",
                                         delete=False) as f:
            tmp = Path(f.name)
        try:
            if not restrict(tmp):
                raise OSError(f"无法保护配置文件：{CONFIG_PATH}")
            tmp.write_text(json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8")
            replace_atomic(tmp, CONFIG_PATH)
        finally:
            tmp.unlink(missing_ok=True)
