# audioscope_live.py
#
# a passive, read-only peek at whatever your default output device is playing.
# WASAPI loopback in SHARED mode: it rides along on the render endpoint's mix,
# never opens the mic, never asks for exclusive mode, never resamples the device.
# the audio callback does the bare minimum -- copy the buffer and grab the peak
# so we don't miss a transient between frames -- and everything expensive (RMS,
# correlation, FFT, the rolling-window math) happens off-thread in the draw loop.
# the whole point is to stay out of the audio path's way.
#
# no recording, no files, no A/B. just live numbers and a rolling summary.
#
#   deps:  pip install sounddevice numpy rich
#   keys:  Z = reset the rolling window / peak hold     Q / Esc = quit

import time
import math
import argparse
import threading
from collections import deque

import numpy as np

try:
    import sounddevice as sd
except Exception:                 # also catches OSError when PortAudio's lib is missing
    sd = None
try:
    from rich.live import Live as RichLive
    from rich.panel import Panel
    from rich.console import Console, Group
    from rich.text import Text
    from rich.table import Table
    HAVE_RICH = True
except Exception:
    HAVE_RICH = False
try:
    import msvcrt
except ImportError:
    msvcrt = None


TINY = 1e-12

# coarse "tonal balance" buckets for the live readout. eyeballed, not octave-exact.
BANDS = [(20, 60, "sub"), (60, 250, "bass"), (250, 500, "lo-mid"),
         (500, 2000, "mid"), (2000, 4000, "hi-mid"), (4000, 8000, "pres"),
         (8000, 20000, "air")]


# ---------------------------------------------------------------------------
#  signal maths  (pure numpy; same routines I validated in the bigger tool)
# ---------------------------------------------------------------------------

def db(x):
    return 20.0 * math.log10(max(float(x), TINY))


def as_stereo(block):
    b = np.asarray(block, dtype=np.float64)
    if b.ndim == 1:
        return np.column_stack([b, b])
    if b.shape[1] == 1:
        return np.column_stack([b[:, 0], b[:, 0]])
    if b.shape[1] > 2:
        return b[:, :2]
    return b


def levels(block):
    b = as_stereo(block)
    L, R = b[:, 0], b[:, 1]
    if L.size == 0:
        return 0.0, 0.0, 0.0, 0.0
    return (math.sqrt(float(np.mean(L * L)) + TINY),
            math.sqrt(float(np.mean(R * R)) + TINY),
            float(np.abs(L).max()), float(np.abs(R).max()))


def balance(rms_l, rms_r):
    return (rms_r - rms_l) / (rms_l + rms_r + TINY)


def correlation(block):
    # +1 mono-ish, 0 wide, -1 someone flipped a polarity (bass dies on mono)
    b = as_stereo(block)
    L, R = b[:, 0], b[:, 1]
    if L.size < 2:
        return 0.0
    L = L - L.mean()
    R = R - R.mean()
    return float((L @ R) / (math.sqrt(float(L @ L) * float(R @ R)) + TINY))


def width(block):
    # side/(mid+side): stays in [0,1) so anti-phase doesn't blow it up to infinity
    b = as_stereo(block)
    mid = (b[:, 0] + b[:, 1]) * 0.5
    side = (b[:, 0] - b[:, 1]) * 0.5
    rms_m = math.sqrt(float(np.mean(mid * mid)) + TINY)
    rms_s = math.sqrt(float(np.mean(side * side)) + TINY)
    return float(rms_s / (rms_m + rms_s + TINY))


def _mag(mono, n):
    w = np.hanning(len(mono)) if len(mono) > 1 else np.ones(len(mono))
    return np.abs(np.fft.rfft(mono * w, n=n))


def spectral(mono, sr):
    mono = np.asarray(mono, dtype=np.float64)
    n = len(mono)
    if n < 2:
        return dict(centroid=0.0, dominant=0.0, rolloff=0.0)
    mag = _mag(mono, n)
    freqs = np.fft.rfftfreq(n, 1.0 / sr)
    total = float(mag.sum()) + TINY
    centroid = float((freqs * mag).sum() / total)
    dominant = float(freqs[1 + int(np.argmax(mag[1:]))]) if n > 2 else 0.0
    csum = np.cumsum(mag)
    rolloff = float(freqs[min(int(np.searchsorted(csum, 0.85 * csum[-1])), len(freqs) - 1)])
    return dict(centroid=centroid, dominant=dominant, rolloff=rolloff)


