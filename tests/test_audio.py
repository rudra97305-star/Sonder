import hashlib
import io
import os
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import soundfile as sf
from imageio_ffmpeg import get_ffmpeg_exe

import kim_engine as kim
import model_store
from app import encode_mp3
from model_store import InvalidModel, ModelStore, configured_uvr


class ModelTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root / "local.onnx"
        self.target = self.root / "model.onnx"
        self.store = ModelStore(self.target, self.source)
        self.weights = b"sample weights"
        settings = patch.multiple(
            model_store, MODEL_BYTES=len(self.weights), MODEL_SHA256=hashlib.sha256(self.weights).hexdigest()
        )
        settings.start()
        self.addCleanup(settings.stop)

    def test_only_verified_models_replace_the_destination(self):
        self.target.write_bytes(b"unchanged")
        for bad in (b"x", b"x" * len(self.weights), self.weights + b"extra"):
            self.source.write_bytes(bad)
            with self.assertRaises(InvalidModel):
                self.store.ensure()
            self.assertEqual(self.target.read_bytes(), b"unchanged")
            self.assertFalse(self.store.installed())
        self.source.write_bytes(self.weights)
        self.assertTrue(self.store.ensure())
        self.assertTrue(self.store.installed())
        self.assertEqual(self.target.read_bytes(), self.weights)
        self.source.write_bytes(b"x" * len(self.weights))
        self.source.replace(self.target)
        self.assertFalse(self.store.installed())

    def test_damaged_local_file_can_be_repaired_by_verified_download(self):
        self.source.write_bytes(b"x")
        with (
            patch("model_store.urllib.request.urlopen", return_value=io.BytesIO(b"bad")),
            self.assertRaises(InvalidModel),
        ):
            self.store.ensure(download=True)
        self.assertFalse(self.target.exists())
        with patch("model_store.urllib.request.urlopen", return_value=io.BytesIO(self.weights)) as fetch:
            self.assertTrue(self.store.ensure(download=True))
            self.assertTrue(self.store.ensure(download=True))
            fetch.assert_called_once()
        self.assertEqual(self.target.read_bytes(), self.weights)

    def test_custom_uvr_install_is_shared_with_the_workspace(self):
        with patch.dict(os.environ, {"SONDER_UVR_INSTALL": ""}):
            self.assertIsNone(configured_uvr(self.root))
            path = self.root / "Custom UVR"
            (self.root / "uvr-install.txt").write_text(str(path), encoding="utf-8-sig")
            self.assertEqual(configured_uvr(self.root), path)
            os.environ["SONDER_UVR_INSTALL"] = str(self.root / "override")
            self.assertEqual(configured_uvr(self.root), self.root / "override")


class PassthroughTransform:
    """Keep sample values so any overlap, trim or padding error is observable."""

    def forward(self, block):
        self.block = block
        return np.zeros((1, 4, 3, 1), dtype=np.float32)

    def inverse(self, spectrum):
        return self.block


class AudioTests(unittest.TestCase):
    def setUp(self):
        self.engine = kim.KimEngine.__new__(kim.KimEngine)
        self.engine._np = np
        self.engine._window = np.hanning(kim.CHUNK_SIZE).astype(np.float32)
        self.engine._inference_lock = threading.Lock()
        self.engine._input_name = "input"
        self.engine._session = SimpleNamespace(run=lambda _, inputs: [inputs["input"]])
        self.engine._stft = PassthroughTransform()

    def test_overlap_add_exact_length_and_reconstruction(self):
        rng = np.random.default_rng(42)
        for n in (
            1,
            kim.STEP - kim.TRIM,
            kim.STEP - kim.TRIM + 1,
            kim.STEP - 1,
            kim.STEP,
            kim.STEP + 1,
            3 * kim.STEP + 11,
        ):
            with self.subTest(frames=n):
                mix = rng.uniform(-0.5, 0.5, size=(n, 2)).astype("<f4")
                voice, backing, progress = [], [], []
                self.engine._separate_pcm(
                    io.BytesIO(mix.tobytes()),
                    n,
                    SimpleNamespace(write=voice.append),
                    SimpleNamespace(write=backing.append),
                    progress.append,
                )
                vocals = np.concatenate(voice)
                self.assertEqual(vocals.shape, (n, 2))
                self.assertTrue(np.isfinite(vocals).all())
                np.testing.assert_allclose(vocals, mix * kim.COMPENSATION, atol=1e-6)
                np.testing.assert_allclose(vocals + np.concatenate(backing), mix, atol=1e-6)
                self.assertEqual((progress[0], progress[-1]), (0, 100))
                self.assertEqual(progress, sorted(progress))

    def test_real_ffmpeg_stft_and_mp3_export_without_a_gpu(self):
        self.engine._stft = kim.MdxStft()
        t = np.arange(48000) / 48000
        signal = np.sin(2 * np.pi * 440 * t) * 0.25
        with TemporaryDirectory() as directory:
            source, vocals, instrumental, mp3 = (
                Path(directory) / name for name in ("mono.wav", "voice.wav", "inst.wav", "Mono (Vocals).mp3")
            )
            sf.write(source, signal, 48000, subtype="FLOAT")
            self.engine.separate(get_ffmpeg_exe(), source, vocals, instrumental, lambda _: None)
            voice, rate = sf.read(vocals)
            backing, _ = sf.read(instrumental)
            self.assertEqual(rate, kim.SAMPLE_RATE)
            self.assertEqual(voice.shape, (rate, 2))
            self.assertGreater(np.max(np.abs(voice)), 0.1)
            mix = voice + backing
            np.testing.assert_allclose(mix[:, 0], mix[:, 1], atol=1e-6)
            # FFmpeg pans a mono channel to stereo at -3 dB per channel.
            expected = np.sin(2 * np.pi * 440 * np.arange(rate) / rate) * 0.25 / np.sqrt(2)
            np.testing.assert_allclose(mix[100:-100, 0], expected[100:-100], atol=1e-4)
            self.assertTrue(np.isfinite(mix).all())
            encode_mp3(get_ffmpeg_exe(), vocals, mp3)
            self.assertGreater(mp3.stat().st_size, 39000)

    def test_long_audio_is_rejected_before_inference_instead_of_truncated(self):
        with TemporaryDirectory() as directory, patch.object(kim, "MAX_AUDIO_SECONDS", 1):
            source = Path(directory) / "audio.wav"
            sf.write(source, np.zeros(kim.SAMPLE_RATE + 1), kim.SAMPLE_RATE)
            with self.assertRaisesRegex(ValueError, "no longer"):
                self.engine.separate(
                    get_ffmpeg_exe(),
                    source,
                    source.with_name("voice.wav"),
                    source.with_name("backing.wav"),
                    lambda _: self.fail("Unexpected inference"),
                )
            self.assertEqual(list(Path(directory).iterdir()), [source])
