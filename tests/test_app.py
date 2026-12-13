"""Exercise the actual ASGI routes with temp storage and a deterministic separator."""

import asyncio
import io
import json
import subprocess
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import httpx
from imageio_ffmpeg import get_ffmpeg_exe

import app
from audio_jobs import MAX_PENDING, AudioQueue, safe_name
from updater import UPDATE_CHECK_INTERVAL, UPDATE_RETRY_INTERVAL, UpdateManager


class FakeEngine:
    device_label = provider = "CPU"

    def separate(self, ffmpeg, source, vocals, instrumental, report):
        report(0)
        vocals.write_bytes(b"voice:" + source.read_bytes())
        instrumental.write_bytes(b"backing:" + source.read_bytes())
        report(100)


def encode(ffmpeg, source, destination):
    destination.write_bytes(source.read_bytes())


def tagged_audio(title, fmt="mp3"):
    """A short silent track with real, independent title, artist and album tags."""
    return subprocess.check_output(
        [
            get_ffmpeg_exe(),
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=d=0.05",
            "-metadata",
            f"title={title}",
            "-metadata",
            "artist=The Band",
            "-metadata",
            "album=The Album",
            "-f",
            fmt,
            "pipe:1",
        ],
        timeout=10,
    )


class StudioTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(TemporaryDirectory()))
        self.data = root / "data"
        self.output = root / "music"
        self.updater = UpdateManager("1.2.0", installed_app=True, portable_app=False)
        self.model = Mock(target=root / "model", local=None)
        self.model.installed.return_value = self.model.ensure.return_value = True
        stack.enter_context(
            patch.multiple(
                app,
                audio=AudioQueue(self.data, app.process_track),
                DEFAULT_OUTPUT_DIR=self.output,
                OUTPUT_SETTINGS=self.data / "output-folder.json",
                updater=self.updater,
                model_store=self.model,
                engine_task=None,
                engine_state={"engine_status": "idle", "provider": None, "engine_error": None},
                open_engine=Mock(return_value=FakeEngine()),
                find_ffmpeg=lambda: "ffmpeg",
                encode_mp3=encode,
            )
        )
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app.app), base_url="http://test")
        self.addAsyncCleanup(self.client.aclose)

    async def submit(self, name="Song.mp3", content=b"song", downloaded=False):
        return await self.client.post(
            "/api/audio/import",
            params={"name": name, "downloaded": downloaded},
            headers={"Content-Type": "application/octet-stream"},
            content=content,
        )

    async def finished(self):
        await asyncio.wait_for(app.audio.drain(), 5)
        self.assertFalse(app.audio.busy)
        return (await self.client.get("/api/status")).json()["jobs"][0]

    async def test_startup_does_not_depend_on_update_cache(self):
        with (
            patch.object(app, "cleanup_old_installers", side_effect=PermissionError),
            patch.object(self.updater, "start_background_check") as check,
        ):
            async with app.lifespan(app.app):
                check.assert_called_once()
                self.assertIn('id="audioFile"', (await self.client.get("/")).text)
                self.assertEqual((await self.client.get("/api/status")).json()["jobs"], [])

    async def test_status_checks_again_after_offline_start_and_during_a_long_session(self):
        def release(tag):
            return io.BytesIO(json.dumps({"tag_name": tag, "assets": []}).encode())

        async def status():
            response = await self.client.get("/api/update")
            self.assertEqual(response.headers["cache-control"], "no-store")
            return response.json()

        with patch("updater.monotonic", return_value=100) as clock, patch("updater._https_opener") as opener:
            fetch = opener.return_value.open
            fetch.side_effect = [OSError("offline"), release("v1.2.0"), release("v1.2.1"), release("v1.3.0")]
            self.updater.start_background_check()
            await self.updater._check_task
            offline = await status()
            self.assertEqual(offline["status"], "unavailable")
            self.assertTrue(offline["retry_on_connect"])
            self.assertEqual(offline["check_after_seconds"], UPDATE_RETRY_INTERVAL)
            clock.return_value += UPDATE_RETRY_INTERVAL - 0.1
            self.assertEqual((await status())["check_after_seconds"], 1)
            fetch.assert_called_once()

            clock.return_value += 1
            self.assertEqual((await status())["status"], "checking")
            await self.updater._check_task
            current = await status()
            self.assertEqual(current["status"], "up_to_date")
            self.assertFalse(current["retry_on_connect"])
            self.assertEqual(current["check_after_seconds"], UPDATE_CHECK_INTERVAL)
            self.assertEqual(fetch.call_count, 2)

            clock.return_value += UPDATE_CHECK_INTERVAL
            self.assertEqual((await status())["status"], "checking")
            await self.updater._check_task
            for _ in range(3):  # More tabs, same backend, no additional GitHub requests.
                state = await status()
                self.assertEqual(state["status"], "available")
                self.assertEqual(state["latest_version"], "1.2.1")
                self.assertFalse(state["can_self_update"])
            self.assertEqual(fetch.call_count, 3)
            manual = await self.client.post("/api/update/check")
            self.assertEqual(manual.json()["latest_version"], "1.3.0")
            self.assertEqual(fetch.call_count, 4)

    async def test_bad_uploads_do_not_leave_files_or_reservations(self):
        self.assertEqual((await self.submit("text.txt")).status_code, 415)
        self.assertEqual((await self.submit("Song.wav", downloaded=True)).status_code, 415)
        self.assertEqual((await self.submit(content=b"")).status_code, 400)
        with patch("audio_jobs.MAX_AUDIO_BYTES", 3):
            self.assertEqual((await self.submit(content=b"four")).status_code, 413)
        self.assertFalse(app.audio.busy)
        self.assertFalse(list(app.audio.imports.iterdir()))
        self.assertEqual(app.audio.jobs, [])

    async def test_local_and_downloaded_tracks_use_the_embedded_song_title(self):
        title = "Nightfall - Part II (Live)"
        for name, fmt, downloaded, directory in [
            ("01. The Band - The Album - Wrong Name.flac", "flac", False, title),
            ("Wrong Name - The Band (SPOTISAVER).mp3", "mp3", True, title + " (2)"),
        ]:
            with self.subTest(name=name):
                data = tagged_audio(title, fmt)
                response = await self.submit(name, data, downloaded)
                self.assertEqual(response.status_code, 202)
                self.assertEqual(response.json()["job"]["title"], title)
                job = await self.finished()
                folder = self.output / directory
                self.assertEqual(job["folder"], str(folder))
                self.assertEqual(
                    {p.name: p.read_bytes() for p in folder.iterdir()},
                    {
                        f"{title}.mp3": data,
                        f"{title} (Vocals).mp3": b"voice:" + data,
                        f"{title} (Instrumental).mp3": b"backing:" + data,
                    },
                )

    async def test_explicit_credits_are_removed_without_losing_the_version(self):
        data = tagged_audio('Daybreak (feat. Guest) (Live) (From "The Album") (SPOTISAVER)')
        await self.submit("Download.mp3", data, downloaded=True)
        job = await self.finished()
        self.assertEqual(job["title"], "Daybreak (Live)")
        self.assertTrue((self.output / "Daybreak (Live)/Daybreak (Live) (Vocals).mp3").is_file())

    async def test_untagged_files_use_the_song_part_of_the_filename(self):
        for name, title in [
            ("Artist - My Song (SPOTISAVER).mp3", "My Song"),
            ("Artist – Album – 02. After-dark (Acoustic).wav", "After-dark (Acoustic)"),
            ("07 - Stay - Live.flac", "Stay - Live"),
            ("Band - Live Your Life.mp3", "Live Your Life"),
            ("7 Rings.mp3", "7 Rings"),
        ]:
            with self.subTest(name=name):
                await self.submit(name, downloaded=name.endswith("(SPOTISAVER).mp3"))
                job = await self.finished()
                self.assertEqual(job["title"], title)
                self.assertTrue((self.output / title / f"{title}.mp3").is_file())

    async def test_title_tags_cannot_add_directories_or_invalid_filename_characters(self):
        data = tagged_audio("The Band - ../Été: Why? - The Album")
        await self.submit("unrelated.mp3", data)
        job = await self.finished()
        folder = self.output / "Été Why"
        self.assertEqual(job["folder"], str(folder))
        self.assertTrue((folder / "Été Why (Instrumental).mp3").is_file())

    async def test_colliding_tracks_are_published_as_separate_complete_sets(self):
        self.assertEqual(safe_name("CON.txt"), "_CON.txt")
        self.assertEqual(safe_name(" .. "), "Untitled")
        for name, directory in [("Mix.wav", "Mix"), ("Mix.mp3", "Mix (2)"), ("Mi?x.mp3", "Mix (3)")]:
            data = name.encode()
            accepted = await self.submit(name, data)
            self.assertEqual(accepted.status_code, 202)
            job = await self.finished()
            folder = self.output / directory
            self.assertEqual(job["folder"], str(folder))
            self.assertEqual(job["status"], "Complete")
            self.assertEqual(
                {p.name: p.read_bytes() for p in folder.iterdir()},
                {
                    "Mix.mp3": data,
                    "Mix (Vocals).mp3": b"voice:" + data,
                    "Mix (Instrumental).mp3": b"backing:" + data,
                },
            )
        self.assertEqual((self.output / "Mix/Mix.mp3").read_bytes(), b"Mix.wav")
        self.assertFalse(list(self.output.glob(".sonder-*")))
        self.assertFalse(list(app.audio.imports.iterdir()))

    async def test_failed_export_preserves_prior_files_and_removes_scratch(self):
        def fail_second(ffmpeg, source, destination):
            if destination.name == "Song (Vocals).mp3":
                raise PermissionError("File locked")
            encode(ffmpeg, source, destination)

        await self.submit()
        await self.finished()
        with patch.object(app, "encode_mp3", fail_second):
            await self.submit(content=b"different")
            job = await self.finished()
        self.assertEqual(job["error"], "File locked")
        self.assertFalse(job.get("retryable"))
        self.assertEqual(list(self.output.iterdir()), [self.output / "Song"])
        self.assertEqual((self.output / "Song/Song.mp3").read_bytes(), b"song")
        self.assertFalse(list(app.audio.imports.iterdir()))

    async def test_download_survives_failure_restart_and_retry_in_new_folder(self):
        data = tagged_audio("Song - Part Two")
        with patch.object(app, "find_ffmpeg", return_value=None):
            result = await self.submit("Artist - Album - Other.mp3", data, downloaded=True)
            job = await self.finished()
        self.assertEqual(result.headers["X-Sonder-Job"], job["id"])
        self.assertTrue(job["retryable"])
        source = Path(job["saved_file"])
        self.assertEqual(source.name, f"{job['id']}--Song - Part Two.mp3")
        self.assertEqual(source.read_bytes(), data)
        app.audio = AudioQueue(self.data, app.process_track)
        app.audio.restore()
        app.audio.restore()
        self.assertEqual(len(app.audio.jobs), 1)
        destination = self.data / "other"
        destination.mkdir()
        result = await self.client.post("/api/output-folder", json={"folder": str(destination)})
        self.assertEqual(result.status_code, 200)
        path = f"/api/audio/{job['id']}/retry"
        self.assertEqual((await self.client.post(path)).status_code, 202)
        saved = await self.finished()
        self.assertEqual(saved["id"], job["id"])
        self.assertEqual(saved["status"], "Complete")
        self.assertFalse(source.exists())
        self.assertEqual(saved["title"], "Song - Part Two")
        self.assertEqual((destination / "Song - Part Two/Song - Part Two.mp3").read_bytes(), data)
        self.assertEqual((await self.client.post(path)).status_code, 404)

    async def test_cancelled_download_can_be_explicitly_discarded(self):
        async def interrupt(*args):
            raise asyncio.CancelledError()

        app.audio = AudioQueue(self.data, interrupt)
        await self.submit(downloaded=True)
        job = await self.finished()
        self.assertTrue(job["retryable"])
        result = await self.client.post(f"/api/audio/{job['id']}/discard")
        self.assertEqual(result.status_code, 200)
        self.assertFalse(Path(job["saved_file"]).exists())
        self.assertEqual(app.audio.jobs, [])

    async def test_bounded_queue_serializes_processing_and_rejects_duplicate(self):
        entered = []
        done = asyncio.Event()

        async def worker(source, folder, job):
            entered.append(job["title"])
            await done.wait()
            return folder

        app.audio = AudioQueue(self.data, worker)
        try:
            for index in range(MAX_PENDING):
                self.assertEqual((await self.submit(f"{index}.wav")).status_code, 202)
            await asyncio.sleep(0)
            self.assertEqual(entered, ["0"])
            self.assertEqual((await self.submit("0.mp3")).status_code, 409)
            self.assertEqual((await self.submit("other.mp3")).status_code, 429)
            self.assertEqual((await self.client.post("/api/update/install")).status_code, 409)
        finally:
            done.set()
            await self.finished()
        self.assertEqual(entered, [str(i) for i in range(MAX_PENDING)])

    async def test_duplicate_tagged_title_releases_only_the_rejected_upload_slot(self):
        done = asyncio.Event()

        async def worker(source, folder, job):
            await done.wait()
            return folder

        app.audio = AudioQueue(self.data, worker)
        data = tagged_audio("Same Title")
        try:
            self.assertEqual((await self.submit("First.mp3", data)).status_code, 202)
            self.assertEqual((await self.submit("Second.mp3", data)).status_code, 409)
            self.assertTrue(app.audio.busy)
            self.assertEqual((await self.submit("Same Title.wav")).status_code, 409)
            # Neither the original upload name nor the rejected name remains reserved.
            self.assertEqual((await self.submit("First.mp3")).status_code, 202)
            self.assertEqual((await self.submit("Second.mp3")).status_code, 202)
        finally:
            done.set()
            await self.finished()
        self.assertFalse(list(app.audio.imports.iterdir()))

    async def test_update_waits_for_incomplete_upload(self):
        started, finish = asyncio.Event(), asyncio.Event()

        async def chunks():
            yield b"partial"
            started.set()
            await finish.wait()
            yield b"audio"

        upload = asyncio.create_task(self.submit(content=chunks()))
        try:
            await asyncio.wait_for(started.wait(), 3)
            self.assertEqual((await self.client.post("/api/update/staged")).status_code, 409)
            self.assertEqual((await self.client.post("/api/update/install")).status_code, 409)
        finally:
            finish.set()
            await upload
            await self.finished()

    async def test_handoff_excludes_new_work_until_desktop_releases_it(self):
        self.updater.status = "ready"
        self.updater.asset_url = "test"
        self.updater.expected_sha256 = "a" * 64
        self.updater.staged_installer = Path("test.exe")
        entered, finish = threading.Event(), threading.Event()

        def verify(*args):
            entered.set()
            finish.wait(4)
            return self.updater.staged_installer

        with patch.object(self.updater, "_verified_cache", verify):
            request = asyncio.create_task(self.client.post("/api/update/staged"))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 3))
                self.assertEqual((await self.submit()).status_code, 409)
                self.assertEqual((await self.client.post("/api/model")).status_code, 409)
            finally:
                finish.set()
            self.assertEqual((await request).status_code, 200)
        self.assertEqual((await self.submit()).status_code, 409)
        await self.client.post("/api/update/cancel")
        self.assertEqual((await self.submit()).status_code, 202)
        await self.finished()

    async def test_installed_model_is_not_ready_until_engine_starts(self):
        app.open_engine.side_effect = RuntimeError("Missing provider")
        self.assertEqual((await self.client.post("/api/model")).status_code, 503)
        status = (await self.client.get("/api/model")).json()
        self.assertTrue(status["installed"])
        self.assertFalse(status["ready"])
        self.assertEqual(status["engine_status"], "error")
        app.open_engine.side_effect = None
        self.assertEqual((await self.client.post("/api/model")).status_code, 200)
        self.assertTrue((await self.client.get("/api/model")).json()["ready"])
