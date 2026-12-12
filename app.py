from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from time import perf_counter

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from audio_jobs import AudioQueue, Job, publish_export
from kim_engine import KimEngine, open_engine
from model_store import MODEL_FILE, InvalidModel, ModelStore, configured_uvr
from updater import UpdateManager, cleanup_old_installers, read_app_version

ROOT = Path(__file__).parent.resolve()
DATA = ROOT / "data"
OUTPUT_SETTINGS = DATA / "output-folder.json"
DEFAULT_OUTPUT_DIR = Path.home() / "Music" / "Sonder"
APP_VERSION = read_app_version(ROOT)
logger = logging.getLogger("uvicorn.error")
SHARE_RUNTIME = (ROOT / "desktop" / "shared-runtime.txt").is_file()
INSTALLED_RUNTIME = (ROOT / "desktop" / "installed-runtime.txt").is_file()
UVR_SOURCE = ROOT / "vendor" / "uvr-headless-master"
UVR_INSTALL = None if SHARE_RUNTIME else configured_uvr(DATA)
GPU_RUNTIME = ROOT / "vendor" / "kim-runtime"
model_store = ModelStore(
    (UVR_SOURCE if SHARE_RUNTIME else Path(os.environ.get("UVR_BASE_PATH") or UVR_SOURCE)) / MODEL_FILE,
    UVR_INSTALL / MODEL_FILE if UVR_INSTALL else None,
)
updater = UpdateManager(
    current_version=APP_VERSION,
    installed_app=INSTALLED_RUNTIME,
    portable_app=SHARE_RUNTIME and not INSTALLED_RUNTIME,
)
REPAIR_SETUP = (
    "Run Sonder-Setup.exe again to repair the installation."
    if INSTALLED_RUNTIME
    else "Extract the entire Sonder ZIP and run Setup Sonder.cmd."
)
engine_task: asyncio.Task[KimEngine | None] | None = None
engine_state: dict[str, str | None] = {"engine_status": "idle", "provider": None, "engine_error": None}


@asynccontextmanager
async def lifespan(_app: FastAPI):
    try:
        await asyncio.to_thread(cleanup_old_installers, APP_VERSION)
    except OSError as exc:
        logger.warning("Could not clean up old installers: %s", exc)
    updater.start_background_check()
    audio.restore()
    if model_store.target.is_file() or model_store.local:
        warm_gpu()
    try:
        yield
    finally:
        await audio.drain()


