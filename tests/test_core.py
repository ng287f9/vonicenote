"""离线测试：用假的转写/声纹替代模型，验证 标记→声纹库→自动识别→纠正→校准 全流程"""
import json, os, subprocess, sys, tempfile, builtins
from pathlib import Path
import numpy as np

tmp = Path(tempfile.mkdtemp())
os.environ["VOICENOTE_CONFIG"] = str(tmp / "cfg.json")
(tmp / "cfg.json").write_text(json.dumps({"output_dir": str(tmp/"out"), "db_path": str(tmp/"db.sqlite")}))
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
    def f(wav_path, wav, cfg, language, *a):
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

# 纠正：把 S4 错标成 Klaus 再改回 Priya，声纹库不应残留错误数据
cli.main(["label", str(d2), "S4", "Klaus"]); cli.main(["label", str(d2), "S4", "Priya"])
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

# ---------------- 第二部分：sync / mine / 导出音频 / 发音接口 / MCP
memo = tmp / "memos"; memo.mkdir()
cfg["watch_dir"] = str(memo)
from voicenote import sync as S
S.STATE = tmp / "processed.json"
old = memo / "old.m4a"; make_audio(old, [("Glenn", 3)])
todo, syncing = S.pending(cfg)            # 首次运行：旧录音标为已处理
assert todo == [] and syncing == []
new = memo / "new.m4a"; s4 = [("Glenn", 6), ("Priya", 5), ("Glenn", 4)]
make_audio(new, s4)
todo, syncing = S.pending(cfg); assert syncing == [new]
import time as _t; os.utime(new, (_t.time() - 120, _t.time() - 120))
pipeline.transcribe_local = fake_local(s4, {"Glenn": "X", "Priya": "Y"})
r = S.sync(cfg); print(r)
assert len(r["processed"]) == 1 and S.pending(cfg) == ([], [])
d4 = Path(r["processed"][0])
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

# MCP：真实启动 stdio 服务并调用工具
import asyncio
async def mcp_test():
    try:
        from mcp.client.stdio import stdio_client, StdioServerParameters
        from mcp import ClientSession
    except ImportError:
        from mcp.client.stdio import stdio_client, StdioServerParameters
        from mcp.client.session import ClientSession
    (tmp / "cfg.json").write_text(json.dumps({"output_dir": str(tmp/"out"), "db_path": str(tmp/"db.sqlite"), "self_name": "Glenn"}))
    params = StdioServerParameters(command=sys.executable, args=["-m", "voicenote.mcp_server"],
                                   env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])})
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            tools = sorted(t.name for t in (await s.list_tools()).tools)
            print("MCP 工具：", tools)
            def text(res): return "".join(getattr(c, "text", "") for c in res.content)
            lt = text(await s.call_tool("list_transcripts", {"limit": 10}))
            assert "new" in lt
            ms = text(await s.call_tool("get_my_speech", {"transcript_id": d4.name}))
            assert "Glenn" in ms and "Priya" in ms
            lb = text(await s.call_tool("label_speaker", {"transcript_id": d4.name, "speaker": "S2", "name": "Priya"}))
            assert '"voiceprint_saved"' in lb or "voiceprint_saved" in lb
            ap = text(await s.call_tool("assess_pronunciation", {"transcript_id": d4.name}))
            assert "false" in ap.lower(), ap
            return tools
tools = asyncio.run(mcp_test())
assert len(tools) == 9
print("ALL TESTS PASSED (part 2)")
