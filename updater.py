"""Check GitHub Releases for Sonder updates and verify staged installers."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import ssl
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from time import monotonic
from typing import Any

GITHUB_OWNER = "rudra97305-star"
GITHUB_REPO = "Sonder"
LATEST_RELEASE_URL = f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/releases/latest"
RELEASES_WEB_URL = f"https://github.com/{GITHUB_OWNER}/{GITHUB_REPO}/releases"
ALLOWED_RELEASE_PREFIX = f"https://github.com/{GITHUB_OWNER}/{GITHUB_REPO}/releases/download/"
ALLOWED_REDIRECT_HOSTS = frozenset({
    "github.com",
    "release-assets.githubusercontent.com",
    "objects.githubusercontent.com",
    "github-releases.githubusercontent.com",
})
INSTALLER_ASSET_NAME = "Sonder-Setup.exe"
MAX_INSTALLER_BYTES = 1024 * 1024 * 1024
UPDATE_CHECK_INTERVAL = 60 * 60
UPDATE_RETRY_INTERVAL = 5 * 60
VERSION_PATTERN = re.compile(r"^v?(\d+(?:\.\d+)*)(?:-([0-9A-Za-z.-]+))?$")
DIGEST_PATTERN = re.compile(r"^sha256:([0-9a-fA-F]{64})$")
BODY_SHA_PATTERN = re.compile(r"\*\*SHA-256\*\*\s+([0-9a-fA-F]{64})")
CACHE_INSTALLER_PATTERN = re.compile(r"^Sonder-Setup-(.+)\.exe$", re.IGNORECASE)

logger = logging.getLogger("uvicorn.error")


def read_app_version(root: Path, default: str = "1.2.1") -> str:
    """Return the version string stored in VERSION, falling back to default."""
    try:
        value = (root / "VERSION").read_text(encoding="utf-8").strip().lstrip("vV")
        if VERSION_PATTERN.fullmatch(value):
            return value
    except OSError:
        pass
    return default


def parse_version(value: str) -> tuple[tuple[int, ...], int, tuple[tuple[int, int | str], ...]] | None:
    """Parse a semantic version like v1.2.0 into a comparable tuple."""
    match = VERSION_PATTERN.fullmatch(value.strip())
    if not match:
        return None
    parts = [int(part) for part in match.group(1).split(".")]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    prerelease_raw = match.group(2)
    if not prerelease_raw:
        return tuple(parts), 1, ()
    prerelease: list[tuple[int, int | str]] = []
    for token in prerelease_raw.split("."):
        if token.isdigit():
            prerelease.append((0, int(token)))
        else:
            prerelease.append((1, token.lower()))
    return tuple(parts), 0, tuple(prerelease)


def is_newer_version(candidate: str, current: str) -> bool:
    """Return True when candidate represents a strictly newer release than current."""
    parsed_candidate = parse_version(candidate)
    parsed_current = parse_version(current)
    if parsed_candidate is None or parsed_current is None:
        return False
    return parsed_candidate > parsed_current


def clean_version(value: str) -> str:
    """Strip any leading 'v' prefix and whitespace from a release tag."""
    return value.strip().lstrip("vV")


def extract_sha256(asset: dict[str, Any], release_body: str = "") -> str | None:
    """Extract a 64-character lowercase SHA-256 digest from release metadata."""
    digest = asset.get("digest")
    if isinstance(digest, str):
        match = DIGEST_PATTERN.fullmatch(digest.strip())
        if match:
            return match.group(1).lower()
    if isinstance(release_body, str):
        body_match = BODY_SHA_PATTERN.search(release_body)
        if body_match:
            return body_match.group(1).lower()
    return None


def update_cache_dir() -> Path:
    """Return the temporary directory used to stage verified installers."""
    return Path(tempfile.gettempdir()) / "SonderUpdate"


def sha256_file(path: Path) -> str:
    """Compute the lowercase SHA-256 hex digest of a file."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest().lower()


