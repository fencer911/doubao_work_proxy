import importlib.util
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import URLError
from urllib.request import urlopen

os.environ.setdefault("NO_PROXY", "127.0.0.1,localhost")

SOURCE = Path(os.environ.get('MEDIA_SOURCE', str(Path(__file__).resolve().parents[1] / 'src/doubao_media_proxy.py')))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
spec = importlib.util.spec_from_file_location('video_transcode', SOURCE)
media = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = media
spec.loader.exec_module(media)

from doubao_proxy import transcode  # noqa: E402
from doubao_proxy.server import make_handler  # noqa: E402


def config(directory="", base_url="", upload_asset=False):
    return SimpleNamespace(
        transcode_download_dir=directory,
        transcode_download_base_url=base_url,
        transcode_upload_asset=upload_asset,
        ark_access_key="ak-test" if upload_asset else "",
        ark_secret_key="sk-test" if upload_asset else "",
        ark_session_token="",
    )


def make_sample(path, width=720, height=1280, with_audio=False):
    exe = transcode._ffmpeg_exe()
    import subprocess
    command = [
        exe, "-y", "-loglevel", "error",
        "-f", "lavfi", "-i", f"testsrc2=size={width}x{height}:rate=25:duration=1",
    ]
    if with_audio:
        command += ["-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-shortest"]
    command += ["-pix_fmt", "yuv420p"]
    if with_audio:
        command += ["-c:a", "aac", "-b:a", "64k"]
    command.append(str(path))
    completed = subprocess.run(command, capture_output=True, timeout=120)
    if completed.returncode != 0:
        raise RuntimeError(completed.stderr.decode("utf-8", "replace")[-400:])


def video_dimensions(path):
    exe = transcode._ffmpeg_exe()
    import subprocess
    completed = subprocess.run([exe, "-i", str(path)], capture_output=True, timeout=60)
    match = re.search(rb"(\d{2,5})x(\d{2,5})", completed.stderr)
    return (int(match.group(1)), int(match.group(2))) if match else None


def has_audio(path):
    exe = transcode._ffmpeg_exe()
    import subprocess
    completed = subprocess.run(
        [exe, "-hide_banner", "-i", str(path)], capture_output=True, timeout=60
    )
    return b"Audio:" in completed.stderr


class SourceServer:
    def __init__(self, payload, content_type="video/mp4"):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                outer.hits += 1
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, fmt, *args):
                pass

        self.hits = 0
        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/source.mp4"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