app = FastAPI(title="Sonder", version=APP_VERSION, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")


class PollLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        return not (
            isinstance(args, tuple) and len(args) == 5 and args[1:3] == ("GET", "/api/status") and args[4] == 200
        )


logging.getLogger("uvicorn.access").addFilter(PollLogFilter())


@app.exception_handler(Exception)
async def unexpected_error(request: Request, exc: Exception):
    return JSONResponse(
        status_code=500,
        content={"detail": f"{type(exc).__name__} while handling {request.url.path}. See the server log for details."},
    )


def warm_gpu(install: bool = False) -> asyncio.Task[KimEngine | None]:
    global engine_task
    ready = engine_state["engine_status"] in ("gpu_ready", "cpu_ready")
    if engine_task is None or (engine_task.done() and (install or not ready)):
        engine_state.update(engine_status="installing" if install else "warming", provider=None, engine_error=None)
        engine_task = asyncio.create_task(prepare_gpu(install))
    return engine_task


async def prepare_gpu(install: bool) -> KimEngine | None:
    started = perf_counter()
    try:
        if not await asyncio.to_thread(model_store.ensure, install and not SHARE_RUNTIME):
            message = REPAIR_SETUP if SHARE_RUNTIME else "Install Kim Vocal 2 in Settings first."
            engine_state.update(engine_status="idle", engine_error=message)
            return None
        engine_state.update(engine_status="warming")
        cuda_dlls = UVR_INSTALL / "torch" / "lib" if UVR_INSTALL else None
        engine = await asyncio.to_thread(open_engine, model_store.target, GPU_RUNTIME, True, cuda_dlls)
    except Exception as exc:
        logger.error("Kim Vocal 2 initialization failed: %s", exc)
        if SHARE_RUNTIME:
            message = f"Kim Vocal 2 could not start. {REPAIR_SETUP}"
        elif isinstance(exc, InvalidModel):
            message = str(exc)
        elif engine_state["engine_status"] == "installing":
            message = "Kim Vocal 2 could not be installed. Check your connection and disk space, then retry."
        else:
            message = "Kim Vocal 2 could not start. Check your graphics driver and rerun Sonder setup."
        engine_state.update(engine_status="error", engine_error=message)
        return None
    engine_state.update(
        engine_status="cpu_ready" if engine.provider == "CPU" else "gpu_ready", provider=engine.provider
    )
    logger.info("Kim Vocal 2 ready on %s in %.1f seconds", engine.device_label, perf_counter() - started)
    return engine


def find_ffmpeg() -> str | None:
    if not SHARE_RUNTIME:
        installed = shutil.which("ffmpeg")
        if installed:
            return installed
        if UVR_INSTALL and (UVR_INSTALL / "ffmpeg.exe").is_file():
            return str(UVR_INSTALL / "ffmpeg.exe")
    try:
        from imageio_ffmpeg import get_ffmpeg_exe

        return get_ffmpeg_exe()
    except (ImportError, RuntimeError):
        return None


def encode_mp3(ffmpeg: str, source: Path, destination: Path) -> None:
    result = subprocess.run(
        [
            ffmpeg,
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(source),
            "-map",
            "0:a:0",
            "-c:a",
            "libmp3lame",
            "-b:a",
            "320k",
            "-ar",
            "44100",
            "-ac",
            "2",
            str(destination),
        ],
        check=False,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )
    if result.returncode or not destination.is_file() or not destination.stat().st_size:
        error = result.stderr.strip()[-1200:] or "FFmpeg did not produce an MP3."
        raise RuntimeError(f"Could not export {destination.name}. {error}")


async def process_track(source: Path, folder: Path, job: Job) -> Path:
    def separation_progress(percent: int) -> None:
        percent = min(100, percent)
        progress = 30 + percent * 55 // 100
        if not job.get("error") and progress >= job["progress"]:
            job.update(status=f"Separating on {engine.device_label} ({percent}%)", progress=progress)

    ffmpeg = await asyncio.to_thread(find_ffmpeg)
    if not ffmpeg:
        raise RuntimeError("FFmpeg is required to export 320 kbps MP3. Rerun Sonder setup or add FFmpeg to PATH.")
    gpu = warm_gpu()
    if not gpu.done():
        job.update(status="Warming up Kim Vocal 2", progress=30)
    engine = await asyncio.shield(gpu)
    if engine is None:
        raise RuntimeError(engine_state["engine_error"] or "Kim Vocal 2 is unavailable.")

    folder.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".sonder-", dir=folder.parent, ignore_cleanup_errors=True) as temporary:
        scratch = Path(temporary)
        export = scratch / "export"
        export.mkdir()
        vocals, instrumental = scratch / "vocals.wav", scratch / "instrumental.wav"
        job.update(status=f"Preparing audio for {engine.device_label}", progress=30)
        started = perf_counter()
        loop = asyncio.get_running_loop()
        await asyncio.to_thread(
            engine.separate,
            ffmpeg,
            source,
            vocals,
            instrumental,
            lambda percent: loop.call_soon_threadsafe(separation_progress, percent),
        )
        logger.info("Separated %s in %.1f seconds on %s.", job["title"], perf_counter() - started, engine.device_label)
        # Use the sanitized title before publish_export numbers any repeat folder.
        title = folder.name
        files = {
            f"{title}.mp3": source,
            f"{title} (Vocals).mp3": vocals,
            f"{title} (Instrumental).mp3": instrumental,
        }
        if not all(path.is_file() and path.stat().st_size for path in files.values()):
            raise RuntimeError("Kim Vocal 2 did not produce both stems.")
        job.update(status="Exporting 320 kbps MP3s", progress=86)
        for index, (name, path) in enumerate(files.items(), start=1):
            await asyncio.to_thread(encode_mp3, ffmpeg, path, export / name)
            job["progress"] = 86 + 4 * index
        return await asyncio.to_thread(publish_export, export, folder)


audio = AudioQueue(DATA, process_track)


@app.get("/")
async def home():
    return FileResponse(ROOT / "static" / "index.html")


def ensure_same_origin(request: Request, message: str) -> None:
    if request.headers.get("origin") not in (None, str(request.base_url).rstrip("/")):
        raise HTTPException(403, message)


def allow_work(request: Request) -> None:
    ensure_same_origin(request, "Open Sonder to start this operation.")
    if updater.install_busy:
        raise HTTPException(409, "An update is in progress. Wait for it to finish before starting new work.")


def require_idle() -> None:
    if audio.busy or (engine_task is not None and not engine_task.done()):
        raise HTTPException(409, "Finish importing, separating or preparing the model before updating Sonder.")


@app.get("/api/status")
async def status():
    return JSONResponse({"jobs": audio.jobs, "version": APP_VERSION}, headers={"Cache-Control": "no-store"})


