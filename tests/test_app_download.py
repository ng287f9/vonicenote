"""多连接下载模型：断点续传、分段校验。用一个本地假服务模拟 Hugging Face（只返回 Range 片段）。"""
import hashlib
import http.server
import threading
import unittest
from pathlib import Path
import tempfile

import helpers  # noqa: F401   （把仓库根目录加进 sys.path）

from voicenote import model_download as md


class RangeServer:
    """只支持 Range 的静态文件服务，用来验证分段下载"""

    def __init__(self, payload: bytes, stall_at=None):
        self.payload = payload
        self.requests = []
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
                body = outer.payload[start:end + 1]
                self.send_response(206 if rng else 200)
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(outer.payload)}")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_HEAD(self):
                self.send_response(200)
                self.send_header("Content-Length", str(len(outer.payload)))
                self.end_headers()

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server.server_address[1]}/model.bin"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class DownloadFileTest(unittest.TestCase):
    def setUp(self):
        self.payload = bytes(range(256)) * 36864     # 9 MB：跨好几个段，才能真正验证分段下
        self.srv = RangeServer(self.payload)
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        self.srv.close()
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_downloads_every_byte(self):
        dest = self.tmp / "model.bin"
        md.download_file(self.srv.url, dest, len(self.payload), workers=4, progress=None)
        self.assertEqual(hashlib.sha1(dest.read_bytes()).hexdigest(),
                         hashlib.sha1(self.payload).hexdigest())
        self.assertGreater(len(self.srv.requests), 1)      # 真的是分段下的
        self.assertFalse(dest.with_name("model.bin.part").exists())

    def test_resumes_from_partial_file(self):
        dest = self.tmp / "model.bin"
        part = dest.with_name("model.bin.part")
        half = len(self.payload) // 2
        part.write_bytes(self.payload[:half])               # 上次下到一半（同一段里）
        md.download_file(self.srv.url, dest, len(self.payload), workers=4, progress=None)
        self.assertEqual(dest.read_bytes(), self.payload)
        starts = [int(r[len("bytes="):].split("-")[0]) for r in self.srv.requests if r.startswith("bytes=")]
        self.assertTrue(starts)
        self.assertGreaterEqual(min(starts), half)          # 已经有的前半段不重下

    def test_existing_complete_file_is_not_downloaded_again(self):
        dest = self.tmp / "model.bin"
        dest.write_bytes(self.payload)
        md.download_file(self.srv.url, dest, len(self.payload), workers=4, progress=None)
        self.assertEqual(self.srv.requests, [])

    def test_size_mismatch_is_reported(self):
        dest = self.tmp / "model.bin"
        with self.assertRaises(IOError):
            md.download_file(self.srv.url, dest, len(self.payload) + 10, workers=4, progress=None)


class RepoNameTest(unittest.TestCase):
    def test_known_aliases(self):
        self.assertEqual(md.resolve_repo("large-v3-turbo"), "mobiuslabsgmbh/faster-whisper-large-v3-turbo")
        self.assertEqual(md.resolve_repo("turbo"), "mobiuslabsgmbh/faster-whisper-large-v3-turbo")
        self.assertEqual(md.resolve_repo("small"), "Systran/faster-whisper-small")

    def test_owner_repo_passes_through(self):
        self.assertEqual(md.resolve_repo("someone/some-model"), "someone/some-model")


if __name__ == "__main__":
    unittest.main()