def cleanup_old_installers(current_version: str) -> None:
    """Delete leftover partial downloads and installers older than or equal to current_version."""
    folder = update_cache_dir()
    if not folder.is_dir():
        return
    for entry in folder.iterdir():
        if not entry.is_file():
            continue
        if entry.name.endswith(".tmp"):
            try:
                entry.unlink()
            except OSError:
                pass
            continue
        match = CACHE_INSTALLER_PATTERN.fullmatch(entry.name)
        if match and not is_newer_version(match.group(1), current_version):
            try:
                entry.unlink()
            except OSError:
                pass


class _StrictHttpsRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urllib.parse.urlsplit(newurl)
        host = (parsed.hostname or "").lower()
        if parsed.scheme != "https" or host not in ALLOWED_REDIRECT_HOSTS:
            raise urllib.error.URLError(f"Blocked unexpected update redirect host: {host or newurl}")
        if host == "github.com" and not newurl.startswith(ALLOWED_RELEASE_PREFIX):
            raise urllib.error.URLError("Blocked unexpected GitHub redirect target.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _https_opener() -> urllib.request.OpenerDirector:
    context = ssl.create_default_context()
    return urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=context),
        _StrictHttpsRedirectHandler(),
    )


class UpdateManager:
    """Shares release checks across Studio windows and verifies installer downloads."""

    def __init__(self, current_version: str, installed_app: bool, portable_app: bool) -> None:
        self.current_version = current_version
        self.installed_app = installed_app
        self.portable_app = portable_app
        self.status = "idle"
        self.latest_version: str | None = None
        self.release_name: str | None = None
        self.release_url: str | None = None
        self.asset_name: str | None = None
        self.asset_url: str | None = None
        self.asset_size: int | None = None
        self.expected_sha256: str | None = None
        self.download_progress = 0
        self.staged_installer: Path | None = None
        self.error: str | None = None
        self._next_check_at = 0.0
        self._retry_on_connect = False
        self._check_task: asyncio.Task[dict[str, Any]] | None = None
        self._download_task: asyncio.Task[dict[str, Any]] | None = None

    @property
    def can_self_update(self) -> bool:
        return bool(self.installed_app and self.asset_url and self.expected_sha256)

    @property
    def install_busy(self) -> bool:
        return self.status in ("downloading", "installing")

    def _require_no_check(self) -> None:
        if self.status == "checking":
            raise RuntimeError("Wait for the current update check to finish.")

    def public_state(self) -> dict[str, Any]:
        return {
            "current_version": self.current_version,
            "installed_app": self.installed_app,
            "portable_app": self.portable_app,
            "can_self_update": self.can_self_update,
            "status": self.status,
            "check_after_seconds": max(0, math.ceil(self._next_check_at - monotonic())),
            "retry_on_connect": self._retry_on_connect,
            "latest_version": self.latest_version,
            "release_name": self.release_name,
            "release_url": self.release_url,
            "asset_name": self.asset_name,
            "asset_size": self.asset_size,
            "download_progress": self.download_progress,
            "error": self.error,
        }

    def start_background_check(self) -> None:
        # Studio wakes this on launch, when its timer expires and after resume.
        # A single deadline keeps extra tabs and progress polls off GitHub.
        if not self.install_busy and monotonic() >= self._next_check_at:
            self._start_check(manual=False)

    async def check(self, manual: bool = False) -> dict[str, Any]:
        if self.install_busy:
            return self.public_state()
        return await asyncio.shield(self._start_check(manual))

    def _start_check(self, manual: bool) -> asyncio.Task[dict[str, Any]]:
        if self._check_task is None or self._check_task.done():
            # Publish 'checking' before returning the status to Studio. A stale
            # result here could postpone the notification for an entire hour.
            previous_status = self.status
            self.status = "checking"
            self.error = None
            self._check_task = asyncio.create_task(self._run_check(manual, previous_status))
        return self._check_task

    async def _run_check(self, manual: bool, previous_status: str) -> dict[str, Any]:
        try:
            release = await asyncio.to_thread(self._fetch_latest_release)
            cached = None
            if release and self.installed_app and release["expected_sha256"]:
                cached = await asyncio.to_thread(
                    self._verified_cache, release["version"], release["expected_sha256"], release["asset_size"],
                )
        except Exception as exc:
            logger.info("Update check skipped or failed: %s", exc)
            self._next_check_at = monotonic() + UPDATE_RETRY_INTERVAL
            self._retry_on_connect = True
            if self.latest_version:
                self.status = "ready" if previous_status == "ready" else "available"
                self.error = "Could not refresh update details." if manual else None
            elif manual:
                self.status = "error"
                self.error = "Could not check GitHub Releases. Check your internet connection and try again."
            else:
                self.status = "unavailable"
                self.error = None
            return self.public_state()

        self._next_check_at = monotonic() + UPDATE_CHECK_INTERVAL
        self._retry_on_connect = False
        if not release:
            self._clear_release()
            self.status = "up_to_date"
            return self.public_state()

        self._apply_release(release, cached)
        return self.public_state()

    def _clear_release(self) -> None:
        self.latest_version = None
        self.release_name = None
        self.release_url = None
        self.asset_name = None
        self.asset_url = None
        self.asset_size = None
        self.expected_sha256 = None
        self.staged_installer = None
        self.download_progress = 0
        self.error = None

    def _fetch_latest_release(self) -> dict[str, Any] | None:
        request = urllib.request.Request(
            LATEST_RELEASE_URL,
            headers={
                "User-Agent": f"Sonder/{self.current_version}",
                "Accept": "application/vnd.github+json",
            },
        )
        opener = _https_opener()
        with opener.open(request, timeout=8) as response:
            payload = json.loads(response.read().decode("utf-8"))

        if not isinstance(payload, dict) or payload.get("draft") or payload.get("prerelease"):
            return None
        tag_name = str(payload.get("tag_name") or "").strip()
        if "-" in tag_name or not is_newer_version(tag_name, self.current_version):
            return None

        version = clean_version(tag_name)
        html_url = str(payload.get("html_url") or "")
        release_url = html_url if html_url.startswith(RELEASES_WEB_URL) else RELEASES_WEB_URL
        body = str(payload.get("body") or "")

        matched_asset: dict[str, Any] | None = None
        for asset in payload.get("assets") or []:
            if not isinstance(asset, dict):
                continue
            if asset.get("name") != INSTALLER_ASSET_NAME:
                continue
            download_url = str(asset.get("browser_download_url") or "")
            if download_url.startswith(ALLOWED_RELEASE_PREFIX):
                matched_asset = asset
                break

        expected_sha256 = extract_sha256(matched_asset, body) if matched_asset else None
        asset_size = matched_asset.get("size") if matched_asset and isinstance(matched_asset.get("size"), int) else None
        return {
            "version": version,
            "release_name": str(payload.get("name") or f"Sonder {version}"),
            "release_url": release_url,
            "asset_name": INSTALLER_ASSET_NAME if matched_asset else None,
            "asset_url": str(matched_asset.get("browser_download_url")) if matched_asset else None,
            "asset_size": asset_size,
            "expected_sha256": expected_sha256,
        }

    def _cached_installer_path(self, version: str) -> Path:
        safe_version = re.sub(r"[^0-9A-Za-z._-]", "", version) or "latest"
        return update_cache_dir() / f"Sonder-Setup-{safe_version}.exe"

    def _verified_cache(self, version: str, expected_sha256: str, expected_size: int | None) -> Path | None:
        try:
            target = self._cached_installer_path(version)
            size = target.stat().st_size
            if not 0 < size <= MAX_INSTALLER_BYTES or (expected_size is not None and size != expected_size):
                return None
            if target.is_file() and sha256_file(target) == expected_sha256:
                return target
        except OSError:
            pass
        return None

    def _apply_release(self, release: dict[str, Any], cached: Path | None = None) -> None:
        self.latest_version = release["version"]
        self.release_name = release["release_name"]
        self.release_url = release["release_url"]
        self.asset_name = release["asset_name"]
        self.asset_url = release["asset_url"]
        self.asset_size = release["asset_size"]
        self.expected_sha256 = release["expected_sha256"]
        self.error = None

        self.staged_installer = cached
        self.download_progress = 100 if cached else 0
        self.status = "ready" if cached else "available"

    def trusted_release_url(self) -> str:
        if self.release_url and self.release_url.startswith(RELEASES_WEB_URL):
            return self.release_url
        return RELEASES_WEB_URL

    def start_download(self) -> dict[str, Any]:
        self._require_no_check()
        if self.status == "installing":
            raise RuntimeError("An update installer is already starting.")
        if not self.can_self_update:
            raise ValueError("Automatic installation is available only for installed Sonder releases with a verified SHA-256 digest.")
        if self._download_task is not None and not self._download_task.done():
            return self.public_state()
        if self.status == "ready":
            # The final handoff rechecks the file off the event loop.
            return self.public_state()
        self.status = "downloading"
        self.download_progress = 0
        self.error = None
        self._download_task = asyncio.create_task(self._run_download())
        return self.public_state()

    async def _run_download(self) -> dict[str, Any]:
        version = self.latest_version
        asset_url = self.asset_url
        expected_sha256 = self.expected_sha256
        expected_size = self.asset_size
        if not version or not asset_url or not expected_sha256:
            self.status = "error"
            self.error = "Update metadata is incomplete."
            return self.public_state()
        try:
            target = await asyncio.to_thread(
                self._download_and_verify,
                version,
                asset_url,
                expected_sha256,
                expected_size,
            )
            self.staged_installer = target
            self.download_progress = 100
            self.status = "ready"
            self.error = None
        except Exception as exc:
            logger.warning("Failed to prepare Sonder update %s: %s", version, exc)
            self.staged_installer = None
            self.download_progress = 0
            self.status = "error"
            self.error = str(exc) or "Could not download the update installer."
        return self.public_state()

    def _download_and_verify(
        self,
        version: str,
        asset_url: str,
        expected_sha256: str,
        expected_size: int | None,
    ) -> Path:
        if not asset_url.startswith(ALLOWED_RELEASE_PREFIX):
            raise ValueError("Refused update download from an untrusted URL.")
        cached = self._verified_cache(version, expected_sha256, expected_size)
        if cached:
            return cached
        target = self._cached_installer_path(version)

        cache_dir = update_cache_dir()
        cache_dir.mkdir(parents=True, exist_ok=True)
        temp_path = cache_dir / f".download-{uuid.uuid4().hex}.tmp"
        request = urllib.request.Request(
            asset_url,
            headers={
                "User-Agent": f"Sonder/{self.current_version}",
                "Accept": "application/octet-stream",
            },
        )
        opener = _https_opener()
        hasher = hashlib.sha256()
        received = 0
        try:
            with opener.open(request, timeout=30) as response:
                total = expected_size or 0
                if not total:
                    header_length = response.headers.get("Content-Length")
                    if header_length and header_length.isdigit():
                        total = int(header_length)
                if total > MAX_INSTALLER_BYTES:
                    raise ValueError("Update installer exceeds the maximum allowed size.")
                with temp_path.open("wb") as handle:
                    while True:
                        chunk = response.read(256 * 1024)
                        if not chunk:
                            break
                        received += len(chunk)
                        if received > MAX_INSTALLER_BYTES:
                            raise ValueError("Update installer exceeded the maximum allowed size.")
                        handle.write(chunk)
                        hasher.update(chunk)
                        if total > 0:
                            self.download_progress = min(99, received * 100 // total)
            if not received or (expected_size and received != expected_size):
                raise ValueError("Update download finished incomplete.")
            actual_sha256 = hasher.hexdigest().lower()
            if actual_sha256 != expected_sha256.lower():
                raise ValueError("Downloaded installer failed SHA-256 verification.")
            temp_path.replace(target)
            return target
        finally:
            temp_path.unlink(missing_ok=True)

    async def begin_handoff(self) -> tuple[str, Path] | None:
        """Keep new work out until the desktop exits or reports a launch failure."""
        self._require_no_check()
        if self.install_busy:
            raise RuntimeError("Another update operation is already in progress.")
        if not self.can_self_update or self.status != "ready" or not self.staged_installer:
            return None
        self.status = "installing"
        try:
            target = await asyncio.to_thread(
                self._verified_cache, self.latest_version, self.expected_sha256, self.asset_size,
            )
        except BaseException:
            self.cancel_handoff()
            raise
        if self.status != "installing":
            return None
        if target != self.staged_installer:
            self.staged_installer = None
            self.status = "error"
            self.download_progress = 0
            self.error = "The saved installer is missing or damaged. Download the update again."
            return None
        return self.expected_sha256, target

    def cancel_handoff(self) -> None:
        if self.status == "installing":
            self.status = "ready"