@unittest.skipUnless(transcode._ffmpeg_exe(), "ffmpeg binary required")
class FinalizeVideo(unittest.TestCase):
    def test_480p_transcodes_replaces_urls_and_reports_meta(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sample = tmp_path / "sample.mp4"
            make_sample(sample)
            source = SourceServer(sample.read_bytes())
            try:
                download_dir = tmp_path / "downloads"
                cfg = config(str(download_dir), "http://example.test/files")
                result = {"video_urls": [source.url], "urls": [source.url],
                          "media_urls": [source.url], "conversation_id": "cgt-dbw-test1"}
                transcode.finalize_video(cfg, {"resolution": "480p"}, result)
            finally:
                source.stop()
            # 先远程探测（读 moov）再整段下载，源站至少被访问两次。
            self.assertGreaterEqual(source.hits, 2)
            (name,) = download_dir.iterdir()
            self.assertTrue(transcode.safe_download_name(name.name))
            self.assertEqual(video_dimensions(name), (480, 854))
            self.assertEqual(result["video_meta"]["width"], 480)
            self.assertEqual(result["video_meta"]["height"], 854)
            self.assertIsNotNone(result["video_meta"]["duration"])
            expected = f"http://example.test/files/{name.name}"
            for key in ("video_urls", "urls", "media_urls"):
                self.assertEqual(result[key], [expected])

    def test_non_480p_keeps_url_but_reports_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sample = tmp_path / "sample.mp4"
            make_sample(sample)
            source = SourceServer(sample.read_bytes())
            try:
                cfg = config(str(tmp_path / "downloads"), "http://example.test/files")
                result = {"video_urls": [source.url], "urls": [source.url]}
                transcode.finalize_video(cfg, {"resolution": "720p"}, result)
            finally:
                source.stop()
            self.assertEqual(result["video_urls"], [source.url])
            self.assertEqual(result["video_meta"]["width"], 720)
            self.assertEqual(result["video_meta"]["height"], 1280)
            self.assertIsNotNone(result["video_meta"]["duration"])

    def test_generate_audio_false_strips_track(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sample = tmp_path / "sample.mp4"
            make_sample(sample, with_audio=True)
            self.assertTrue(has_audio(sample))
            source = SourceServer(sample.read_bytes())
            try:
                download_dir = tmp_path / "downloads"
                cfg = config(str(download_dir), "http://example.test/files")
                result = {"video_urls": [source.url],
                          "conversation_id": "cgt-dbw-audio"}
                transcode.finalize_video(
                    cfg, {"resolution": "720p", "generate_audio": False}, result
                )
            finally:
                source.stop()
            (name,) = download_dir.iterdir()
            self.assertTrue(name.name.endswith("-noaudio.mp4"), name.name)
            self.assertFalse(has_audio(name))
            self.assertEqual(video_dimensions(name), (720, 1280))
            self.assertEqual(result["video_urls"],
                             [f"http://example.test/files/{name.name}"])

    def test_audio_off_on_silent_source_keeps_original_url(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sample = tmp_path / "sample.mp4"
            make_sample(sample)
            self.assertFalse(has_audio(sample))
            source = SourceServer(sample.read_bytes())
            try:
                download_dir = tmp_path / "downloads"
                cfg = config(str(download_dir), "http://example.test/files")
                result = {"video_urls": [source.url], "urls": [source.url],
                          "conversation_id": "cgt-dbw-silent"}
                transcode.finalize_video(
                    cfg, {"resolution": "720p", "generate_audio": False}, result
                )
            finally:
                source.stop()
            self.assertEqual(result["video_urls"], [source.url])
            self.assertEqual(result["urls"], [source.url])
            self.assertFalse(download_dir.exists())
            self.assertEqual(result["video_meta"]["width"], 720)
            self.assertEqual(result["video_meta"]["height"], 1280)

    def test_480p_on_small_source_keeps_original_url(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sample = tmp_path / "sample.mp4"
            make_sample(sample, width=480, height=854)
            source = SourceServer(sample.read_bytes())
            try:
                download_dir = tmp_path / "downloads"
                cfg = config(str(download_dir), "http://example.test/files")
                result = {"video_urls": [source.url], "conversation_id": "cgt-dbw-small"}
                transcode.finalize_video(cfg, {"resolution": "480p"}, result)
            finally:
                source.stop()
            self.assertEqual(result["video_urls"], [source.url])
            self.assertFalse(download_dir.exists())
            self.assertEqual(result["video_meta"]["width"], 480)
            self.assertEqual(result["video_meta"]["height"], 854)

    def test_480p_on_silent_source_omits_noaudio_suffix(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sample = tmp_path / "sample.mp4"
            make_sample(sample)
            self.assertFalse(has_audio(sample))
            source = SourceServer(sample.read_bytes())
            try:
                download_dir = tmp_path / "downloads"
                cfg = config(str(download_dir), "http://example.test/files")
                result = {"video_urls": [source.url], "conversation_id": "cgt-dbw-8"}
                transcode.finalize_video(
                    cfg, {"resolution": "480p", "generate_audio": False}, result
                )
            finally:
                source.stop()
            (name,) = download_dir.iterdir()
            self.assertEqual(name.name, "cgt-dbw-8-480p.mp4")
            self.assertEqual(video_dimensions(name), (480, 854))
            self.assertFalse(has_audio(name))

    def test_return_last_frame_hosts_jpg_matching_video(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sample = tmp_path / "sample.mp4"
            make_sample(sample)
            source = SourceServer(sample.read_bytes())
            try:
                download_dir = tmp_path / "downloads"
                cfg = config(str(download_dir), "http://example.test/files")
                result = {"video_urls": [source.url],
                          "conversation_id": "cgt-dbw-last"}
                transcode.finalize_video(
                    cfg, {"resolution": "720p", "return_last_frame": True}, result
                )
            finally:
                source.stop()
            frame_url = result["last_frame_url"]
            self.assertTrue(frame_url.startswith("http://example.test/files/"))
            frame_name = frame_url.rsplit("/", 1)[1]
            self.assertTrue(frame_name.endswith("-last.jpg"), frame_name)
            frame_path = download_dir / frame_name
            self.assertTrue(frame_path.is_file())
            self.assertEqual(video_dimensions(frame_path), (720, 1280))
            self.assertEqual(result["video_meta"]["width"], 720)

    def test_480p_and_audio_off_combined_suffix(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sample = tmp_path / "sample.mp4"
            make_sample(sample, with_audio=True)
            source = SourceServer(sample.read_bytes())
            try:
                download_dir = tmp_path / "downloads"
                cfg = config(str(download_dir), "http://example.test/files")
                result = {"video_urls": [source.url],
                          "conversation_id": "cgt-dbw-7"}
                transcode.finalize_video(
                    cfg, {"resolution": "480p", "generate_audio": False}, result
                )
            finally:
                source.stop()
            (name,) = download_dir.iterdir()
            self.assertEqual(name.name, "cgt-dbw-7-480p-noaudio.mp4")
            self.assertEqual(video_dimensions(name), (480, 854))
            self.assertFalse(has_audio(name))

    def test_output_format_mov_remuxes_to_mov(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sample = tmp_path / "sample.mp4"
            make_sample(sample, with_audio=True)
            source = SourceServer(sample.read_bytes())
            try:
                download_dir = tmp_path / "downloads"
                cfg = config(str(download_dir), "http://example.test/files")
                result = {"video_urls": [source.url],
                          "conversation_id": "cgt-dbw-mov"}
                transcode.finalize_video(
                    cfg, {"resolution": "720p", "output_format": "mov"}, result
                )
            finally:
                source.stop()
            (name,) = download_dir.iterdir()
            self.assertTrue(name.name.endswith("-mov.mov"), name.name)
            self.assertEqual(video_dimensions(name), (720, 1280))
            self.assertTrue(has_audio(name))
            self.assertEqual(result["video_urls"],
                             [f"http://example.test/files/{name.name}"])

    def test_unconfigured_transcode_disabled(self):
        original = {"video_urls": ["https://upstream/v.mp4"]}
        transcode.finalize_video(config(), {"resolution": "480p"}, original)
        self.assertEqual(original["video_urls"], ["https://upstream/v.mp4"])
        self.assertNotIn("video_meta", original)

    def test_download_failure_keeps_original(self):
        original = {"video_urls": ["https://upstream/unreachable.mp4"], "urls": [], "media_urls": []}
        with tempfile.TemporaryDirectory() as tmp:
            cfg = config(tmp, "http://example.test/files")
            with patch("doubao_proxy.reference_media.urlopen", side_effect=URLError("refused")):
                transcode.finalize_video(cfg, {"resolution": "480p"}, original)
        self.assertEqual(original["video_urls"], ["https://upstream/unreachable.mp4"])

    def test_failed_status_untouched(self):
        original = {"status": "failed", "video_urls": ["https://upstream/v.mp4"]}
        with tempfile.TemporaryDirectory() as tmp:
            cfg = config(tmp, "http://example.test/files")
            transcode.finalize_video(cfg, {"resolution": "480p"}, original)
        self.assertEqual(original["video_urls"], ["https://upstream/v.mp4"])

    def test_480p_with_asset_upload_returns_tos_url(self):
        FakeClient, calls = make_ark_client()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sample = tmp_path / "sample.mp4"
            make_sample(sample)
            source = SourceServer(sample.read_bytes())
            try:
                cfg = config(str(tmp_path / "downloads"), "http://example.test/files",
                             upload_asset=True)
                result = {"video_urls": [source.url], "conversation_id": "cgt-dbw-test2"}
                with patch.object(transcode.doubao_ark_assets, "ArkAssetClient", FakeClient):
                    transcode.finalize_video(cfg, {"resolution": "480p"}, result)
            finally:
                source.stop()
            (url,) = result["video_urls"]
            self.assertEqual(url, "https://tos/signed.mp4")
            create = next(call for call in calls if call[0] == "create_asset")
            self.assertEqual(create[1], "group-existing")
            self.assertTrue(create[2].startswith("http://example.test/files/"))
            self.assertTrue(create[2].endswith("-480p.mp4"))
            self.assertEqual(create[3], "Video")


def make_ark_client(*, configured=True, group_id="group-existing",
                    create_error=None, states=None):
    calls = []
    base = list(states or [("Active", "https://tos/signed.mp4")])
    pending = list(base)

    class FakeClient:
        def __init__(self, **kwargs):
            self.configured = configured
            calls.append(("init", kwargs))

        def find_group_by_name(self, name):
            calls.append(("find_group", name))
            return group_id

        def create_asset(self, group, url, asset_type, name=""):
            calls.append(("create_asset", group, url, asset_type, name))
            if create_error:
                raise create_error
            return {"Id": "asset-new-1", "Status": "Processing"}

        def get_asset(self, asset_id):
            calls.append(("get_asset", asset_id))
            if not pending:
                pending.extend(base)
            status, url = pending.pop(0)
            return {"Status": status, "URL": url}

    return FakeClient, calls


class AssetUpload(unittest.TestCase):
    def setUp(self):
        transcode._asset_group_id = ""
        transcode._asset_next_slot = 0.0

    def upload(self, result):
        cfg = config("unused", "http://example.test/files", upload_asset=True)
        transcode._upload_asset_url(cfg, result, result["video_urls"][0], "abc-480p.mp4")

    def test_upload_replaces_files_url_with_tos_url(self):
        FakeClient, calls = make_ark_client()
        result = {"video_urls": ["http://example.test/files/abc-480p.mp4"]}
        with patch.object(transcode.doubao_ark_assets, "ArkAssetClient", FakeClient):
            self.upload(result)
        self.assertEqual(result["video_urls"], ["https://tos/signed.mp4"])
        self.assertEqual([call[0] for call in calls],
                         ["init", "find_group", "create_asset", "get_asset"])
        create = calls[2]
        self.assertEqual(create[1], "group-existing")
        self.assertEqual(create[2], "http://example.test/files/abc-480p.mp4")
        self.assertEqual(create[3], "Video")

    def test_upload_polls_until_active(self):
        FakeClient, _ = make_ark_client(
            states=[("Processing", ""), ("Active", "https://tos/late.mp4")])
        result = {"video_urls": ["http://example.test/files/abc-480p.mp4"]}
        with patch.object(transcode.doubao_ark_assets, "ArkAssetClient", FakeClient), \
             patch.object(transcode, "_ASSET_ACTIVE_POLL_SECONDS", 0):
            self.upload(result)
        self.assertEqual(result["video_urls"], ["https://tos/late.mp4"])

    def test_upload_failure_keeps_files_url(self):
        FakeClient, _ = make_ark_client(create_error=RuntimeError("QuotaSharedPoolExceeded"))
        result = {"video_urls": ["http://example.test/files/abc-480p.mp4"]}
        with patch.object(transcode.doubao_ark_assets, "ArkAssetClient", FakeClient):
            self.upload(result)
        self.assertEqual(result["video_urls"], ["http://example.test/files/abc-480p.mp4"])

    def test_asset_failed_status_keeps_files_url(self):
        FakeClient, _ = make_ark_client(states=[("Failed", "")])
        result = {"video_urls": ["http://example.test/files/abc-480p.mp4"]}
        with patch.object(transcode.doubao_ark_assets, "ArkAssetClient", FakeClient):
            self.upload(result)
        self.assertEqual(result["video_urls"], ["http://example.test/files/abc-480p.mp4"])

    def test_volc_unconfigured_keeps_files_url(self):
        FakeClient, calls = make_ark_client(configured=False)
        result = {"video_urls": ["http://example.test/files/abc-480p.mp4"]}
        with patch.object(transcode.doubao_ark_assets, "ArkAssetClient", FakeClient):
            self.upload(result)
        self.assertEqual(result["video_urls"], ["http://example.test/files/abc-480p.mp4"])
        self.assertEqual([call[0] for call in calls], ["init"])

    def test_group_resolution_cached_across_uploads(self):
        FakeClient, calls = make_ark_client()
        result = {"video_urls": ["http://example.test/files/abc-480p.mp4"]}
        with patch.object(transcode.doubao_ark_assets, "ArkAssetClient", FakeClient):
            self.upload(result)
            self.upload(result)
        self.assertEqual([call[0] for call in calls].count("find_group"), 1)


class FilesRoute(unittest.TestCase):
    def run(self, result=None):
        with tempfile.TemporaryDirectory() as tmp:
            self.tmp = Path(tmp)
            self.handler = make_handler(SimpleNamespace(config=config(str(self.tmp))), "")
            self.httpd = HTTPServer(("127.0.0.1", 0), self.handler)
            self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
            threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
            try:
                super().run(result)
            finally:
                self.httpd.shutdown()
                self.httpd.server_close()

    def get(self, path):
        return urlopen(self.base + path, timeout=5)

    def test_serves_file_with_mp4_content_type(self):
        payload = b"0123456789abcdef"
        (self.tmp / "abc-480p.mp4").write_bytes(payload)
        with self.get("/files/abc-480p.mp4") as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers["Content-Type"], "video/mp4")
            self.assertEqual(int(response.headers["Content-Length"]), len(payload))
            self.assertEqual(response.read(), payload)

    def test_serves_jpg_with_image_content_type(self):
        payload = b"\xff\xd8\xff\xe0jfif-fake-jpeg"
        (self.tmp / "abc-last.jpg").write_bytes(payload)
        with self.get("/files/abc-last.jpg") as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers["Content-Type"], "image/jpeg")
            self.assertEqual(response.read(), payload)

    def test_missing_file_404(self):
        with self.assertRaises(Exception) as ctx:
            self.get("/files/missing-480p.mp4")
        self.assertIn("404", str(ctx.exception))

    def test_traversal_blocked(self):
        for path in ("/files/../secret.mp4", "/files/..%2Fsecret.mp4", "/files/.tmp-x.mp4"):
            with self.assertRaises(Exception) as ctx:
                self.get(path)
            self.assertIn("404", str(ctx.exception), path)


if __name__ == "__main__":
    unittest.main()
