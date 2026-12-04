"""声纹批量提取（GPU 路径）：形状必须对，批量结果必须和逐段一致，对不上就退回逐段。

背景：Embedder.embed_many 曾把 N 段音频叠成 (N, T) 交给 pyannote 的 Inference.__call__。后者把它当成
“N 个声道的一条音频”，只返回一个 256 维声纹；再被改形状成 (N, 256/N)。N=2、4、8、16（能整除 256）时
不报错，悄悄产生维度错误的“声纹”。

前半部分用假的 Inference 验证保护逻辑（只需要 numpy）；后半部分用真实的 pyannote 声纹模型验证批量结果
和逐段一致（需要 pyannote 和本机已缓存的模型，没有就跳过）。
"""
import os
import sys
import types
import unittest
from unittest import mock

import helpers  # noqa: F401   （把仓库根目录加进 sys.path）

try:
    import numpy as np
except ImportError:      # CI 的纯标准库环境：整个文件跳过
    np = None

DIM = 256


class FakeInference:
    """假的 pyannote Inference：embedding = 音频前 DIM 个采样；mode 控制批量接口的“行为”"""

    def __init__(self, mode="good"):
        self.mode = mode
        self.calls = []

    @staticmethod
    def _vec(chunk):
        v = np.zeros(DIM, dtype=np.float32)
        v[:min(DIM, len(chunk))] = chunk[:DIM]
        return v

    def __call__(self, file):
        wav = np.asarray(file["waveform"])
        self.calls.append(("call", wav.shape))
        if wav.ndim != 2 or wav.shape[0] != 1:
            # 真实的 Inference.__call__ 会把多声道混成一条，只给一个声纹：(N, T) 叠起来的输入在这里复现
            return self._vec(wav.mean(axis=0))
        return self._vec(wav[0])

    def infer(self, batch):
        batch = np.asarray(batch)
        self.calls.append(("infer", batch.shape))
        out = np.stack([self._vec(b[0]) for b in batch])
        if self.mode == "wrong_shape":
            return out[:, :DIM // len(batch)] if DIM % len(batch) == 0 else out[:, :7]
        if self.mode == "single_vector":
            return out[0]
        if self.mode == "different_values":
            return out[:, ::-1].copy()
        if self.mode == "nan":
            out[0, 0] = np.nan
        return out


def make_embedder(mode="good", device="cuda"):
    from voicenote.voiceprint import Embedder
    e = Embedder.__new__(Embedder)
    e.torch = types.SimpleNamespace(from_numpy=lambda a: a, device=lambda s: s)
    e.device = device
    e.inf = FakeInference(mode)
    e.dim = None
    e.batch_ok = True
    e.model_name = "fake"
    return e


def chunks(n, length=1600, seed=0):
    rng = np.random.default_rng(seed)
    return [rng.standard_normal(length).astype(np.float32) for _ in range(n)]


@unittest.skipIf(np is None, "没装 numpy")
class BatchGuardTest(unittest.TestCase):
    def reference(self, cs):
        e = make_embedder()
        return [e.embed(c) for c in cs]

    def test_good_batch_matches_single_for_every_n(self):
        for n in (2, 3, 4, 5, 8, 16, 20):
            with self.subTest(n=n):
                cs = chunks(n)
                e = make_embedder("good")
                got = e.embed_many(cs)
                self.assertEqual(len(got), n)
                for g, r in zip(got, self.reference(cs)):
                    self.assertEqual(g.shape, (DIM,))
                    self.assertAlmostEqual(float(np.dot(g, r)), 1.0, places=5)
                self.assertTrue(any(c[0] == "infer" for c in e.inf.calls), "应该真的走了批量")

    def test_batch_goes_through_infer_with_channel_axis(self):
        e = make_embedder("good")
        e.embed_many(chunks(4))
        infer = [c for c in e.inf.calls if c[0] == "infer"]
        self.assertEqual(infer[0][1], (4, 1, 1600))      # (N, 通道=1, 时间)，不是 (N, T)

    def test_wrong_shape_for_n_that_divides_256_falls_back_instead_of_storing_garbage(self):
        """原来的缺陷：N=2/4/8/16 时形状被悄悄改成 (N, 256/N)"""
        for n in (2, 4, 8, 16):
            with self.subTest(n=n):
                cs = chunks(n)
                e = make_embedder("wrong_shape")
                got = e.embed_many(cs)
                self.assertEqual([g.shape for g in got], [(DIM,)] * n)
                for g, r in zip(got, self.reference(cs)):
                    self.assertAlmostEqual(float(np.dot(g, r)), 1.0, places=5)

    def test_single_vector_result_falls_back(self):
        cs = chunks(4)
        got = make_embedder("single_vector").embed_many(cs)
        self.assertEqual([g.shape for g in got], [(DIM,)] * 4)

    def test_non_finite_result_falls_back(self):
        cs = chunks(3)
        got = make_embedder("nan").embed_many(cs)
        self.assertTrue(all(np.all(np.isfinite(g)) for g in got))

    def test_batch_that_disagrees_with_single_is_disabled_for_good(self):
        """形状对、数值不对（比如精度设置不同）：第一次就发现，之后不再用批量"""
        cs = chunks(4)
        e = make_embedder("different_values")
        got = e.embed_many(cs)
        for g, r in zip(got, self.reference(cs)):
            self.assertAlmostEqual(float(np.dot(g, r)), 1.0, places=5)
        self.assertFalse(e.batch_ok)
        before = len([c for c in e.inf.calls if c[0] == "infer"])
        e.embed_many(chunks(4, seed=1))
        self.assertEqual(len([c for c in e.inf.calls if c[0] == "infer"]), before, "关掉之后不该再调批量")

    def test_unequal_lengths_use_single_path(self):
        e = make_embedder("good")
        cs = [np.ones(1600, dtype=np.float32), np.ones(1700, dtype=np.float32)]
        got = e.embed_many(cs)
        self.assertEqual(len(got), 2)
        self.assertFalse(any(c[0] == "infer" for c in e.inf.calls))

    def test_cpu_never_uses_batch(self):
        e = make_embedder("good", device="cpu")
        e.embed_many(chunks(4))
        self.assertFalse(any(c[0] == "infer" for c in e.inf.calls))

    def test_empty_chunks_are_dropped(self):
        e = make_embedder("good")
        self.assertEqual(e.embed_many([]), [])
        got = e.embed_many([np.zeros(0, dtype=np.float32)] + chunks(2))
        self.assertEqual(len(got), 2)


# ---------------------------------------------------------------- 真实 pyannote 声纹模型
def _real_embedder():
    """本机已缓存的声纹模型；离线加载，加载不了（没装 / 没缓存）就返回 None"""
    try:
        import torch  # noqa: F401
        import pyannote.audio  # noqa: F401
    except Exception:
        return None
    from voicenote.config import DEFAULTS
    from voicenote.voiceprint import Embedder
    cfg = dict(DEFAULTS, device="auto")
    with mock.patch.dict(os.environ, {"HF_HUB_OFFLINE": "1"}):
        try:
            return Embedder(cfg)
        except Exception:
            return None


@unittest.skipIf(np is None, "没装 numpy")
class RealPyannoteTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.emb = _real_embedder()

    def setUp(self):
        if self.emb is None:
            self.skipTest("没有 pyannote 或本机没缓存声纹模型")

    def audio(self, n, seconds=5):
        rng = np.random.default_rng(7)
        return [(0.1 * rng.standard_normal(16000 * seconds)).astype(np.float32) for _ in range(n)]

    def test_real_batch_has_the_right_shape_and_matches_single(self):
        for n in (2, 3, 4, 8):
            with self.subTest(n=n):
                cs = self.audio(n)
                batch = self.emb._embed_batch(cs)
                self.assertIsNotNone(batch, "批量结果的形状应该是 (N, 维度)")
                single = [self.emb.embed(c) for c in cs]
                self.assertEqual(len(batch), n)
                for b, s in zip(batch, single):
                    self.assertEqual(b.shape, s.shape)
                    self.assertGreater(float(np.dot(b, s)), 0.99)

    def test_embed_many_never_returns_a_wrong_sized_vector(self):
        for n in (2, 4, 8, 16):
            with self.subTest(n=n):
                got = self.emb.embed_many(self.audio(n, seconds=2))
                self.assertEqual({g.shape for g in got}, {(self.emb.dim,)})


if __name__ == "__main__":
    unittest.main()
