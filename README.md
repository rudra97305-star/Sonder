# Sonder

Sonder is a Windows desktop app for separating vocals and instrumentals with Kim Vocal 2. Choose or drop a local audio file, or paste an individual Spotify track link to use the existing automatic link-download flow. To use TuneFab's Spotify-to-MP3 tool instead, [open TuneFab](https://player.tunefab.com/tools/spotify-to-mp3/) in your browser, download an MP3 there, then import it into Sonder. This link does not change the automatic Spotify-link download flow; separation and MP3 encoding run on your computer.

## Install on Windows

1. Download **Sonder-Setup.exe** from [Releases](https://github.com/rudra97305-star/Sonder/releases) for 64-bit Windows 10 (1809 or later) or Windows 11. The installer includes the model and audio runtime. It can install the Microsoft Visual C++ runtime and uses Microsoft's online bootstrapper if Edge WebView2 is missing.
2. Open **Sonder** from Start. **Settings → Separation engine** shows the active provider. The packaged app prefers DirectML and falls back to CPU if necessary. An NVIDIA GPU is not required.
3. Choose audio in Studio. Pasting a supported track link starts the lookup automatically. If a match is unavailable or requires interactive verification, use a local file instead. No Telegram account is needed.

The installer is unsigned. Windows Smart App Control or organizational policies may block it. If using the portable ZIP instead, extract the entire folder somewhere writable, run **Setup Sonder.cmd**, then open **Sonder.exe**. See the [portable instructions](desktop/share/READ%20ME.txt).

## Update notifications

- **v1.1.0 and earlier:** these versions have no update checker. Close Sonder and run a newer `Sonder-Setup.exe` once, in the same installation folder. If you distribute the installer, share the new release link with these users directly.
- **v1.2.0:** checks for a newer stable release when opened online. Reopen Sonder after a release or use **Settings → Check for updates**.
- **v1.2.1 and later:** installed, portable and source copies check at startup and hourly while Studio is open. If the service is unreachable, Sonder retries after five minutes or when the connection returns. The check only requests public release metadata, not your music or library.
- **v1.2.2:** adds a direct link to TuneFab's standalone Spotify-to-MP3 tool. The existing automatic Spotify-link download flow is unchanged.

A newer release appears at the top of Studio. If the desktop window is in the background, Sonder also requests a Windows notification once per new version per session, subject to Windows notification settings. Select it to review the update, not to install it. **Later** hides that version for this session; **Settings → Review update** brings it back. To get release notices while Sonder is closed, you can subscribe to **Watch → Custom → Releases** on the [repository](https://github.com/rudra97305-star/Sonder).

**Update now** is available on installed copies with a verifiable Windows installer. It downloads and verifies the installer, upgrades in place and reopens Sonder. Finish active work first. If Windows refuses to start the installer, Studio remains open. Portable and source copies, or releases without a verified installer, offer **View release** instead.

## Tracks, storage and recovery

- Inputs: MP3, WAV, FLAC, M4A, AAC, AIFF, Ogg, Opus or WMA, up to **128 MiB and 60 minutes**. The queue accepts four tracks, including the current separation and any uploads. One runs at a time. Wait for an active track to finish before submitting the same name again.
- Sonder uses the **song title** for both local files and downloads, without adding the artist or album. It reads the embedded title first. For untagged files it uses the filename, recognizing `Artist - Title` and `Artist - Album - Title`. If a file uses a different order, set its title tag for an exact match.
- For example, `Music\Sonder\Daybreak\` contains `Daybreak.mp3`, `Daybreak (Vocals).mp3` and `Daybreak (Instrumental).mp3` (320 kbps, stereo, 44.1 kHz). The first is a re-encoded mix, not a bit-for-bit backup. Local originals are never moved or modified.
- Change the parent folder in **Settings → Save to**. Repeats get a new folder (`Daybreak (2)`, `Daybreak (3)`, etc.) with the same filenames. The three MP3s appear together only after successful encoding.
- Decoded audio and working WAVs use temporary disk space on the output drive, not whole-track arrays in RAM. Allow roughly **4 GB** free for an hour-long track.
- If a downloaded track fails, **Your sessions → Retry** uses the saved MP3 and the current output folder, even after restarting. **Remove** deletes that saved copy after confirmation. A rejected import may instead show a file path to choose manually. For a failed local file, select the original again.
- Keep the workspace's `data/` folder private. It contains settings, logs, WebView profiles and any saved downloads (`data/recovery/`). Other session history is in memory. For the installed app the default workspace is `%LOCALAPPDATA%\Programs\Sonder`.

## Run from source

Use 64-bit **Python 3.10** with the Windows Python launcher, Windows PowerShell, .NET Framework 4.8 and the [Edge WebView2 Runtime](https://developer.microsoft.com/microsoft-edge/webview2/). Start in the repository root:

```powershell
.\run.bat --desktop
```

This prepares `.venv310`, checks the pinned packages, builds `outputs\Sonder.exe` and opens it. On first launch, open **Settings → Get model**. Sonder checks the known SHA-256 before installing the weights, then warms the engine. Subsequent launches can use `outputs\Sonder.exe` directly; keep it with the workspace. Rebuild after editing the C# launcher.

Other development modes:

```powershell
.\run.bat --setup                  # Prepare Python only; no server or window
.\desktop\build.ps1                # Build just the launcher
.\run.bat                          # Local file UI at http://127.0.0.1:8765
```

Close the browser-mode server before opening the desktop app. Track links and the native folder picker require the desktop window. The build restores `Microsoft.Web.WebView2` **1.0.3240.44** from NuGet into `vendor/`. For an offline build, pass `-WebViewSdkRoot` pointing to the extracted package or set `SONDER_WEBVIEW_SDK`. The SDK is separate from the browser runtime.

The source runtime uses the same pinned audio dependencies as the installer. It no longer downloads a moving UVR branch or installs the upstream Torch/CLI stack. If an older `.venv310` has conflicting packages, close Sonder, rename that environment as a backup, and rerun `run.bat --setup`. Do not remove `data/` or your model. FFmpeg is supplied by `imageio-ffmpeg`; a source checkout also checks PATH and the configured UVR folder first.

### Optional CUDA setup

For a UVR installation that already contains Kim Vocal 2, CUDA 11 and cuDNN 8:

```powershell
.\run.bat --setup
.\desktop\setup-gpu.ps1 -UvrInstall 'C:\Apps\Ultimate Vocal Remover'
.\desktop\setup-gpu.ps1 -CheckOnly
```

After the inference check passes, the script saves the selected directory in `data/uvr-install.txt`. Restart the app. Source builds use this directory for the model, CUDA DLLs and FFmpeg. `SONDER_UVR_INSTALL` overrides the saved directory. `UVR_BASE_PATH`, if set, changes the source workspace's **model destination**, not the UVR installation. Packaged builds use their bundled files.

## Tests

Use Python 3.10 or 3.11 and Node.js 22. The regression suite requires no GPU, real model, Spotify account or live release service. It uses temporary folders, synthetic audio, real FFmpeg, a simulated inference session and mocked network responses.

```sh
python -m pip install -r requirements-test.txt
python -m unittest discover -s tests -v
node --test tests/studio.test.cjs
```

[CI](.github/workflows/test.yml) runs both suites on Linux and Windows and compiles the Windows launcher. A manual **Run workflow** also downloads the checksum-verified model and starts the real engine from both staged Windows layouts. It does not publish or install anything. After changing a dependency, update `desktop/share/requirements.txt` (shared lock) and verify both packaging modes.

## Build and verify a release

Prepare a source workspace with `run.bat --setup` and install the model in Settings. Packaging expects `vendor\uvr-headless-master\models\MDX_Net_Models\Kim_Vocal_2.onnx` under the repository root. The name is retained for compatibility with existing workspaces. Set `VERSION` to `major.minor.patch` before building.

Use the Inno Setup compiler, the official Windows x64 embedded Python **3.10.11** ZIP, the x64 Visual C++ redistributable and the WebView2 Evergreen Bootstrapper. For example, with the prerequisites in `C:\SonderBuild`:

```powershell
.\desktop\build-installer.ps1 `
  -InnoCompiler 'C:\Program Files (x86)\Inno Setup 6\ISCC.exe' `
  -EmbeddedPython 'C:\SonderBuild\python-3.10.11-embed-amd64.zip' `
  -VCRedistributable 'C:\SonderBuild\vc_redist.x64.exe' `
  -WebViewBootstrap 'C:\SonderBuild\MicrosoftEdgeWebview2Setup.exe'
```

`-BuildPython`, `-WheelDirectory` and `-WebViewSdkRoot` override the Python executable, offline wheel directory and extracted SDK. The result is `outputs\Sonder-Setup.exe`. For the ZIP, `desktop/build-share.ps1` additionally requires `-PythonInstaller` (3.10.11 x64) and `-PipWheel` (25.3) instead of the Inno compiler and WebView bootstrapper.

Before publishing, smoke-test a fresh Windows install and an in-place upgrade: verify CPU/GPU status, local separation, repeated filenames, retry, saved output settings, app restart and preserved tracks. Use a stable `v<version>` release tag and the exact asset name `Sonder-Setup.exe`. The installer build prints the SHA-256. The updater uses the GitHub asset digest or a release-body line formatted `**SHA-256** <64 hex characters>`.

Building an installer alone does not notify users. Publish a **newer** version as the latest stable GitHub Release with the installer attached. Drafts, prereleases and replacements under the same version do not trigger a new alert. For startup failures, inspect `data/desktop.log` before reopening the app.

## License

Copyright (c) 2026 **Rudra Balpande**. Licensed under the [MIT License](LICENSE). See [NOTICE](NOTICE) for third-party notices.
