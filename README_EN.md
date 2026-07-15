# IndexTTS2 Voice Clone

[简体中文](README.md) · Unofficial community client

A creator-focused macOS client for an existing IndexTTS2 service running on a Windows GPU machine.

This repository contains **only the voice-cloning tool**. It does not include the creator dashboard, avatar generation, knowledge base, or other private workspace modules.

![Voice clone workspace](docs/images/voice-clone-main.jpg)

![Generation parameters](docs/images/voice-clone-parameters.jpg)

[Watch the 9-second interface demo](docs/demo/voice-clone-demo.mp4)

## Features

- Long-form Chinese text segmentation and editable segment cards
- Batch generation, single-segment retry, stop, and resumable project history
- Three mutually exclusive emotion modes: voice-reference tone, emotion-reference audio, and fine emotion vectors
- Configurable emotion weight, default `0.90`
- Audio merging with configurable pauses
- Optional `Voice Enhance V2` post-processing
- Local macOS interface with a remote Windows IndexTTS2 backend

## API compatibility

When testing a connection, the client inspects Gradio's `/config` and supports both profiles without forcing one into the other:

- official IndexTTS2 `/gen_single`: 24 inputs, without `speech_speed`;
- custom `/gen_single`: 25 inputs, with `speech_speed` inserted at input index 16.

The speed control is shown only for the 25-input profile. Existing saved 25-input configurations remain unchanged. Other endpoint shapes can still be configured by editing the input template.

## Requirements

- macOS 10.15 or later
- Apple Silicon (arm64) for the current binary release
- Python 3.9 or later
- A separately deployed IndexTTS2 Gradio service
- FFmpeg for Voice Enhance V2 and certain audio-merge fallbacks

Python 3.13 is supported through the included standard-library multipart parser; the removed `cgi` module is not required. Python, FFmpeg, IndexTTS2 server code, and model weights are not bundled.

## Install the macOS build

Download `IndexTTS2-Voice-Clone-v0.1.0-macOS-arm64.dmg` from Releases, open it, and drag the app to Applications. The v0.1 build is ad-hoc signed and not notarized, so on first launch you may need to right-click the app in Finder and choose **Open**.

Enter the Windows IndexTTS2 service address and click the connection test. The client will select a detected official 24-input or custom 25-input template.

## Run from source

1. Copy `config.example.json` to `config.json`, or configure the Windows address in the UI.
2. Run `scripts/start_voice_clone.command`.
3. Open `http://127.0.0.1:8787` if the browser does not open automatically.

Runtime configuration, projects, reference voices, and generated audio are stored under:

`~/Library/Application Support/IndexTTS2 Voice Clone`

On first launch, existing data from older `Indextts2Batch` installations is copied to the new location when found. The old copy is left untouched.

## Build a macOS release

Run `scripts/build_release.command`. It creates an ad-hoc signed app, ZIP, and DMG under `dist/`, with versioned architecture-specific names such as:

- `IndexTTS2-Voice-Clone-v0.1.0-macOS-arm64.zip`
- `IndexTTS2-Voice-Clone-v0.1.0-macOS-arm64.dmg`

The app embeds the public Python source and does not depend on an external source folder, but the system still provides Python and FFmpeg where required. Developer ID signing and notarization are needed to avoid Gatekeeper warnings for public binaries.

## Privacy and responsible use

The local interface binds to `127.0.0.1`. Windows inference normally travels over plain HTTP on the trusted LAN; use a VPN or authenticated tunnel outside a trusted network.

Only clone voices you own or have explicit permission to use. See [RESPONSIBLE_USE.md](RESPONSIBLE_USE.md). Report security issues through the repository's private vulnerability-reporting form.

## What is not included

- IndexTTS2 model weights or server code
- Avatar generation, creator dashboard, knowledge base, or auxiliary tools
- Reference voices, generated audio, project history, logs, or personal configuration

## License

MIT. This license covers this client repository only. IndexTTS2, model weights, and connected services retain their own licenses.

Official IndexTTS2 project: [index-tts/index-tts](https://github.com/index-tts/index-tts)