def tonal_balance(mono, sr):
    mono = np.asarray(mono, dtype=np.float64)
    if len(mono) < 2:
        return {n: 0.0 for _, _, n in BANDS}
    mag = _mag(mono, len(mono))
    freqs = np.fft.rfftfreq(len(mono), 1.0 / sr)
    p = mag * mag
    total = float(p.sum()) + TINY
    return {name: float(p[(freqs >= lo) & (freqs < hi)].sum() / total) for lo, hi, name in BANDS}


def spectrum_bars(mono, sr, n=28, fmin=40.0, fmax=18000.0):
    mono = np.asarray(mono, dtype=np.float64)
    if len(mono) < 32:
        return np.zeros(n)
    mag = _mag(mono, len(mono))
    freqs = np.fft.rfftfreq(len(mono), 1.0 / sr)
    edges = np.logspace(math.log10(fmin), math.log10(fmax), n + 1)
    out = np.empty(n)
    for i in range(n):
        sel = (freqs >= edges[i]) & (freqs < edges[i + 1])
        out[i] = math.sqrt(float(np.mean(mag[sel] ** 2))) if sel.any() else 0.0
    return out


def side_word(b):
    return ("hard left" if b < -0.4 else "left" if b < -0.05 else "center"
            if b <= 0.05 else "right" if b <= 0.4 else "hard right")


def corr_word(c):
    return ("mono / in-phase" if c > 0.9 else "narrow" if c > 0.5 else "moderate"
            if c > 0.1 else "wide" if c > -0.1 else "OUT OF PHASE!")


# ---------------------------------------------------------------------------
#  rolling-window summary  (kept as a free function so it's trivial to test)
# ---------------------------------------------------------------------------

def window_summary(rows, window_s, now):
    """rows: list of (t, overall_db, peak_db, corr, centroid, balance, clipped).
    everything here is honestly computable from a stream -- no loudness-standard
    cosplay, just RMS-based level stats, phase, brightness, pan, and clip counts."""
    r = [x for x in rows if now - x[0] <= window_s]
    if not r:
        return None
    lv = [x[1] for x in r]
    pk = [x[2] for x in r]
    co = [x[3] for x in r]
    ce = [x[4] for x in r]
    ba = [x[5] for x in r]
    clips = sum(1 for x in r if x[6])
    oop = sum(1 for c in co if c < -0.1) / len(co)        # fraction of window out-of-phase
    return dict(
        n=len(r), span=now - r[0][0],
        level_avg=sum(lv) / len(lv), level_min=min(lv), level_max=max(lv),
        peak_max=max(pk),
        corr_avg=sum(co) / len(co), corr_worst=min(co), oop_frac=oop,
        cen_avg=sum(ce) / len(ce), cen_min=min(ce), cen_max=max(ce),
        bal_avg=sum(ba) / len(ba), bal_min=min(ba), bal_max=max(ba),
        clips=clips,
    )


# ---------------------------------------------------------------------------
#  drawing  (the meter tricks from the bigger version, carried over verbatim)
# ---------------------------------------------------------------------------

BLOCKS = " ▏▎▍▌▋▊▉█"     # empty + 8 fill steps -> 8x sub-cell horizontal res
SPARK = " ▁▂▃▄▅▆▇█"


def clamp01(x):
    return 0.0 if x < 0 else 1.0 if x > 1 else x


def _paint(cells):
    out, i, n = [], 0, len(cells)
    while i < n:
        ch, st = cells[i]
        run = [ch]; j = i + 1
        while j < n and cells[j][1] == st:
            run.append(cells[j][0]); j += 1
        seg = "".join(run)
        out.append(f"[{st}]{seg}[/]" if st else seg)
        i = j
    return "".join(out)


def draw_meter(value01, peak01, w=36):
    value01, peak01 = clamp01(value01), clamp01(peak01)
    full, rem = divmod(int(round(value01 * w * 8)), 8)
    zone = "bright_red" if value01 > 0.92 else "yellow" if value01 > 0.75 else "bright_green"
    cells = []
    for i in range(w):
        if i < full:
            cells.append(("█", zone))
        elif i == full and rem:
            cells.append((BLOCKS[rem], zone))
        else:
            cells.append((" ", "grey30"))
    needle = min(int(round(peak01 * (w - 1))), w - 1)
    cells[needle] = ("┃" if cells[needle][0] != " " else "╎", "bold white")
    return _paint(cells)