def output_folder() -> Path:
    try:
        selected = Path(json.loads(OUTPUT_SETTINGS.read_text(encoding="utf-8"))["folder"])
        if selected.is_absolute():
            return selected
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return DEFAULT_OUTPUT_DIR


class OutputFolder(BaseModel):
    folder: str


@app.get("/api/output-folder")
async def get_output_folder():
    return JSONResponse({"folder": str(output_folder())}, headers={"Cache-Control": "no-store"})


@app.post("/api/output-folder")
async def set_output_folder(request: Request, data: OutputFolder):
    ensure_same_origin(request, "Open Sonder to change the output folder.")
    try:
        folder = Path(data.folder.strip()).expanduser()
        if not folder.is_absolute() or not folder.is_dir():
            raise HTTPException(400, "Choose an existing folder.")
        folder = folder.resolve()
        with TemporaryFile(dir=folder):
            pass
    except (OSError, ValueError, RuntimeError) as exc:
        raise HTTPException(400, "Sonder cannot write to that folder. Choose another location.") from exc

    temporary = OUTPUT_SETTINGS.with_suffix(f".{uuid.uuid4().hex}.tmp")
    try:
        OUTPUT_SETTINGS.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(json.dumps({"folder": str(folder)}, ensure_ascii=False), encoding="utf-8")
        temporary.replace(OUTPUT_SETTINGS)
    except OSError as exc:
        raise HTTPException(500, "Sonder could not remember this folder.") from exc
    finally:
        temporary.unlink(missing_ok=True)
    return {"folder": str(folder)}


@app.post("/api/audio/import", status_code=202)
async def import_audio(request: Request, name: str, downloaded: bool = False):
    allow_work(request)
    if request.headers.get("content-type") != "application/octet-stream":
        raise HTTPException(415, "Send an audio file from Sonder.")
    job = await audio.submit(name, request.stream(), output_folder(), downloaded)
    return JSONResponse({"job": job}, status_code=202, headers={"X-Sonder-Job": job["id"]})


@app.post("/api/audio/{job_id}/retry", status_code=202)
async def retry_audio(request: Request, job_id: str):
    allow_work(request)
    return {"job": audio.retry(job_id, output_folder())}


@app.post("/api/audio/{job_id}/discard")
async def discard_audio(request: Request, job_id: str):
    allow_work(request)
    audio.discard(job_id)
    return {"ok": True}


@app.get("/api/model")
async def model_status():
    installed = await asyncio.to_thread(model_store.installed)
    ready = installed and engine_state["engine_status"] in ("gpu_ready", "cpu_ready")
    return JSONResponse({"installed": installed, "ready": ready, **engine_state}, headers={"Cache-Control": "no-store"})


@app.post("/api/model")
async def model(request: Request):
    allow_work(request)
    engine = await asyncio.shield(warm_gpu(install=True))
    if engine is None:
        raise HTTPException(503, engine_state["engine_error"] or "Kim Vocal 2 could not start.")
    return {"ok": True, "message": f"Kim Vocal 2 is ready on {engine.device_label}."}


@app.get("/api/update")
async def get_update():
    updater.start_background_check()
    return JSONResponse(updater.public_state(), headers={"Cache-Control": "no-store"})


@app.post("/api/update/check")
async def check_for_updates(request: Request):
    ensure_same_origin(request, "Open Sonder to check for updates.")
    state = await updater.check(manual=True)
    return JSONResponse(state, headers={"Cache-Control": "no-store"})


@app.post("/api/update/install", status_code=202)
async def install_update(request: Request):
    ensure_same_origin(request, "Open Sonder to install updates.")
    require_idle()
    try:
        state = updater.start_download()
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc
    return JSONResponse(state, headers={"Cache-Control": "no-store"})


@app.post("/api/update/staged")
async def staged_update(request: Request):
    ensure_same_origin(request, "Open Sonder to install updates.")
    require_idle()
    # begin_handoff takes the exclusive slot before its first await. Imports
    # and model setup use the same event loop and cannot slip past this check.
    try:
        handoff = await updater.begin_handoff()
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc
    if handoff is None:
        raise HTTPException(404, "No verified update installer is ready.")
    return PlainTextResponse(f"{handoff[0]}|{handoff[1]}", headers={"Cache-Control": "no-store"})


@app.post("/api/update/cancel")
async def cancel_update(request: Request):
    ensure_same_origin(request, "Open Sonder to cancel an installer handoff.")
    updater.cancel_handoff()
    return {"ok": True}


@app.get("/api/update/release-url")
async def update_release_url():
    return PlainTextResponse(updater.trusted_release_url(), headers={"Cache-Control": "no-store"})
