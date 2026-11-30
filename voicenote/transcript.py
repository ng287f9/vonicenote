"""转写结果的数据结构、保存与渲染"""
import json
import re
from pathlib import Path

CJK = re.compile(r"[\u3000-\u9fff\uff00-\uffef]")


def fmt_ts(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 3600:02d}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


def join_text(a: str, b: str) -> str:
    a, b = a.rstrip(), b.lstrip()
    if not a:
        return b
    if not b:
        return a
    if CJK.match(a[-1]) or CJK.match(b[0]):
        return a + b
    return a + " " + b


def normalize_speakers(utts: list) -> list:
    """把服务商的 A/B、0/1、SPEAKER_00 等统一为 S1、S2…（按出现顺序）"""
    mapping = {}
    out = []
    for u in utts:
        raw = str(u["speaker"])
        if raw not in mapping:
            mapping[raw] = f"S{len(mapping) + 1}"
        out.append({**u, "speaker": mapping[raw]})
    return out


def merge_adjacent(utts: list, max_gap: float = 1.0) -> list:
    out = []
    for u in utts:
        if not u["text"].strip():
            continue
        if out and out[-1]["speaker"] == u["speaker"] and u["start"] - out[-1]["end"] <= max_gap:
            out[-1]["end"] = u["end"]
            out[-1]["text"] = join_text(out[-1]["text"], u["text"])
        else:
            out.append(dict(u))
    return out


def display_name(data: dict, spk: str) -> str:
    meta = data.get("speakers", {}).get(spk, {})
    return meta.get("name") or f"说话人 {spk[1:]}"


def load(out_dir) -> dict:
    return json.loads((Path(out_dir) / "transcript.json").read_text(encoding="utf-8"))


def save(out_dir, data: dict) -> None:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "transcript.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "transcript.md").write_text(render_md(data), encoding="utf-8")
    (out_dir / "transcript.txt").write_text(render_txt(data), encoding="utf-8")


def speaker_status(data: dict, spk: str) -> str:
    m = data["speakers"].get(spk, {})
    if m.get("confirmed"):
        return "已确认"
    if m.get("auto") and m.get("name"):
        return f"自动识别，相似度 {m.get('score', 0):.2f}"
    if m.get("suggestion"):
        return f"未识别（可能是 {m['suggestion']}，{m.get('suggestion_score', 0):.2f}）"
    return "未识别"


def render_md(data: dict) -> str:
    lines = [f"# {data.get('title', Path(data['source']).stem)}", ""]
    lines.append(f"- 来源：`{data['source']}`")
    lines.append(f"- 时长：{fmt_ts(data.get('duration', 0))}　引擎：{data.get('backend')}　语言：{data.get('language') or '-'}")
    lines.append("")
    lines.append("## 说话人")
    for spk in sorted(data["speakers"], key=lambda s: int(s[1:])):
        lines.append(f"- **{spk}** → {display_name(data, spk)}（{speaker_status(data, spk)}）")
    lines += ["", "## 文本", ""]
    for u in data["utterances"]:
        lines.append(f"**[{fmt_ts(u['start'])}] {display_name(data, u['speaker'])}：** {u['text']}")
        lines.append("")
    return "\n".join(lines)


def render_txt(data: dict) -> str:
    return "\n".join(f"[{fmt_ts(u['start'])}] {display_name(data, u['speaker'])}: {u['text']}"
                     for u in data["utterances"]) + "\n"