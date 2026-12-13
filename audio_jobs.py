"""Bounded audio imports, resumable downloads and all-or-nothing exports."""

from __future__ import annotations

import asyncio
import logging
import re
import subprocess
import uuid
from collections.abc import AsyncIterable, Awaitable, Callable
from itertools import count
from pathlib import Path
from typing import Any

from fastapi import HTTPException
from tinytag import TinyTag, TinyTagException

MAX_AUDIO_BYTES = 128 * 1024 * 1024
MAX_PENDING = 4  # Includes uploads, waiting tracks and the current separation.
MAX_HISTORY = 50
MAX_LABEL_CHARS = 1024  # Bound the text considered from each filename or tag.
AUDIO_SUFFIXES = {".aac", ".aif", ".aiff", ".flac", ".m4a", ".mp3", ".oga", ".ogg", ".opus", ".wav", ".wma"}
VERSION_SUFFIX = re.compile(
    r"live(?: (?:at|in|from) .+)?|acoustic|remix|radio edit|(?:\d{4} )?remaster(?:ed)?(?: \d{4})?", re.I
)
logger = logging.getLogger("uvicorn.error")
Job = dict[str, Any]


def song_title(source: Path, stem: str) -> str:
    """Prefer the track's own title, even when its filename includes credits."""
    try:
        tags = TinyTag.get(source, duration=False)
    except (OSError, TinyTagException):
        # Missing or unreadable tags need not prevent FFmpeg decoding the audio.
        tags = TinyTag()

    fields = (tags.artist, tags.albumartist, tags.album, "SpotiSaver")
    credits = {s[:MAX_LABEL_CHARS].strip().casefold() for s in fields if s}

    def is_credit(part: str) -> bool:
        label = part.strip().casefold()
        return (
            label in credits
            or label.startswith(("feat. ", "feat ", "ft. ", "ft ", "featuring ", 'from "', "from “", "from '"))
            or (label.startswith("from ") and label[5:] in credits)
        )

    def clean_label(value: str) -> str:
        # Remove explicit credits such as (feat. Artist) but keep (Live), (Remix), etc.
        return re.sub(
            r"\s*[(\[]([^()\[\]]+)[)\]]", lambda m: "" if is_credit(m[1]) else m[0], value[:MAX_LABEL_CHARS]
        ).strip()

    tagged = clean_label(tags.title or "")
    # Capture the separators to preserve titles like "Nightfall – Part II".
    parts = re.split(r"(\s+[-–—]\s+)", tagged or clean_label(stem))
    while len(parts) > 1 and is_credit(parts[-1]):
        del parts[-2:]
    keep = 3 if VERSION_SUFFIX.fullmatch(parts[-1]) else 1  # Title, separator, version
    if tagged:
        while len(parts) > keep and is_credit(parts[0]):
            del parts[:2]
        title = "".join(parts)
    else:
        # Common untagged filenames: Artist - Title or Artist - Album - Title.
        title = "".join(parts[-keep:])
        title = re.sub(r"^(?:\d{1,3}[.)]\s+|0\d\s+)", "", title)
    return title[:160].strip() or "Untitled"


def safe_name(value: str) -> str:
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", value).strip(" .")
    # Leave room for the recovery ID and MP3 suffix on byte-limited filesystems.
    name = value[:120].encode("utf-8")[:216].decode("utf-8", "ignore").rstrip(" .") or "Untitled"
    if re.fullmatch(r"(?i:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])", name.split(".")[0].rstrip()):
        return "_" + name
    return name


def publish_export(staging: Path, requested: Path) -> Path:
    """Rename a complete, same-volume directory. Never replace individual stems."""
    for number in count(1):
        target = requested if number == 1 else requested.with_name(f"{requested.name} ({number})")
        if target.exists() or target.is_symlink():
            continue
        try:
            return staging.rename(target)
        except OSError:
            # Another process may have published this name since the check.
            if not (target.exists() or target.is_symlink()):
                raise


