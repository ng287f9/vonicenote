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
    "watch_dir": "",
    "self_name": "Glenn",          # 你在声纹库里的名字，用于“提取我的发言”
    "pronunciation_provider": "none",  # 发音评测接口：none（未启用）；以后可接 azure 等
    "pronunciation": {},           # 发音评测服务的参数（key、region 等）
}

ENV_KEYS = {
    "assemblyai_api_key": "ASSEMBLYAI_API_KEY",
    "deepgram_api_key": "DEEPGRAM_API_KEY",
    "hf_token": "HF_TOKEN",
}


def load_config() -> dict:
    cfg = dict(DEFAULTS)
    if CONFIG_PATH.exists():
        cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
    for key, env in ENV_KEYS.items():
        if os.environ.get(env):
            cfg[key] = os.environ[env]
    for key in ("output_dir", "db_path", "watch_dir"):
        if cfg.get(key):
            cfg[key] = str(Path(cfg[key]).expanduser())
    return cfg