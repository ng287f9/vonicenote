"""多连接下载模型：断点续传、分段校验、校验和。用一个本地假服务模拟 Hugging Face（只返回 Range 片段）。"""
import hashlib
import http.server
import json
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import helpers  # noqa: F401   （把仓库根目录加进 sys.path）

from voicenote import model_download as md

SMALL = 1 << 16        # 测试里把每段缩到 64 KB：1 MB 的假模型就有 16 段


class RangeServer:
    """只支持 Range 的静态文件服务；可以让指定的段一直失败 / 只失败一次 / 不认 Range"""

    def __init__(self, payload: bytes):
        self.payload = payload
        self.requests = []
        self.fail_starts = set()     # 这些起点的请求一直返回 500
        self.fail_once = set()       # 这些起点的请求只失败第一次
        self.ignore_range = False    # 不认 Range：永远回 200 + 整个文件
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                rng = self.headers.get("Range") or ""
                outer.requests.append(rng)
                start, end = 0, len(outer.payload) - 1
                if rng.startswith("bytes="):
                    a, _, b = rng[len("bytes="):].partition("-")
                    start = int(a)
                    end = int(b) if b else end
                end = min(end, len(outer.payload) - 1)
                if start in outer.fail_starts or start in outer.fail_once:
                    outer.fail_once.discard(start)
                    self.send_response(500)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if outer.ignore_range:
                    body = outer.payload
                    self.send_response(200)
                else:
                    body = outer.payload[start:end + 1]
                    self.send_response(206 if rng else 200)
                    self.send_header("Content-Range", f"bytes {start}-{end}/{len(outer.payload)}")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server.server_address[1]}/model.bin"

    def starts(self):
        return sorted(int(r[len("bytes="):].split("-")[0]) for r in self.requests if r.startswith("bytes="))

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class DownloadFileTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(md, "CHUNK", SMALL)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.payload = bytes(range(256)) * 4096          # 1 MB，16 段
        self.srv = RangeServer(self.payload)
        self.tmp = Path(tempfile.mkdtemp())
        self.dest = self.tmp / "model.bin"
        self.part = self.tmp / "model.bin.part"
        self.side = self.tmp / "model.bin.part.json"

    def tearDown(self):
        self.srv.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_download(self, **kw):
        return md.download_file(self.srv.url, self.dest, len(self.payload), workers=4, progress=None, **kw)

    def test_downloads_every_byte(self):
        self.run_download()
        self.assertEqual(self.dest.read_bytes(), self.payload)
        self.assertGreater(len(self.srv.requests), 1)      # 真的是分段下的
        self.assertFalse(self.part.exists())
        self.assertFalse(self.side.exists())               # 进度文件下完就清掉

    def test_failed_run_keeps_progress_and_the_next_run_only_fetches_the_rest(self):
        bad = 5 * SMALL
        self.srv.fail_starts = {bad}
        with self.assertRaises(IOError):
            self.run_download()
        self.assertFalse(self.dest.exists())               # 没下完，不能出现一个“成品”
        done = set(json.loads(self.side.read_text())["done"])
        self.assertNotIn(5, done)                          # 失败的那一段没有登记
        self.srv.requests.clear()
        self.srv.fail_starts = set()
        self.run_download()
        self.assertEqual(self.dest.read_bytes(), self.payload)
        refetched = {s // SMALL for s in self.srv.starts()}
        self.assertTrue(refetched.isdisjoint(done), "已经下完的段不该重下")
        self.assertIn(5, refetched)

    def test_a_presized_part_without_progress_is_not_trusted(self):
        """原来的缺陷：失败后 .part 已经被撑到完整大小（全是零），重试把它当成下完了"""
        self.part.write_bytes(b"\0" * len(self.payload))
        self.run_download()
        self.assertEqual(self.dest.read_bytes(), self.payload)    # 不是一个全零文件
        self.assertEqual(len(self.srv.starts()), len(self.payload) // SMALL)   # 每一段都重新下了

    def test_progress_for_a_different_file_is_ignored(self):
        self.part.write_bytes(b"\0" * len(self.payload))
        self.side.write_text(json.dumps({"size": len(self.payload) + 1, "chunk": SMALL, "done": [0, 1, 2]}))
        self.run_download()
        self.assertEqual(self.dest.read_bytes(), self.payload)

    def test_corrupt_progress_file_falls_back_to_a_full_download(self):
        self.part.write_bytes(b"\0" * len(self.payload))
        self.side.write_text("{ not json")
        self.run_download()
        self.assertEqual(self.dest.read_bytes(), self.payload)

    def test_transient_error_is_retried(self):
        self.srv.fail_once = {3 * SMALL}
        self.run_download()
        self.assertEqual(self.dest.read_bytes(), self.payload)

    def test_server_ignoring_range_is_an_error_not_a_corrupt_model(self):
        self.srv.ignore_range = True
        with self.assertRaises(IOError):
            md.download_file(self.srv.url, self.dest, len(self.payload), workers=1, progress=None)
        self.assertFalse(self.dest.exists())

    def test_checksum_must_match(self):
        good = hashlib.sha256(self.payload).hexdigest()
        self.run_download(sha256=good)
        self.assertEqual(self.dest.read_bytes(), self.payload)

    def test_wrong_checksum_deletes_the_download(self):
        with self.assertRaises(IOError) as ctx:
            self.run_download(sha256="0" * 64)
        self.assertIn("校验失败", str(ctx.exception))
        self.assertFalse(self.dest.exists())
        self.assertFalse(self.part.exists())
        self.assertFalse(self.side.exists())

    def test_existing_complete_file_is_not_downloaded_again(self):
        self.dest.write_bytes(self.payload)
        self.run_download()
        self.assertEqual(self.srv.requests, [])

    def test_existing_bad_model_of_correct_size_is_replaced(self):
        self.dest.write_bytes(b"\0" * len(self.payload))
        self.run_download(sha256=hashlib.sha256(self.payload).hexdigest())
        self.assertEqual(self.dest.read_bytes(), self.payload)
        self.assertTrue(self.srv.requests)

    def test_size_mismatch_is_reported(self):
        with self.assertRaises(IOError):
            md.download_file(self.srv.url, self.dest, len(self.payload) + 10, workers=4, progress=None)
        self.assertFalse(self.dest.exists())


class RepoNameTest(unittest.TestCase):
    def test_known_aliases(self):
        self.assertEqual(md.resolve_repo("large-v3-turbo"), "mobiuslabsgmbh/faster-whisper-large-v3-turbo")
        self.assertEqual(md.resolve_repo("turbo"), "mobiuslabsgmbh/faster-whisper-large-v3-turbo")
        self.assertEqual(md.resolve_repo("small"), "Systran/faster-whisper-small")

    def test_owner_repo_passes_through(self):
        self.assertEqual(md.resolve_repo("someone/some-model"), "someone/some-model")

    def test_list_files_returns_sha256_for_lfs_files(self):
        info = {"siblings": [
            {"rfilename": "model.bin", "size": 10, "lfs": {"sha256": "ab" * 32, "size": 10}},
            {"rfilename": "config.json", "size": 5},
            {"rfilename": "README.md", "size": 1},          # 不需要
            {"rfilename": "sub/other.bin", "size": 3},      # 子目录里的不要
        ]}

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps(info).encode()

        with mock.patch.object(md, "_get", return_value=Resp()):
            files = md.list_files("owner/repo")
        self.assertEqual(files, [("config.json", 5, ""), ("model.bin", 10, "ab" * 32)])


if __name__ == "__main__":
    unittest.main()
