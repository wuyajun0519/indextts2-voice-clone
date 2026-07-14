# IndexTTS2 Voice Clone

A creator-focused macOS client for an existing IndexTTS2 service running on a Windows GPU.

This repository contains **only the voice-cloning tool**. It does not include the creator dashboard, avatar generation, knowledge base or other private workspace modules.

![Voice clone workspace](docs/images/voice-clone-main.jpg)

![Generation parameters](docs/images/voice-clone-parameters.jpg)

[Watch the 9-second interface demo](docs/demo/voice-clone-demo.mp4)

## Features

- Long-form Chinese text segmentation and editable segment cards
- Batch generation, single-segment generation, retry and stop
- Resume-friendly project history and per-segment audio management
- Three mutually exclusive emotion modes:
  - follow the voice reference tone;
  - use a separate emotion-reference audio file;
  - fine emotion-vector controls
- Configurable emotion weight, default `0.90`
- Audio merge with configurable pauses
- Optional `人声增强 · V2` post-processing
- Local macOS interface with a remote Windows IndexTTS2 backend

## What is not included

- IndexTTS2 model weights or server code
- MuseTalk or avatar-generation features
- The maintainer's creator dashboard, knowledge base or auxiliary tools
- Reference voices, generated audio, project history or personal configuration

## Requirements

- macOS 10.15 or later
- Python 3.9 or later
- `ffmpeg` and `ffprobe` for merging and voice enhancement
- A separately deployed IndexTTS2 Gradio service, normally with a compatible `/gen_single` endpoint

Python 3.13 is supported through the included standard-library multipart parser; the removed `cgi` module is not required.

## Run from source

1. Copy `config.example.json` to `config.json`, or configure the Windows address in the UI.
2. Run `scripts/start_voice_clone.command`.
3. Open `http://127.0.0.1:8787` if the browser does not open automatically.

Runtime configuration, projects, reference voices and generated audio are stored under:

`~/Library/Application Support/IndexTTS2 Voice Clone`

On first launch, existing data from older `Indextts2Batch` installations is copied to the new location when found. The old copy is left untouched.

## Build a macOS release

Run `scripts/build_release.command`. It creates an ad-hoc signed standalone `.app`, GitHub Release ZIP and DMG under `dist/`. The app embeds the public Python source and does not depend on an external source folder.

Public binaries still require Developer ID signing and notarization to avoid Gatekeeper warnings.

## Privacy and responsible use

The local interface binds to `127.0.0.1`. Windows inference normally travels over plain HTTP on the trusted LAN; use a VPN or authenticated tunnel outside a trusted network.

Only clone voices you own or have explicit permission to use. See [RESPONSIBLE_USE.md](RESPONSIBLE_USE.md).

## License

MIT. This license covers this client repository only. IndexTTS2, model weights and connected services retain their own licenses.
