"""Install only the verified Kim Vocal 2 weights, without the full UVR Python stack."""

from __future__ import annotations

import hashlib
import os
import urllib.request
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import BinaryIO

MODEL_FILE = Path("models") / "MDX_Net_Models" / "Kim_Vocal_2.onnx"
MODEL_URL = "https://github.com/TRvlvr/model_repo/releases/download/all_public_uvr_models/Kim_Vocal_2.onnx"
MODEL_BYTES = 66_759_214
MODEL_SHA256 = "ce74ef3b6a6024ce44211a07be9cf8bc6d87728cc852a68ab34eb8e58cde9c8b"


def configured_uvr(data: Path) -> Path | None:
    """Read the same installation that desktop/setup-gpu.ps1 validated."""
    try:
        location = os.getenv("SONDER_UVR_INSTALL") or (data / "uvr-install.txt").read_text(encoding="utf-8-sig")
        path = Path(location.strip()).expanduser()
        return path if path.is_absolute() else None
    except (OSError, ValueError, RuntimeError):
        return None


class InvalidModel(ValueError):
    pass


class ModelStore:
    def __init__(self, target: Path, local: Path | None):
        self.target = target
        self.local = local
        self._verified = None

    def installed(self) -> bool:
        """Avoid rehashing 64 MB on every status poll; invalidate on file changes."""
        try:
            stat = self.target.stat()
            if stat.st_size != MODEL_BYTES:
                return False
            identity = (stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns)
            if self._verified != identity:
                with self.target.open("rb") as source:
                    self._verify(source)
                self._verified = identity
            return True
        except (OSError, InvalidModel):
            return False

    @staticmethod
    def _verify(source: BinaryIO, destination: BinaryIO | None = None) -> None:
        digest = hashlib.sha256()
        size = 0
        while chunk := source.read(1024 * 1024):
            size += len(chunk)
            if size > MODEL_BYTES:
                break
            digest.update(chunk)
            if destination is not None:
                destination.write(chunk)
        if size != MODEL_BYTES or digest.hexdigest() != MODEL_SHA256:
            raise InvalidModel("Kim Vocal 2 is incomplete or damaged. Get the model again in Settings.")

    def _install(self, source: BinaryIO) -> None:
        self.target.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=self.target.parent) as directory:
            temporary = Path(directory) / self.target.name
            with temporary.open("xb") as destination:
                self._verify(source, destination)
            temporary.replace(self.target)
            self._verified = None

    def ensure(self, download: bool = False) -> bool:
        if self.installed():
            return True
        if self.local and self.local.is_file():
            try:
                with self.local.open("rb") as source:
                    self._install(source)
                return True
            except InvalidModel:
                if not download:
                    raise
        if download:
            with urllib.request.urlopen(MODEL_URL, timeout=30) as response:
                self._install(response)
            return True
        if self.target.is_file():
            raise InvalidModel("Kim Vocal 2 is damaged. Get the model again in Settings.")
        return False
