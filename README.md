# Code Hunter

[![tests](https://github.com/DavidTorresRial/code-hunter/actions/workflows/tests.yml/badge.svg)](https://github.com/DavidTorresRial/code-hunter/actions/workflows/tests.yml)
![Python](https://img.shields.io/badge/python-3.11%2B-3776AB)
![Platform](https://img.shields.io/badge/platform-Windows-555)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

Real-time detection of gift codes in live streams. Code Hunter watches many Twitch and YouTube
live streams at once (18 on the [test machine](#performance)), reads both the **video** (GPU OCR
+ QR) and the **chat**, and the moment a code is confirmed it copies it to the clipboard, beeps, and files a complete record of
where and when it appeared.

Everything runs locally on one Windows PC. No paid APIs, no cloud services.

The story behind it, and how it works in practice, is in this
**[LinkedIn post](https://www.linkedin.com/feed/update/urn:li:ugcPost:7530027332116578305/)**.

![Control panel: codes detected on screen, in QR and in chat (sample data)](docs/panel.png)
<sub>Control panel, codes tab (sample data).</sub>

> **About this repository.** This is the public, *detection-only* edition of a private project.
> See [What is not included, and why](#what-is-not-included-and-why).

## Highlights

- **Custom GPU OCR engine** (`hunter/fastocr.py`): PP-OCRv6 models on ONNX Runtime (DirectML),
  with image preparation and box search done in OpenCV instead of Python and fixed-size batches
  sent to the GPU. **50-100 ms per frame instead of 300-450 ms** with the stock RapidOCR pipeline.
- **Two-read confirmation**: a code on screen only counts when two independent reads agree, which
  absorbs single-character OCR errors (O/0, S/5, Z/2…). QR codes are accepted on the first read.
- **Chat trust model**: codes posted by the streamer, moderators, VIPs or Twitch staff (by their
  badge) trigger an alert; anyone else's are stored as "untrusted", since trolls paste fake codes.
- **Self-tuning load**: channels are spread across worker processes, frames per second are
  allocated by priority, channels that give out codes more often get more frames, and static
  images are not re-read.
- **Resilience**: automatic reconnects, lag detection (a stream that falls more than 3 s behind is
  reconnected), ad-break detection and a supervisor that restarts crashed workers.
- **Local web panel** (`python -m hunter panel`): live channel thumbnails, per-channel screen
  zones, code history with captures, statistics, diagnostics timeline and settings.
- **109 automated tests** (pytest), no network or GPU needed to run them.

## How it works

```
Chat (anonymous IRC, one connection for all channels) ─► code regex ─────────────┐
                                                                                 ├─► record + clipboard + beep
Video per channel (streamlink, low latency ─► FFmpeg)                            │
  └─► N frames/s ─► GPU OCR: detect text ─► drop boxes that can't be a code ─►   │
      recognise ─► regex ─► 2 matching reads ────────────────────────────────────┘
```

| Module | Role |
|---|---|
| `stream.py`, `scanner.py` | Pull each stream with streamlink + FFmpeg and schedule frames across processes |
| `fastocr.py`, `ocr.py` | GPU text detection and recognition (PP-OCRv6, ONNX Runtime DirectML) |
| `codes.py`, `voting.py` | Code formats, false-positive filters and the two-read vote |
| `chat.py` | Twitch IRC client, badge-based trust, chat context saved with each code |
| `sink.py` | Confirms, de-duplicates, alerts and writes the record (SQLite + JSON + captures) |
| `panel.py`, `panel.html` | Local HTTP API and single-page control panel (no framework) |
| `diag.py`, `health.py`, `checks.py` | Event log, health checks and pre-flight checks |

## Performance

All figures were measured on the machine below. On other hardware the number of streams it can
handle will differ: the GPU (OCR) and the network (6-8 Mbps per 1080p stream) are the limits.

| Test machine | |
|---|---|
| CPU | Intel Core i9-14900HX (24 cores, 32 threads) |
| GPU | NVIDIA GeForce RTX 5070 Laptop (OCR via DirectML) |
| RAM | 32 GB |
| OS | Windows 11 Pro |
| Network | Wired, 1 Gbps |

Real Twitch streams at 1080p60:

| Streams at once | Network | CPU | GPU | Frames analysed per second | Streams lagging |
|---|---|---|---|---|---|
| 6 | 49 Mbps | 15 % | 47 % | 43 | none |
| 12 | 89 Mbps | 21 % | 52 % | 40 | none |
| 18 | 126 Mbps | 30 % | 55 % | 48 | none |

18 is the most that was tested, not a hard limit: the GPU was at ~55 %. On slower hardware the program lowers the frames per
channel automatically when the GPU or the network can't keep up.

OCR engine comparison with 20 streams at 720p:

| | Stock RapidOCR | **Custom engine** |
|---|---|---|
| Time per frame | 300-450 ms | **50-100 ms** |
| Frames per channel | ~1/s | **~3/s** |
| CPU | 50-85 % | **15-33 %** |

Latency added by the program, from the code appearing in the video it receives to the clipboard:
**~0.2 s** (next frame + OCR + confirming read). Twitch's own stream delay (2-5 s) comes on top
and is the same for every viewer. Codes in chat arrive in under 1 s.

## Getting started

Requirements: Windows 10/11, Python 3.11+, [FFmpeg](https://ffmpeg.org/) on the PATH, and a GPU
with DirectML support for the fast OCR path (it also runs on CPU, slower).

```bat
setup.bat                       :: creates .venv and installs requirements.txt
copy config.example.toml config.toml
panel.bat                       :: opens the control panel at http://127.0.0.1:8765
```

Add channels from the panel (or in `config.toml`) and press **Encender**. Other commands:

```bat
.venv\Scripts\python -m hunter test-text "giveaway: 7KQ2-MX4P-9RTB"   :: try the detector on text
.venv\Scripts\python -m hunter test-image screenshot.png             :: try the OCR on an image
.venv\Scripts\python -m hunter test-alert                            :: clipboard + beep with a fake code
.venv\Scripts\python -m hunter comprobar                             :: network, GPU, disk and clock checks
.venv\Scripts\python -m pytest -q                                    :: run the test suite
```

The panel, the logs and the config comments are in Spanish.

## What is not included, and why

The private version of this project goes one step further: it **redeems** the code by itself.
It drives the store's redeem form in the browser, reads the result back with OCR, and spreads
codes across several accounts. That part is deliberately **left out of this repository**:

- **Platform rules.** Automating a store's redeem flow and running several accounts to collect
  giveaway codes goes against the terms of service of the platforms involved. Publishing it
  would mean distributing a tool built to break those rules.
- **Fairness.** Streamer giveaways are meant for the people watching. A public, ready-to-run
  auto-redeemer would let anyone take those codes from real viewers within a second.
- **Privacy and security.** That code is tied to personal browser profiles, account sessions
  and local paths, none of which belong in a public repository.

What stays here is the technically interesting part, and it is complete and usable on its own:
multi-stream video ingestion, the GPU OCR engine, chat monitoring, confirmation logic, storage,
diagnostics and the panel. When a code is confirmed, this edition **alerts you and stops there**:
what to do with it is up to you.

## License

[MIT](LICENSE) © 2026 David Torres Rial
