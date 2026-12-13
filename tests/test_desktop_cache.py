import json
import os
import unittest
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch
from urllib.parse import urlsplit
from wsgiref.util import setup_testing_defaults

from backend import __main__ as launcher


class DesktopCacheTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(dir=Path(__file__).resolve().parent)))
        self.index = self.root / "index.html"
        self.index.write_bytes(b"<html>desktop</html>")
        self.storage = self.root / "state" / "webview"
        self.profile = self.storage / "EBWebView" / "Default"
        self.stamp = self.storage / ".frontend-stamp"
        self.local_storage = self.profile / "Local Storage" / "preferences"
        self.local_storage.parent.mkdir(parents=True)
        self.local_storage.write_bytes(b"theme=dark;glass=on")

    def make_caches(self):
        for name in ("Cache", "Code Cache"):
            cache = self.profile / name
            cache.mkdir()
            (cache / "entry").write_bytes(b"stale")

    def assert_caches_cleared(self):
        self.assertFalse((self.profile / "Cache").exists())
        self.assertFalse((self.profile / "Code Cache").exists())
        self.assertEqual(self.local_storage.read_bytes(), b"theme=dark;glass=on")
        info = self.index.stat()
        self.assertEqual(self.stamp.read_text(encoding="ascii"), f"{info.st_mtime_ns}:{info.st_size}")

    def test_clears_both_caches_on_first_run_and_skips_matching_stamp(self):
        self.make_caches()
        self.assertTrue(launcher._clear_stale_webview_cache(self.storage, self.index))
        self.assert_caches_cleared()

        self.make_caches()
        stamp_mtime = self.stamp.stat().st_mtime_ns
        self.assertFalse(launcher._clear_stale_webview_cache(self.storage, self.index))
        for name in ("Cache", "Code Cache"):
            self.assertEqual((self.profile / name / "entry").read_bytes(), b"stale")
        self.assertEqual(self.stamp.stat().st_mtime_ns, stamp_mtime)

    def test_mtime_or_size_change_invalidates_both_caches(self):
        launcher._clear_stale_webview_cache(self.storage, self.index)
        self.make_caches()
        info = self.index.stat()
        os.utime(self.index, ns=(info.st_atime_ns, info.st_mtime_ns + 2_000_000_000))
        self.assertEqual(self.index.stat().st_size, info.st_size)
        self.assertTrue(launcher._clear_stale_webview_cache(self.storage, self.index))
        self.assert_caches_cleared()

        self.make_caches()
        info = self.index.stat()
        self.index.write_bytes(b"<html>updated desktop</html>")
        os.utime(self.index, ns=(info.st_atime_ns, info.st_mtime_ns))
        self.assertEqual(self.index.stat().st_mtime_ns, info.st_mtime_ns)
        self.assertTrue(launcher._clear_stale_webview_cache(self.storage, self.index))
        self.assert_caches_cleared()

    def test_skips_symlinked_cache_and_junction_ancestor(self):
        self.make_caches()
        cache = self.profile / "Cache"
        code_cache = self.profile / "Code Cache"
        with patch.object(Path, "is_symlink", autospec=True, side_effect=lambda path: path == cache):
            self.assertTrue(launcher._clear_stale_webview_cache(self.storage, self.index))
        self.assertEqual((cache / "entry").read_bytes(), b"stale")
        self.assertFalse(code_cache.exists())
        self.assertFalse(self.stamp.exists())

        with patch.object(Path, "is_junction", autospec=True, side_effect=lambda path: path == self.profile):
            self.assertTrue(launcher._clear_stale_webview_cache(self.storage, self.index))
        self.assertEqual((cache / "entry").read_bytes(), b"stale")
        self.assertFalse(self.stamp.exists())

    def test_locked_cache_leaves_stamp_unchanged_until_retry(self):
        launcher._clear_stale_webview_cache(self.storage, self.index)
        original_stamp = self.stamp.read_bytes()
        self.index.write_bytes(b"<html>new build</html>")
        self.make_caches()
        with patch.object(launcher.shutil, "rmtree", side_effect=PermissionError("cache is locked")):
            self.assertTrue(launcher._clear_stale_webview_cache(self.storage, self.index))
        self.assertEqual(self.stamp.read_bytes(), original_stamp)
        self.assertTrue((self.profile / "Cache").is_dir())
        self.assertTrue(launcher._clear_stale_webview_cache(self.storage, self.index))
        self.assert_caches_cleared()

    def test_desktop_cleans_before_start_and_accepts_webview_without_http(self):
        self.make_caches()
        webview = SimpleNamespace(create_window=Mock(return_value=MagicMock()), start=Mock())
        webview.start.side_effect = lambda **kwargs: self.assert_caches_cleared()
        with patch.object(launcher, "ROOT", self.root), patch.object(launcher, "set_process_app_id"):
            launcher._desktop(webview, Mock(), Mock(), self.index)
        self.assertNotIn("server", webview.start.call_args.kwargs)
        self.assertFalse(webview.start.call_args.kwargs["private_mode"])
        self.assertEqual(webview.start.call_args.kwargs["storage_path"], str(self.storage))