def draw_slider(value, w=23, lo=-1.0, hi=1.0, danger=None):
    pos = min(int(round(clamp01((value - lo) / (hi - lo)) * (w - 1))), w - 1)
    mid = w // 2
    cells = [("┼" if i == mid else "─", "grey42") for i in range(w)]
    cells[pos] = ("●", "bold red" if (danger and danger(value)) else "bold cyan")
    return _paint(cells)


class Braille:
    """packs a 2x4 dot grid into each cell via the Unicode braille block."""
    _BIT = ((0x01, 0x02, 0x04, 0x40), (0x08, 0x10, 0x20, 0x80))

    def __init__(self, w, h):
        self.w, self.h = w, h
        self.clear()

    def clear(self):
        self.cells = [[0] * self.w for _ in range(self.h)]

    def plot(self, px, py):
        if 0 <= px < self.w * 2 and 0 <= py < self.h * 4:
            self.cells[py >> 2][px >> 1] |= Braille._BIT[px & 1][py & 3]

    def rows(self):
        return ["".join(chr(0x2800 + c) for c in row) for row in self.cells]


def draw_goniometer(block, canvas, n_pts=700):
    # rotate L/R 45deg into mid/side: mono -> vertical line, anti-phase -> flat
    canvas.clear()
    b = as_stereo(block)
    if len(b) == 0:
        return
    idx = np.linspace(0, len(b) - 1, min(n_pts, len(b))).astype(int)
    L, R = b[idx, 0], b[idx, 1]
    x = (L - R) * 0.70710678
    y = (L + R) * 0.70710678
    W, H = canvas.w * 2, canvas.h * 4
    s = min(W, H) * 0.5 * 0.92
    px = (W * 0.5 + x * s).astype(int)
    py = (H * 0.5 - y * s).astype(int)
    for a, c in zip(px, py):
        canvas.plot(int(a), int(c))


class Needle:
    """meter inertia: snap up fast, sag down slow, hold the peak then let it fall.
    raw per-block levels jump around 40x/sec; this is what makes it readable."""
    __slots__ = ("v", "peak", "_held")
    ATTACK, RELEASE, HOLD, DROP = 24.0, 7.0, 1.0, 0.55

    def __init__(self):
        self.v = self.peak = self._held = 0.0

    def push(self, target, dt):
        self.v += (target - self.v) * min(1.0, dt * (self.ATTACK if target > self.v else self.RELEASE))
        if target >= self.peak:
            self.peak, self._held = target, 0.0
        else:
            self._held += dt
            if self._held > self.HOLD:
                self.peak = max(target, self.peak - dt * self.DROP)
        return self.v, self.peak


def db_unit(d, floor=-60.0):
    return clamp01((d - floor) / (0.0 - floor))


def hz(f):
    return f"{f / 1000:.2f}k" if f >= 1000 else f"{f:.0f}"


# ---------------------------------------------------------------------------
#  capture
# ---------------------------------------------------------------------------

class Tap:
    """owns the loopback stream. callback is deliberately tiny."""

    def __init__(self, sr, ch):
        self.sr, self.ch = sr, ch
        self.lock = threading.Lock()
        self.latest = None
        self.pk_l = self.pk_r = 0.0      # true peak since last display read

    def callback(self, indata, frames, t_info, status):
        # the only thing the audio thread does: copy + cheap peak. no FFT here.
        b = np.array(indata, dtype=np.float64, copy=True)
        s = as_stereo(b)
        if len(s):
            pl = float(np.abs(s[:, 0]).max())
            pr = float(np.abs(s[:, 1]).max())
            with self.lock:
                self.latest = b
                if pl > self.pk_l:
                    self.pk_l = pl
                if pr > self.pk_r:
                    self.pk_r = pr

    def read(self):
        with self.lock:
            b = self.latest
            pk_l, pk_r = self.pk_l, self.pk_r
            self.pk_l = self.pk_r = 0.0          # reset the inter-frame peak hold
        return b, pk_l, pk_r


# ---------------------------------------------------------------------------
#  the dashboard
# ---------------------------------------------------------------------------