class AudioQueue:
    """One event-loop-owned queue. Reserve a slot *before* reading an upload."""

    def __init__(self, data: Path, process: Callable[[Path, Path, Job], Awaitable[Path]]):
        self.imports = data / "audio-imports"
        self.recovery = data / "recovery"
        self.jobs: list[Job] = []
        self._process = process
        self._reserved: set[Path] = set()
        self._saved: dict[str, Path] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._worker = asyncio.Lock()

    @property
    def busy(self) -> bool:
        return bool(self._reserved)

    def _reserve(self, folder: Path, *, previous: Path | None = None) -> Path:
        if folder == previous:
            return folder
        if folder in self._reserved:
            raise HTTPException(409, "A track with this name is already being processed.")
        if previous is not None:
            self._reserved.remove(previous)
        elif len(self._reserved) >= MAX_PENDING:
            raise HTTPException(429, "The track queue is full. Wait for a track to finish and try again.")
        self._reserved.add(folder)
        return folder

    def restore(self) -> None:
        # Only fully received provider MP3s enter recovery. Their filenames are
        # sufficient to recover a job even after a power loss or forced exit.
        for source in self.recovery.glob("*.mp3"):
            match = re.fullmatch(r"([0-9a-f]{32})--(.+)", source.stem)
            if not match or not source.is_file() or source.is_symlink():
                continue
            job_id, title = match.groups()
            if job_id in self._saved:
                continue
            self._saved[job_id] = source
            self.jobs.append(
                {
                    "id": job_id,
                    "title": title,
                    "status": "Could not finish",
                    "progress": 0,
                    "error": "Separation did not finish. Retry or remove the saved copy.",
                    "retryable": True,
                    "saved_file": str(source),
                }
            )

    async def submit(self, name: str, stream: AsyncIterable[bytes], output: Path, downloaded: bool) -> Job:
        name = name.replace("\\", "/").rsplit("/", 1)[-1]
        suffix = Path(name).suffix.lower()
        if suffix not in AUDIO_SUFFIXES or (downloaded and suffix != ".mp3"):
            raise HTTPException(415, "Choose an MP3, WAV, FLAC, or another supported audio file.")
        stem = Path(name).stem[:MAX_LABEL_CHARS]
        job_id = uuid.uuid4().hex
        source = self.imports / f"{job_id}{suffix}"
        folder = self._reserve(output / safe_name(stem))
        try:
            self.imports.mkdir(parents=True, exist_ok=True)
            size = 0
            with source.open("xb") as audio:
                async for chunk in stream:
                    size += len(chunk)
                    if size > MAX_AUDIO_BYTES:
                        raise HTTPException(413, "Choose an audio file no larger than 128 MiB.")
                    audio.write(chunk)
            if not size:
                raise HTTPException(400, "This audio file is empty.")
            # The title may only be available at the end of the file. Transfer
            # the upload slot to the final name before accepting the job.
            title = await asyncio.to_thread(song_title, source, stem)
            folder = self._reserve(output / safe_name(title), previous=folder)
            if downloaded:
                self.recovery.mkdir(exist_ok=True)
                source = source.rename(self.recovery / f"{job_id}--{folder.name}.mp3")
                self._saved[job_id] = source
            return self._start(job_id, title, source, folder)
        except BaseException:
            self._reserved.discard(folder)
            if job_id not in self._saved:
                source.unlink(missing_ok=True)
            raise

    def _failed_download(self, job_id: str) -> tuple[Job, Path]:
        job = next((j for j in self.jobs if j["id"] == job_id and j.get("retryable")), None)
        if not job or job_id not in self._saved:
            raise HTTPException(404, "No saved download is waiting for retry.")
        return job, self._saved[job_id]

    def retry(self, job_id: str, output: Path) -> Job:
        job, source = self._failed_download(job_id)
        if not source.is_file():
            raise HTTPException(404, "The saved MP3 has been moved or deleted.")
        folder = self._reserve(output / safe_name(job["title"]))
        self.jobs.remove(job)
        return self._start(job_id, job["title"], source, folder)

    def discard(self, job_id: str) -> None:
        job, source = self._failed_download(job_id)
        source.unlink(missing_ok=True)
        del self._saved[job_id]
        self.jobs.remove(job)

    def _start(self, job_id: str, title: str, source: Path, folder: Path) -> Job:
        job = {"id": job_id, "title": title, "status": "Queued", "progress": 0, "folder": str(folder)}
        self.jobs.insert(0, job)
        task = asyncio.create_task(self._run(source, folder, job))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return job

    async def _run(self, source: Path, folder: Path, job: Job) -> None:
        try:
            # Serialize the entire pipeline, not just model inference: decoding
            # and exporting also use memory, subprocesses and scratch space.
            async with self._worker:
                job.update(status="Audio received", progress=30)
                result = await self._process(source, folder, job)
                job.update(status="Complete", progress=100, folder=str(result))
        except asyncio.CancelledError:
            job.update(
                status="Could not finish", progress=0, error="Sonder stopped before finishing.", error_status=503
            )
            raise
        except Exception as exc:
            error = str(exc)[-1500:] or type(exc).__name__
            timed_out = isinstance(exc, (TimeoutError, subprocess.TimeoutExpired))
            job.update(status="Could not finish", progress=0, error=error, error_status=504 if timed_out else 500)
            logger.warning("Processing failed for %s: %s", job["title"], error)
        finally:
            self._reserved.discard(folder)
            if job.get("error") and job["id"] in self._saved:
                job.update(retryable=True, saved_file=str(source))
            else:
                self._saved.pop(job["id"], None)
                try:
                    source.unlink(missing_ok=True)
                except OSError as exc:
                    logger.warning("Could not remove temporary audio %s: %s", source, exc)
            # Never trim a pending job or a user's only copy of a download.
            self.jobs[MAX_HISTORY:] = [
                j
                for j in self.jobs[MAX_HISTORY:]
                if j.get("retryable") or j["status"] not in ("Complete", "Could not finish")
            ]

    async def drain(self) -> None:
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
