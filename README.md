# Game Clipper

Record and clip **only your game** on Windows. Overlays like Crosshair X, Discord and stat overlays stay out of your videos.

**[Download and website](https://shadowclipper.github.io/game-clipper/)**  ·  [Latest release](https://github.com/ShadowClipper/game-clipper/releases/latest)

## Features
- Game-window capture (Windows Graphics Capture) or whole-screen capture
- Start/stop recording, plus instant replay from 10 seconds up to 20 minutes
- Pick every sound: game only, any app (Discord, Spotify...), all PC sound from any output, any microphone - each with its own volume
- Push to talk with as many keys as you need (voice + radio)
- GPU encoding (NVIDIA NVENC, AMD AMF, Intel QSV) at 30/60/120 FPS
- Changeable global hotkeys (default Alt+F9 record, Alt+F10 save clip)

## Requirements
Windows 10 (2004+) or 11, Python 3 (the app offers to install it) and FFmpeg 8+ (the app downloads it on first run).

## Source
`src/` holds the app (`clipper.py` UI, `engine.py` capture/audio), the WASAPI audio helper (`proc_audio.cpp`) and the one-file launcher (`src/build/`).
Video is recorded with [FFmpeg](https://ffmpeg.org) (GPL v3).
