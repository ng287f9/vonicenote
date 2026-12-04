"""声纹：提取、存储（SQLite）、匹配、根据标记自动校准阈值"""
import base64
import datetime
import sqlite3
from collections import defaultdict
from pathlib import Path

import numpy as np

from .audio import SR


def _norm(v: np.ndarray) -> np.ndarray:
    n = np.linalg.norm(v, axis=-1, keepdims=True)
    return v / np.where(n == 0, 1, n)


# ---------------------------------------------------------------- 提取
class Embedder:
    def __init__(self, cfg: dict):
        import torch

        from . import hardware

        hardware.import_pyannote()      # 顺便把“torchcodec 没装好”的无关警告压掉
        from pyannote.audio import Inference, Model

        name, tok = cfg["embedding_model"], cfg.get("hf_token") or None
        try:
            model = Model.from_pretrained(name, token=tok)
        except TypeError:
            model = Model.from_pretrained(name, use_auth_token=tok)
        if model is None:
            raise RuntimeError(f"无法加载声纹模型 {name}，请检查 hf_token 并在 Hugging Face 上接受模型条款")
        self.torch = torch
        hardware.tune_torch(cfg)
        device = hardware.torch_device(cfg)
        self.device = str(device)
        # batch_size 让 pyannote 内部按批算：GPU 上一次几十段，比一段一次快一个数量级
        batch = 32 if self.device.startswith("cuda") else 1
        try:
            self.inf = Inference(model, window="whole", device=device, batch_size=batch)
        except TypeError:   # 老版本没有 batch_size：结果一样，只是慢一点
            self.inf = Inference(model, window="whole", device=device)
        self.model_name = name
        self.dim = None          # 单段声纹的维度；第一次提取时记下，批量结果必须和它一致
        self.batch_ok = True     # 批量结果和逐段对不上一次，就再也不用批量

    def embed(self, samples: np.ndarray) -> np.ndarray:
        wav = self.torch.from_numpy(np.ascontiguousarray(samples, dtype=np.float32))[None]
        v = np.asarray(self.inf({"waveform": wav, "sample_rate": SR}), dtype=np.float32).reshape(-1)
        v = _norm(v)
        if self.dim is None:
            self.dim = int(v.shape[0])
        return v

    def _embed_batch(self, chunks: list):
        """一次前向算 N 段等长音频。返回 N 个声纹；任何一点对不上就返回 None（调用方退回逐段）。

        注意形状：`Inference.__call__` 的输入是**一个**音频（通道 × 时间），N 段叠成 (N, T) 会被它当成
        N 个声道、混成一条，只给出**一个**声纹——再硬改形状，就得到维度错误的“声纹”（N 能整除 256 时
        不报错，悄悄存进库里）。批量必须走 `infer`，输入 (N, 1, T)，输出 (N, 维度)。"""
        wav = self.torch.from_numpy(np.stack(chunks).astype(np.float32))[:, None, :]
        try:     # __call__ 每次都会做这一步（固定随机性、关 TF32）；批量也保持一致，结果才和逐段可比
            from pyannote.audio.utils.reproducibility import fix_reproducibility
            fix_reproducibility(self.torch.device(self.device))
        except Exception:
            pass
        arr = np.asarray(self.inf.infer(wav), dtype=np.float32)
        if self.dim is None:
            self.embed(chunks[0])
        if arr.ndim != 2 or arr.shape != (len(chunks), self.dim) or not np.all(np.isfinite(arr)):
            return None
        return [_norm(v) for v in arr]

    def embed_many(self, chunks: list) -> list:
        """一次算多段（GPU 上更快）。批量结果不可信时一律退回逐段，宁可慢，不能错。"""
        chunks = [c for c in chunks if len(c)]
        if not chunks:
            return []
        lengths = {len(c) for c in chunks}
        if self.device.startswith("cuda") and self.batch_ok and len(chunks) > 1 and len(lengths) == 1:
            try:
                out = self._embed_batch(chunks)
                if out is not None and self._first_batch_matches_single(chunks[0], out[0]):
                    return out
            except Exception:   # 批量失败（显存不够等）不影响结果，逐段来
                pass
        return [self.embed(c) for c in chunks]

    def _first_batch_matches_single(self, chunk, batched_vec) -> bool:
        """第一次用批量时，拿第一段和逐段算出来的比一下；对不上就关掉批量。之后不再重复检查（省时间）"""
        if getattr(self, "_batch_checked", False):
            return True
        single = self.embed(chunk)
        same = float(np.dot(single, batched_vec)) > 0.98
        self._batch_checked = True
        if not same:
            self.batch_ok = False
        return same