class DesktopStaticServerTests(unittest.TestCase):
    def test_bottle_serves_uncacheable_files_and_preserves_js_bridge(self):
        try:
            import webview
        except ImportError as exc:
            self.skipTest(f"Optional pywebview dependency unavailable: {exc}")

        root = Path(self.enterContext(TemporaryDirectory(dir=Path(__file__).resolve().parent)))
        index = root / "index.html"
        index.write_bytes(b"<html>desktop</html>")
        assets = root / "assets"
        assets.mkdir()
        script = assets / "index-test.js"
        script.write_bytes(b"console.log('desktop')")
        webview_mock = SimpleNamespace(http=webview.http, create_window=Mock(return_value=MagicMock()), start=Mock())
        with patch.object(launcher, "ROOT", root), patch.object(launcher, "set_process_app_id"):
            launcher._desktop(webview_mock, Mock(), Mock(), index)
        server_cls = webview_mock.start.call_args.kwargs["server"]
        self.assertTrue(issubclass(server_cls, webview.http.BottleServer))

        port = launcher.DEFAULT_DESKTOP_HTTP_PORT
        with patch.object(webview.http.bottle, "run") as run:
            address, common_path, server = webview.http.start_server([str(index)], port, server_cls)
            server.thread.join(2)
            app = run.call_args.kwargs["app"]
        self.assertEqual(urlsplit(address).port, server.port)
        self.assertGreater(server.port, 0)
        self.assertEqual(Path(common_path), root)

        for path, expected in (("/index.html", index.read_bytes()), ("/assets/index-test.js", script.read_bytes())):
            with self.subTest(path=path):
                status, headers, body = self.request(app, path)
                self.assertEqual((status, body), ("200 OK", expected))
                self.assert_no_cache(headers)
                self.assertNotIn("Access-Control-Allow-Origin", headers)
                status, headers, body = self.request(app, path, HTTP_IF_NONE_MATCH=headers["Etag"])
                self.assertEqual((status, body), ("304 Not Modified", b""))
                self.assert_no_cache(headers)

        server.js_callback["window"] = lambda payload: {"result": payload["value"]}
        status, headers, body = self.request(app, urlsplit(server.js_api_endpoint).path,
                                             payload={"uid": "window", "value": 42})
        self.assertEqual((status, json.loads(body)), ("200 OK", {"result": 42}))
        self.assertNotIn("Access-Control-Allow-Origin", headers)

    def assert_no_cache(self, headers):
        self.assertEqual(headers["Cache-Control"], "no-cache, no-store, must-revalidate")
        self.assertEqual(headers["Pragma"], "no-cache")
        self.assertEqual(headers["Expires"], "0")

    @staticmethod
    def request(app, path, payload=None, **request_headers):
        environ = {"PATH_INFO": path, **request_headers}
        setup_testing_defaults(environ)
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            environ.update(REQUEST_METHOD="POST", CONTENT_LENGTH=str(len(data)))
            environ["wsgi.input"] = BytesIO(data)
        response = []

        def start_response(status, headers, exc_info=None):
            response.extend((status, dict(headers)))

        body = app(environ, start_response)
        try:
            return (*response, b"".join(body))
        finally:
            if hasattr(body, "close"):
                body.close()
