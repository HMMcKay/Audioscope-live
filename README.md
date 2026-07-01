# audioscope · live

A passive, read-only peek at whatever your **default Windows output device** is playing —
live level meters, stereo/goniometer, spectrum, tonal balance, and a rolling summary,
rendered in the terminal.

It rides along on the render endpoint's mix via **WASAPI loopback in shared mode**: it never
opens the mic, never asks for exclusive mode, never resamples the device, and never records
anything. Just live numbers.

```
 keys:  Z = reset the rolling window / peak hold      Q / Esc = quit
```

---

## ⚠️ Windows only — by design

This tool taps the Windows audio mixer through **WASAPI loopback**, and uses `msvcrt` for
keyboard handling. Both are Windows-only. It **cannot** run in a Linux/Docker container:
a container is isolated from the host's audio endpoint, so there is no output mix to tap and
no WASAPI host API present. Run it directly on Windows.

Requires **Python 3.9+** on Windows 10/11.

---

## Quick start (one click)

Double-click **`run.bat`**, or from a terminal:

```bat
run.bat
```

On first run it creates an isolated `.venv`, installs the dependencies
(`sounddevice`, `numpy`, `rich`), and launches. Later runs skip straight to launch.

Arguments are forwarded to the app:

```bat
run.bat --list                 REM list audio devices / host APIs, then exit
run.bat --window 60 --fps 30   REM 60s rolling window, 30 fps redraw
run.bat --device 7             REM force a specific output device index
```

## Standalone executable (no Python needed to run)

Build a single self-contained binary with PyInstaller:

```bat
build_exe.bat
```

This produces `dist\audioscope-live.exe` (PortAudio, numpy, and rich all bundled). Ship or
run that `.exe` on any Windows machine without installing Python.

## Manual install (if you prefer)

```bat
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
python audioscope_live.py
```

---

## Command-line options

| Flag          | Default | Meaning                                             |
|---------------|---------|-----------------------------------------------------|
| `--list`      | —       | Print audio devices and host APIs, then exit        |
| `--device N`  | auto    | Force output device index (see `--list`)            |
| `--blocksize` | 2048    | Capture block size in frames                         |
| `--window`    | 30.0    | Rolling-window length in seconds                     |
| `--fps`       | 20      | Redraw rate                                          |

## What it shows

- **Levels** — L/R RMS + true peak meters with attack/release ballistics, sum level, crest factor, clip flag.
- **Stereo** — pan (balance), phase correlation, width, and a live braille **goniometer**.
- **Spectrum** — log-frequency bars with falling peak hold; centroid / dominant / rolloff readouts.
- **Tonal balance** — coarse 7-band (sub → air) relative energy.
- **Rolling window** — level / peak / phase / brightness / pan ranges and clip count over the last *N* seconds (press **Z** to reset).

The audio callback does the bare minimum — copy the buffer and grab the peak so no transient
is missed between frames — while all the expensive math (RMS, correlation, FFT, rolling stats)
happens off-thread in the draw loop, staying out of the audio path's way.

## Troubleshooting

- **"no WASAPI host API — loopback is windows-only"** — you're not on Windows (or in a container). This tool must run natively on Windows.
- **"missing: sounddevice"** — the PortAudio native library didn't load; reinstall with `pip install --force-reinstall sounddevice`.
- **No signal / silence** — make sure audio is actually playing on the *default* output device, or pick the right one with `--list` then `--device N`.

## License

MIT — see [LICENSE](LICENSE).