def cluster_segments(utts: list, min_dur=1.5, chunk=10.0, max_per_speaker=20) -> dict:
    """为每个说话人挑选用于提取声纹的片段（较长、干净的片段优先）"""
    by = defaultdict(list)
    for u in utts:
        by[u["speaker"]].append((u["start"], u["end"]))
    result = {}
    for spk, segs in by.items():
        segs.sort(key=lambda s: s[1] - s[0], reverse=True)
        chosen = []
        for s, e in segs:
            if e - s < min_dur:
                break
            while e - s >= min_dur and len(chosen) < max_per_speaker:
                chosen.append((s, min(e, s + chunk)))
                s += chunk
            if len(chosen) >= max_per_speaker:
                break
        if not chosen and segs and segs[0][1] - segs[0][0] >= 0.5:
            chosen = [segs[0]]
        result[spk] = chosen
    return result


def extract_cluster_embeddings(embedder: Embedder, wav: np.ndarray, utts: list) -> dict:
    out = {}
    for spk, segs in cluster_segments(utts).items():
        chunks = [wav[int(s * SR):int(e * SR)] for s, e in segs]
        vecs = [v for v in embedder.embed_many(chunks) if v.size and np.all(np.isfinite(v))]
        if vecs:
            out[spk] = np.stack(vecs)
    return out


# ---------------------------------------------------------------- 匹配
def score(cluster_vecs: np.ndarray, profile_vecs: np.ndarray, k: int = 5) -> float:
    """说话人（多个片段）与某人声纹库的相似度：片段均值 vs 声纹库里最像的 k 条"""
    c = _norm(np.mean(cluster_vecs, axis=0))
    sims = _norm(profile_vecs) @ c
    k = min(k, len(sims))
    return float(np.mean(np.sort(sims)[-k:]))


def identify(clusters: dict, profiles: dict, threshold: float):
    """返回 (matched, best)：matched = {spk: (name, score)}（一对一最优分配），best = 每个说话人最像的人"""
    cands, best = [], {}
    for spk, cv in clusters.items():
        for name, pv in profiles.items():
            sc = score(cv, pv)
            cands.append((sc, spk, name))
            if spk not in best or sc > best[spk][1]:
                best[spk] = (name, sc)
    # 一对一最优分配（匈牙利算法），避免贪心在"甲对两人都高"时挤掉乙的匹配
    matched = {}
    spks = list(clusters)
    names = list(profiles)
    if spks and names:
        try:
            from scipy.optimize import linear_sum_assignment
            mat = np.zeros((len(spks), len(names)))
            for a, spk in enumerate(spks):
                for b, name in enumerate(names):
                    mat[a, b] = -score(clusters[spk], profiles[name])  # 求最小化
            rows, cols = linear_sum_assignment(mat)
            for a, b in zip(rows, cols):
                sc = score(clusters[spks[a]], profiles[names[b]])
                if sc >= threshold:
                    matched[spks[a]] = (names[b], sc)
        except ImportError:  # scipy 不可用时退回贪心
            cands.sort(reverse=True)
            used_s, used_n = set(), set()
            for sc, spk, name in cands:
                if sc < threshold:
                    break
                if spk in used_s or name in used_n:
                    continue
                matched[spk] = (name, sc)
                used_s.add(spk)
                used_n.add(name)
    return matched, best