class Dashboard:
    def __init__(self, tap, name, window_s):
        self.tap = tap
        self.name = name
        self.window_s = window_s
        self.nl, self.nr = Needle(), Needle()
        self.gonio = Braille(20, 8)
        self.spec_hold = None
        self.bal_s = self.corr_s = self.width_s = 0.0
        self.rows = deque(maxlen=8000)           # rolling history, sampled at fps
        self._t0 = time.time()

    def reset_window(self):
        self.rows.clear()
        self.nl.peak = self.nr.peak = 0.0

    def _ema(self, attr, val, a=0.25):
        v = getattr(self, attr) * (1 - a) + val * a
        setattr(self, attr, v)
        return v

    def frame(self, dt):
        block, pk_l, pk_r = self.tap.read()
        sr = self.tap.sr
        now = time.time()

        if block is not None and len(as_stereo(block)) > 1:
            b = as_stereo(block)
            mono = (b[:, 0] + b[:, 1]) * 0.5
            rms_l, rms_r, _, _ = levels(b)
            corr = correlation(b)
            wid = width(b)
            bal = balance(rms_l, rms_r)
            sp = spectral(mono, sr)
            tb = tonal_balance(mono, sr)
            bars = self._decay(spectrum_bars(mono, sr), dt)
            draw_goniometer(block, self.gonio)
        else:
            rms_l = rms_r = TINY
            corr = wid = bal = 0.0
            sp = dict(centroid=0.0, dominant=0.0, rolloff=0.0)
            tb = {n: 0.0 for _, _, n in BANDS}
            bars = self.spec_hold if self.spec_hold is not None else np.zeros(28)

        rms_l_db, rms_r_db = db(rms_l), db(rms_r)
        pk_l_db, pk_r_db = db(pk_l), db(pk_r)
        overall_db = db(math.sqrt((rms_l ** 2 + rms_r ** 2) * 0.5))
        peak_db = max(pk_l_db, pk_r_db)
        crest = peak_db - overall_db
        clipped = max(pk_l, pk_r) >= 0.999

        # park one row per frame into the rolling history (fps-sampled is plenty
        # for 30s averages, and keeps the audio thread free of bookkeeping)
        self.rows.append((now, overall_db, peak_db, corr, sp["centroid"], bal, clipped))
        summ = window_summary(list(self.rows), self.window_s, now)

        # ---- live levels ----
        vl, pl = self.nl.push(db_unit(rms_l_db), dt)
        vr, pr = self.nr.push(db_unit(rms_r_db), dt)
        clip_tag = "  [bold white on red] CLIP [/]" if clipped else ""
        levels_txt = (f"L  {draw_meter(vl, db_unit(pk_l_db))}  [bold]{rms_l_db:6.1f}[/] dB  pk {pk_l_db:5.1f}\n"
                      f"R  {draw_meter(vr, db_unit(pk_r_db))}  [bold]{rms_r_db:6.1f}[/] dB  pk {pk_r_db:5.1f}\n"
                      f"\nsum [bold]{overall_db:6.1f}[/] dB    crest [bold]{crest:4.1f}[/] dB"
                      f"   [dim](peak-to-RMS; low = squashed)[/]{clip_tag}")

        # ---- stereo + goniometer ----
        bal_e = self._ema("bal_s", bal)
        corr_e = self._ema("corr_s", corr)
        wid_e = self._ema("width_s", wid)
        stereo_txt = (f"pan   {draw_slider(bal_e)} [bold]{bal_e:+.2f}[/] [dim]{side_word(bal_e)}[/]\n"
                      f"phase {draw_slider(corr_e, danger=lambda c: c < -0.1)} "
                      f"[bold]{corr_e:+.2f}[/] [dim]{corr_word(corr_e)}[/]\n"
                      f"width [bold]{wid_e:.2f}[/] [dim](0 mono · 1 anti-phase)[/]")
        gonio = Panel(Text.from_markup("[green]" + "\n".join(self.gonio.rows()) + "[/]"),
                      title="goniometer", border_style="green", width=24)
        top = Table.grid(padding=(0, 2))
        top.add_column(); top.add_column()
        top.add_row(Text.from_markup(levels_txt + "\n\n" + stereo_txt), gonio)

        # ---- spectrum ----
        spark = "".join(SPARK[min(int(clamp01((db(v) + 60) / 60) * 8 + 0.5), 8)] for v in bars)
        n = len(bars)
        marks = {0: "40", n // 4: "150", n // 2: "1k", 3 * n // 4: "5k", n - 1: "18k"}
        ticks = "".join(marks[i][0] if i in marks else " " for i in range(n)) + "  Hz"
        spec_line = (f"centroid [bold]{hz(sp['centroid'])}[/]   "
                     f"dominant [bold]{hz(sp['dominant'])}[/]   "
                     f"rolloff [bold]{hz(sp['rolloff'])}[/]")
        spec = Panel(Text.from_markup(f"[bright_magenta]{spark}[/]\n[dim]{ticks}[/]\n{spec_line}"),
                     title="spectrum (log f, falling peaks)", border_style="magenta")

        # ---- tonal balance (coarse 7-band, relative) ----
        mx = max(tb.values()) + TINY
        tline = " ".join(f"{name}[bright_cyan]{SPARK[min(int(tb[name] / mx * 8 + 0.5), 8)]}[/]"
                         for _, _, name in BANDS)
        tonal = Panel(Text.from_markup(tline), title="tonal balance", border_style="cyan")

        # ---- rolling window ----
        if summ:
            roll_txt = (
                f"level   avg [bold]{summ['level_avg']:6.1f}[/]   "
                f"min {summ['level_min']:6.1f}   max {summ['level_max']:6.1f} dB\n"
                f"peak    [bold]{summ['peak_max']:6.1f}[/] dB  (loudest in window)\n"
                f"phase   avg [bold]{summ['corr_avg']:+.2f}[/]   worst {summ['corr_worst']:+.2f}   "
                f"out-of-phase [bold]{summ['oop_frac'] * 100:4.1f}%[/]\n"
                f"bright  avg [bold]{hz(summ['cen_avg'])}[/]   "
                f"range {hz(summ['cen_min'])}–{hz(summ['cen_max'])}\n"
                f"pan     avg [bold]{summ['bal_avg']:+.2f}[/]   "
                f"range {summ['bal_min']:+.2f}..{summ['bal_max']:+.2f}\n"
                f"clips   [bold]{summ['clips']}[/] frames over 0 dBFS")
        else:
            roll_txt = "[dim]warming up...[/]"
        roll = Panel(Text.from_markup(roll_txt),
                     title=f"rolling {int(self.window_s)}s  (Z resets)", border_style="blue")

        head = Panel(Text.from_markup(
            f"[bold]audioscope · live[/]   {self.name}   {sr} Hz · {self.tap.ch}ch   "
            f"[green]● passive loopback[/]"), border_style="bright_white")
        foot = Panel(Text.from_markup("[dim]Z reset window · Q quit · read-only WASAPI shared-mode tap[/]"),
                     border_style="white")

        return Group(head, Panel(top, border_style="cyan", title="live"),
                     spec, tonal, roll, foot)

    def _decay(self, cur, dt, tau=0.32):
        if self.spec_hold is None or len(self.spec_hold) != len(cur):
            self.spec_hold = cur
        else:
            self.spec_hold = np.maximum(cur, self.spec_hold * math.exp(-dt / tau))
        return self.spec_hold


# ---------------------------------------------------------------------------
#  device + main
# ---------------------------------------------------------------------------

def list_devices():
    if sd is None:
        print("no sounddevice — pip install sounddevice")
        return
    print(sd.query_devices())
    print("\nhost APIs:")
    for i, a in enumerate(sd.query_hostapis()):
        print(f"  [{i}] {a['name']}  default-out={a['default_output_device']}")


def find_loopback(forced=None):
    # capture an INPUT stream pointed at the OUTPUT device — that's loopback.
    if sd is None:
        raise RuntimeError("sounddevice not installed")
    if forced is not None:
        d = sd.query_devices(forced)
        return forced, int(d["default_samplerate"]), max(1, min(2, d["max_output_channels"] or 2)), d["name"]
    wasapi = next((i for i, a in enumerate(sd.query_hostapis()) if "WASAPI" in a["name"]), None)
    if wasapi is None:
        raise RuntimeError("no WASAPI host API — loopback is windows-only")
    out = sd.query_hostapis(wasapi)["default_output_device"]
    d = sd.query_devices(out)
    # capture at the device's own samplerate so WASAPI never has to resample for us
    return out, int(d["default_samplerate"]), max(1, min(2, d["max_output_channels"] or 2)), d["name"]


# monitor-style INPUT devices that mirror the output mix, used when the installed
# sounddevice has no real WASAPI loopback (stock PyPI builds don't).
LOOPBACK_INPUT_HINTS = ("stereo mix", "what u hear", "wave out", "loopback", "rec. playback")


def _wasapi_loopback_settings():
    """sd.WasapiSettings(loopback=True) only exists on patched/forked builds.
    return the settings object, or None if this build can't do it."""
    try:
        return sd.WasapiSettings(loopback=True)   # shared mode; the passive bit
    except TypeError:
        return None


def find_loopback_input():
    """fallback for stock sounddevice: an INPUT device (Stereo Mix / What U Hear)
    that carries the render mix. returns (index, sr, ch, name) or None."""
    for i, d in enumerate(sd.query_devices()):
        if d["max_input_channels"] > 0 and any(h in d["name"].lower() for h in LOOPBACK_INPUT_HINTS):
            return (i, int(d["default_samplerate"]),
                    max(1, min(2, d["max_input_channels"])), d["name"])
    return None


def open_stream(tap, device, sr, ch, blocksize, name):
    """returns (stream, resolved_name). prefers true WASAPI loopback; falls back
    to a Stereo-Mix-style monitor input when the sounddevice build lacks it."""
    lb = _wasapi_loopback_settings()
    if lb is not None:
        try:
            return sd.InputStream(device=device, channels=ch, samplerate=sr, blocksize=blocksize,
                                  dtype="float32", callback=tap.callback, extra_settings=lb), name
        except Exception:
            tap.ch = 2
            return sd.InputStream(device=device, channels=2, samplerate=sr, blocksize=blocksize,
                                  dtype="float32", callback=tap.callback, extra_settings=lb), name

    # --- this sounddevice build has no WASAPI loopback: use a monitor input ---
    found = find_loopback_input()
    if found is None:
        raise RuntimeError(
            "this sounddevice build has no WASAPI loopback (stock PyPI builds don't), and no "
            "monitor input was found. Enable 'Stereo Mix' in Windows Sound settings "
            "(Recording tab > right-click > Show Disabled Devices > Enable), then retry.")
    dev, sr2, ch2, name2 = found
    tap.sr, tap.ch = sr2, ch2
    return sd.InputStream(device=dev, channels=ch2, samplerate=sr2, blocksize=blocksize,
                          dtype="float32", callback=tap.callback), name2


def main():
    ap = argparse.ArgumentParser(description="passive live monitor of the default output device")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--device", type=int, default=None)
    ap.add_argument("--blocksize", type=int, default=2048)
    ap.add_argument("--window", type=float, default=30.0, help="rolling window seconds")
    ap.add_argument("--fps", type=int, default=20)
    args = ap.parse_args()

    if args.list:
        list_devices()
        return
    missing = [n for n, ok in (("sounddevice", sd is not None), ("rich", HAVE_RICH)) if not ok]
    if missing:
        print("missing:", ", ".join(missing), "\n  pip install sounddevice numpy rich")
        return
    if msvcrt is None:
        print("live UI uses windows keyboard input (msvcrt). run on windows.")
        return

    try:
        device, sr, ch, name = find_loopback(args.device)
    except Exception as e:
        print("couldn't set up loopback:", e)
        return

    tap = Tap(sr, ch)
    try:
        stream, name = open_stream(tap, device, sr, tap.ch, args.blocksize, name)
    except Exception as e:
        print("failed to open loopback stream:", e)
        return

    dash = Dashboard(tap, name, args.window)
    period = 1.0 / max(1, args.fps)
    last = time.time()
    with stream, RichLive(dash.frame(period), console=Console(), screen=True,
                          refresh_per_second=args.fps) as view:
        running = True
        while running:
            loop_t = time.time()
            dt = min(loop_t - last, 0.1)
            last = loop_t
            while msvcrt.kbhit():
                k = msvcrt.getwch().lower()
                if k in ("q", "\x1b"):
                    running = False
                elif k == "z":
                    dash.reset_window()
            view.update(dash.frame(dt))
            spent = time.time() - loop_t
            if spent < period:
                time.sleep(period - spent)
    print("done.")


if __name__ == "__main__":
    main()
