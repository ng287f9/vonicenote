"""离线集成测试：用假的转写/声纹替代模型，验证 标记→声纹库→自动识别→纠正→校准 全流程。
需要 numpy 和 ffmpeg，所以不在 CI 里自动跑：python tests/test_core.py
（不依赖这两样的测试在 tests/test_app_*.py，CI 跑的是那些。）"""
import json, os, subprocess, sys, tempfile, builtins
from pathlib import Path
import numpy as np

# 绝不能碰到真的大模型：环境里有密钥时，转写流程会去调用它（审查记录 M4）
for _k in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "LLM_API_KEY", "ASSEMBLYAI_API_KEY", "DEEPGRAM_API_KEY", "HF_TOKEN"):
    os.environ.pop(_k, None)

tmp = Path(tempfile.mkdtemp())
os.environ["VOICENOTE_CONFIG"] = str(tmp / "cfg.json")
(tmp / "cfg.json").write_text(json.dumps({"output_dir": str(tmp/"out"), "db_path": str(tmp/"db.sqlite"),
                                          "learning_dir": str(tmp/"learning"), "upload_dir": str(tmp/"uploads"), "log_dir": str(tmp/"logs"), "backup_dir": str(tmp/"backups"),
                                          "llm_api_key": "", "llm_tidy": False, "llm_proofread": False}))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from voicenote import pipeline, backends, cli, transcript as T
from voicenote.voiceprint import VoiceDB, calibrate
from voicenote.config import load_config
cfg = load_config()

rng = np.random.default_rng(0)
VOICES = {n: rng.normal(size=256) for n in ["Glenn", "Priya", "Mehmet", "Klaus"]}

class FakeEmb:
    model_name = cfg["embedding_model"]
    def embed(self, samples):
        # 用音频里的“频率标记”代表是谁在说话
        f = int(round(np.abs(np.fft.rfft(samples)).argmax() * 16000 / len(samples) / 100))
        name = {3: "Glenn", 5: "Priya", 7: "Mehmet", 9: "Klaus"}[f]
        v = VOICES[name] + rng.normal(scale=0.6, size=256)
        return v / np.linalg.norm(v)
pipeline._EMBEDDER.clear()  # 新键控缓存：直接清空，get_embedder 会命中 FakeEmb 分支
_real_get_embedder = pipeline.get_embedder
pipeline.get_embedder = lambda cfg: FakeEmb()  # 测试始终用假声纹

FREQ = {"Glenn": 300, "Priya": 500, "Mehmet": 700, "Klaus": 900}
def make_audio(path, script):
    sig = []
    for who, dur in script:
        t = np.arange(int(dur * 16000)) / 16000
        sig.append(0.3 * np.sin(2 * np.pi * FREQ[who] * t))
    wavf = path.with_suffix(".wav")
    import wave
    with wave.open(str(wavf), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
        w.writeframes((np.concatenate(sig) * 32767).astype(np.int16).tobytes())
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(wavf), str(path)], check=True)
    wavf.unlink()

def fake_local(script, labels):
    def f(wav_path, wav, cfg, language, *a, **kw):
        utts, t = [], 0.0
        for (who, dur) in script:
            utts.append({"speaker": labels[who], "start": t, "end": t + dur, "text": f"hello from {who} 你好"})
            t += dur
        return utts, "en"
    return f

def run(name, script, labels):
    src = tmp / f"{name}.m4a"
    make_audio(src, script)
    pipeline.transcribe_local = fake_local(script, labels)
    return pipeline.process(src, cfg, backend="local")

# 录音1：三人，全部未识别 -> 手动标记
s1 = [("Glenn", 6), ("Priya", 5), ("Mehmet", 7), ("Glenn", 4), ("Priya", 6)]
d1 = run("meeting1", s1, {"Glenn": "SPEAKER_00", "Priya": "SPEAKER_01", "Mehmet": "SPEAKER_02"})
data = T.load(d1)
assert not any(m.get("name") for m in data["speakers"].values())
for spk, n in [("S1", "Glenn"), ("S2", "Priya"), ("S3", "Mehmet")]:
    cli.main(["label", str(d1), spk, n])

# 录音2：说话顺序不同 + 新人 Klaus -> 前三人自动识别，Klaus 未识别
s2 = [("Mehmet", 6), ("Klaus", 6), ("Glenn", 5), ("Priya", 6), ("Klaus", 4)]
d2 = run("meeting2", s2, {"Mehmet": "A", "Klaus": "B", "Glenn": "C", "Priya": "D"})
data = T.load(d2)
got = {s: m.get("name") for s, m in data["speakers"].items()}
print("录音2 自动识别：", got)
assert got == {"S1": "Mehmet", "S2": None, "S3": "Glenn", "S4": "Priya"}, got

# 交互标记：S1 回车确认，S2 输入 Klaus，S3 播放后确认，S4 跳过
answers = iter(["", "Klaus", "", "-"])
builtins.input = lambda *_: next(answers)
cli.main(["label", str(d2)])
data = T.load(d2)
assert data["speakers"]["S2"]["name"] == "Klaus" and data["speakers"]["S1"]["confirmed"]
assert "Klaus" in (d2 / "transcript.md").read_text()

# 纠正：把 S4 错标成已有的 Klaus —— 会并掉 S4 且无法再分开，所以必须被拒绝，声纹库也不能被动
try:
    cli.main(["label", str(d2), "S4", "Klaus"]); raise AssertionError("同名应被拒绝")
