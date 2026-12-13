import asyncio
import hashlib
import io
import json
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, Mock, patch

import updater

DATA = b"mock installer bytes"
SHA = hashlib.sha256(DATA).hexdigest()
URL = updater.ALLOWED_RELEASE_PREFIX + "v1.3.0/Sonder-Setup.exe"
RELEASE = {
    "version": "1.3.0",
    "release_name": "Sonder",
    "release_url": updater.RELEASES_WEB_URL,
    "asset_name": updater.INSTALLER_ASSET_NAME,
    "asset_url": URL,
    "expected_sha256": SHA,
    "asset_size": len(DATA),
}


class ReleaseTests(unittest.TestCase):
    def test_only_strictly_newer_versions(self):
        for candidate, current, newer in [
            ("1.2", "v1.2.0", False),
            ("v1.10.0", "1.9.9", True),
            ("1.2.0-rc.2", "1.2.0", False),
            ("1.2.0-rc.10", "1.2.0-rc.2", True),
            ("garbage", "1.2.0", False),
            ("v1.1.0", "1.2.0", False),
        ]:
            with self.subTest(candidate=candidate):
                self.assertEqual(updater.is_newer_version(candidate, current), newer)

    def test_release_eligibility_and_digest(self):
        manager = updater.UpdateManager("1.2.0", True, False)
        asset = {"name": "Sonder-Setup.exe", "browser_download_url": URL, "digest": f"sha256:{SHA}"}
        payload = {"tag_name": "v1.3.0", "assets": [asset]}

        def fetch(**overrides):
            with patch("updater._https_opener") as opener:
                opener.return_value.open.return_value = io.BytesIO(json.dumps({**payload, **overrides}).encode())
                return manager._fetch_latest_release()

        self.assertIsNone(fetch(prerelease=True))
        self.assertIsNone(fetch(tag_name="v1.3.0-rc.1"))
        self.assertIsNone(fetch(draft=True))
        self.assertIsNone(fetch(tag_name="v1.2.0"))
        self.assertEqual(fetch()["expected_sha256"], SHA)
        self.assertEqual(fetch(assets=[dict(asset, digest=None)], body=f"**SHA-256** {SHA}")["expected_sha256"], SHA)
        manager._apply_release(fetch(assets=[dict(asset, digest="missing")]))
        self.assertFalse(manager.can_self_update)
        with self.assertRaises(ValueError):
            manager.start_download()
        portable = updater.UpdateManager("1.2.0", False, True)
        portable._apply_release(fetch())
        self.assertFalse(portable.can_self_update)


class UpdateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.cache = Path(directory.name)
        cache_patch = patch("updater.update_cache_dir", return_value=self.cache)
        cache_patch.start()
        self.addCleanup(cache_patch.stop)
        self.manager = updater.UpdateManager("1.2.0", True, False)
        self.manager._apply_release(RELEASE)
        self.path = self.manager._cached_installer_path(RELEASE["version"])

    async def test_release_notice_is_independent_of_install_type_and_digest(self):
        for installed, portable, digest in [(True, False, SHA), (True, False, None), (False, True, SHA), (False, False, SHA)]:
            with self.subTest(installed=installed, portable=portable, digest=digest):
                manager = updater.UpdateManager("1.2.0", installed, portable)
                release = dict(RELEASE, expected_sha256=digest)
                with (
                    patch.object(manager, "_fetch_latest_release", return_value=release),
                    patch.object(manager, "_download_and_verify") as download,
                ):
                    manager.start_background_check()
                    state = await manager._check_task
                    self.assertEqual(state["status"], "available")
                    self.assertEqual(state["latest_version"], RELEASE["version"])
                    self.assertEqual(state["can_self_update"], installed and bool(digest))
                    self.assertEqual(state["release_url"], updater.RELEASES_WEB_URL)
                    self.assertFalse(manager.install_busy)
                    download.assert_not_called()

    async def test_refresh_cannot_race_an_install(self):
        # Even before the newly created check task first runs, a download must
        # not capture metadata from the previous release.
        newer = dict(RELEASE, version="1.4.0")
        with patch.object(self.manager, "_fetch_latest_release", return_value=newer) as fetch:
            self.manager.start_background_check()
            with self.assertRaisesRegex(RuntimeError, "check"):
                self.manager.start_download()
            with self.assertRaisesRegex(RuntimeError, "check"):
                await self.manager.begin_handoff()
            state = await self.manager.check(manual=True)
            self.assertEqual(state["latest_version"], "1.4.0")
            fetch.assert_called_once()

    async def test_checks_and_duplicate_clicks_reuse_current_download(self):
        started, resume = threading.Event(), threading.Event()

        def download(*args):
            started.set()
            resume.wait(5)
            self.path.write_bytes(DATA)
            return self.path

        with (
            patch.object(self.manager, "_download_and_verify", side_effect=download) as transfer,
            patch.object(self.manager, "_fetch_latest_release") as fetch,
        ):
            self.manager.start_download()
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 3))
                self.manager.start_background_check()
                self.assertEqual((await self.manager.check())["status"], "downloading")
                self.assertEqual(self.manager.start_download()["status"], "downloading")
                fetch.assert_not_called()
            finally:
                resume.set()
                await self.manager._download_task
            transfer.assert_called_once()
        self.assertEqual(await self.manager.begin_handoff(), (SHA, self.path))
        self.assertTrue(self.manager.install_busy)
        self.manager.cancel_handoff()
        self.assertFalse(self.manager.install_busy)

    async def test_cached_installer_is_reverified_before_handoff(self):
        self.path.write_bytes(DATA)
        with patch.object(self.manager, "_fetch_latest_release", return_value=RELEASE):
            state = await self.manager.check()
        self.assertEqual(state["status"], "ready")
        self.path.write_bytes(b"x" * len(DATA))
        self.assertIsNone(await self.manager.begin_handoff())
        self.assertEqual(self.manager.status, "error")
        self.assertFalse(self.manager.install_busy)
        self.assertIsNone(self.manager.staged_installer)

    async def test_bad_or_interrupted_download_cleans_temp_and_allows_retry(self):
        interrupted = Mock()
        interrupted.read.side_effect = [DATA[:3], OSError("disconnected")]
        response = MagicMock()
        response.__enter__.return_value = interrupted
        with patch("updater._https_opener") as opener:
            opener.return_value.open.side_effect = [
                io.BytesIO(DATA[:3]),
                io.BytesIO(b"x" * len(DATA)),
                response,
                io.BytesIO(DATA),
            ]
            for reason in ("incomplete", "SHA-256", "disconnected"):
                self.manager.start_download()
                result = await self.manager._download_task
                self.assertEqual(result["status"], "error")
                self.assertIn(reason, result["error"])
                self.assertFalse(self.manager.install_busy)
                self.assertFalse(list(self.cache.iterdir()))
            self.manager.start_download()
            await self.manager._download_task
            self.assertEqual(self.manager.status, "ready")
            self.assertEqual(self.path.read_bytes(), DATA)
            self.assertEqual(list(self.cache.iterdir()), [self.path])

    async def test_offline_check_keeps_previous_release(self):
        with patch.object(self.manager, "_fetch_latest_release", side_effect=OSError("offline")):
            state = await self.manager.check(manual=True)
        self.assertEqual(state["status"], "available")
        self.assertEqual(state["latest_version"], "1.3.0")
        self.assertTrue(state["error"])
