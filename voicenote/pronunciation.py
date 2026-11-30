"""发音 / 口音评测接口（预留）

当前只提供接口与数据格式，默认 provider = "none"（未启用）。
以后接入评测服务（如 Azure 发音评测）时，只需：
  1. 写一个继承 PronunciationAssessor 的类，实现 assess_segment()
  2. 在 PROVIDERS 里注册
  3. 在 config.json 设置 "pronunciation_provider" 和 "pronunciation" 参数
CLI（voicenote pronounce）和 MCP 工具（assess_pronunciation）无需改动。

统一输出格式（pronunciation.json）：
{
  "provider": "azure", "language": "en-GB", "speaker": "Glenn",
  "overall": {"pronunciation": 0-100, "accuracy": 0-100, "fluency": 0-100,
              "prosody": 0-100, "completeness": 0-100},
  "segments": [{"start": 秒, "end": 秒, "text": "...",
                "scores": {...同 overall...},
                "words": [{"word": "...", "accuracy": 0-100,
                           "error_type": "None|Mispronunciation|Omission|Insertion",
                           "phonemes": [{"phoneme": "...", "accuracy": 0-100}]}]}],
  "issues": [{"word": "...", "count": 次数, "avg_accuracy": 0-100}]   # 最常读错的词
}
"""
import json
from collections import defaultdict
from pathlib import Path

from .speech import export_speaker_audio


class NotConfigured(RuntimeError):
    pass


class PronunciationAssessor:
    name = "base"

    def __init__(self, options: dict):
        self.options = options or {}

    def assess_segment(self, audio_path: str, reference_text: str, language: str) -> dict:
        """评测一个片段。返回 {"scores": {...}, "words": [...]}（格式见模块说明）"""
        raise NotImplementedError


class NoneAssessor(PronunciationAssessor):
    name = "none"

    def assess_segment(self, audio_path, reference_text, language):
        raise NotConfigured("发音评测尚未启用：请在 ~/.voicenote/config.json 设置 pronunciation_provider "
                            "并实现对应的评测类（见 voicenote/pronunciation.py）")


PROVIDERS = {"none": NoneAssessor}


def get_assessor(cfg) -> PronunciationAssessor:
    name = cfg.get("pronunciation_provider", "none")
    if name not in PROVIDERS:
        raise NotConfigured(f"未知的发音评测服务：{name}（可选：{', '.join(PROVIDERS)}）")
    return PROVIDERS[name](cfg.get("pronunciation", {}))


def _avg(items, key):
    vals = [i["scores"][key] for i in items if key in i.get("scores", {})]
    return round(sum(vals) / len(vals), 1) if vals else None


def assess_speaker(out_dir: Path, data: dict, speaker: str, cfg, language=None) -> dict:
    assessor = get_assessor(cfg)
    if isinstance(assessor, NoneAssessor):
        assessor.assess_segment("", "", "")  # 直接抛出 NotConfigured，避免白白导出音频
    lang = language or data.get("language") or "en-US"
    manifest = export_speaker_audio(out_dir, data, speaker)
    segs = []
    for s in manifest["segments"]:
        r = assessor.assess_segment(s["file"], s["text"], lang)
        segs.append({"start": s["start"], "end": s["end"], "text": s["text"], **r})
    words = defaultdict(list)
    for s in segs:
        for w in s.get("words", []):
            if w.get("error_type", "None") != "None" or w.get("accuracy", 100) < 60:
                words[w["word"].lower()].append(w.get("accuracy", 0))
    result = {
        "provider": assessor.name, "language": lang, "speaker": speaker,
        "overall": {k: _avg(segs, k) for k in ("pronunciation", "accuracy", "fluency", "prosody", "completeness")},
        "segments": segs,
        "issues": sorted(({"word": w, "count": len(v), "avg_accuracy": round(sum(v) / len(v), 1)}
                          for w, v in words.items()), key=lambda x: (-x["count"], x["avg_accuracy"]))[:30],
    }
    (Path(out_dir) / "pronunciation.json").write_text(json.dumps(result, ensure_ascii=False, indent=2),
                                                       encoding="utf-8")
    return result