def calibrate(rows: list):
    """用已标记的数据做“留一录音”验证，自动选出最佳阈值。
    rows: [(name, source, speaker, vec)]"""
    groups = defaultdict(list)
    for name, src, spk, vec in rows:
        groups[(name, src, spk)].append(vec)
    names = sorted({g[0] for g in groups})
    pos, neg = [], []
    for (gname, gsrc, gspk), vecs in groups.items():
        cv = np.stack(vecs)
        for name in names:
            others = [v for (n, s, sp), vs in groups.items()
                      if n == name and (s, sp) != (gsrc, gspk) for v in vs]
            if not others:
                continue
            (pos if name == gname else neg).append(score(cv, np.stack(others)))
    if not pos or not neg:
        return None
    pos, neg = np.array(pos), np.array(neg)
    best_t, best_acc = 0.5, -1.0
    for t in np.linspace(0.0, 1.0, 201):
        acc = ((pos >= t).mean() + (neg < t).mean()) / 2
        if acc > best_acc + 1e-9:
            best_t, best_acc = float(t), float(acc)
    # 在同样准确率的区间里取中点，更稳健
    ts = [t for t in np.linspace(0.0, 1.0, 201)
          if abs(((pos >= t).mean() + (neg < t).mean()) / 2 - best_acc) < 1e-9]
    best_t = float((min(ts) + max(ts)) / 2)
    return {"threshold": round(best_t, 3), "balanced_accuracy": round(best_acc, 3),
            "same_person": (len(pos), float(pos.mean()), float(pos.min())),
            "different_person": (len(neg), float(neg.mean()), float(neg.max()))}


# ---------------------------------------------------------------- 存储
SCHEMA = """
CREATE TABLE IF NOT EXISTS people(id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, created TEXT);
CREATE TABLE IF NOT EXISTS embeddings(
  id INTEGER PRIMARY KEY,
  person_id INTEGER NOT NULL REFERENCES people(id) ON DELETE CASCADE,
  model TEXT, source TEXT, speaker TEXT, dim INTEGER, vec BLOB, created TEXT);
CREATE INDEX IF NOT EXISTS idx_emb_src ON embeddings(source, speaker);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
"""

MAX_PER_PERSON = 400


def _now():
    return datetime.datetime.now().isoformat(timespec="seconds")