except SystemExit:
    pass
assert T.load(d2)["speakers"]["S4"]["name"] == "Priya"
cli.main(["label", str(d2), "S4", "Priya"])
db = VoiceDB(cfg["db_path"])
assert all(not (src.endswith(d2.name) and spk == "S4" and n == "Klaus") for n, src, spk, _ in db.rows(cfg["embedding_model"]))
print(db.people())

# 校准
cli.main(["calibrate"])
r = calibrate(db.rows(cfg["embedding_model"]))
assert r["balanced_accuracy"] >= 0.95, r

# 录音3：四人全部自动识别
s3 = [("Klaus", 5), ("Priya", 5), ("Glenn", 5), ("Mehmet", 5)]
d3 = run("meeting3", s3, {"Klaus": 0, "Priya": 1, "Glenn": 2, "Mehmet": 3})
got = {s: m.get("name") for s, m in T.load(d3)["speakers"].items()}
print("录音3 自动识别：", got)
assert got == {"S1": "Klaus", "S2": "Priya", "S3": "Glenn", "S4": "Mehmet"}

cli.main(["people", "rename", "Klaus", "Klaus Weber"])
cli.main(["reidentify", "--all"])
print((d3 / "transcript.txt").read_text()); assert T.load(d2)["speakers"]["S2"]["name"] == "Klaus Weber"

# 词→说话人分配（本地模式）
utts = backends.assign_words([(0, .5, " Hi"), (.5, 1, " there"), (1.2, 1.6, "你"), (1.6, 2, "好")],
                             [(0, 1.1, "A"), (1.1, 2, "B")])
assert [u["text"] for u in utts] == ["Hi there", "你好"], utts
print("ALL TESTS PASSED")

# ---------------- 第二部分：录音库 / mine / 导出音频 / 发音接口 / 网页里的编辑与学习
memo = tmp / "memos"; memo.mkdir()
cfg["watch_dir"] = str(memo)
from voicenote import library as LB
old = memo / "old.m4a"; make_audio(old, [("Glenn", 3)])
new = memo / "new.m4a"; s4 = [("Glenn", 6), ("Priya", 5), ("Glenn", 4)]
make_audio(new, s4)
res = LB.scan(cfg, mark_seen=True)
assert len(res["items"]) == 2 and all(i["state"] == "syncing" for i in res["items"]), res   # 刚写入：视为仍在同步
import time as _t
for f in (old, new):
    os.utime(f, (_t.time() - 120, _t.time() - 120))
res = LB.scan(cfg)
assert all(i["state"] == "ready" and not i["is_new"] and not i["transcript_id"] for i in res["items"]), res
item = next(i for i in res["items"] if i["name"] == "new.m4a")
pipeline.transcribe_local = fake_local(s4, {"Glenn": "X", "Priya": "Y"})
d4 = pipeline.process(item["path"], cfg, backend="local", title="周会", recorded="2026-11-30T10:00:00")
assert pipeline.process(item["path"], cfg, backend="local") == d4           # 同一录音永远是同一目录
assert (d4 / "transcript.json.bak").exists()
res = LB.scan(cfg)
assert next(i for i in res["items"] if i["name"] == "new.m4a")["transcript_id"] == d4.name
from voicenote.speech import my_speech, export_speaker_audio
mine = my_speech(T.load(d4), "Glenn")
assert len(mine) == 2 and mine[1]["context"].startswith("Priya"), mine
m = export_speaker_audio(d4, T.load(d4), "Glenn")
assert len(m["segments"]) == 2 and Path(m["merged"]).exists()

from voicenote import pronunciation as P
try:
    P.assess_speaker(d4, T.load(d4), "Glenn", cfg); raise AssertionError
except P.NotConfigured as e:
    print("未启用提示：", e)
class FakeAssessor(P.PronunciationAssessor):
    name = "fake"
    def assess_segment(self, audio_path, text, lang):
        return {"scores": {"pronunciation": 80, "accuracy": 75, "fluency": 90},
                "words": [{"word": "hello", "accuracy": 40, "error_type": "Mispronunciation"}]}
P.PROVIDERS["fake"] = FakeAssessor
res = P.assess_speaker(d4, T.load(d4), "Glenn", {**cfg, "pronunciation_provider": "fake"})
assert res["overall"]["accuracy"] == 75 and res["issues"][0] == {"word": "hello", "count": 2, "avg_accuracy": 40.0}

# 网页里的编辑：改说话人（存声纹）、改文字（被学习）
from voicenote import store, learning
r = store.rename_speaker(cfg, d4.name, "S2", "Priya")
assert r["voiceprint_saved"] and T.load(d4)["speakers"]["S2"]["confirmed"]
assert ("Priya", ) in [(n,) for n, _, _ in VoiceDB(cfg["db_path"]).people()]
uid = T.load(d4)["utterances"][0]["id"]    # 按句子编号修改，不是按位置
for i in range(2):
    store.edit_utterance(cfg, d4.name, uid, f"hello from Glenn {i}")   # 随便改一下
store.edit_utterance(cfg, d4.name, uid, "hello from Glenn 你好")
assert not cfg.get("llm_api_key") and T.load(d4)["rev"] >= 3 and learning.snapshot(cfg)["stats"]["text_edit"] >= 3
print("ALL TESTS PASSED (part 2)")