class VoiceDB:
    def __init__(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.con = sqlite3.connect(str(path))
        self.con.execute("PRAGMA foreign_keys=ON")
        self.con.executescript(SCHEMA)
        self._closed = False

    # -- 连接的生命周期
    # Windows 上没关掉的连接会一直占着 db 文件（删不掉、换不掉）：所以用完就关，
    # 也可以 `with VoiceDB(path) as db:`。
    def close(self) -> None:
        if self._closing_done():
            return
        try:
            self.con.close()
        finally:
            self._closed = True

    def _closing_done(self) -> bool:
        return bool(getattr(self, "_closed", True))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    def __del__(self):
        try:
            self.close()
        except Exception:      # 解释器退出时 sqlite 模块可能已经拆了：忽略
            pass

    # -- people
    def person_id(self, name: str, create=True):
        from .transcript import sanitize_name
        name = sanitize_name(name)
        r = self.con.execute("SELECT id FROM people WHERE name=?", (name,)).fetchone()
        if r:
            return r[0]
        if not create:
            return None
        cur = self.con.execute("INSERT INTO people(name, created) VALUES(?,?)", (name, _now()))
        self.con.commit()
        return cur.lastrowid

    def people(self):
        return self.con.execute(
            "SELECT p.name, COUNT(e.id), COUNT(DISTINCT e.source || '|' || e.speaker) "
            "FROM people p LEFT JOIN embeddings e ON e.person_id=p.id GROUP BY p.id ORDER BY p.name").fetchall()

    def rename(self, old, new):
        from .transcript import sanitize_name
        new = sanitize_name(new)
        if old == new:  # 防呆：自合并会因 CASCADE 清空全部声纹
            return
        if self.person_id(new, create=False):
            return self.merge(old, new)
        self.con.execute("UPDATE people SET name=? WHERE name=?", (new, old))
        self.con.commit()

    def merge(self, src, dst):
        from .transcript import sanitize_name
        dst = sanitize_name(dst)
        if src == dst:  # 防呆：同上
            return
        sid, did = self.person_id(src, create=False), self.person_id(dst)
        if sid is None:
            raise KeyError(src)
        self.con.execute("UPDATE embeddings SET person_id=? WHERE person_id=?", (did, sid))
        self.con.execute("DELETE FROM people WHERE id=?", (sid,))
        self.con.commit()

    def delete(self, name):
        self.con.execute("DELETE FROM people WHERE name=?", (name,))
        self.con.commit()

    # -- embeddings
    def remove_source_speaker(self, source, speaker):
        self.con.execute("DELETE FROM embeddings WHERE source=? AND speaker=?", (source, speaker))
        self.con.commit()

    def remove_source(self, source) -> int:
        """删除某份转写稿（source）留下的所有声纹。只清掉因此变成“一条声纹都没有”的人；返回删掉的声纹条数"""
        ids = [r[0] for r in self.con.execute("SELECT DISTINCT person_id FROM embeddings WHERE source=?", (source,))]
        n = self.con.execute("DELETE FROM embeddings WHERE source=?", (source,)).rowcount
        for pid in ids:
            self.con.execute("DELETE FROM people WHERE id=? AND id NOT IN (SELECT DISTINCT person_id FROM embeddings)", (pid,))
        self.con.commit()
        return n

    def add(self, name, vecs: np.ndarray, model, source, speaker):
        """标记/纠正：同一录音同一说话人的旧声纹会先被删除，再写入新的人名下"""
        self.remove_source_speaker(source, speaker)
        pid = self.person_id(name)
        now = _now()
        self.con.executemany(
            "INSERT INTO embeddings(person_id, model, source, speaker, dim, vec, created) VALUES(?,?,?,?,?,?,?)",
            [(pid, model, source, speaker, int(v.shape[0]), v.astype(np.float32).tobytes(), now) for v in vecs])
        # 控制每人声纹条数，删除最旧的
        self.con.execute(
            "DELETE FROM embeddings WHERE person_id=? AND id NOT IN "
            "(SELECT id FROM embeddings WHERE person_id=? ORDER BY id DESC LIMIT ?)", (pid, pid, MAX_PER_PERSON))
        self.con.commit()

    def rekey(self, source, old, new) -> None:
        """两位说话人并成一个人以后，把声纹库里 old 那几行改记到 new 名下（声纹还是同一个人的，不丢）"""
        self.con.execute("UPDATE embeddings SET speaker=? WHERE source=? AND speaker=?", (new, source, old))
        self.con.commit()

    def export_rows(self, pairs) -> list:
        """导出若干 (录音, 说话人) 在声纹库里的行，供“撤销”时放回去"""
        out = []
        for src, spk in pairs:
            for name, model, dim, vec, created in self.con.execute(
                    "SELECT p.name, e.model, e.dim, e.vec, e.created FROM embeddings e JOIN people p ON p.id=e.person_id "
                    "WHERE e.source=? AND e.speaker=?", (src, spk)):
                out.append({"source": src, "speaker": spk, "name": name, "model": model, "dim": dim,
                            "vec": base64.b64encode(vec).decode("ascii"), "created": created})
        return out

    def replace_rows(self, pairs, rows) -> None:
        """把这些 (录音, 说话人) 在声纹库里的行换成 rows（撤销 / 重做用）。随后清掉没有任何声纹的人"""
        for src, spk in pairs:
            self.con.execute("DELETE FROM embeddings WHERE source=? AND speaker=?", (src, spk))
        for r in rows:
            self.con.execute(
                "INSERT INTO embeddings(person_id, model, source, speaker, dim, vec, created) VALUES(?,?,?,?,?,?,?)",
                (self.person_id(r["name"]), r["model"], r["source"], r["speaker"], r["dim"],
                 base64.b64decode(r["vec"]), r["created"]))
        self.con.execute("DELETE FROM people WHERE id NOT IN (SELECT DISTINCT person_id FROM embeddings)")
        self.con.commit()

    def rows(self, model):
        out = []
        for name, src, spk, blob in self.con.execute(
                "SELECT p.name, e.source, e.speaker, e.vec FROM embeddings e JOIN people p ON p.id=e.person_id "
                "WHERE e.model=?", (model,)):
            out.append((name, src, spk, np.frombuffer(blob, dtype=np.float32)))
        return out

    def profiles(self, model, exclude_source=None) -> dict:
        by = defaultdict(list)
        for name, src, spk, vec in self.rows(model):
            if exclude_source and src == exclude_source:
                continue
            by[name].append(vec)
        return {n: np.stack(v) for n, v in by.items()}

    def other_models(self, model):
        return [r[0] for r in self.con.execute("SELECT DISTINCT model FROM embeddings WHERE model!=?", (model,))]

    # -- meta
    def get_meta(self, key, default=None):
        r = self.con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return r[0] if r else default

    def set_meta(self, key, value):
        self.con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES(?,?)", (key, str(value)))
        self.con.commit()

    def threshold(self, cfg) -> float:
        return float(self.get_meta("threshold", cfg["match_threshold"]))