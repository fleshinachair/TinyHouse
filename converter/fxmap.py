"""Serum 2 FX -> the TinyHouse FX block (src/dsp/fx.h).

What is mapped, and how each part is known:

  EQ      every rack-0 EQ band is rebuilt from Serum's stored values with the laws measured in
          calibration/fx_probe.py (types, Q from Reso, the unwritten defaults), summed into one
          target curve, and reduced to the engine's four bands if there are more than four.
  Delay   times, mode, feedback and the feedback filter follow measured laws; the mix comes from
          measuring the preset's own delay in Serum (fx_fingerprints.json).
  Reverb  Serum's reverb is not modelled. Its decay, brightness and width are measured on the
          preset's own reverb in Serum, and the engine's are searched until the same
          measurement on the real Tablor engine agrees (closed loop, tablor_cli.exe).
  Width   chorus, Hyper, flanger and phaser together are one width control, matched on the
          side energy they add to a noise burst, the same way.

Not mapped, and said so in the report: distortion, compressor, filters, bit/frequency shift,
stereo utilities, convolution that is not a reverb, FX in the two bus racks, and any
modulation of an FX parameter.
"""
from __future__ import annotations

import copy
import json
import math
import os
import re
import struct
import subprocess
import tempfile
from pathlib import Path

import numpy as np

import fxmetrics as M

REPO = Path(__file__).resolve().parent                       # the repository (the converter lives in converter/); the browser bundle has calibration/ beside the modules
if not (REPO / "calibration").is_dir(): REPO = REPO.parent
ROOT = REPO
CLI = ROOT / "calibration/tablor_cli.exe"
FINGERPRINTS = ROOT / "calibration/fx_fingerprints.json"
TABLOR_CACHE = ROOT / "calibration/fx_tablor_cache.json"
SR = 44100

EQ_OFF, EQ_BELL, EQ_LOSHELF, EQ_HISHELF, EQ_HIPASS, EQ_LOPASS = range(6)
KIND_ID = {"bell": EQ_BELL, "loshelf": EQ_LOSHELF, "hishelf": EQ_HISHELF, "hp": EQ_HIPASS, "lp": EQ_LOPASS}

# Serum's Reso (0..100) -> Q, measured (fx_probe.py eqfit). Identical to potEqQ in fx.h.
RESO = [0, 10, 25, 40, 50, 60, 75, 90, 100]
Q_BELL = [0.10, 0.10, 0.16, 0.58, 1.25, 2.4, 5.5, 10.0, 14.0]
Q_SHELF = [0.40, 0.40, 0.44, 0.51, 0.64, 0.79, 1.13, 1.67, 2.10]

# What an EQ band is when its key is not written (fx_probe.py eqfit, defaults section)
EQ_DEFAULT = {1: {"type": 0, "freq": 200.0, "reso": 60.0}, 2: {"type": 0, "freq": 2100.0, "reso": 60.0}}
BAND_KIND = {(1, 0): "loshelf", (2, 0): "hishelf", (1, 1): "bell", (2, 1): "bell", (1, 2): "hp", (2, 2): "lp"}

# Delay (fx_probe.py delay, delaydef): time in ms is 5030 x the stored value, the unwritten Time is
# 0.1, feedback 40 %, and the feedback filter a very wide band-pass.
DELAY_MS_PER_UNIT = 5030.0          # no longer read: the stored time is a position in a list of note lengths (delay_ms below)
# Serum's delay time is tempo-synced and the stored TimeL/TimeR is a position on a stepped knob, not milliseconds. Measured in Serum
# (calibration/delay_sync_probe.json: the first echo of a burst for TimeL = TimeR from 0 to 0.25) at its default 120 BPM: edges between steps at
# about 0.032, 0.063, 0.105 and 0.185 and the lengths 1/16, 1/8, 1/4, 1/2 and one bar. A preset that stores no time plays 1/4. OffsetL / OffsetR
# multiply their side's time (1.5 is a dotted note: a 1/8 plays 0.375 s). At another tempo the real thing follows it; this stays at 120 BPM.
DELAY_STEPS = [(0.004, 62.5), (0.032, 125.0), (0.063, 250.0), (0.105, 500.0), (0.185, 1000.0), (9.9, 2000.0)]
DELAY_DEFAULT_POS = 0.083
DELAY_BW_SCALE = 1.6               # the filter's edges are at Freq / 2^(BW x scale / 2) and Freq x 2^(BW x scale / 2): fitted against Serum (calibration probe_delay_filter2.py: third-octave response of eight Freq / BW pairs; a 1-pole high-pass and low-pass, unity gain at the centre; 2.0 was the older, coarser fit)


def delay_ms(pp: dict, side: str = "L") -> float:
    v = float(pp.get(f"kParamTime{side}", DELAY_DEFAULT_POS))
    base = next(ms for edge, ms in DELAY_STEPS if v <= edge)
    return base * float(pp.get(f"kParamOffset{side}", 1.0))

DELAY_DEFAULT = {"time": 0.1, "fb": 40.0, "freq": 1000.0, "bw": 6.75, "mode": 0}

EQ_SLOTS = 4
FGRID = np.geomspace(40.0, 18000.0, 72)


def kind_of(node: dict) -> str | None:
    return next((k[2:] for k in node if k.startswith("FX")), None)


def plain(node: dict) -> dict:
    p = node.get(f"FX{kind_of(node)}", {}).get("plainParams")
    return p if isinstance(p, dict) else {}


def enabled(node: dict) -> bool:
    return plain(node).get("kParamEnable", 1.0) != 0.0


WET_DEFAULT = {"Reverb": 25.0, "Delay": 25.0, "Conv": 25.0}
BODE_IDLE_KEYS = {"kParamWet", "kParamLevelOut", "kParamRange", "kParamSwapAB", "kParamMonoInput", "kParamRetrig", "kParamBeatSync"}
DRY_KINDS = ("Distortion", "Comp", "Bode", "Filter", "Utils", "Split", "Split3", "SplitMS")      # effects whose Wet 0 is bypass (not Chorus / Flanger / Phaser: those still add)


def idle_effect(x: dict) -> bool:
    """A Delay or HyperD that does nothing: Wet under 1 % (a HyperD also no Dimension Wet; an unwritten Dimension Wet is 0), and no Level Out (an unwritten one is 0.5, no gain).
    calibration/dev/probe_split_dry_wet0.py: a saw through a Delay at Wet 0 (Time, Feedback, Freq and BW stored or not) or a HyperD at Wet 0 (Detune, Unison, Dimension Size stored) leaves the
    Mid at +-0.07 dB and the Side inside the source's own spread; a Delay at Wet 0 with Level Out 0.576 was +2.4 dB louder, and a Dimension Wet of 45 % added 4 to 14 dB of Side."""
    k, pp = kind_of(x), plain(x)
    if k not in ("Delay", "HyperD") or abs(float(pp.get("kParamLevelOut", 0.5)) - 0.5) >= 0.02:
        return False
    return float(pp.get("kParamWet", 25.0)) < 1.0 and (k == "Delay" or float(pp.get("kParamDimEWet", 0.0)) < 1.0)


def fold_macro_wets(nodes: list[dict], mods: list[dict], macros: list[float]) -> list[dict]:
    """The rack with every macro that drives an effect's Wet applied at its saved position (Serum adds amount x macro, in
    percentage points of Wet; a Distortion / Comp / Bode / Filter / Utils / Split that stores no Wet is fully wet, which a -100 % route at macro 0 leaves at 100: ARP - Aardvark,
    FX - Church, PD - Butterbrot). Envelope and LFO routes to a Wet are dynamic and left alone."""
    out = copy.deepcopy(nodes)
    for m in mods or []:
        if not (m.get("dest_type", "").startswith("FX") and m.get("dest_param") == "kParamWet" and foldable_source(m, macros)):
            continue
        i = m.get("dest_id")
        if not isinstance(i, int) or not 0 <= i < len(out) or kind_of(out[i]) != m["dest_type"][2:]:
            continue
        mv = macro_value(m, macros)
        node = out[i]
        key = f"FX{kind_of(node)}"
        if not isinstance(node[key].get("plainParams"), dict):
            node[key]["plainParams"] = {}
        pp = node[key]["plainParams"]
        d = (mv - 0.5) if m.get("bipolar") else mv                 # a bipolar route is the source minus one half (probe_macro_bipolar.py)
        pp["kParamWet"] = min(max(pp.get("kParamWet", WET_DEFAULT.get(kind_of(node), 100.0 if kind_of(node) in DRY_KINDS else 0.0)) + m["amount_pct"] * d, 0.0), 100.0)
    return out


# Macro routes into an EQ band's knobs, measured on Serum (calibration/dev/probe_fx_macro.py eq: noise through a bell / low-pass with a route from Macro 1 at 100 %): the gain
# knob spans -24..+24 dB, so a route adds 0.48 dB per percent (25 % from 0 dB gave +11.9, 50 % from -12 dB +11.8, 100 % clipped at +24); the frequency knob is a log scale from
# 21.5332 Hz (the value Serum stores for the knob's left end) to 20 kHz, so a route adds its amount to the knob position (+10 % = +0.99 octave, +25 % from 3 kHz = 16.9 kHz). A
# macro only sits at its saved position (a bipolar route is the macro minus one half, probe_macro_bipolar.py), so the route is folded into the stored value. Before this a
# macro-driven EQ was carried at its stored knobs (Camp Fire 1: a low-pass at 21 Hz that the HIGH CUT macro opens to 20 kHz stayed shut, 28 dB too quiet).
# A Distortion's Drive is a percentage and a route adds its amount in percentage points (probe_fx_macro.py dist: drive 10/25/50 + 20/40/-10 % x macro 100 % gave the static
# drive of the sum on the 3rd harmonic of a sine, to 0.1).
EQ_GAIN_RANGE_DB = 48.0
EQ_FREQ_MIN, EQ_FREQ_MAX = 21.5332, 20000.0
# A Utils Width is a knob with its own law (calibration/dev/probe_utils.py width: a stored 0 plus a route of 10..100 % at macro 100 % reads the width at that knob position): the
# width in percent is about 100 (2 x)^3 for the knob position x (0.2: 6 %, 0.4: 50 %, 0.5: 99 %, 0.6: 172 %, 0.8: 397 %, 1.0: 768 %), side scale = width / 100 (stored 25 / 50 /
# 150 / 200: -12 / -6 / +3.5 / +6 dB of side against mid), and a route adds its amount to the position (a stored 50 % = position 0.4 plus 25 % read 213 %, measured 207-213).
UTILS_WIDTH_KNOB = [(0.0, 0.0), (0.1, 0.8), (0.2, 6.2), (0.3, 21.8), (0.4, 49.5), (0.5, 98.6), (0.6, 171.5), (0.7, 265.1), (0.8, 397.2), (0.9, 566.0), (1.0, 767.5)]
# The Utils HPF / LPF knobs are logarithmic and a route moves them by about 8.6 octaves per 100 % (calibration/dev/probe_utils.py route: +10 % = +0.82..0.92 octaves, +25 % = +1.9..2.2,
# -10 % = -0.85..-0.94); the LPF knob's stored ends are 50 Hz and 19.9 kHz, 8.64 octaves, which is the span taken for both (the HPF's top end is not known, 640 Hz assumed).
UTILS_CUT_OCTAVES = 8.64
UTILS_CUT_RANGE = {"kParamHPF": (1.34, 640.0), "kParamLPF": (50.0, 19924.0)}
# A Comp's own knobs (calibration/dev/probe_comp_macro.py: a sine through one Comp, the level against the stored value, then with a route from Macro 1 at 100 %): the three band Gains are in
# dB and a route adds 0.48 dB per percent (the EQ gain law: +10 % = +4.8 dB, +25 % = +12.0, +50 % = +24.0 and clamped there, -50 % from 0 = -24.0; stored -12 + 25 % = 0.0, stored 6 + 25 % = +18.0);
# Thresh is a knob 0..1 and a route adds its amount to the knob position (0.3 + 10 / 25 / 50 % read as the static 0.40 / 0.55 / 0.80, 0.5 - 10 % as 0.40, 0.7 - 25 % as 0.45). Makeup is
# a knob with its own curve over 0..+30.1 dB (stored factor 1 = 0 dB is the left end, anything over a factor of 32 reads +30.1): a route adds its amount to the knob position, and the position
# to dB law is read off the routes from a stored 1 (the table below; stored 2 / 4 / 8 plus 10-20 % then read the dB the same table gives, within 0.3 dB). Before this a macro-driven Comp was carried at its
# stored knobs: INIT - Brass Multisample stores band gains of -10 / -16 / -13 dB that its HIGH / MID / LOW macros lift to -0.3 / -2.9 / +12 dB, so the engine's Comp took 19 dB off a sound Serum's took 2 dB off.
COMP_GAIN_RANGE_DB = 48.0
COMP_MAKEUP_KNOB = [(0.0, 0.0), (0.02, 0.1), (0.04, 0.4), (0.06, 0.9), (0.08, 1.6), (0.1, 2.3), (0.15, 4.6), (0.2, 7.0), (0.3, 11.6), (0.4, 15.5), (0.5, 18.8), (0.6, 21.7), (0.8, 26.4), (1.0, 30.1)]
FOLDED_KNOBS = {"FXEQ": ("kParamGain1", "kParamGain2", "kParamFreq1", "kParamFreq2"), "FXDistortion": ("kParamDrive",), "FXUtils": ("kParamWidth", "kParamHPF", "kParamLPF"),
                "FXComp": ("kParamGain0", "kParamGain1", "kParamGain2", "kParamThresh", "kParamMakeup")}


def fold_macro_knobs(nodes: list[dict], mods: list[dict], macros: list[float]) -> list[dict]:
    """The rack with the macros that drive an EQ band's gain or frequency, or a Distortion's drive, applied at their saved position."""
    out = copy.deepcopy(nodes)
    for m in mods or []:
        if m.get("dest_param") not in FOLDED_KNOBS.get(m.get("dest_type"), ()) or not foldable_source(m, macros):
            continue
        i = m.get("dest_id")
        kind = m["dest_type"][2:]
        if not isinstance(i, int) or not 0 <= i < len(out) or kind_of(out[i]) != kind:
            continue
        d = macro_value(m, macros) - (0.5 if m.get("bipolar") else 0.0)
        a = m["amount_pct"] / 100.0
        if not isinstance(out[i][f"FX{kind}"].get("plainParams"), dict):
            out[i][f"FX{kind}"]["plainParams"] = {}
        pp = out[i][f"FX{kind}"]["plainParams"]
        param = m["dest_param"]
        band = int(param[-1]) if kind == "EQ" else 0
        if kind == "Utils" and param in UTILS_CUT_RANGE:
            lo, hi = UTILS_CUT_RANGE[param]
            f0 = float(pp.get(param, lo if param == "kParamHPF" else hi))
            pp[param] = min(max(f0 * 2.0 ** (UTILS_CUT_OCTAVES * a * d), lo), hi)
        elif kind == "Utils":
            xs, ws = [p[0] for p in UTILS_WIDTH_KNOB], [p[1] for p in UTILS_WIDTH_KNOB]
            x = float(np.interp(float(pp.get(param, 100.0)), ws, xs))
            pp[param] = float(np.interp(min(max(x + a * d, 0.0), 1.0), xs, ws))
        elif kind == "Distortion":
            pp[param] = min(max(float(pp.get(param, DIST_DEFAULT_DRIVE)) + m["amount_pct"] * d, 0.0), 100.0)
        elif kind == "Comp":
            if param == "kParamThresh":
                pp[param] = min(max(float(pp.get(param, 0.5)) + a * d, 0.0), 1.0)
            elif param == "kParamMakeup":
                xs, dbs = [q[0] for q in COMP_MAKEUP_KNOB], [q[1] for q in COMP_MAKEUP_KNOB]
                x0 = float(np.interp(20.0 * math.log10(max(float(pp.get(param, 1.0)), 1.0)), dbs, xs))
                pp[param] = 10.0 ** (float(np.interp(min(max(x0 + a * d, 0.0), 1.0), xs, dbs)) / 20.0)
            else:
                pp[param] = min(max(float(pp.get(param, 0.0)) + a * d * COMP_GAIN_RANGE_DB, -COMP_GAIN_RANGE_DB / 2), COMP_GAIN_RANGE_DB / 2)
        elif param.startswith("kParamGain"):
            pp[param] = min(max(float(pp.get(param, 0.0)) + a * d * EQ_GAIN_RANGE_DB, -EQ_GAIN_RANGE_DB / 2), EQ_GAIN_RANGE_DB / 2)
        else:
            span = math.log(EQ_FREQ_MAX / EQ_FREQ_MIN)
            x = math.log(max(float(pp.get(param, EQ_DEFAULT[band]["freq"])), EQ_FREQ_MIN) / EQ_FREQ_MIN) / span
            pp[param] = EQ_FREQ_MIN * math.exp(min(max(x + a * d, 0.0), 1.0) * span)
    return out


def norm_name(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", s.lower())


# ------------------------------------------------------------------------------ EQ
def q_from_reso(kind: str, reso: float) -> float:
    tab = Q_SHELF if kind in ("loshelf", "hishelf") else Q_BELL
    return float(math.exp(np.interp(reso, RESO, np.log(tab))))


def reso_from_q(kind: str, q: float) -> float:
    tab = Q_SHELF if kind in ("loshelf", "hishelf") else Q_BELL
    return float(np.interp(math.log(max(q, 1e-3)), np.log(tab), RESO))


VELOCITY_NOMINAL = 100              # the velocity a static preset's velocity routes are taken at; the same value as deephouse2move.VELOCITY_NOMINAL (the engine's vca_vel default)
NOTE_NOMINAL = 60                   # and the note (middle C, where the engine's key tracking pivots)


def foldable_source(m: dict, macros: list) -> bool:
    """A route whose source sits at a fixed value in a static preset: a macro at its saved position, velocity at its nominal value, the note at middle C, the mod wheel at rest (0)."""
    s = m.get("source", 0)
    return (25 <= s <= 32 and bool(macros)) or s in (1, 16, 17)


def curve_in(x: float, c: float) -> float:
    """A route's Curve In (kParamCurveIn, percent): the source bent before the depth, v = (e^(a x) - 1) / (e^a - 1) with a = -10.2 atanh(c / 100), so +100 is a step up at once and
    -100 holds 0 until the end (calibration/dev/probe_main_curve.py CURVEIN=1: a macro route's value at 0.1 .. 0.9 for c = -97 .. +50 fits to a few hundredths)."""
    if abs(c) < 0.5 or x <= 0.0 or x >= 1.0:
        return min(max(x, 0.0), 1.0)
    if c >= 99.9:
        return 1.0
    if c <= -99.9:
        return 0.0
    a = -10.2 * math.atanh(c / 100.0)
    return math.expm1(a * x) / math.expm1(a)


def macro_value(m: dict, macros: list) -> float:
    """The value 0..1 a macro (or velocity / the note, at their nominal values) gives a route: the source's position, through the route's own curve when it has one."""
    s = m["source"]
    x = macros[s - 25] / 100.0 if 25 <= s <= 32 else VELOCITY_NOMINAL / 127.0 if s == 16 else (macros[8] / 100.0 if len(macros) > 8 else 0.0) if s == 1 else NOTE_NOMINAL / 127.0
    lut = m.get("curve")
    x = curve_in(x, m.get("curve_in", 0.0))
    return float(np.interp(x, np.linspace(0.0, 1.0, len(lut)), lut)) if lut else x


def biquad_db(kind: str, fc: float, gain_db: float, q: float, f) -> np.ndarray:
    """RBJ cookbook magnitude at f, at 44.1 kHz: the filters fx.h runs."""
    fc = min(max(fc, 10.0), SR * 0.45)
    w0 = 2 * np.pi * fc / SR
    A = 10 ** (gain_db / 40)
    cw, sw = np.cos(w0), np.sin(w0)
    al = sw / (2 * max(q, 0.05))
    if kind == "bell":
        b = [1 + al * A, -2 * cw, 1 - al * A]; a = [1 + al / A, -2 * cw, 1 - al / A]
    elif kind == "loshelf":
        r = 2 * np.sqrt(A) * al
        b = [A * ((A + 1) - (A - 1) * cw + r), 2 * A * ((A - 1) - (A + 1) * cw), A * ((A + 1) - (A - 1) * cw - r)]
        a = [(A + 1) + (A - 1) * cw + r, -2 * ((A - 1) + (A + 1) * cw), (A + 1) + (A - 1) * cw - r]
    elif kind == "hishelf":
        r = 2 * np.sqrt(A) * al
        b = [A * ((A + 1) + (A - 1) * cw + r), -2 * A * ((A - 1) + (A + 1) * cw), A * ((A + 1) + (A - 1) * cw - r)]
        a = [(A + 1) - (A - 1) * cw + r, 2 * ((A - 1) - (A + 1) * cw), (A + 1) - (A - 1) * cw - r]
    elif kind == "hp":
        b = [(1 + cw) / 2, -(1 + cw), (1 + cw) / 2]; a = [1 + al, -2 * cw, 1 - al]
    else:
        b = [(1 - cw) / 2, 1 - cw, (1 - cw) / 2]; a = [1 + al, -2 * cw, 1 - al]
    z = np.exp(-1j * 2 * np.pi * np.asarray(f) / SR)
    h = (b[0] + b[1] * z + b[2] * z ** 2) / (a[0] + a[1] * z + a[2] * z ** 2)
    return 20 * np.log10(np.maximum(np.abs(h), 1e-9))


def branch_nodes(nodes: list[dict]) -> set[int]:
    """Indices of the nodes that sit inside a Split / SplitMS branch rather than on the master
    signal. After a split node come ModuleCount1 modules for the first branch (Mid for a SplitMS) and ModuleCount2
    for the second (Side), each 0 when unwritten (calibration/dev/probe_splitms.py: with three EQs after a SplitMS that stores only ModuleCount2 = 1,
    the first EQ acted on the side alone and the other two on the whole signal); everything after those is back on the master. An
    EQ inside a branch shapes only that part of the signal, so it is not a master EQ."""
    inside, skip = set(), 0
    for i, n in enumerate(nodes):
        if skip > 0:
            if not n.get("_hoisted"):                # a module the engine's band stage carries (hoist_branch) is treated as a master one
                inside.add(i)
            skip -= 1
            continue
        if kind_of(n) in ("Split", "Split3", "SplitMS") and enabled(n):
            pp = plain(n)
            skip = sum(int(round(pp.get(f"kParamModuleCount{b}", 0))) for b in (1, 2, 3))         # a Split3 (three frequency bands) has a third branch
    return inside


def ms_branches(nodes: list[dict]) -> dict[int, str]:
    """{node index: "mid" | "side"} for the modules inside the two branches of a SplitMS node (the first ModuleCount1 are the Mid branch, the next ModuleCount2 the Side:
    calibration/dev/probe_splitms.py). A plain Split is a frequency split and is not in here."""
    out, skip = {}, 0
    for i, n in enumerate(nodes):
        if skip > 0:
            skip -= 1
            continue
        if kind_of(n) in ("Split", "Split3", "SplitMS") and enabled(n):
            pp = plain(n)
            c1, c2 = int(round(pp.get("kParamModuleCount1", 0))), int(round(pp.get("kParamModuleCount2", 0)))
            if kind_of(n) == "Split3":
                skip = c1 + c2 + int(round(pp.get("kParamModuleCount3", 0)))
                continue
            if kind_of(n) == "SplitMS":
                for j in range(i + 1, i + 1 + c1):
                    if not nodes[j].get("_hoisted"): out[j] = "mid"
                for j in range(i + 1 + c1, i + 1 + c1 + c2):
                    if not nodes[j].get("_hoisted"): out[j] = "side"
            skip = c1 + c2
    return out


def branch_of(nodes: list[dict]) -> dict[int, tuple[int, int]]:
    """{node index: (index of its Split / Split3 / SplitMS node, branch 1..3)} for every module inside a branch (hoisted ones too)."""
    out, i = {}, 0
    while i < len(nodes):
        n = nodes[i]
        if kind_of(n) in ("Split", "Split3", "SplitMS") and enabled(n):
            pp, j = plain(n), i + 1
            for b in (1, 2, 3):
                for _ in range(int(round(pp.get(f"kParamModuleCount{b}", 0)))):
                    if j < len(nodes):
                        out[j] = (i, b)
                    j += 1
            i = j
        else:
            i += 1
    return out


def eq_bands(nodes: list[dict], which: str | None = None, skip: frozenset = frozenset()) -> list[dict]:
    """Every audible band of every master-signal rack-0 EQ, from Serum's stored values; with which = "mid" or "side", of the EQs in that branch of a SplitMS instead; "band": of the EQs in the Split branch the engine's band stage carries (tagged _bandeq).
    skip: (node, band) pairs left out (the ones the engine carries as modulated bands: eq_mod_plan)."""
    out = []
    inside = branch_nodes(nodes)
    ms = ms_branches(nodes)
    for i, n in enumerate(nodes):
        if kind_of(n) != "EQ" or not enabled(n) or (i in inside if which is None else (not n.get("_bandeq") if which == "band" else ms.get(i) != which)):
            continue
        pp = plain(n)
        for b in (1, 2):
            if (i, b) in skip:
                continue
            d = EQ_DEFAULT[b]
            ty = int(round(pp.get(f"kParamType{b}", d["type"])))
            kind = BAND_KIND.get((b, ty))
            if kind is None:
                continue
            fc = float(pp.get(f"kParamFreq{b}", d["freq"]))
            gain = float(pp.get(f"kParamGain{b}", 0.0))
            q = q_from_reso(kind, float(pp.get(f"kParamReso{b}", d["reso"])))
            if kind == "hp":
                if fc < 25:
                    continue
                gain = 0.0
            elif kind == "lp":
                if fc > 19000:
                    continue
                gain = 0.0
            elif abs(gain) < 0.25:
                continue
            out.append({"kind": kind, "fc": fc, "gain": gain, "q": q})
    return out


EQ_PIN_MAX_LOSS_DB = 1.0              # a routed band may cost the other bands at most this much rms error (dB) in the slots it leaves
EQ_MOD_PARAMS = ("kParamFreq1", "kParamGain1", "kParamFreq2", "kParamGain2")


def eq_mod_plan(nodes: list[dict], mods: list, macros: list, rack: int) -> dict:
    """The routes from an envelope or LFO to a master-rack EQ band's Freq or Gain that the engine carries, and where.
    {"carried": the routes, "why": what was left out, "slots": {(node, band): engine EQ slot 1..4}, "dest": {(node, param): the engine destination's name}}.
    Serum adds depth x source to the knob (Gain spans 48 dB, Freq is a log scale: the folded macro routes in fold_macro_knobs are the same law); the engine's EQ bands (fx.h setEqMod) take
    the same offsets. A routed band is pinned to a slot of its own (the last ones) and the other bands are fitted into the slots that remain; only the main rack's EQs outside any Split
    branch, and at most four routed bands."""
    out = {"carried": [], "why": [], "slots": {}, "dest": {}}
    if rack != 0:
        return out
    inside = branch_nodes(nodes)
    want = {}
    for m in mods:
        if m.get("dest_type") != "FXEQ" or m.get("dest_param") not in EQ_MOD_PARAMS + ("kParamReso1", "kParamReso2") or foldable_source(m, macros):
            continue
        did, param, src = m.get("dest_id"), m["dest_param"], m.get("source")
        if not isinstance(did, int) or did // 100 != rack:
            continue
        i = did % 100
        n = nodes[i] if 0 <= i < len(nodes) else None
        if n is None or kind_of(n) != "EQ" or not enabled(n):
            continue
        b = int(param[-1])
        pp = plain(n)
        d = EQ_DEFAULT[b]
        kind = BAND_KIND.get((b, int(round(pp.get(f"kParamType{b}", d["type"])))))
        if kind is None or (kind in ("hp", "lp") and param.startswith("kParamGain")):
            continue                                            # an off band, or a cut's Gain: the route changes nothing
        if param.startswith("kParamReso"):
            out["why"].append("EQ Reso moved by an envelope/LFO (the band's width is not modulated)")
        elif not isinstance(src, int) or not (6 <= src <= 15 or (2 <= src <= 5 and not m.get("bipolar"))):
            out["why"].append("EQ band moved by a source the engine has no route for (the sweep itself is left out)")
        elif i in inside:
            out["why"].append("EQ band moved by an envelope/LFO in a Split branch (the sweep itself is left out)")
        else:
            want.setdefault((i, b), []).append(m)
    pins = sorted(want)
    if len(pins) > EQ_SLOTS:
        out["why"].append(f"EQ: {len(pins)} bands moved by an envelope/LFO, the engine has four (the last {len(pins) - EQ_SLOTS} are not carried)")
        pins = pins[:EQ_SLOTS]
    first = EQ_SLOTS - len(pins) + 1
    for k, key in enumerate(pins):
        out["slots"][key] = first + k
        for m in want[key]:
            out["carried"].append(m)
            out["dest"][(key[0], m["dest_param"])] = f"EQ{first + k} {'Freq' if m['dest_param'].startswith('kParamFreq') else 'Gain'}"
    return out


def eq_pinned_bands(nodes: list[dict], slots: dict) -> list[dict]:
    """The stored bands (from the folded nodes) of the pinned (node, band) pairs, in slot order, audible or not: the engine moves them."""
    out = []
    for (i, b), _ in sorted(slots.items(), key=lambda kv: kv[1]):
        pp = plain(nodes[i])
        d = EQ_DEFAULT[b]
        kind = BAND_KIND[(b, int(round(pp.get(f"kParamType{b}", d["type"]))))]
        fc = float(pp.get(f"kParamFreq{b}", d["freq"]))
        gain = 0.0 if kind in ("hp", "lp") else float(pp.get(f"kParamGain{b}", 0.0))
        out.append({"kind": kind, "fc": fc, "gain": gain, "q": q_from_reso(kind, float(pp.get(f"kParamReso{b}", d["reso"])))})
    return out


# Serum's FX Filter, taken as a static low-pass or high-pass in the EQ stage. Its cutoff is the same scale as the
# voice filter's (8.18 Hz * 2697^x). Only plain LP/HP models are carried (the ladders, whose 18/24 dB slope is
# approximated by the EQ's 12 dB biquad at the same cutoff); band-pass, comb, formant and DJ-mixer models are
# not. A filter whose cutoff, wet or resonance is moved by anything but a macro (envelope, LFO, velocity) is
# dynamic and is not carried: macros sit at their saved value, so they are folded into the cutoff.
FX_FILTER_LP = {"MgL24", "L24", "MgL18", "L18", "DirtyMg", "LadderAcid", "ZDF_A", "MgL12", "L12", "MgL6", "L6"}
FX_FILTER_HP = {"H24", "H18", "H12", "H6"}
FX_FILTER_RATIO = {"MgL24": 0.47, "L24": 0.47, "MgL18": 0.53, "L18": 0.53, "DirtyMg": 0.53, "LadderAcid": 0.53, "ZDF_A": 0.53,
                   "MgL12": 0.67, "L12": 0.67, "MgL6": 1.0 / 0.64, "L6": 1.0 / 0.64,
                   "H24": 0.9, "H18": 0.9, "H12": 0.9, "H6": 0.9}      # -3 dB point / stated cutoff, measured
FX_FILTER_POLES = {"MgL24": 4, "L24": 4, "MgL18": 3, "L18": 3, "DirtyMg": 3, "LadderAcid": 3, "ZDF_A": 3, "MgL12": 2, "L12": 2, "MgL6": 1, "L6": 1,
                    "H24": 4, "H18": 3, "H12": 2, "H6": 1}   # DirtyMg, LadderAcid and ZDF_A unmeasured (taken as three); the H types: probe_fxfilter_types.py --hp
FX_FILTER_MIN_ROUTE_PCT = 1.0            # a route into a Filter FX knob with under 1 % depth moves nothing audible (Talk Box 2: an LFO at 1.2 %; Slippery Snake, Blessings of Peace: 0 %)
FX_FILTER_MIN_WET = 50.0                 # below this the filtered signal is too small a part of the output to stand in for


def serum_filter_hz(norm: float) -> float:
    return 8.18 * 2697.0 ** min(max(norm, 0.0), 1.0)


# The default-type Filter FX with resonance, measured on Serum (calibration/dev/probe_fxfilter_drive.py: noise through one Filter FX, half-octave points,
# cutoff 0.7 = 2062 Hz at its -3 dB point). Resonance lowers the passband (about -2.8 dB at the default Reso 10, -7.3 at 35, -14 at 100) and puts a peak
# at the cutoff (+2 dB above the passband at 10, +10 at 35, +13 at 50), while the stop band stays on the 6 dB/octave slope. Drive is a plain gain
# (+3.2 dB at 10, +7.7 at 25, +14 at 50, +23.5 at 100) that does not depend on the level, whatever the type.
FX_FILTER_DRIVE_DB = [(0, 0.0), (10, 3.2), (25, 7.7), (50, 14.0), (75, 18.8), (100, 23.5)]
FX_FILTER_RESO_FILE = ROOT / "calibration/fxfilter_drive_probe2.json"
FX_FILTER_RESO_MAXDB = 14.0              # the half-octave probe cannot resolve the self-oscillating peak above Reso 70; a peak that high is not asked of one band
_reso_table: dict = {}


def fx_filter_reso(reso: float, f) -> tuple[np.ndarray, float]:
    """The default Filter FX's response change from its resonance, in dB at frequencies f relative to the same filter at Reso 0 (the cutoff
    is the one given by `fc3` in the caller: f must be in units of it), and its passband gain. Interpolated between the probed resonances."""
    if not _reso_table:
        d = json.loads(FX_FILTER_RESO_FILE.read_text(encoding="utf-8")) if FX_FILTER_RESO_FILE.exists() else {}
        grid = np.array(d.get("grid", []), dtype=float)
        rows = {int(k.split("|")[2][1:]): np.array(v) for k, v in d.items() if k.startswith("default|f0.7|r") and k.endswith("|d0")}
        if len(grid) and 0 in rows:
            base = rows.pop(0)
            rows = {r: np.minimum(v - base, FX_FILTER_RESO_MAXDB) for r, v in rows.items()}
            _reso_table.update(octaves=np.log2(grid / 2062.0), resos=np.array([0] + sorted(rows)), delta=np.array([np.zeros(len(grid))] + [rows[r] for r in sorted(rows)]))
    if not _reso_table:
        return np.zeros(len(f)), 0.0
    t = _reso_table
    lo = np.array([np.interp(reso, t["resos"], t["delta"][:, k]) for k in range(t["delta"].shape[1])])
    out = np.interp(np.log2(np.asarray(f, dtype=float)), t["octaves"], lo, left=lo[0], right=0.0)
    return out, float(lo[0])


def fit_filter_curve(target: np.ndarray, fc: float, n: int = 3, stop: float = 1.0) -> list[dict]:
    """A few EQ bands (greedy: the best single band for what is still missing, three times at most) following a Filter FX's curve."""
    bands, resid = [], target.copy()
    for _ in range(n):
        best = None
        for kind, centre, spread in (("hishelf", fc, 1.5), ("loshelf", fc, 1.5), ("bell", 0.85 * fc, 1.0)):
            b, err = fit_one(resid, kind, centre, spread)
            if best is None or err < best[0]:
                best = (err, b)
        bands.append(best[1])
        resid = resid - biquad_db(best[1]["kind"], best[1]["fc"], best[1]["gain"], best[1]["q"], FGRID)
        if best[0] < stop:
            break
    return refine_bands(bands, target)


def refine_bands(bands: list[dict], target: np.ndarray) -> list[dict]:
    """Coordinate descent on every band's frequency, gain and Q together: the greedy fit places each band for what the one before left, and two
    shelves and a peak that must sum to a resonant low-pass need adjusting against each other."""
    bands = [dict(b) for b in bands]
    qmax = {"bell": 14.0}
    err_of = lambda bs: float(np.sqrt(np.mean((curve(bs) - target) ** 2)))
    best = err_of(bands)
    steps = [0.5, 3.0, 0.4]                                     # octaves of frequency, dB of gain, octaves of Q
    while steps[0] > 0.01:
        improved = False
        for b in bands:
            for k, key in enumerate(("fc", "gain", "q")):
                for sign in (1.0, -1.0):
                    old = b[key]
                    if key == "fc":
                        b[key] = min(max(old * 2 ** (sign * steps[0]), 20.0), 20000.0)
                    elif key == "gain":
                        b[key] = min(max(old + sign * steps[1], -24.0), 24.0)
                    else:
                        b[key] = min(max(old * 2 ** (sign * steps[2]), 0.3), qmax.get(b["kind"], 4.0))
                    e = err_of(bands)
                    if e < best - 1e-4:
                        best, improved = e, True
                        break
                    b[key] = old
        if not improved:
            steps = [x / 2 for x in steps]
    return bands


FILTER_FX_ENABLED = True       # calibration/ablation scripts turn this off to hear the preset without its Filter effect


# Envelope sources are 2..5; 0 and 1 are not moved in a render (a velocity sweep changes nothing audible), so they are set aside.
ENV_SOURCES = range(2, 6)


def node_mods(mods: list[dict], i: int, rack: int = 0) -> list[dict]:
    """The Filter FX routes that belong to node i of a rack (a route names its node by dest_id: rack x 100 + index, the main rack being 0; one without it is taken for every node)."""
    return [m for m in mods if m.get("dest_id") in (None, rack * 100 + i)]


# Serum's comb / flange / phaser Filter FX models the engine's Filter FX stage carries with the voice filter's laws (comb.h; calibration/dev/probe_fxfilter_comb.py: 0.7-0.9 dB rms against the law
# for comb / flange at every Freq / Reso probed, phasers the same up to Reso 0 and 3-5 dB at Reso 80). fxf_vsk is 7 + the position in this list.
FX_COMB_MODELS = ("CombP", "CombN", "FlangeP", "FlangeN", "Phase12P", "Phase24P", "Phase36P", "Phase48P")
# (Drive on these models is a plain gain: calibration/dev/probe_fxfilter_comb_drive.py)
# Filter FX models that leave the mid spectrum alone: Diffuser is flat to 0.2 dB (sd 0.5) at every Freq / Reso probed and leaves no tail after the note off (calibration/dev/probe_fxfilter_misc.py,
# probe_fxfilter_tail.py). It is skipped, as the voice filter's Diffuser is; what it changes is phase and stereo spread, which the importer's gate does not see.
FX_FLAT_MODELS = ("Diffuser",)


def dynamic_filter(nodes: list[dict], ctx: dict | None, folded: bool = False) -> dict | None:
    """A master-rack Filter FX that an envelope or an LFO moves (and nothing else but macros): the engine runs it as its own Filter FX stage (cutoff, resonance, Wet).
    Returns {"index", "model", "norm", "reso", "wet", "envs": {env index: amount}, "lfos", "wet_envs", "wet_lfos", "ignored": [sources]} or None. The cutoff and the Wet are the stored
    values plus the macros at their saved position (`folded`: the nodes already carry the macros' Wet, as in map_fx); the envelope amounts are fractions of the cutoff knob.
    A route to the Wet from an envelope or an LFO goes to the engine's FX Filter Wet destination."""
    allmods = [m for m in (ctx or {}).get("mods", []) if m.get("dest_type") == "FXFilter" and abs(m.get("amount_pct", 100.0)) >= FX_FILTER_MIN_ROUTE_PCT]
    macros = (ctx or {}).get("macros", [])
    if not folded:
        nodes = fold_macro_wets(nodes, (ctx or {}).get("mods", []), macros)
    inside = branch_nodes(nodes)
    fx = [i for i, n in enumerate(nodes) if kind_of(n) == "Filter" and enabled(n) and i not in inside and str(plain(n).get("kParamType", "default")) not in FX_FLAT_MODELS]
    if not fx or not FILTER_FX_ENABLED:
        return None
    rack = (ctx or {}).get("rack", 0)
    movers = [i for i in fx if any(not foldable_source(m, macros) and m.get("dest_param") in ("kParamFreq", "kParamWet") for m in node_mods(allmods, i, rack))]
    combs = [i for i in fx if rack == 0 and str(plain(nodes[i]).get("kParamType", "default")) in FX_COMB_MODELS]
    i = movers[0] if movers else combs[0] if combs else fx[0]
    mods = node_mods(allmods, i, rack)
    pp = plain(nodes[i])
    comb = str(pp.get("kParamType", "default")) in FX_COMB_MODELS
    if comb and rack != 0:
        return None                                 # the buses' Filter FX runs no model
    envs, lfos, ignored, norm = {}, [], [], float(pp.get("kParamFreq", 0.5))
    wet_envs, wet_lfos = [], []
    reso = float(pp.get("kParamReso", 10.0))
    for m in mods:
        if m.get("dest_param") == "kParamWet":
            s = m["source"]
            if foldable_source(m, macros):
                continue                                # already in the node's Wet (fold_macro_wets)
            if 2 <= s <= 5 and not m.get("bipolar"):
                wet_envs.append(s)
            elif 6 <= s <= 15 and (ctx or {}).get("fxf_lfo"):
                wet_lfos.append(s)
            else:
                return None                             # a bipolar envelope, an LFO in a bus rack (no route there), or a source the engine has not
            continue
        if m.get("dest_param") != "kParamFreq":
            if 6 <= m["source"] <= 15:
                return None
            continue
        a = m["amount_pct"] / 100.0
        if foldable_source(m, macros):
            mv = macro_value(m, macros)
            norm += a * ((mv - 0.5) if m.get("bipolar") else mv)
        elif m["source"] in ENV_SOURCES:
            envs[m["source"] - 2] = envs.get(m["source"] - 2, 0.0) + a * (0.5 if m.get("bipolar") else 1.0)
        elif 6 <= m["source"] <= 15:
            if not (ctx or {}).get("fxf_lfo"):          # only the main rack has the engine's LFO route to "FX Filter Freq" (deephouse2move.map_lfos); a bus rack's filter stays flagged
                return None
            lfos.append(m["source"])
        else:
            ignored.append(m["source"])
    wet = float(pp.get("kParamWet", 100.0))
    if not (comb or envs or lfos or wet_envs or wet_lfos) or (wet < 1.0 and not (wet_envs or wet_lfos)):
        return None
    return {"index": i, "model": str(pp.get("kParamType", "default")), "norm": norm, "reso": reso, "wet": wet, "drive": float(pp.get("kParamDrive", 0.0)), "envs": envs, "lfos": lfos, "wet_envs": wet_envs, "wet_lfos": wet_lfos, "ignored": ignored}


FX_MODEL_FILE = ROOT / "calibration/fxfilter_models_probe.json"
FX_MODEL_FIXED = {"HEQ6", "HEQ12", "LB12"}      # their shape does not scale with the cutoff (probe_fxfilter_models.py: 4-7 dB between Freq 0.4, 0.55 and 0.7; the rest scale to within 1.7 dB): read at the
#                                                 stated Freq between the three measured cutoffs in absolute Hz, only inside 0.4 .. 0.7 and at Reso 0
FX_MODEL_FIT_MAX_DB = 4.0                       # a model whose three-band fit is further than this (rms dB, floored at -40) from Serum's curve is not carried
_fx_models = None


# TH_FILTER_FALLBACK=1: a Filter FX model the engine has no stage for is swapped for the nearest one it has (or left out as flat) and the Serum gate judges the result, as for the voice filters.
FALLBACK_NOTES: list[str] = []          # notes the Filter FX fallbacks add (read back by map_fx)
FX_MODEL_FALLBACK = {"Combs": "CombP", "Comb2": "CombP", "CombH6P": "CombP", "CombHL6P": "CombP", "CombH6N": "CombN", "CombHL6N": "CombN",
                     "FlangeHL6N": "FlangeN", "FlangeHL6P": "FlangeP", "FlangeH6N": "FlangeN", "FlangeH6P": "FlangeP",
                     "Phase12N": "Phase12P", "Phase24N": "Phase24P", "Phase36N": "Phase36P", "Phase48N": "Phase48P",
                     "Phase48HL6N": "Phase48P", "Phase48HL6P": "Phase48P", "Phase48H6P": "Phase48P", "Phase24H6P": "Phase24P", "Phase12H6P": "Phase12P",
                     "Allpasses": "Diffuser", "DJMixer": "Diffuser", "Exp": "Diffuser", "Wsp": "Diffuser", "ADD_BASS": "Diffuser", "SNH1": "Diffuser", "RM": "Diffuser",
                     "Scream3LP": "Diffuser", "Reverb1": "Diffuser", "HEQ6": "Diffuser"}


def filter_fx_fallback(nodes: list[dict], only: set | None = None) -> tuple[list[dict], list[str]]:
    """Swap each unsupported Filter FX model (main rack, outside a Split branch) for FX_MODEL_FALLBACK's choice (only the models in `only`, if given); the notes say which ones,
    in words the import report lists as "not carried"."""
    inside = branch_nodes(nodes)
    out, notes = [], []
    known = set(FX_FILTER_LP) | set(FX_FILTER_HP) | set(FX_COMB_MODELS) | set(FX_FLAT_MODELS) | set(fx_models().keys())
    for i, n in enumerate(nodes):
        ty = str(plain(n).get("kParamType", "default")) if kind_of(n) == "Filter" else "default"
        if kind_of(n) == "Filter" and enabled(n) and i not in inside and ty != "default" and ty not in known and ty in FX_MODEL_FALLBACK and (only is None or ty in only):
            to = FX_MODEL_FALLBACK[ty]
            n = copy.deepcopy(n)
            n["FXFilter"]["plainParams"]["kParamType"] = to
            notes.append(f"Filter FX model {ty} not carried (left out: the engine has no stage for it)" if to in FX_FLAT_MODELS
                         else f"Filter FX model {ty} not carried as such: {to} used (close, not exact)")
        out.append(n)
    return out, notes


def fx_models() -> dict:
    """The Filter FX models other than the ladders, as magnitude curves measured on Serum (calibration/dev/probe_fxfilter_models.py): {model: {reso: dB on the probe grid}} at Freq 0.55."""
    global _fx_models
    if _fx_models is None:
        d = json.loads(FX_MODEL_FILE.read_text(encoding="utf-8")) if FX_MODEL_FILE.exists() else {}
        _fx_models = {"grid": np.array(d.get("grid", []), float)}
        for k, v in d.items():
            if k != "grid":
                ty, fr, r = k.split("|")
                if ty in FX_MODEL_FIXED:
                    if r == "r0":
                        _fx_models.setdefault(ty, {}).setdefault("fixed", {})[float(fr[1:])] = np.array(v, float)
                elif fr == "f0.55":
                    _fx_models.setdefault(ty, {})[int(r[1:])] = np.array(v, float)
    return _fx_models


def fx_model_target(ty: str, norm: float, reso: float, wet: float, drive: float = 0.0) -> np.ndarray:
    """dB over FGRID of Filter FX model `ty` at the stated Freq `norm`, Reso and Wet: the measured curve (Freq 0.55) read at the same position relative to the cutoff, resonance
    interpolated between the measured 0 / 50 / 100, a curve whose peak is under -3 dB lifted so the peak is at 0 (the loudness fit takes the level), a partial Wet as (1 - s^2) + s h
    like the ladders (magnitude only: the phase of the filtered and the dry part is not carried)."""
    m = fx_models()
    g, c = m["grid"], m[ty]
    if "fixed" in c:                                  # a model whose shape does not scale: the three measured curves, blended in dB by the stated Freq
        frs = sorted(c["fixed"])
        w = (min(max(norm, frs[0]), frs[-1]) - frs[0]) / (frs[-1] - frs[0])
        k = min(int(w * (len(frs) - 1)), len(frs) - 2)
        t = w * (len(frs) - 1) - k
        a, b = (np.interp(np.log(FGRID), np.log(g), np.maximum(c["fixed"][frs[j]], -40.0)) for j in (k, k + 1))
        db = a + (b - a) * t
        s_w = smoothstep(min(max(wet, 0.0), 100.0) / 100.0)
        if s_w < 0.99:
            return 20.0 * np.log10(np.maximum((1.0 - s_w ** 2) + s_w * 10 ** (db / 20.0), 1e-6))
        return db - db.max() if db.max() < -3.0 else db
    x = FGRID / serum_filter_hz(norm) * serum_filter_hz(0.55)
    at = lambda r: np.interp(np.log(x), np.log(g), np.maximum(c[r], -40.0))
    reso = min(max(reso, 0.0), 100.0)
    db = at(0) + (at(50) - at(0)) * reso / 50.0 if reso <= 50 else at(50) + (at(100) - at(50)) * (reso - 50.0) / 50.0
    s_w = smoothstep(min(max(wet, 0.0), 100.0) / 100.0)
    if s_w < 0.99:        # the dry part stays, so the filtered part keeps its level; Drive is a plain gain on it (probe_fxfilter_modeldrive.py: B24 +14 dB at 50, +23.5 at 100, as the ladders)
        gain = float(np.interp(drive, [d for d, _ in FX_FILTER_DRIVE_DB], [g_ for _, g_ in FX_FILTER_DRIVE_DB]))
        return 20.0 * np.log10(np.maximum((1.0 - s_w ** 2) + s_w * 10 ** ((db + gain) / 20.0), 1e-6))
    if db.max() < -3.0:
        db = db - db.max()
    return db


def filter_bands(nodes: list[dict], ctx: dict | None, handled: set | None = None) -> tuple[list[dict], list[str]]:
    """The static low-pass / high-pass Filter FX nodes of the master rack as EQ bands, and why any were left out. `handled` collects the indices of the nodes dealt
    with: carried as bands, or open (a low-pass above 19 kHz or a high-pass under 25 Hz changes nothing) or dry."""
    out, why = [], []
    handled = handled if handled is not None else set()
    if not FILTER_FX_ENABLED:
        return out, why
    inside = branch_nodes(nodes)
    mods = (ctx or {}).get("mods", [])
    macros = (ctx or {}).get("macros", [])
    fmods = [m for m in mods if m.get("dest_type") == "FXFilter" and abs(m.get("amount_pct", 100.0)) >= FX_FILTER_MIN_ROUTE_PCT]
    spec = dynamic_filter(nodes, ctx, folded=True)
    for i, n in enumerate(nodes):
        if kind_of(n) != "Filter" or not enabled(n):
            continue
        pp = plain(n)
        if i in inside:
            why.append("Filter in a Split branch")
            continue
        if spec is not None and spec["index"] == i:
            continue                                    # moved by an envelope: the engine's second filter carries it (dynamic_filter)
        if str(pp.get("kParamType", "default")) in FX_FLAT_MODELS:
            handled.add(i)
            continue                                    # flat in level (Diffuser): the signal goes past it
        dynamic = any(not foldable_source(m, macros) for m in node_mods(fmods, i, (ctx or {}).get("rack", 0)))
        # An unwritten type is Serum's default, measured with test patches (calibration/dev/probe_filterfx.py): a 6 dB/octave
        # low-pass with its -3 dB point at the stated cutoff.
        ty = str(pp.get("kParamType", "default"))
        kind = "lp" if (ty in FX_FILTER_LP or ty == "default") else "hp" if ty in FX_FILTER_HP else None
        if kind is None and ty not in fx_models():
            if float(pp.get("kParamWet", 100.0)) < 1.0 and not dynamic:
                handled.add(i)
                continue                                # a model the engine has no curve for, but dry at the saved position (Wet 0, nothing moves it): the signal goes past it
            why.append(f"Filter model {ty}")
            continue
        wet = float(pp.get("kParamWet", 100.0))
        if wet < 1.0:
            handled.add(i)
            continue                                    # dry: the signal goes past it
        fallback = bool(os.environ.get("TH_FILTER_FALLBACK"))
        if dynamic and not fallback:
            why.append("Filter moved by an envelope/LFO/velocity")
            continue
        norm = float(pp.get("kParamFreq", 0.5))
        for m in node_mods(fmods, i, (ctx or {}).get("rack", 0)):      # this node's routes only: every Filter FX route used to be added to every Filter FX node (SY - Tomb Beneath Petra's
            if m.get("dest_param") == "kParamFreq" and foldable_source(m, macros):    # idle H12 took the other Filter's +77 % macro route and became a 3.7 kHz high-pass, 14 dB off)
                mv = macro_value(m, macros)
                norm += m["amount_pct"] / 100.0 * ((mv - 0.5) if m.get("bipolar") else mv)
        if dynamic:
            # TH_FILTER_FALLBACK: a modulated Filter FX is carried at its average position (a modulator at its middle: a bipolar one adds nothing, a unipolar one half its depth) and the
            # Serum gate judges the result; the sweep itself is not carried
            for m in node_mods(fmods, i, (ctx or {}).get("rack", 0)):
                if m.get("dest_param") == "kParamFreq" and not foldable_source(m, macros):
                    norm += m["amount_pct"] / 100.0 * (0.0 if m.get("bipolar") else 0.5)
            why_note = "Filter FX moved by a modulator carried at its average position (the sweep itself is left out)"
            if why_note not in FALLBACK_NOTES:
                FALLBACK_NOTES.append(why_note)
        if kind is None:                                # a measured model (bandpass, notch, band-reject, low + high ...): its curve, fitted by up to three EQ bands
            if "fixed" in fx_models()[ty] and (not 0.4 <= norm <= 0.7 or float(pp.get("kParamReso", 0.0)) > 1.0 or float(pp.get("kParamDrive", 0.0)) > 0.5):
                why.append(f"Filter model {ty} outside the measured Freq {0.4}-{0.7} / Reso 0")
                continue
            target = fx_model_target(ty, norm, float(pp.get("kParamReso", 0.0)), wet, float(pp.get("kParamDrive", 0.0)))
            fcm = serum_filter_hz(norm)
            bands = fit_filter_curve(target, fcm, n=3)
            err = float(np.sqrt(np.mean((np.maximum(curve(bands), -40.0) - np.maximum(target, -40.0)) ** 2))) if bands else float(np.sqrt(np.mean(np.maximum(target, -40.0) ** 2)))
            if err > FX_MODEL_FIT_MAX_DB:
                why.append(f"Filter model {ty} (three bands follow it to {err:.1f} dB only)")
                continue
            handled.add(i)
            out += bands
            continue
        # The stated cutoff is not where the filter is 3 dB down. Measured on Serum (probe_filterfx.py), the -3 dB point as a
        # fraction of the stated cutoff is 0.47 for the 24 dB ladders, 0.53 for 18 dB, 0.67 for 12 dB; the engine's biquad has
        # its -3 dB point at its own frequency, so that is where it goes. The 6 dB/octave default is matched by a critically
        # damped biquad (Q 0.5, -3 dB at 0.64 of its frequency) placed so its -3 dB point is at the stated cutoff.
        ratio = FX_FILTER_RATIO.get(ty, 1.0 / 0.64 if ty == "default" else 0.9)
        fc = serum_filter_hz(norm) * ratio
        reso = float(pp.get("kParamReso", 0.0))                # an unwritten Reso plays as 0 (no passband loss, no peak): measured, probe_fxfilter_types.py
        q = (0.5 if ty == "default" else 0.7071) + 4.0 * min(max(reso, 0.0), 100.0) / 100.0 * (0.0 if ty == "default" else 1.0)
        if (kind == "lp" and fc > 19000) or (kind == "hp" and fc < 25):
            handled.add(i)
            continue                                    # out of the audible band: nothing to carry
        handled.add(i)
        # Wet is a smoothstep s with the dry part kept, (1 - s^2) + s h, as for the other effects (calibration/dev/probe_fxfilter_wet.py: MgL24 / MgL12 at Wet 25 / 50 / 75 fit it to
        # 0.4-1.0 dB, a linear mix is 2-3 dB off at 25 and 50). The default-type branch used a linear mix, and every other type ignored the Wet.
        s_w = smoothstep(min(max(wet, 0.0), 100.0) / 100.0)
        if kind == "lp" and (ty in ("default", "MgL6", "L6")):
            # A 6 dB/octave low-pass (the default Filter FX, MG Low 6): the engine's EQ has only 12 dB/octave biquads, and one of those falls
            # twice as fast past the corner (Keys - Zerb's high end was 12 dB too low at 12 kHz). A high shelf of up to -24 dB, fitted to the
            # one-pole curve, follows it through the audible range. The stated cutoff is the -3 dB point.
            fc3 = serum_filter_hz(norm)
            if ty == "default":
                # with its resonance (the passband and the peak at the cutoff) and, mixed under a Wet below 100, with the dry signal; the Drive is a gain
                # that only counts against that dry signal (an all-over gain is the preset's loudness, fitted afterwards)
                h = 1.0 / (1.0 + 1j * FGRID / fc3)
                delta, _ = fx_filter_reso(reso, FGRID / fc3)
                w = min(max(wet, 0.0), 100.0) / 100.0
                drive = float(np.interp(float(pp.get("kParamDrive", 0.0)), [d for d, _ in FX_FILTER_DRIVE_DB], [g for _, g in FX_FILTER_DRIVE_DB]))
                lin = 10 ** ((drive if w < 0.99 else 0.0) / 20) * 10 ** (delta / 20)
                target = 20.0 * np.log10(np.maximum(np.abs((1.0 - s_w ** 2) + s_w * h * lin), 1e-6))
                out += fit_filter_curve(target, fc3)
                continue
            h = 1.0 / (1.0 + 1j * FGRID / fc3)
            if s_w < 0.99:
                out += fit_filter_curve(20.0 * np.log10(np.maximum(np.abs((1.0 - s_w ** 2) + s_w * h), 1e-6)), fc3)
                continue
            target = -10.0 * np.log10(1.0 + (FGRID / fc3) ** 2)
            band, _ = fit_one(target, "hishelf", fc3, spread=1.5)
            out.append(band)
            continue
        if kind in ("lp", "hp") and ty in FX_FILTER_POLES:
            # A ladder type with no resonance is that many identical one-pole low-passes in a row at the stated cutoff (measured on Serum,
            # probe_fxfilter_types.py: 800 Hz of a stated 630 Hz is -16.7 dB for four, -12.5 for three, -8.3 for two, to within 0.5 dB). Two of them
            # are a Q 0.5 biquad; an odd one left over is fitted by a shelf, since the engine's EQ has no one-pole.
            n = FX_FILTER_POLES[ty]
            fp = serum_filter_hz(norm)
            if s_w < 0.99:                                   # partly wet: the filtered part mixed with the dry one, fitted by a few bands
                x = FGRID / fp
                h = (1.0 / (1.0 + 1j * x)) ** n if kind == "lp" else (1j * x / (1.0 + 1j * x)) ** n
                out += fit_filter_curve(20.0 * np.log10(np.maximum(np.abs((1.0 - s_w ** 2) + s_w * h), 1e-6)), fp)
                continue
            out += [{"kind": kind, "fc": fp, "gain": 0.0, "q": 0.5} for _ in range(n // 2)]
            if n % 2:
                one = (FGRID / fp) ** 2 if kind == "lp" else (fp / FGRID) ** 2
                band, _ = fit_one(-10.0 * np.log10(1.0 + one), "hishelf" if kind == "lp" else "loshelf", fp, spread=1.5)
                out.append(band)
            continue
        out.append({"kind": kind, "fc": fc, "gain": 0.0, "q": q})
    return out, why


# Serum's Split / SplitMS branch -> the engine's band stage (fx.h processBand: split_band / split_freq / split_stages). A Split is a 4th-order Linkwitz-Riley crossover, -6 dB at Freq
# (calibration/dev/probe_split_band.py); the Distortion and the Chorus / Flanger / Phaser stages of ONE branch (the Mid or Side of a SplitMS: the Distortion only) then work on that band
# alone. The nodes are tagged "_hoisted", which branch_nodes / ms_branches read as "on the master signal", so every master mapping below takes them as it takes a master effect.
MOD_KINDS = ("Chorus", "Flanger", "Phaser")


def hoist_branch(nodes: list[dict]) -> tuple[list[dict], dict]:
    """(nodes with the engine-carried modules of one branch tagged, {"band": 1 low / 2 high / 3 Mid / 4 Side, "hz": crossover Hz, "idx": [hoisted node indices]}); the branch with the
    most distortion (then modulation) in it, and only modules the engine's single distortion / modulation stages are free for (none of that kind on the master signal)."""
    inside = branch_nodes(nodes)
    master = [x for i, x in enumerate(nodes) if i not in inside and enabled(x)]
    master_kinds = {kind_of(x) for x in master if float(plain(x).get("kParamWet", 100.0)) >= (0.01 if kind_of(x) in MOD_KINDS else 1.0)}
    master_wide = any(kind_of(x) == "HyperD" and not idle_effect(x) for x in master)            # the engine's one width stage is already the master HyperD's
    best, best_key = None, None
    for i, n in enumerate(nodes):
        if i in inside or kind_of(n) not in ("Split", "SplitMS") or not enabled(n):
            continue
        pp = plain(n)
        c1, c2 = int(round(pp.get("kParamModuleCount1", 0))), int(round(pp.get("kParamModuleCount2", 0)))
        for b, (lo, hi) in ((1, (i + 1, i + 1 + c1)), (2, (i + 1 + c1, i + 1 + c1 + c2))):
            if hi <= lo:
                continue
            ms = kind_of(n) == "SplitMS"
            band = (3 if b == 1 else 4) if ms else b
            kinds_ok = ("Distortion",) if ms else ("Distortion",) + MOD_KINDS
            mods = [j for j in range(lo, hi) if kind_of(nodes[j]) in kinds_ok and enabled(nodes[j])]
            dist = [j for j in mods if kind_of(nodes[j]) == "Distortion"]
            # the engine runs its distortion, then its modulation, unless the branch's modulation sits ahead of its distortion and nothing of it follows (bit 8: modulation first)
            mod_first = False
            if dist:
                first_d = dist[0]
                after = [j for j in mods if kind_of(nodes[j]) != "Distortion" and j > first_d]
                before = [j for j in mods if kind_of(nodes[j]) != "Distortion" and j < first_d]
                if before and not after:
                    mod_first = True
                else:
                    mods = [j for j in mods if kind_of(nodes[j]) == "Distortion" or j > first_d]
            if "Distortion" in master_kinds:
                mods = [j for j in mods if kind_of(nodes[j]) != "Distortion"]
            if master_kinds & set(MOD_KINDS):
                mods = [j for j in mods if kind_of(nodes[j]) not in MOD_KINDS]
            # A HyperD that widens (a Dimension Wet, or a Wet) works on the band as the engine's width stage, after the band's other stages: its place among them is not kept.
            if not ms and not master_wide:
                mods = mods + [j for j in range(lo, hi) if kind_of(nodes[j]) == "HyperD" and enabled(nodes[j]) and not idle_effect(nodes[j])]
            # A Reverb / Conv of a plain Split's band is the engine's band reverb (bits 64 / 128): it runs after the band's other stages, so it is carried only when none of them (nor an EQ) follows it
            # in the branch, and only when the master signal has no reverb of its own (the engine has one reverb and one convolver).
            if not ms and not (master_kinds & {"Reverb", "Conv"}):
                rv = [j for j in range(lo, hi) if kind_of(nodes[j]) in ("Reverb", "Conv") and enabled(nodes[j]) and not idle_effect(nodes[j])]
                if rv and not [j for j in range(rv[0] + 1, hi) if kind_of(nodes[j]) in ("Distortion", "HyperD", "EQ") + MOD_KINDS and enabled(nodes[j]) and not idle_effect(nodes[j])]:
                    mods = mods + rv
            if not mods:
                continue
            key = (any(kind_of(nodes[j]) == "Distortion" for j in mods), len(mods), -i)
            if best_key is None or key > best_key:
                best_key, best = key, (i, band, mods, mod_first, lo, hi)
    if best is None:
        return nodes, {}
    i, band, mods, mod_first, lo, hi = best
    out = list(nodes)
    for j in mods:
        out[j] = dict(nodes[j]); out[j]["_hoisted"] = True
    # A Split band (not a SplitMS Mid / Side) also has a band EQ: the EQ modules after its last distortion, and the post-filter of its distortions (the engine's Mid-EQ slots, bit 16 of split_stages),
    # when the preset has no SplitMS EQ of its own to use them.
    ms_eq = any(kind_of(nodes[j]) == "EQ" and enabled(nodes[j]) for j in ms_branches(nodes))
    # (A SplitMS Mid / Side branch keeps its post-filter bands in the Mid / Side EQ slots the master path already runs: no bit needed.)
    if band <= 2 and not ms_eq:
        last_d = max([j for j in mods if kind_of(nodes[j]) == "Distortion"], default=-1)
        for j in range(lo, hi):
            if kind_of(nodes[j]) == "EQ" and enabled(nodes[j]) and j > last_d:
                out[j] = dict(nodes[j]); out[j]["_bandeq"] = True
    if band > 2 or not ms_eq:
        for j in mods:
            if kind_of(nodes[j]) == "Distortion":
                out[j]["_bandpost"] = band
    hz = float(plain(nodes[i]).get("kParamFreq", 250.0)) if band <= 2 else 0.0
    return out, {"band": band, "hz": hz, "idx": mods, "split": i, "mod_first": mod_first}


def split_pots(nodes: list[dict], hoist: dict) -> tuple[dict, list[str]]:
    """The engine's split_* pots for the hoisted modules that were actually carried (a distortion that is off, or a modulation effect with no wet, sets no bit)."""
    if not hoist:
        return {}, []
    # The bits say which stages are IN the band, not whether they are audible at the saved position (a macro that raises a chorus from 0 must not change the stage routing).
    bits = 0
    if any(kind_of(nodes[j]) == "Distortion" for j in hoist["idx"]):
        bits |= 2
    if any(kind_of(nodes[j]) in MOD_KINDS for j in hoist["idx"]):
        bits |= 4
    if any(kind_of(nodes[j]) == "HyperD" for j in hoist["idx"]):
        bits |= 32
    if any(kind_of(nodes[j]) == "Conv" for j in hoist["idx"]):
        bits |= 64
    if any(kind_of(nodes[j]) == "Reverb" for j in hoist["idx"]):
        bits |= 128
    if not bits:
        return {}, []
    if bits & 4 and hoist.get("mod_first"):
        bits |= 8
    if hoist["band"] <= 2 and (eq_bands(nodes, "band") or dist_band_filters(nodes, (1, 2))):
        bits |= 16
    hz = min(max(hoist["hz"], 20.0), 20000.0)
    P = {"split_band": hoist["band"], "split_stages": bits,
         "split_freq": int(round(min(max(127.0 * math.log(hz / 20.0) / math.log(1000.0), 0.0), 127.0))) if hoist["band"] <= 2 else 64}
    names = {1: "the low band below", 2: "the high band above", 3: "the Mid of a SplitMS", 4: "the Side of a SplitMS"}[hoist["band"]]
    what = ", ".join(x for x, bit in (("Distortion", 2), ("modulation effects", 4), ("width (HyperD Dimension)", 32), ("Conv", 64), ("Reverb", 128)) if bits & bit)
    return P, [f"Split carried: {what} work on {names}" + (f" {hz:.0f} Hz (4th-order Linkwitz-Riley)" if hoist["band"] <= 2 else "")]


# The Distortion effect has a filter of its own, before or after the distorting (PrePost 2 is before, 1 is after; 0 and unwritten is off: noise through
# Overdrive at Drive 100, calibration/dev/probe_dist_prepost.py, and Bass - AVAION, whose bass keeps the harmonics the overdrive makes above its 144 Hz filter), a 12 dB/octave state-variable filter
# at Freq with BW as its resonance and LPHP morphing from low-pass (0, and unwritten) to high-pass (100). Measured with noise through Drive 0
# (calibration/dev/probe_dist_filter.py): at Freq 0.5 the -3 dB point is the stated cutoff (serum_filter_hz), the peak over the passband is 1.3 dB at BW 1, 4.3 at
# BW 2 (the unwritten BW is about 2) and 6.9 at BW 3, which is a biquad with Q = 0.5 + 0.55 BW. Only the two ends of LPHP are carried, and only a filter AFTER
# the distortion: the engine's EQ comes after it, and a filter before it (PrePost 2) decides what the distortion makes harmonics of, which an EQ cannot do.
DIST_FILTER_Q_BASE, DIST_FILTER_Q_PER_BW, DIST_FILTER_BW_DEFAULT = 0.5, 0.55, 2.0
DIST_MORPH_EDGE = 0.03                    # an LPHP this close to an end is that end


def dist_band_filters(nodes: list[dict], bands: tuple = (1, 2, 3, 4)) -> list[dict]:
    """The filter after the distortion of a hoisted Distortion (in the Split band numbers `bands`: 1 low, 2 high, 3 Mid, 4 Side), as EQ bands for that band's own EQ: the master path's fit, of the node taken alone."""
    out = []
    for n in nodes:
        if kind_of(n) == "Distortion" and enabled(n) and n.get("_hoisted") and n.get("_bandpost") in bands:
            solo = {k: v for k, v in n.items() if k not in ("_hoisted", "_bandpost")}
            out += dist_filter_bands([solo])[0]
    return out


def dist_filter_bands(nodes: list[dict]) -> tuple[list[dict], list[str]]:
    out, why = [], []
    inside = branch_nodes(nodes)
    for i, n in enumerate(nodes):
        if kind_of(n) != "Distortion" or not enabled(n) or i in inside:
            continue
        pp = plain(n)
        pre_post = int(round(pp.get("kParamPrePost", 0.0)))
        if n.get("_hoisted") and pre_post != 2:
            if n.get("_bandpost"):
                continue                                              # carried by dist_band_filters, as the band's own EQ
            # the filter after a branch's distortion shapes only that band's wet part; an EQ band on the master signal would not
            t_, fc_ = float(pp.get("kParamLPHP", 0.0)) / 100.0, serum_filter_hz(float(pp.get("kParamFreq", 0.5)))
            if pp.get("kParamWet", 100.0) >= 1.0 and pre_post == 1 and not ((t_ <= 0.5 and fc_ > 19000) or (t_ > 0.5 and fc_ < 25)):
                why.append("Distortion filter after the distortion in a Split branch")
            continue
        # A filter before the distorting is the engine's own pre-filter when this is the node the engine's distortion carries (dist_params); a drive-0 node distorts
        # nothing, so its filter is the same filter before or after and goes to the EQ like the one after; any other node with drive is not carried.
        pre_engine = pre_post == 2 and float(pp.get("kParamDrive", DIST_DEFAULT_DRIVE)) > 0.5
        if pre_post == 2 and not pre_engine:
            pre_post = 1
        if pre_engine and pp.get("kParamWet", 100.0) >= 1.0 and i != dist_chosen(nodes) and i != dist2_chosen(nodes):
            why.append("Distortion filter before the distortion (a second distortion)")
        if pre_post != 1 or pp.get("kParamWet", 100.0) < 1.0:
            continue
        if float(pp.get("kParamDrive", DIST_DEFAULT_DRIVE)) > 0.5 and i in (dist_chosen(nodes), dist2_chosen(nodes)) and dist_params(nodes, pick=0 if i == dist_chosen(nodes) else 1)[0].get("dist_ppos"):
            continue                                          # the engine's distortion stage runs this filter after its curve (dist_pre_params), in place, not as an EQ after every later effect
        t = float(pp.get("kParamLPHP", 0.0)) / 100.0
        fc = serum_filter_hz(float(pp.get("kParamFreq", 0.5)))
        q = DIST_FILTER_Q_BASE + DIST_FILTER_Q_PER_BW * float(pp.get("kParamBW", DIST_FILTER_BW_DEFAULT))
        if DIST_MORPH_EDGE < t < 1.0 - DIST_MORPH_EDGE:
            # Between its ends the filter morphs LP -> band-pass -> HP linearly in the three outputs of the state-variable filter, the band-pass being j x / D (its peak is Q): measured
            # (calibration/dev/probe_dist_morph.py: LPHP 20..80 % within 0.7-1.1 dB rms of the measured transfer, the crossfade of LP and HP 6-17 dB off). Carried as a few EQ bands fitted to that curve.
            x = FGRID / fc
            den = 1.0 - x ** 2 + 1j * x / q
            lp, bp, hp = 1.0 / den, 1j * x / den, -(x ** 2) / den
            wl, wb, wh = max(1.0 - 2.0 * t, 0.0), (2.0 * t if t <= 0.5 else 2.0 - 2.0 * t), max(2.0 * t - 1.0, 0.0)
            w = min(max(float(pp.get("kParamWet", 100.0)), 0.0), 100.0) / 100.0
            target = 20.0 * np.log10(np.maximum(np.abs((1.0 - w) + w * (wl * lp + wb * bp + wh * hp)), 1e-6))
            out += fit_filter_curve(target, fc, n=3)
            continue
        kind = "lp" if t <= 0.5 else "hp"
        if (kind == "lp" and fc > 19000) or (kind == "hp" and fc < 25):
            continue
        w = min(max(float(pp.get("kParamWet", 100.0)), 0.0), 100.0) / 100.0
        if w < 0.99:
            # only the distorted part goes through the filter: the dry part stays, so the cut is shallower
            f0 = fc
            x = FGRID / f0
            h = (1.0 / (1.0 - x ** 2 + 1j * x / q)) if kind == "lp" else (-(x ** 2) / (1.0 - x ** 2 + 1j * x / q))
            target = 20.0 * np.log10(np.maximum(np.abs((1.0 - w) + w * h), 1e-6))
            out += fit_filter_curve(target, fc, n=2)
        else:
            out.append({"kind": kind, "fc": fc, "gain": 0.0, "q": q})
    return out, why


# Serum's Distortion onto the engine's stage, from measurement (calibration/dev/probe_dist.py plays a sine through every mode and drive;
# calibrate_dist.py finds the engine drive whose 2nd and 3rd harmonics match). The modes differ in kind as well as in scale: the
# clippers (SoftClip, HardClip, Overdrive) are clean until the drive passes a threshold, the default and the asymmetric/diode modes
# distort from the start. An unwritten mode is the default mode; an unwritten drive is 25 (its harmonics match the drive-25 curve).
# Downsample is a sample-and-hold (the engine's Hold mode, dist_params).
DIST_SCALES_FILE = ROOT / "calibration/dist_scales.json"
DIST_DEFAULT_DRIVE = 25.0
# The calibrated law (the engine's dist_cal; calibration/dev/probe_dist_transfer.py, probe_dist_wet.py, calibrate_dist2.py). Serum's curve is measured at its
# output with the probe preset's default master; the engine stage sits before its own master gain, which at that default master is 10^(master_default_db/20),
# so a measured pre-gain G becomes G x that and an output gain K becomes K / that. Wet is a smoothstep s with the dry part (1 - s^2); LevelOut (unwritten 0.5)
# is a gain on the sum of (LevelOut / 0.5)^2.
DIST_CURVES_FILE = ROOT / "calibration/dist_curves.json"
DIST_PROBE_GAIN = 10 ** (-2.4186 / 20)
DOWNSAMPLE_HOLD_PER_DRIVE2 = 0.0088          # Serum's Downsample: hold length = 1 + 0.0088 Drive^2 samples (Drive in percent)
DIST_LEVELOUT_DEFAULT = 0.5
# Serum's own curves for the modes that are static shapers (calibration/dev/probe_dist_fxtable.py; the engine's dist_tables.h, made by tools/gen_dist_tables.py): the engine's
# Distortion Table runs the mode's measured curve at Serum's Drive, in place of the Soft / Asym / Hard / Sine fit of dist_curves.json (which several modes only had through
# the default's entry). Overdrive is in with its input high-pass (it has memory; NumStages 1 only), the folds and Downsample are not in the table and keep the fit.
DIST_TABLE_FILE = ROOT / "calibration/dist_table_modes.json"


def smoothstep(w: float) -> float:
    w = min(max(w, 0.0), 1.0)
    return w * w * (3.0 - 2.0 * w)


def dist_candidates(nodes: list[dict]) -> list:
    inside = branch_nodes(nodes)
    cands = []
    for i, n in enumerate(nodes):
        if kind_of(n) != "Distortion" or not enabled(n) or i in inside:
            continue
        pp = plain(n)
        wet = float(pp.get("kParamWet", 100.0))
        dyn = float(n.get("_dynwet", 0.0))                       # percent of Wet an envelope / LFO route adds (tag_dynamic_wet)
        if wet < 1.0 and dyn <= 0.0:
            continue
        cands.append(((wet + dyn) / 100.0 * float(pp.get("kParamDrive", DIST_DEFAULT_DRIVE)) / 100.0, -i, n))
    return cands


def tag_dynamic_wet(nodes: list[dict], ctx: dict | None) -> list[dict]:
    """Tag ("_dynwet" = the route depth in percent) every Distortion whose Wet an envelope or an LFO moves (source ids 2..5 Env1..4 and 6..15 LFO1..10; a bipolar envelope route is left out:
    the engine's envelopes are unipolar). Macro routes are folded at their saved position (fold_macro_wets) and are not in here. The engine carries these as a Dist Wet route (voice.h
    MD_DIST_WET) on top of the pot's own Wet."""
    out, depth = list(nodes), {}
    for m in (ctx or {}).get("mods", []):
        src = m.get("source")
        if m.get("dest_type") != "FXDistortion" or m.get("dest_param") != "kParamWet" or not isinstance(src, int) or not 2 <= src <= 15:
            continue
        if src <= 5 and m.get("bipolar"):
            continue
        depth[m.get("dest_id")] = depth.get(m.get("dest_id"), 0.0) + abs(float(m.get("amount_pct", 0.0)))
    for i, d in depth.items():
        if isinstance(i, int) and 0 <= i < len(out) and kind_of(out[i]) == "Distortion" and enabled(out[i]):
            out[i] = dict(out[i]); out[i]["_dynwet"] = d
    return out


def dist_dynamic(nodes: list[dict], ctx: dict | None) -> int | None:
    """The index of the Distortion the engine's stage carries when an envelope / LFO moves its Wet (the converter then routes the modulators to the engine's Dist Wet destination)."""
    nodes = fold_macro_wets(nodes, (ctx or {}).get("mods", []), (ctx or {}).get("macros", []))
    nodes = fold_macro_knobs(nodes, (ctx or {}).get("mods", []), (ctx or {}).get("macros", []))
    nodes, _ = hoist_branch(tag_dynamic_wet(nodes, ctx))
    i = dist_chosen(nodes)
    return i if i is not None and nodes[i].get("_dynwet") else None


def dist_chosen(nodes: list[dict]) -> int | None:
    """The index of the Distortion the engine's one distortion stage carries (the master one that does the most)."""
    c = dist_candidates(nodes)
    return -max(c, key=lambda x: (x[0], x[1]))[1] if c else None


DIST2_MIN_SCORE = 0.05         # a second Distortion that does less than this (Wet x Drive, 0..1) is left out as before: its curve is not worth a stage


def dist2_chosen(nodes: list[dict]) -> int | None:
    """The index of the second Distortion the engine's second stage carries (calibrated law, modes Soft / Asym / Hard / Sine / Hold), or None."""
    c = sorted(dist_candidates(nodes), key=lambda x: (x[0], x[1]), reverse=True)
    if len(c) < 2 or c[1][0] < DIST2_MIN_SCORE:
        return None
    P, _ = dist_params(nodes, pick=1)
    if not P or P.get("dist_cal") != 1 or P.get("dist_mode", 9) > 4:
        return None
    return -c[1][1]


def dist2_params(nodes: list[dict]) -> tuple[dict, list[str]]:
    """The second Distortion as the engine's second distortion stage (dist2_*): the first's law on its own pots, run before the first when it comes first in the rack."""
    i2 = dist2_chosen(nodes)
    if i2 is None:
        return {}, []
    P, notes = dist_params(nodes, pick=1)
    out = {"dist2_" + k[5:]: v for k, v in P.items() if k.startswith("dist_") and k != "dist_cal"}
    out["dist2_pos"] = 1 if i2 < dist_chosen(nodes) else 0
    return out, [x.replace("Distortion carried", "Second distortion carried") for x in notes]


DIST_PRE_FREQ_LO, DIST_PRE_FREQ_HI = 20.0, 20000.0       # the engine's dist_pre_freq pot range (log); Q 0.3 * 10 ** (pot / 127)


def dist_pre_params(n: dict) -> dict:
    """The engine's pre-filter pots for a Distortion whose own filter sits before the distorting (PrePost 2): the 12 dB/octave state-variable filter of dist_filter_bands (cutoff
    serum_filter_hz, Q 0.5 + 0.55 BW), low-pass or high-pass at the ends of LPHP and, between them, the engine's Morph (the filter's low-pass, band-pass and high-pass outputs weighted as measured)."""
    pp = plain(n)
    place = int(round(pp.get("kParamPrePost", 0.0)))
    if place not in (1, 2):
        return {}
    t = float(pp.get("kParamLPHP", 0.0)) / 100.0
    morph = DIST_MORPH_EDGE < t < 1.0 - DIST_MORPH_EDGE
    kind = "lp" if t <= 0.5 else "hp"
    fc = serum_filter_hz(float(pp.get("kParamFreq", 0.5)))
    if not morph and ((kind == "lp" and fc > 19000) or (kind == "hp" and fc < 25)):
        return {}
    q = DIST_FILTER_Q_BASE + DIST_FILTER_Q_PER_BW * float(pp.get("kParamBW", DIST_FILTER_BW_DEFAULT))
    pot = lambda v, lo, hi: int(round(min(max(127.0 * math.log(v / lo) / math.log(hi / lo), 0.0), 127.0)))
    P = {"dist_pre": 3 if morph else 1 if kind == "lp" else 2, "dist_pre_freq": pot(fc, DIST_PRE_FREQ_LO, DIST_PRE_FREQ_HI), "dist_pre_q": pot(q, 0.3, 3.0)}
    if morph:
        P["dist_pre_morph"] = int(round(min(max(127.0 * t, 0.0), 127.0)))
    if place == 1:
        P["dist_ppos"] = 1                                # PrePost 1: after the curve, on the distorted part (Distortion Filter Place = After), right where Serum has it
    return P


def dist_params(nodes: list[dict], pick: int = 0) -> tuple[dict, list[str]]:
    """The first Distortion on the master signal as the engine's distortion stage: mode, drive and wet mix. pick 1: the second-best one (dist2_params renames its keys)."""
    scales = json.loads(DIST_SCALES_FILE.read_text(encoding="utf-8"))
    inside = branch_nodes(nodes)
    # The engine has one distortion stage: the master Distortion that does the most, wet part times drive (an unwritten drive is 25; one at 0 is only its own filter). The first
    # in the rack used to be taken, whatever it did (Bass - SWEDISHMF has a 19 % TapeSat ahead of a 100 % wet drive-72 one; Bass - The Selected a drive-0 filter ahead of a
    # soft clip at 75); a first node that is off ended the search.
    cands = sorted(dist_candidates(nodes), key=lambda c: (c[0], c[1]), reverse=True)
    if len(cands) <= pick:
        return {}, []
    for _, _, n in [cands[pick]]:
        pp = plain(n)
        mode = str(pp.get("kParamMode", "default"))
        wet = float(pp.get("kParamWet", 100.0))
        drive = float(pp.get("kParamDrive", DIST_DEFAULT_DRIVE))
        if mode == "kDownsample":
            # A sample-and-hold of N samples, N = 1 + 0.0088 Drive^2 (calibration/dev/probe_dist_downsample.py: images at 44100/N +- f0 for N = 2, 5, 9, 15, 23, 33, 44, 57, 72, 89 at Drive 10..100;
            # none at 0), the held level unchanged. The engine's Hold mode takes N - 1 on its Drive pot; the curve's output gain is 0 dB, LevelOut and Wet as for the other modes.
            hold = int(min(max(round(1.0 + DOWNSAMPLE_HOLD_PER_DRIVE2 * drive * drive), 1), 128))
            lo = float(pp.get("kParamLevelOut", DIST_LEVELOUT_DEFAULT))
            lv_db = 40.0 * math.log10(max(lo, 1e-3) / DIST_LEVELOUT_DEFAULT)
            P = {"dist_cal": 1, "dist_mode": 4, "dist_drive": hold - 1, "dist_out": int(round(36.0 * 127.0 / 48.0)),
                 "dist_level": int(round(min(max(64.0 + lv_db * 64.0 / 24.0, 0), 127))), "dist_mix": int(round(min(max(127.0 * smoothstep(wet / 100.0), 0), 127)))}
            return P, [f"Distortion carried: Serum Downsample drive {drive:.0f} %, wet {wet:.0f} % -> engine hold of {hold} samples"]
        curves = json.loads(DIST_CURVES_FILE.read_text(encoding="utf-8"))
        cv = curves.get(mode) or curves["default"]
        if len(cv["drives"]) >= 2:
            lg = float(np.interp(drive, cv["drives"], np.log(cv["G"])))
            lk = float(np.interp(drive, cv["drives"], np.log(cv["K"])))
            g_db = 20.0 * math.log10(math.exp(lg) * DIST_PROBE_GAIN)
            k_db = 20.0 * math.log10(math.exp(lk) / DIST_PROBE_GAIN)
            lo = float(pp.get("kParamLevelOut", DIST_LEVELOUT_DEFAULT))
            lv_db = 40.0 * math.log10(max(lo, 1e-3) / DIST_LEVELOUT_DEFAULT)
            P = {"dist_cal": 1, "dist_mode": int(cv["engine_mode"]),
                 "dist_drive": int(round(min(max((g_db + 16.0) * 127.0 / 70.0, 0), 127))),
                 "dist_out": int(round(min(max((k_db + 36.0) * 127.0 / 48.0, 0), 127))),
                 "dist_level": int(round(min(max(64.0 + lv_db * 64.0 / 24.0, 0), 127))),
                 "dist_mix": int(round(min(max(127.0 * smoothstep(wet / 100.0), 0), 127)))}
            tab = json.loads(DIST_TABLE_FILE.read_text(encoding="utf-8"))["modes"] if DIST_TABLE_FILE.exists() else []
            if mode in tab and not (mode == "kOverdrive" and int(round(float(pp.get("kParamNumStages", 1.0)))) != 1):      # Overdrive with more stages is not one curve (probe_dist_od_stages.py)
                P.update({"dist_tab": tab.index(mode) + 1, "dist_tamt": int(round(min(max(drive, 0.0), 100.0)))})
            if float(pp.get("kParamDrive", DIST_DEFAULT_DRIVE)) > 0.5:
                P.update(dist_pre_params(n))
            return P, [f"Distortion carried: Serum {mode} drive {drive:.0f} %, wet {wet:.0f} %, level out {lo:.2f} -> engine {('soft', 'asym', 'hard', 'sine')[P['dist_mode']]} "
                       f"pre-gain {g_db:+.1f} dB, output {k_db:+.1f} dB, level {lv_db:+.1f} dB"]
        sc = scales.get(mode) or scales["default"]
        pot = float(np.interp(drive, sc["drives"], sc["pots"]))
        P = {"dist_drive": int(round(pot)), "dist_mode": int(sc["engine_mode"]), "dist_mix": int(round(min(max(127.0 * wet / 100.0, 0), 127)))}
        return P, [f"Distortion carried: Serum {mode} drive {drive:.0f} %, wet {wet:.0f} % -> engine {('soft', 'asym', 'hard')[sc['engine_mode']]} drive {P['dist_drive']}"]
    return {}, []


# Serum's compressor, measured with a saw through it (calibration/dev/probe_comp2.py, probe_comp3.py): the static curve of every setting fitted
# with the engine's own law (12 dB soft knee, on the peak level), the attack and release from the gain-reduction trajectory. Omitted
# parameters are Serum's defaults: threshold 0.5, ratio 4, attack 90, release 90, makeup 1 (unity, a linear factor), wet 100.
COMP_THRESH_DB = [(0.0, -1.0), (0.3, -3.0), (0.4, -7.0), (0.5, -12.0), (0.6, -17.0), (0.7, -24.0), (0.8, -34.0), (0.85, -41.5), (0.9, -52.0), (0.95, -70.0), (1.0, -90.0)]
COMP_THRESH_LIMIT_DB = [(0.0, -8.0), (0.4, -14.5), (0.5, -19.0), (0.6, -24.5), (0.7, -32.0), (0.8, -43.0), (0.9, -58.0), (1.0, -80.0)]   # at an infinite ratio
MB_THRESH_DB_PER_T2 = 123.6                                   # Serum's multiband Thresh: the band thresholds and floor at -123.6 Thresh^2 dB + const (probe_mbcomp_floor.py)
MB_BOOST_CAP_DB = 36                                          # Serum's multiband upward lift stops at about +36 dB (probe_mbcomp_floor.py, probe_mbcomp_params.py CASES=upward)
COMP_ATTACK_K, COMP_RELEASE_K = 0.75, 0.45                # fitted on the gain-reduction trajectory (calibration/dev/fit_comp_time.py)
COMP_ATTACK_LAG_MS = 15.0                                     # the engine's 20 ms detector adds its own lag                    # Serum's Attack / Release setting (ms) -> the engine's time constant


def comp_wet_dynamic(nodes: list[dict], ctx: dict | None) -> int | None:
    """The index of the master Comp (nodes already macro-folded) whose Wet an envelope / LFO moves: the engine carries it as a Comp Wet route on top of the pot's own mix."""
    inside = branch_nodes(nodes)
    for i, n in enumerate(nodes):
        if kind_of(n) != "Comp" or not enabled(n) or i in inside:
            continue
        macros = (ctx or {}).get("macros") or [None]
        if any(m.get("dest_type") == "FXComp" and m.get("dest_param") == "kParamWet" and m.get("dest_id") == i and not foldable_source(m, macros)
               and isinstance(m.get("source"), int) and 2 <= m["source"] <= 15 and not (m["source"] <= 5 and m.get("bipolar"))
               for m in (ctx or {}).get("mods", [])):
            return i
        return None
    return None


def comp_dynamic(nodes: list[dict], ctx: dict | None) -> int | None:
    """comp_wet_dynamic on the preset's own nodes (the converter's route loop calls this: it folds the macros first, as map_fx does)."""
    nodes = fold_macro_wets(nodes, (ctx or {}).get("mods", []), (ctx or {}).get("macros", []))
    nodes = fold_macro_knobs(nodes, (ctx or {}).get("mods", []), (ctx or {}).get("macros", []))
    return comp_wet_dynamic(nodes, ctx)


def comp_params(nodes: list[dict], dyn_i: int | None = None) -> tuple[dict, list[str]]:
    """The first single-band Comp on the master signal as the engine's compressor stage (a Wet an envelope / LFO moves, dyn_i, is carried at its stored value plus a Comp Wet route)."""
    inside = branch_nodes(nodes)
    for i, n in enumerate(nodes):
        if kind_of(n) != "Comp" or not enabled(n) or i in inside:
            continue
        pp = plain(n)
        multi = float(pp.get("kParamMultiband", 0.0)) >= 0.5
        wet = float(pp.get("kParamWet", 100.0))
        if wet < 1.0 and i != dyn_i:
            return {}, []
        thresh = float(pp.get("kParamThresh", 0.5))
        ratio = float(pp.get("kParamRatio", 4.0))
        att = float(pp.get("kParamAttack", 90.0))
        rel = float(pp.get("kParamRelease", 90.0))
        mk = float(pp.get("kParamMakeup", 1.0))            # a linear factor (1 is unity), measured: 20 log10(makeup) dB
        limiter = ratio >= 100.0                             # an infinite ratio is a limiter: lower plateau, narrow knee
        table = COMP_THRESH_LIMIT_DB if limiter else COMP_THRESH_DB
        t_db = float(np.interp(thresh, [x for x, _ in table], [y for _, y in table]))
        r_eng = 100.0 if limiter else max(ratio, 1.0)
        knee_db = 6.0 if limiter else min(max(0.9 * abs(t_db), 6.0), 40.0)       # the knee widens with the threshold's depth
        att_ms, rel_ms = max(att * COMP_ATTACK_K - COMP_ATTACK_LAG_MS, 2.0), max(rel * COMP_RELEASE_K, 10.0)
        if multi:
            # Three bands (crossovers 120 Hz and 2.4 kHz). Measured with a sine in the mid band (probe_mbcomp*.py): ThreshUD is the band's downward
            # threshold, about -21 - 0.24 (143 - UD) dB (the default is 100); Ratio Below is the slope of the upward compression under a floor
            # 11 dB lower (0 = none); Gain0..2 are the bands' gains in dB. Omitted: UD 100, gains 0, Below 0, ratio 4.
            ud = [float(pp.get(f"kParamThreshUD{b}", 100.0)) for b in range(3)]
            # the main Thresh moves all three band thresholds (and the upward floor under them) by -123.6 (Thresh^2 - 0.25) dB from the default 0.5 at which the ThreshUD law above
            # was measured (calibration/dev/probe_mbcomp_floor.py: noise with RatioBelow 1, the floor within 0.2 dB of that from Thresh 0 to 0.6, the downward part following it to 0.8);
            # Serum's upward lift stops at about +36 dB (the engine's Comp Boost Cap) and its reduction at about -40 dB
            t_shift = -MB_THRESH_DB_PER_T2 * (min(max(thresh, 0.0), 1.0) ** 2 - 0.25)
            t_band = [-21.0 - 0.24 * (143.0 - u) + t_shift for u in ud]
            gains = [float(pp.get(f"kParamGain{b}", 0.0)) for b in range(3)]
            below = min(max(float(pp.get("kParamRatioBelow", 0.0)), 0.0), 1.0)
            knee_db = 2.0                                      # the band curves have a hard knee (fitted)
            gp = lambda g: int(round(min(max(64.0 + (g / 24.0 * 63.0 if g >= 0 else g / 24.0 * 64.0), 0.0), 127.0)))
            P = {"comp_on": 1, "comp_multi": 1,
                 "comp_thresh_out_db": t_band[0], "comp_thresh2_out_db": t_band[1], "comp_thresh3_out_db": t_band[2],
                 "comp_gain1": gp(gains[0]), "comp_gain2": gp(gains[1]), "comp_gain3": gp(gains[2]), "comp_below": int(round(below * 127)),
                 "comp_ratio": int(round(min(max(math.log(max(ratio, 1.0)) / math.log(100.0), 0.0), 1.0) * 127)),
                 "comp_attack": int(round(min(max(math.log10(max(att * COMP_ATTACK_K - COMP_ATTACK_LAG_MS, 2.0) / 0.1) / 3.0, 0.0), 1.0) * 127)),
                 "comp_release": int(round(min(max(math.log(max(rel * COMP_RELEASE_K, 10.0) / 10.0) / math.log(300.0), 0.0), 1.0) * 127)),
                 "comp_makeup": int(round(min(max(20.0 * math.log10(max(mk, 1.0)) / 24.0, 0.0), 1.0) * 127)),
                 "comp_mix": int(round(min(max(wet / 100.0, 0.0), 1.0) * 127)),
                 "comp_knee": int(round(min(max(knee_db / 48.0, 0.0), 1.0) * 127)), "comp_boost": MB_BOOST_CAP_DB}
            for bnd in range(3):                                # per band, Ratio{b} / RatioBelow{b} scale the shared knob's slope for that band (probe_mbcomp_params.py CASES=ratios; default 1)
                for key, pk in ((f"kParamRatio{bnd}", f"comp_rs{bnd + 1}"), (f"kParamRatioBelow{bnd}", f"comp_bs{bnd + 1}")):
                    if key in pp:
                        P[pk] = int(round(min(max(float(pp[key]), 0.0), 1.0) * 127))
            for key, pk in (("kParamXoverLow", "comp_xlo"), ("kParamXoverHi", "comp_xhi")):      # the crossovers (probe_mbcomp_params.py); unwritten = the engine's 120 Hz / 2.4 kHz, Serum's defaults
                if key in pp:
                    P[pk] = int(round(min(max(127.0 * math.log(max(float(pp[key]), 20.0) / 20.0) / math.log(1000.0), 1.0), 127.0)))
            return P, [f"Comp carried (multiband): thresholds UD {ud[0]:.0f}/{ud[1]:.0f}/{ud[2]:.0f}, gains {gains[0]:.1f}/{gains[1]:.1f}/{gains[2]:.1f} dB, below {below:.2f}"]
        P = {"comp_on": 1,
             "comp_thresh_out_db": t_db,                  # a level at Serum's output: the converter turns it into the stage's input level (pre master gain)
             "comp_ratio": int(round(min(max(math.log(r_eng) / math.log(100.0), 0.0), 1.0) * 127)),
             "comp_attack": int(round(min(max(math.log10(att_ms / 0.1) / 3.0, 0.0), 1.0) * 127)),
             "comp_release": int(round(min(max(math.log(rel_ms / 10.0) / math.log(300.0), 0.0), 1.0) * 127)),
             "comp_makeup": int(round(min(max(20.0 * math.log10(max(mk, 1.0)) / 24.0, 0.0), 1.0) * 127)),
             "comp_mix": int(round(min(max(wet / 100.0, 0.0), 1.0) * 127)),
             "comp_knee": int(round(min(max(knee_db / 48.0, 0.0), 1.0) * 127))}
        return P, [f"Comp carried: threshold {thresh:.2f}, ratio {ratio:g}, attack {att:g}, release {rel:g}, makeup x{mk:g}"]
    return {}, []


UTILS_STEREO_KEYS = ("kParamWidth", "kParamLFMono", "kParamLFXover", "kParamBalance")


UTIL_OUT_UNITY = 0.5                    # the Level Out knob's default (its gain is (knob / 0.5)^2: calibration/dev/probe_utils_level.py)
UTIL_OUT_AFTER = ("EQ", "Filter", "Utils")      # the effects that may sit behind a Utils whose gain pumps: they are linear, so the gain commutes with them


def util_out_plan(nodes: list[dict], mods: list, macros: list, rack: int) -> tuple[list[dict], list[str]]:
    """The routes from an envelope or LFO to the Level Out of a Utils that the engine carries as a gain on the rack's output (the main rack is 0, the buses 1 and 2; a bus rack's mod
    destination id is 100 x rack + the node's place), and why any were not. The engine's gain is (2 x (the stored knob + the route's offset, kept in 0..1))^2, Serum's law
    (calibration/dev/probe_utils_level_route.py: the route adds to the knob and the knob stops at 0 and 1); it is carried for one Utils per rack when that Utils is not in a
    Split branch and only linear effects (EQ, Filter, Utils) follow it in the rack, so the gain on the output is the gain at the node. The stored knob goes to the engine as the rack's util_out pot."""
    carried, why = [], []
    inside = branch_nodes(nodes)
    for m in mods:
        if m.get("dest_type") != "FXUtils" or m.get("dest_param") != "kParamLevelOut" or foldable_source(m, macros):
            continue
        did = m.get("dest_id")
        if not isinstance(did, int) or did // 100 != rack:
            continue
        i = did % 100
        n = nodes[i] if 0 <= i < len(nodes) else None
        if n is None or kind_of(n) != "Utils":
            why.append("Utils Level Out moved by an envelope/LFO (the pumping of its volume is not carried: the Utils node was not found)")
            continue
        if not enabled(n):
            continue                                            # a bypassed Utils: the route changes nothing
        src = m.get("source")
        if not isinstance(src, int) or not (6 <= src <= 15 or (2 <= src <= 5 and not m.get("bipolar"))):
            why.append("Utils Level Out moved by a source the engine has no route for (the pumping of its volume is not carried)")
        elif i in inside:
            why.append("Utils Level Out moved by an envelope/LFO in a Split branch (the pumping of its volume is not carried)")
        elif any(c["dest_id"] != did for c in carried):
            why.append("Utils Level Out moved by an envelope/LFO on a second Utils of the rack (the pumping of its volume is not carried)")
        elif any(kind_of(x) not in UTIL_OUT_AFTER for x in nodes[i + 1:] if enabled(x)):
            why.append("Utils Level Out moved by an envelope/LFO with a non-linear effect behind it in the rack (the pumping of its volume is not carried)")
        else:
            carried.append(m)
    return carried, why


def utils_level_why(nodes: list[dict], ctx: dict | None) -> list[str]:
    """A Utils Level Out moved by an envelope or LFO (a gain that pumps with it, as on the hardstyle kicks) that the engine does not carry: the rest of the Utils is still carried."""
    c = ctx or {}
    if "rack_nodes" in c:
        carried, why = util_out_plan(c["rack_nodes"], c.get("mods", []), c.get("macros", []), c.get("rack", 0))
        return sorted(set(why))
    mods = [m for m in c.get("mods", []) if m.get("dest_type") == "FXUtils" and m.get("dest_param") == "kParamLevelOut"]
    if any(not foldable_source(m, c.get("macros", [])) for m in mods):
        return ["Utils Level Out moved by an envelope/LFO (the pumping of its volume is not carried)"]
    return []


UTILS_MIN_ROUTE_PCT = 1.0          # a modulator pointed at a Utils knob with under 1 % depth moves nothing audible (five granular presets carry a 0 to 0.4 % LFO route to Balance)


def utils_balance_pot(gl: float, gr: float) -> int:
    """The engine's mbal pot for the left / right gains of Serum's Utils Balance (64 centre; under it the right side at pot / 64, over it the left at (127 - pot) / 63)."""
    if gr < gl:
        return int(round(min(max(64.0 * gr / gl, 0.0), 64.0)))
    if gl < gr:
        return int(round(min(max(127.0 - 63.0 * gl / gr, 64.0), 127.0)))
    return 64


def utils_stereo(nodes: list[dict], ctx: dict | None, bal: list | None = None) -> tuple[float, float | None, list[str]]:
    """Serum's Utils effect on the master signal as (width factor, mono-below Hz or None, why not). Width is the
    product of every Utils width (100 % = 1); Low Freq Mono is the highest crossover set. Anything moved by an
    envelope, LFO or velocity is dynamic and left out; a macro only moves a value to the saved position, and
    Utils widths here are stored values. bal, if given, gets the Balance's [left gain, right gain]: each Utils scales its
    far side by 1 - |Balance| / 100 and keeps the near side (calibration/dev/probe_utils.py balance)."""
    width, mono, why = 1.0, None, []
    gains = bal if bal is not None else [1.0, 1.0]
    gains[:] = [1.0, 1.0]
    inside = branch_nodes(nodes)
    mods = [m for m in (ctx or {}).get("mods", []) if m.get("dest_type") == "FXUtils"]
    dynamic = any(not foldable_source(m, (ctx or {}).get("macros", [])) and m.get("dest_param") in UTILS_STEREO_KEYS and abs(m.get("amount_pct", 100.0)) >= UTILS_MIN_ROUTE_PCT for m in mods)       # a Level Out route is a gain: utils_level_why
    for i, n in enumerate(nodes):
        if kind_of(n) != "Utils" or not enabled(n):
            continue
        if i in inside:
            why.append("Utils in a Split branch")
            continue
        if dynamic:
            why.append("Utils moved by an envelope/LFO/velocity")
            continue
        pp = plain(n)
        width *= float(pp.get("kParamWidth", 100.0)) / 100.0
        b = min(max(float(pp.get("kParamBalance", 0.0)), -100.0), 100.0) / 100.0
        gains[1 if b < 0.0 else 0] *= 1.0 - abs(b)
        if float(pp.get("kParamLFMono", 0.0)) >= 0.5:
            hz = float(pp.get("kParamLFXover", 150.0))
            mono = hz if mono is None else max(mono, hz)
    return width, mono, why


# The Utils effect's own HPF and LPF knobs (Hz), measured with noise through one Utils node (calibration/dev/probe_utils.py filters): the high-pass is a 3rd-order Butterworth (-12 dB at
# 0.70 and -24 dB at 0.45 of the stated 100 Hz, 0.74 / 0.47 at 400 Hz) whose -3 dB point sits at about 1.14 x the stated frequency; the low-pass is a 2nd-order Butterworth at the stated
# frequency (-12 dB at 2.0 x, -24 dB at 3.9 x). The knob ends (HPF under 25 Hz, LPF over 19 kHz) are off. 32 factory presets store an HPF (median 60 Hz) and 17 an LPF (median 1.2 kHz),
# which the EQ stage now carries (a Utils with only these used to read "not carried").
UTILS_HPF_CORNER = 1.14


def utils_filter_bands(nodes: list[dict], ctx: dict | None, handled: set | None = None) -> tuple[list[dict], list[str]]:
    """The HPF and LPF of every enabled master-signal Utils as EQ bands, and why any were left out."""
    out, why = [], []
    handled = handled if handled is not None else set()
    inside = branch_nodes(nodes)
    mods = [m for m in (ctx or {}).get("mods", []) if m.get("dest_type") == "FXUtils"]
    for i, n in enumerate(nodes):
        if kind_of(n) != "Utils" or not enabled(n) or i in inside:
            continue
        pp = plain(n)
        if any(m["dest_id"] == i and m["dest_param"] in ("kParamHPF", "kParamLPF") and not foldable_source(m, (ctx or {}).get("macros", [])) for m in mods):
            why.append("Utils HPF / LPF moved by a route")
            continue
        handled.add(i)
        hp, lp = float(pp.get("kParamHPF", 0.0)), float(pp.get("kParamLPF", 20000.0))
        if hp >= 25.0:
            fc = hp * UTILS_HPF_CORNER
            out.append({"kind": "hp", "fc": fc, "gain": 0.0, "q": 1.0})
            band, _ = fit_one(-10.0 * np.log10(1.0 + (fc / FGRID) ** 2), "loshelf", fc, spread=1.5)             # the third pole: a one-pole high-pass
            out.append(band)
        if lp <= 19000.0:
            out.append({"kind": "lp", "fc": lp, "gain": 0.0, "q": 0.7071})
    return out, why


# Serum's Convolution reverb with a SHORT embedded IR (a microphone or speaker response, a few tens of ms) is a static filter, which the EQ stage can stand in for. Measured on Serum
# (calibration/dev/probe_conv_size.py: noise through one Conv at Wet 100 %, its 1/3-octave power response against the same noise without it; Synth_Pierre's 33 ms condenser-mic IR):
#   - the response is the IR's |H| after the IR is stretched in time by s = max(0.2, (Size / 100) ** 0.7)  (fit 0.3-0.6 dB rms from Size 20 up, 1.2 dB at the 0.2 floor), not the stored IR's own;
#   - the gain is the IpTrim knob in dB plus a level that depends on Size (CONV_LEVEL_DB, over the response's mean in dB between 80 Hz and 14 kHz, resampled the way conv_target does);
#   - unstored Size and IpTrim are 100 % and -18 dB.
# Only Wet >= 99.5 is carried: a blend with the dry signal is a comb filter whose phase this does not model. Damping / Tone / Decay / Predelay are not probed, so a Conv that stores
# any of them is not carried either.
CONV_STRETCH_MIN, CONV_SIZE_EXP = 0.2, 0.7
CONV_LEVEL_DB = [(10.0, 20.13), (20.0, 13.08), (35.0, 12.72), (50.0, 12.05), (75.0, 12.92), (100.0, 12.35)]
CONV_DEFAULTS = {"kParamSize": 100.0, "kParamIpTrim": -18.0}
CONV_KNOBS = {"kParamEnable", "kParamSize", "kParamIpTrim", "kParamWet"}
CONV_MAX_STRETCHED_S = 0.05
_conv_cache: dict = {}


def conv_target(ir: np.ndarray, size: float, trim_db: float, sr: float = SR) -> tuple[np.ndarray, float, float]:
    """(response on FGRID in dB with its mean over 80 Hz-14 kHz removed, that mean plus the gain in dB, the stretched IR's length in s) of a Conv node's IR at these knobs."""
    s = max(CONV_STRETCH_MIN, (min(max(size, 0.0), 100.0) / 100.0) ** CONV_SIZE_EXP) * SR / sr
    n = len(ir)
    r = np.interp(np.arange(int(n * s) + 1) / s, np.arange(n), ir, right=0.0)
    h = np.abs(np.fft.rfft(r, 65536)) ** 2
    ff = np.fft.rfftfreq(65536, 1.0 / SR)
    w = 1.0 / 6.0
    db = np.array([10 * np.log10(h[(ff >= fc * 2 ** -w) & (ff <= fc * 2 ** w)].mean() + 1e-18) for fc in FGRID])
    band = (FGRID >= 80.0) & (FGRID <= 14000.0)
    mean = float(db[band].mean())
    level = float(np.interp(size, [a for a, _ in CONV_LEVEL_DB], [b for _, b in CONV_LEVEL_DB])) + trim_db
    return db - mean, mean + level, len(r) / SR


def fit_curve(target: np.ndarray, max_bands: int = 6) -> tuple[list[dict], float]:
    """The EQ bands (bell / shelves, greedily added where they reduce the rms error most) whose sum is closest to a target curve on FGRID, and the error left."""
    resid = target.copy()
    bands = []
    for _ in range(max_bands):
        base = float(np.sqrt(np.mean(resid ** 2)))
        best = (base * 0.93, None)                                 # a band must take 7 % off the error to be worth a slot
        for kind, centre in (("bell", float(FGRID[int(np.argmax(np.abs(resid)))])), ("loshelf", 200.0), ("hishelf", 3000.0)):
            b, err = fit_one(resid, kind, centre, spread=2.0 if kind == "bell" else 1.5)
            if err < best[0]:
                best = (err, b)
        if best[1] is None:
            break
        bands.append(best[1])
        resid = resid - biquad_db(best[1]["kind"], best[1]["fc"], best[1]["gain"], best[1]["q"], FGRID)
    return bands, float(np.sqrt(np.mean(resid ** 2)))


def conv_bands(nodes: list[dict], handled: set) -> tuple[list[dict], list[str], list[str], float]:
    """The EQ bands that stand in for each enabled master-signal Conv with a short embedded IR, the notes, why any were left out, and the gain (dB) they take out of the shape."""
    out, notes, why, level = [], [], [], 0.0
    inside = branch_nodes(nodes)
    for i, n in enumerate(nodes):
        if kind_of(n) != "Conv" or not enabled(n) or i in inside:
            continue
        pp, node = plain(n), n["FXConv"]
        ir = node.get("embeddedIR")
        if ir is None or not len(np.ravel(ir)):
            continue                                              # a file IR (Serum's own folder), which the converter does not read: left to the caller's "not carried"
        if set(pp) - CONV_KNOBS:
            why.append("Convolution reverb stores " + ", ".join(sorted(k[6:] for k in set(pp) - CONV_KNOBS)) + " (not probed)")
            continue
        if pp.get("kParamWet", WET_DEFAULT["Conv"]) < 99.5:
            why.append(f"Convolution reverb at Wet {pp.get('kParamWet', WET_DEFAULT['Conv']):.0f} % (a blend with the dry signal)")
            continue
        arr = np.asarray(ir, dtype=float).ravel()
        nf, nc = int(node.get("numFrames", len(arr))), max(int(node.get("numChannels", 1)), 1)
        arr = arr[:nf] if nc > 1 else arr
        size, trim = float(pp.get("kParamSize", CONV_DEFAULTS["kParamSize"])), float(pp.get("kParamIpTrim", CONV_DEFAULTS["kParamIpTrim"]))
        key = (hash(arr.tobytes()), size, trim, float(node.get("sampleRate", SR)))
        if key not in _conv_cache:
            tgt, lvl, dur = conv_target(arr, size, trim, float(node.get("sampleRate", SR)) or SR)
            _conv_cache[key] = (tgt, lvl, dur) + fit_curve(tgt)
        tgt, lvl, dur, bands, err = _conv_cache[key]
        if dur > CONV_MAX_STRETCHED_S:
            why.append(f"Convolution reverb is a {dur * 1000:.0f} ms reverb, not a filter")
            continue
        handled.add(i)
        out += [dict(b) for b in bands]
        level += lvl
        notes.append(f"Convolution (a {dur * 1000:.0f} ms IR at Size {size:.0f}) carried as {len(bands)} EQ band(s), rms {err:.1f} dB, {lvl:+.1f} dB gain")
    return out, notes, why, level


# Serum's Convolution reverb as the engine's convolver (schwung-tablor/src/dsp/conv.h): an IR file played at the node's own settings, the IR written already processed.
# Measured on Serum (calibration/probe_conv_blend.py, probe_conv_file.py, probe_conv_levels.py, probe_conv_norm.py):
#   - Wet: a crossfade, dry cos(pi w / 2) and wet sin^2(pi w / 2) of the Wet-100 gain (within 3 % at Wet 10..75): the engine applies it, the pot holds Wet;
#   - Size: the time stretch s = max(0.2, (Size / 100) ** 0.7), also on a 4.9 s IR (0.2 dB rms of shape);
#   - Decay: an exponential envelope of -52.8 dB per Decay seconds of the stretched IR, for Decay below 35 (off from 40 up);
#   - Damping up to 90 and Attack up to 0.01 do nothing audible;
#   - level: Serum's gain is IpTrim plus the IR's own band-mean power (80 Hz - 14 kHz) plus CONV_FILE_OFFSET_DB; across nine factory IRs that offset is +2.0 dB with a spread of 3 dB, and Size and
#     Decay move it by a further -4..+6 dB depending on the IR (probe_conv_levels.py): without Serum to measure, the level of a file IR is good to about 3-5 dB.
CONV_DECAY_OFF, CONV_DECAY_DB = 35.0, 52.8
CONV_IR_MAX_S, CONV_IR_FLOOR_DB = 6.0, -80.0
CONV_FILE_OFFSET_DB = 2.0
CONV_MODELLED = {"kParamEnable", "kParamSize", "kParamIpTrim", "kParamWet", "kParamDecay", "kParamDamping", "kParamAttack"}
CONV_PLANS: dict = {}                      # preset name -> the plan map_fx made, for the caller that writes the IR file (deephouse2move.map_to_tablor)


def conv_ir_processed(audio: np.ndarray, rate: float, size: float, decay: float | None) -> np.ndarray:
    """The IR after Serum's Size stretch and Decay envelope, cut where it is 80 dB under its peak (and at CONV_IR_MAX_S)."""
    s = max(CONV_STRETCH_MIN, (min(max(size, 0.0), 100.0) / 100.0) ** CONV_SIZE_EXP)
    n = len(audio)
    idx = np.arange(int(n * s) + 1) / s
    y = np.stack([np.interp(idx, np.arange(n), audio[:, c], right=0.0) for c in range(audio.shape[1])], 1)
    if decay is not None and decay < CONV_DECAY_OFF:
        t = np.arange(len(y)) / rate
        y = y * (10.0 ** (-CONV_DECAY_DB * t / max(decay, 0.05) / 20.0))[:, None]
    y = y[:int(CONV_IR_MAX_S * rate)]
    pk = float(np.abs(y).max())
    if pk <= 0.0:
        return y[:1]
    w = max(int(0.01 * rate), 1)
    env = np.abs(y).max(1)
    blocks = np.array([env[i:i + w].max() for i in range(0, len(env), w)])
    live = np.nonzero(blocks > pk * 10.0 ** (CONV_IR_FLOOR_DB / 20.0))[0]
    end = min(len(y), (int(live[-1]) + 1) * w) if len(live) else len(y)
    y = y[:end].copy()
    fade = min(int(0.02 * rate), len(y) // 4)
    if fade > 1:
        y[-fade:] *= np.linspace(1.0, 0.0, fade)[:, None]
    return y


def conv_gain_measured(y: np.ndarray, rate: float, serum_level_db: float, cli: Path) -> float | None:
    """The convolver's gain (dB) that puts the engine's steady noise level through this (processed) IR at Wet 100 where Serum's Conv alone put it (serum_level_db re the dry noise): the
    IR is written at gain 0, rendered by the CLI, and the difference is the gain. None if the CLI is not built or the render fails."""
    import sample_export as SE
    if not cli.exists():
        return None
    sub = "_conv_probe"
    d = ROOT / "out/move/data/UserData/UserLibrary/Samples" / sub
    d.mkdir(parents=True, exist_ok=True)
    try:
        f = SE.write_ir(y, rate, 0.0, d / "probe.tbs")
        ref_db = M.window_db(render_cli(noise_patch({}), 3.0, 2.9, cli), 1.5, 3.0)
        got = render_cli(noise_patch({"conv_set": f"/data/UserData/UserLibrary/Samples/{sub}/{f.name}", "conv_mix": 127, "rev_on": 1}), 3.0, 2.9, cli)
        lev = M.window_db(got, 1.5, 3.0) - ref_db
    except Exception:
        return None
    return serum_level_db - lev if math.isfinite(lev) and lev > -90.0 else None


def conv_plan(name: str, nodes: list[dict], handled=(), fp: dict | None = None, cli: Path | None = None) -> tuple[dict, list[str]]:
    """The pot values (conv_mix) and notes for the first enabled master-signal Conv that the EQ stand-in did not take; the IR to write goes to CONV_PLANS[name]."""
    import sample_export as SE
    CONV_PLANS.pop(name, None)
    inside = branch_nodes(nodes)
    todo = [i for i, n in enumerate(nodes) if kind_of(n) == "Conv" and enabled(n) and i not in inside and i not in handled]
    if not todo:
        return {}, []
    node, pp = nodes[todo[0]]["FXConv"], plain(nodes[todo[0]])
    notes = []
    if len(todo) > 1:
        notes.append(f"{len(todo)} Convolution reverbs: only the first is carried")
    wet = float(pp.get("kParamWet", WET_DEFAULT["Conv"]))
    if wet <= 0.0:
        return {}, notes
    got = SE.ir_audio(node)
    if got is None:
        notes.append(f"Convolution reverb not carried (its IR file {node.get('relativePathToIR')} is not on this machine)")
        return {}, notes
    audio, rate = got
    size, trim = float(pp.get("kParamSize", CONV_DEFAULTS["kParamSize"])), float(pp.get("kParamIpTrim", CONV_DEFAULTS["kParamIpTrim"]))
    decay = float(pp["kParamDecay"]) if "kParamDecay" in pp else None
    y = conv_ir_processed(audio, rate, size, decay)
    gain, how = trim + CONV_FILE_OFFSET_DB, f"estimated from the IR (+-3-5 dB)"
    meas = (fp or {}).get("conv", {}).get("level100_db") if isinstance((fp or {}).get("conv"), dict) else None
    if meas is not None and cli is not None:
        g = conv_gain_measured(y, rate, float(meas), cli)
        if g is not None and abs(g - gain) < 30.0:
            gain, how = g, f"set from Serum's own level ({g - trim - CONV_FILE_OFFSET_DB:+.1f} dB from the estimate)"
    CONV_PLANS[name] = {"audio": y, "rate": rate, "gain_db": gain, "level": how, "file": str(node.get("relativePathToIR") or "embedded IR"), "size": size, "decay": decay, "trim": trim}
    left = [k[6:] for k in sorted(set(pp) - CONV_MODELLED)]
    if pp.get("kParamDamping", 0.0) > 90.0:
        left.append("Damping above 90")
    if pp.get("kParamAttack", 0.0) > 0.01:
        left.append("Attack")
    notes.append(f"Convolution reverb carried by the engine's convolver: {CONV_PLANS[name]['file']} at Size {size:.0f}" + (f", Decay {decay:.1f}" if decay is not None and decay < CONV_DECAY_OFF else "") +
                 f", Wet {wet:.0f} %, {len(y) / rate:.2f} s after the stretch, level {how}" + (f" (not modelled: {', '.join(left)})" if left else ""))
    return {"conv_mix": int(round(min(max(wet, 0.0), 100.0) / 100.0 * 127))}, notes


def curve(bands: list[dict]) -> np.ndarray:
    y = np.zeros_like(FGRID)
    for b in bands:
        y += biquad_db(b["kind"], b["fc"], b["gain"], b["q"], FGRID)
    return y


_Z1 = np.exp(-1j * 2 * np.pi * np.asarray(FGRID) / SR)
_Z2 = _Z1 ** 2


def biquad_db_rows(kind: str, fc: np.ndarray, gain_db: np.ndarray, q: np.ndarray) -> np.ndarray:
    """biquad_db on FGRID for many bands at once (one row each), with the same arithmetic element by element: fit_one tries 350 bands per call, and as a loop of
    biquad_db calls that was most of a preset's conversion time (the Move runs the converter, where it took up to 23 s)."""
    fc = np.minimum(np.maximum(np.asarray(fc, dtype=float), 10.0), SR * 0.45)
    w0 = 2 * np.pi * fc / SR
    A = 10 ** (np.asarray(gain_db, dtype=float) / 40)
    cw, sw = np.cos(w0), np.sin(w0)
    al = sw / (2 * np.maximum(np.asarray(q, dtype=float), 0.05))
    if kind == "bell":
        b = [1 + al * A, -2 * cw, 1 - al * A]; a = [1 + al / A, -2 * cw, 1 - al / A]
    elif kind == "loshelf":
        r = 2 * np.sqrt(A) * al
        b = [A * ((A + 1) - (A - 1) * cw + r), 2 * A * ((A - 1) - (A + 1) * cw), A * ((A + 1) - (A - 1) * cw - r)]
        a = [(A + 1) + (A - 1) * cw + r, -2 * ((A - 1) + (A + 1) * cw), (A + 1) + (A - 1) * cw - r]
    elif kind == "hishelf":
        r = 2 * np.sqrt(A) * al
        b = [A * ((A + 1) + (A - 1) * cw + r), -2 * A * ((A - 1) + (A + 1) * cw), A * ((A + 1) + (A - 1) * cw - r)]
        a = [(A + 1) - (A - 1) * cw + r, 2 * ((A - 1) - (A + 1) * cw), (A + 1) - (A - 1) * cw - r]
    elif kind == "hp":
        b = [(1 + cw) / 2, -(1 + cw), (1 + cw) / 2]; a = [1 + al, -2 * cw, 1 - al]
    else:
        b = [(1 - cw) / 2, 1 - cw, (1 - cw) / 2]; a = [1 + al, -2 * cw, 1 - al]
    b = [np.broadcast_to(x, fc.shape)[:, None] for x in b]
    a = [np.broadcast_to(x, fc.shape)[:, None] for x in a]
    h = (b[0] + b[1] * _Z1 + b[2] * _Z2) / (a[0] + a[1] * _Z1 + a[2] * _Z2)
    return 20 * np.log10(np.maximum(np.abs(h), 1e-9))


def fit_one(target: np.ndarray, kind: str, centre: float, spread: float = 1.2) -> tuple[dict, float]:
    """The single band of this kind that is closest (rms dB) to a target curve: every centre and Q of the grid tried at once, the first best (centre outer, Q inner) kept."""
    fcs = centre * 2 ** np.linspace(-spread, spread, 25)
    qs = np.geomspace(0.1 if kind in ("bell", "hp", "lp") else 0.4, 14.0 if kind == "bell" else 4.0, 14)
    fc, q = np.repeat(fcs, len(qs)), np.tile(qs, len(fcs))
    if kind in ("hp", "lp"):
        gains = np.zeros(len(fc))
    else:
        shape = biquad_db_rows(kind, fc, np.full(len(fc), 6.0), q) / 6.0
        gains = np.clip(np.einsum("ij,j->i", shape, target) / np.maximum(np.einsum("ij,ij->i", shape, shape), 1e-9), -24, 24)
    trial = biquad_db_rows(kind, fc, gains, q)
    err = np.sqrt(np.mean((trial - target) ** 2, axis=1))
    err = np.where(np.isnan(err), np.inf, err)
    i = int(np.argmin(err))
    if not err[i] < 1e9:
        return None, 1e9
    return {"kind": kind, "fc": float(fc[i]), "gain": float(gains[i]), "q": float(q[i])}, float(err[i])


_REDUCE_CACHE: dict = {}


def reduce_bands(bands: list[dict], slots: int = EQ_SLOTS) -> tuple[list[dict], float]:
    """_reduce_bands, remembered: the same bands give the same answer, and a preset is mapped again for each of its macros."""
    key = (json.dumps(bands, sort_keys=True, default=float), slots)
    hit = _REDUCE_CACHE.get(key)
    if hit is None:
        hit = _REDUCE_CACHE[key] = _reduce_bands(bands, slots)
    return [dict(b) for b in hit[0]], hit[1]


def _reduce_bands(bands: list[dict], slots: int = EQ_SLOTS) -> tuple[list[dict], float]:
    """At most `slots` bands whose summed response is as close to the original as it gets.
    Cuts are kept first, since nothing else can stand in for one; shaped bands are merged
    pairwise, cheapest merge first. Returns the bands and the rms error (dB) over the grid."""
    target = curve(bands)
    cuts = sorted([b for b in bands if b["kind"] in ("hp", "lp")], key=lambda b: -b["fc"] if b["kind"] == "hp" else b["fc"])
    keep_cuts = []
    for k, most in (("hp", 2), ("lp", 2)):                                # two cuts in a row are a steeper one (the ladder Filter FX)
        keep_cuts += [b for b in cuts if b["kind"] == k][:most]
    shaped = [b for b in bands if b["kind"] not in ("hp", "lp")]
    room = slots - len(keep_cuts)
    while len(shaped) > room and len(shaped) > 1:
        best = (1e9, None, None)
        for i in range(len(shaped)):
            for j in range(i + 1, len(shaped)):
                pair = curve([shaped[i], shaped[j]])
                kind = shaped[i]["kind"] if shaped[i]["kind"] == shaped[j]["kind"] else \
                    next((k for k in (shaped[i]["kind"], shaped[j]["kind"]) if k != "bell"), "bell")
                centre = math.sqrt(shaped[i]["fc"] * shaped[j]["fc"])
                merged, err = fit_one(pair, kind, centre)
                # cost: how far the merged band is from the pair it replaces
                if err < best[0]:
                    best = (err, (i, j), merged)
        _, (i, j), merged = best
        shaped = [b for n, b in enumerate(shaped) if n not in (i, j)] + [merged]
    if len(shaped) > room:                           # only when room is 0
        shaped = shaped[:max(room, 0)]
    out = keep_cuts + shaped
    # Below -40 dB nothing is audible, and two cascaded low-passes reach -80: floor both curves there
    err = float(np.sqrt(np.mean((np.maximum(curve(out), -40) - np.maximum(target, -40)) ** 2))) if (bands or out) else 0.0
    return out, err


def pot_freq(f: float) -> int:
    return int(round(min(max(127 * math.log(max(f, 20.0) / 20.0) / math.log(1000.0), 0), 127)))


def pot_gain(db: float) -> int:
    return int(round(min(max(64 + db / 24.0 * 63.0, 0), 127)))


def map_eq(nodes: list[dict], ctx: dict | None = None) -> tuple[dict, list[str], dict]:
    P = {}
    for n in range(1, EQ_SLOTS + 1):
        P.update({f"eq{n}_type": EQ_OFF, f"eq{n}_freq": 64, f"eq{n}_gain": 64, f"eq{n}_q": 64})
    c = ctx or {}
    plan = eq_mod_plan(c.get("rack_nodes", nodes), c.get("mods", []), c.get("macros", []), c.get("rack", 0))
    bands = eq_bands(nodes, skip=frozenset(plan["slots"]))
    handled: set = set()
    fbands, fwhy = filter_bands(nodes, ctx, handled)
    ubands, uwhy_f = utils_filter_bands(nodes, ctx, handled)
    fbands, fwhy = fbands + ubands, fwhy + uwhy_f
    dbands, dwhy = dist_filter_bands(nodes)
    fbands, fwhy = fbands + dbands, fwhy + dwhy
    conv_handled: set = set()
    cbands, cnotes, cwhy, clevel = conv_bands(nodes, conv_handled)
    rest = fbands + cbands                               # the Filter FX, Utils-filter, Distortion-filter and Conv stand-ins that share the four slots
    bands = bands + rest
    notes, info = [], {"eq_bands_in": len(bands), "filter_fx_bands": len(fbands), "filter_fx_handled": sorted(handled)}
    if conv_handled:
        info.update(conv_handled=sorted(conv_handled), conv_level_db=round(clevel, 2))
    notes += cnotes
    if cwhy:
        info["conv_why"] = cwhy
    if fbands:
        notes.append("Filter FX (and Utils HPF / LPF) carried as " + ", ".join(f"{b['kind']} {b['fc']:.0f} Hz" for b in fbands) + " in the EQ")
    if fwhy:
        notes.append("Filter FX not carried: " + "; ".join(sorted(set(fwhy))))
    inside = branch_nodes(nodes)
    ms = ms_branches(nodes)
    branch_eqs = sum(1 for i in inside if kind_of(nodes[i]) == "EQ" and enabled(nodes[i]) and i not in ms and not nodes[i].get("_bandeq"))
    if branch_eqs:
        notes.append(f"EQ: {branch_eqs} in a Split branch, which only shapes half the signal, not carried")
    for side, tag in (("mid", "m"), ("side", "s")):
        sb = eq_bands(nodes, side)
        if side == "mid":
            sb = sb + eq_bands(nodes, "band") + dist_band_filters(nodes, (1, 2, 3))          # a Split band's own EQ uses the Mid slots (split_stages bit 16; the converter never uses both)
        else:
            sb = sb + dist_band_filters(nodes, (4,))
        for n in range(1, EQ_SLOTS + 1):
            P.update({f"eq{tag}{n}_type": EQ_OFF, f"eq{tag}{n}_freq": 64, f"eq{tag}{n}_gain": 64, f"eq{tag}{n}_q": 64})
        if not sb:
            continue
        sout, serr = reduce_bands(sb)
        for n, b in enumerate(sout, 1):
            P[f"eq{tag}{n}_type"] = KIND_ID[b["kind"]]
            P[f"eq{tag}{n}_freq"] = pot_freq(b["fc"])
            P[f"eq{tag}{n}_gain"] = pot_gain(b["gain"])
            P[f"eq{tag}{n}_q"] = int(round(min(max(reso_from_q(b["kind"], b["q"]) * 1.27, 0), 127)))
        notes.append(f"EQ: {len(sb)} band(s) in the SplitMS {side} branch carried in the mid/side domain" + (f" ({len(sb)} fitted to {len(sout)}, rms {serr:.1f} dB)" if len(sb) > len(sout) else ""))
    notes += sorted(set(plan["why"]))
    pinned = eq_pinned_bands(nodes, plan["slots"])
    if not bands and not pinned:
        return P, notes, info
    free = EQ_SLOTS - len(pinned)
    out, err = reduce_bands(bands, free) if bands else ([], 0.0)
    if pinned:
        # The routed bands take slots from the others. If the rest then fit worse than all of them would have in four slots (ZAGEN: five bands, a low shelf merged into a bell, 0.2 -> 2.3 dB
        # rms and 9 dB gone from the lows), the sweep is not worth it: every band stays static and the routes are left out (info eq_pins_dropped: the converter takes them off the matrix).
        full, ferr = reduce_bands(eq_bands(nodes) + rest, EQ_SLOTS)
        if len(out) > free or err > ferr + EQ_PIN_MAX_LOSS_DB:
            info["eq_pins_dropped"] = len(pinned)
            notes.append(f"EQ: {len(pinned)} band(s) moved by an envelope/LFO kept static (the other bands would fit {err:.1f} dB rms in the slots left, against {ferr:.1f} with all four)")
            bands, pinned, free = eq_bands(nodes) + rest, [], EQ_SLOTS
            plan = dict(plan, slots={})
            out, err = reduce_bands(bands, EQ_SLOTS)
    info.update(eq_bands_out=len(out) + len(pinned), eq_rms_db=round(err, 2), eq_pinned=len(pinned))
    if pinned:
        notes.append(f"EQ: {len(pinned)} band(s) moved by an envelope/LFO carried as engine EQ band(s) {', '.join(str(plan['slots'][k]) for k in sorted(plan['slots'], key=plan['slots'].get))} with their routes")
    placed = list(enumerate(out, 1)) + [(plan["slots"][k], b) for k, b in zip(sorted(plan["slots"], key=plan["slots"].get), pinned)]          # the routed bands sit in the slots the routes name
    for n, b in placed:
        P[f"eq{n}_type"] = KIND_ID[b["kind"]]
        P[f"eq{n}_freq"] = pot_freq(b["fc"])
        P[f"eq{n}_gain"] = pot_gain(b["gain"])
        P[f"eq{n}_q"] = int(round(min(max(reso_from_q(b["kind"], b["q"]) * 1.27, 0), 127)))
    if len(bands) > len(out):
        notes.append(f"EQ: {len(bands)} bands fitted to {len(out)} (rms {err:.1f} dB)")
    return P, notes, info


# ------------------------------------------------------------------------------ delay
def branch_delay_ok(nodes: list[dict], i: int, where: dict) -> bool:
    """A Delay in the high band of a plain Split can be the engine's master delay when its own high-pass (the Delay's Freq and BW) starts at least twice the crossover up: what it
    adds is then high-band material anyway, and the lows it would also have delayed are not in its wet."""
    s, b = where.get(i, (None, 0))
    if s is None or kind_of(nodes[s]) != "Split" or b != 2:
        return False
    pp = plain(nodes[i])
    lo = float(pp.get("kParamFreq", DELAY_DEFAULT["freq"])) / 2 ** (float(pp.get("kParamBW", DELAY_DEFAULT["bw"])) * DELAY_BW_SCALE / 2)
    return lo >= 2.0 * float(plain(nodes[s]).get("kParamFreq", 250.0))


def map_delay(nodes: list[dict], fp: dict | None) -> tuple[dict, list[str], dict]:
    P = {"dly_mix": 0, "dly_time": 94, "dly_timer": 94, "dly_fb": 50, "dly_lo": 0, "dly_hi": 127, "dly_mode": 0, "dly_sync": 0,
         "dly2_mix": 0, "dly2_time": 94, "dly2_timer": 94, "dly2_fb": 50, "dly2_lo": 0, "dly2_hi": 127, "dly2_mode": 0}
    inside, where = branch_nodes(nodes), branch_of(nodes)
    ds = [n for i, n in enumerate(nodes) if kind_of(n) == "Delay" and enabled(n) and (i not in inside or branch_delay_ok(nodes, i, where))]
    left = [n for i, n in enumerate(nodes) if kind_of(n) == "Delay" and enabled(n) and i in inside and not idle_effect(n) and not branch_delay_ok(nodes, i, where)]
    carried_in_band = [n for i, n in enumerate(nodes) if kind_of(n) == "Delay" and enabled(n) and i in inside and branch_delay_ok(nodes, i, where) and not idle_effect(n)]
    pre_notes = []
    if left:
        pre_notes.append("Delay in a Split branch (one frequency band only) not carried")
    if carried_in_band:
        pre_notes.append("Delay in the high band of a Split carried on the whole signal (its own high-pass starts well above the crossover)")
    if not ds:
        return P, pre_notes, {}
    # Two delays are carried (the engine has two, one after the other): the two with the most wet, in the rack's order
    keep = sorted(sorted(ds, key=lambda n: -plain(n).get("kParamWet", 0.0))[:2], key=ds.index)
    d = DELAY_DEFAULT
    notes, info = list(pre_notes), {"delay_ms": [], "delay_wet": []}
    pot_ms = lambda ms: int(round(min(max(127 * math.log(max(ms, 1.0)) / math.log(1500.0), 0), 127)))
    for n, node in enumerate(keep):
        pre = "dly_" if n == 0 else "dly2_"
        pp = plain(node)
        ms_l = delay_ms(pp, "L")
        ms_r = delay_ms(pp, "R")
        fb = pp.get("kParamFeedback", d["fb"]) / 100.0
        f, bw = pp.get("kParamFreq", d["freq"]), pp.get("kParamBW", d["bw"])
        lo, hi = f / 2 ** (bw * DELAY_BW_SCALE / 2), f * 2 ** (bw * DELAY_BW_SCALE / 2)
        P.update({pre + "time": pot_ms(ms_l), pre + "timer": pot_ms(ms_r), pre + "fb": int(round(min(fb, 0.97) * 127)),
                  pre + "lo": pot_freq(lo), pre + "hi": pot_freq(min(hi, 20000.0)), pre + "mode": int(round(pp.get("kParamMode", d["mode"])))})
        # The mix is the stored Wet (macros folded in) through the delay's own wet law, which the engine shares (a smoothstep, measured on Serum). It was
        # read off a burst through Serum at an assumed echo time before, and a time that missed the echo (tempo-synced, ping-pong) gave a ratio of 1.0.
        ratio = M.smooth(min(max(pp.get("kParamWet", 25.0), 0.0), 100.0) / 100.0)
        w = M.inv_smoothstep(ratio)
        P[pre + "mix"] = int(round(w * 127))
        info["delay_ms"].append([round(ms_l), round(ms_r)]); info["delay_wet"].append(round(w, 3))
        if ms_l > 1500 or ms_r > 1500:
            notes.append("Delay: a time over 1.5 s is clamped")
    P["dly_sync"] = 1                       # Serum's Delay times are note steps (DELAY_STEPS, at 120 BPM here): the engine's follow the host tempo
    if len(ds) > 2:
        notes.append(f"Delay: {len(ds)} delays, the two with the most wet are carried")
    if len(info["delay_ms"]) == 1:
        info = {"delay_ms": info["delay_ms"][0], "delay_wet": info["delay_wet"][0]}
    return P, notes, info


# ------------------------------------------------------------------------------ chorus, flanger, phaser
# The engine's three modulated stages (fx.h, ModFx). Serum stores a value only when it differs from its default, and the defaults are not
# known for every control: the ones used here that no probe has measured are marked, and the report says when a preset leans on them.
MOD_DEFAULT = {"Chorus": {"Rate": 0.5, "Delay": 5.0, "Delay2": 5.2, "Depth": 80.0, "Feedback": 9.5, "Filt": 1000.0, "FiltMode": 0.0},
               "Flanger": {"Rate": 0.5, "Depth": 50.0, "Feedback": 0.0, "Width": 0.0},
               "Phaser": {"Rate": 0.5, "Depth": 50.0, "Depth2": 0.0, "Freq": 300.0, "Feedback": 0.0, "Width": 0.0, "NumPoles": 4.0}}
MOD_MEASURED = {"Chorus": ("Delay", "Delay2", "Filt"), "Flanger": (), "Phaser": ()}      # defaults taken from a probe (5.0 and about 5.2 ms; Filt about 1 kHz, a 12 dB/oct low-pass)


def _rate_pot(hz: float) -> int:             # engine: 20 Hz * x^3
    return int(round(min(max((max(hz, 0.0) / 20.0) ** (1.0 / 3.0), 0.0), 1.0) * 127))


def _hz_pot(hz: float) -> int:               # engine: 20 Hz .. 20 kHz, logarithmic
    return int(round(min(max(math.log(max(hz, 20.0) / 20.0) / math.log(1000.0), 0.0), 1.0) * 127))


def modfx_params(nodes: list[dict]) -> tuple[dict, list[str]]:
    """The master-rack Chorus, Flanger and Phaser as the engine's three stages (the loudest of each kind), already folded for macros."""
    P, notes = {}, []
    inside = branch_nodes(nodes)
    for kind, pre in (("Chorus", "chor"), ("Flanger", "flan"), ("Phaser", "phas")):
        cands = [(plain(n).get("kParamWet", 100.0), i) for i, n in enumerate(nodes) if kind_of(n) == kind and enabled(n) and i not in inside]
        cands = [c for c in cands if c[0] > 0.0]
        if not cands:
            continue
        wet, i = max(cands)
        pp = plain(nodes[i])
        d = MOD_DEFAULT[kind]
        g = lambda k: float(pp.get(f"kParam{k}", d.get(k, 0.0)))
        used_default = [k for k in d if f"kParam{k}" not in pp and k not in MOD_MEASURED[kind] and k in ("Rate", "Depth", "Freq", "NumPoles")]
        P[f"{pre}_on"] = 1
        P[f"{pre}_mix"] = int(round(min(wet, 100.0) / 100.0 * 127))
        P[f"{pre}_rate"] = _rate_pot(g("Rate"))
        P[f"{pre}_depth"] = int(round(min(g("Depth"), 100.0) / 100.0 * 127))
        if kind == "Chorus":
            P["chor_d1"] = int(round(min(g("Delay"), 30.0) / 30.0 * 127))
            P["chor_d2"] = int(round(min(g("Delay2"), 30.0) / 30.0 * 127))
            P["chor_fb"] = int(round(min(g("Feedback") / 100.0 / 0.8, 1.0) * 127))
            P["chor_filt"] = _hz_pot(g("Filt"))
            P["chor_fmode"] = int(round(g("FiltMode")) >= 1)
        elif kind == "Flanger":
            P["flan_fb"] = int(round(min(g("Feedback") / 100.0 / 0.8, 1.0) * 127))
            P["flan_phase"] = int(round(min(g("Width"), 100.0) / 100.0 * 127))
        else:
            d2 = g("Depth2")
            P["phas_depth2"] = int(round(min(d2 if d2 <= 1.0 else d2 / 100.0, 1.0) * 127))
            P["phas_freq"] = _hz_pot(g("Freq"))
            P["phas_fb"] = int(round(min(g("Feedback") / 100.0 / 0.8, 1.0) * 127))
            P["phas_phase"] = int(round(min(g("Width"), 100.0) / 100.0 * 127))
            P["phas_poles"] = int(min(max(round(g("NumPoles")), 2), 12))
        notes.append(f"{kind} carried: wet {wet:.0f} %, rate {g('Rate'):.2f} Hz" + (f" (Serum default assumed for {', '.join(used_default)})" if used_default else ""))
        if len(cands) > 1:
            notes.append(f"{kind}: {len(cands)} in the rack, the one with the most wet is carried")
    return P, notes


# ------------------------------------------------------------------------------ closed loop
def noise_patch(extra: dict) -> str:
    """A blob that plays white noise straight to the FX block: one oscillator off, noise on,
    instant attack, full sustain, filter open."""
    base = {"wt1_level": 0, "noise_level": 23, "noise_type": 0, "vca_a": 0, "vca_s": 127, "vca_d": 64, "vca_r": 30,
            "volume": 100, "flt_freq": 127}
    base.update(extra)
    return "TBLR2;" + ";".join(f"{k}={v}" for k, v in base.items()) + ";"


def render_cli(blob: str, dur: float, hold: float, cli: Path = CLI):
    with tempfile.TemporaryDirectory() as td:
        bf, rf = Path(td, "b.txt"), Path(td, "o.raw")
        bf.write_text(blob, encoding="utf-8", newline="\n")
        r = subprocess.run([str(cli), str(ROOT / "out/move"), str(bf), str(rf), str(dur), str(hold), "100", "48", "1"],
                           capture_output=True, timeout=120)
        if r.returncode:
            raise RuntimeError(r.stderr.decode(errors="replace")[:120])
        raw = rf.read_bytes()
    x = np.array(struct.unpack(f"<{len(raw) // 4}f", raw), dtype=np.float64)
    return np.stack([x[0::2], x[1::2]])


def finite(x: float, ceiling: float = 60.0) -> float:
    """A measurement that failed (nan) reads as nothing; one that never decays reads as the ceiling."""
    return 0.0 if x != x else min(x, ceiling)


def bisect(f, lo: int, hi: int, target: float, rising: bool = True) -> int:
    """Integer in lo..hi whose f is closest to target, f monotonic (rising or falling)."""
    best = (abs(f(lo) - target), lo)
    a, b = lo, hi
    while b - a > 1:
        m = (a + b) // 2
        v = f(m)
        if abs(v - target) < best[0]:
            best = (abs(v - target), m)
        if (v < target) == rising:
            a = m
        else:
            b = m
    for x in (a, b):
        v = f(x)
        if abs(v - target) < best[0]:
            best = (abs(v - target), x)
    return best[1]


def map_reverb(fp: dict | None, cache: dict, cli: Path = CLI) -> tuple[dict, list[str], dict]:
    P = {"rev_mix": 0, "rev_decay": 70, "rev_damp": 110, "rev_lo": 0, "rev_width": 127}
    if not fp or "reverb" not in fp or fp["reverb"]["wet_ratio"] < 0.02:
        return P, [], {}
    r = fp["reverb"]
    colour = math.isfinite(r["centroid"]) and math.isfinite(r["side_mid"])         # a tail too quiet to read a colour from (fxmetrics.tail_window)
    if not colour:
        # Serum's reverb at Wet 100 leaves nothing above -85 dB after the burst: it has no tail to match (a short Vintage reverb, Basist's: its engine tail ran at the 30 s fallback and kept
        # sounding after the note, where Serum's stops). The wet ratio read from two silent windows is a ratio of floors, so it is not used either: the reverb is left off.
        return P, ["Reverb: Serum's tail is below -85 dB (nothing to match), left off"], {}
    key = json.dumps([round(r["rt60"], 2), round(r["centroid"]), round(r["side_mid"], 1), round(r["wet_ratio"], 3), round(r["level100_db"], 1)])
    if key in cache:
        return P | cache[key]["params"], cache[key]["notes"], cache[key]["info"]
    notes = []

    def tail(decay, damp, width=127):
        b = noise_patch({"rev_mix": 127, "rev_decay": decay, "rev_damp": damp, "rev_width": width})
        return M.reverb_tail(render_cli(b, 5.0, 0.12, cli))

    # rt60 nan = the tail fell 20 dB in under 50 ms (a very short reverb), inf = it never fell: only that one is a 30 s tail
    rt_t = r["rt60"] if math.isfinite(r["rt60"]) and r["rt60"] > 0 else (0.1 if math.isnan(r["rt60"]) else 30.0)
    cen_t = min(max(r["centroid"], 250.0), 9000.0)
    if r["centroid"] < 250:
        notes.append(f"Reverb: the measured tail is nearly all bass (centroid {r['centroid']:.0f} Hz), matched as dark as it goes")
    decay, damp = 70, 110
    for _ in range(2):
        decay = bisect(lambda d: finite(tail(d, damp)["rt60"]), 0, 127, min(rt_t, 30.0))
        damp = bisect(lambda p: finite(tail(decay, p)["centroid"], 1e5), 20, 127, cen_t)
    got = tail(decay, damp)
    base_sm = got["side_mid"]
    width = 127
    if r["side_mid"] < base_sm - 3:
        width = int(round(min(max(127 * 10 ** ((r["side_mid"] - base_sm) / 20), 0), 127)))
    # the level: the engine's wet-100 steady level at these settings against Serum's
    ref = render_cli(noise_patch({}), 3.0, 2.9, cli)
    ref_db = M.window_db(ref, 1.5, 3.0)
    st = render_cli(noise_patch({"rev_mix": 127, "rev_decay": decay, "rev_damp": damp, "rev_width": width}), 3.0, 2.9, cli)
    lev_e = M.window_db(st, 1.5, 3.0) - ref_db
    gap = r["level100_db"] - lev_e
    if abs(gap) > 12:                          # a level that far off is a measurement to doubt, not to chase
        notes.append(f"Reverb: Serum's level is {gap:+.0f} dB from the engine's, limited to 12 dB")
        gap = max(min(gap, 12.0), -12.0)
    g = 10 ** (gap / 20)
    wg = min(r["wet_ratio"] * g, 1.0)
    if r["wet_ratio"] * g > 1.0:
        notes.append(f"Reverb: Serum's is {20 * math.log10(r['wet_ratio'] * g):.1f} dB louder than the engine's maximum, so the tail is that much quieter")
    w = M.inv_smoothstep(wg)
    P.update(rev_mix=int(round(w * 127)), rev_decay=decay, rev_damp=damp, rev_width=width)
    info = {"reverb_rt60": [round(r["rt60"], 2), round(got["rt60"], 2)], "reverb_centroid": [round(r["centroid"]), round(got["centroid"]) if math.isfinite(got["centroid"]) else 0],
            "reverb_level_db": [round(r["level100_db"], 1), round(lev_e, 1)], "reverb_wet": round(w, 3)}
    cache[key] = {"params": {k: P[k] for k in ("rev_mix", "rev_decay", "rev_damp", "rev_width")}, "notes": notes, "info": info}
    return P, notes, info


def map_wide(fp: dict | None, cache: dict, cli: Path = CLI) -> tuple[dict, list[str], dict]:
    P = {"fx_wide": 0, "fx_wrate": 40, "fx_wdepth": 64}
    if not fp or "wide" not in fp or fp["wide"]["side_added_db"] < -30:
        return P, [], {}
    t = fp["wide"]["side_added_db"]
    key = f"wide:{round(t, 1)}"
    if key in cache:
        return P | cache[key]["params"], cache[key]["notes"], cache[key]["info"]
    dry = render_cli(noise_patch({}), 2.0, 1.9, cli)

    def added(v):
        return M.side_added_db(render_cli(noise_patch({"fx_wide": v}), 2.0, 1.9, cli), dry, 0.3, 1.8)

    top = added(127)
    notes = []
    if t > top:
        notes.append(f"Width: Serum's adds {t:.0f} dB side, the engine's maximum is {top:.0f}")
        v = 127
    else:
        v = bisect(added, 1, 127, t)
    P["fx_wide"] = v
    info = {"wide_side_added_db": [round(t, 1), round(added(v), 1)]}
    cache[key] = {"params": {"fx_wide": v}, "notes": notes, "info": info}
    return P, notes, info


# ------------------------------------------------------------------------------ static laws (no Serum, no render)
FX_LAWS = ROOT / "calibration/fx_laws.json"
REVERB_DEFAULTS = {"size": 35.0, "dly": 31.0, "fb": 0.0, "fq": 0.0, "fqb": 35.0, "w": 20.0}
REVERB_KEYS = {"size": "kParamSize", "dly": "kParamDelay", "fb": "kParamFeedback", "fq": "kParamFreq", "fqb": "kParamFreqB", "w": "kParamWidth"}
REVERB_FEATURES = {          # the feature vectors calibration/dev/fit_fx_laws.py regresses log RT60 on
    "quad": lambda f: [f["size"], f["dly"], f["fqb"], f["fq"], f["fb"], f["size"] * f["dly"] / 100, f["dly"] * f["fqb"] / 100, f["size"] * f["fqb"] / 100,
                       f["dly"] ** 2 / 100, f["size"] ** 2 / 100, f["fqb"] ** 2 / 100, 1.0],
    "size": lambda f: [f["size"], 1.0],
    "sds": lambda f: [f["size"], f["dly"], f["size"] * f["dly"] / 100, 1.0],
}
_laws: dict | None = None


def fx_laws() -> dict:
    global _laws
    if _laws is None:
        _laws = json.loads(FX_LAWS.read_text(encoding="utf-8")) if FX_LAWS.exists() else {}
    return _laws


def map_reverb_static(nodes: list[dict]) -> tuple[dict, list[str]]:
    """The engine's reverb from Serum's Reverb node alone (calibration/dev/fit_fx_laws.py): the same mapping the closed loop reaches, read off the node's own settings, for a preset that
    has no Serum fingerprint (a user's own: the remote UI's Import). Size / Delay / FreqB / Freq / Feedback give the RT60, the engine's decay table turns that into the decay pot, damping and
    width follow the reverb Type, mix follows Wet. The rack's loudest Reverb is carried."""
    P = {"rev_mix": 0, "rev_decay": 70, "rev_damp": 110, "rev_lo": 0, "rev_width": 127}
    law = fx_laws().get("reverb")
    cands = [n for n in nodes if kind_of(n) == "Reverb" and enabled(n)]
    if not law or not cands:
        return P, []
    n = max(cands, key=lambda x: plain(x).get("kParamWet", WET_DEFAULT["Reverb"]))
    pp = plain(n)
    wet = float(pp.get("kParamWet", WET_DEFAULT["Reverb"]))
    if wet < 1.0:
        return P, []
    ty = pp.get("kParamType", "none")
    if ty not in law["rt60"]:
        return P, [f"Reverb type {str(ty)[1:] if str(ty).startswith('k') else ty} is not carried (no measurements for it)"]
    f = {k: float(pp.get(v, REVERB_DEFAULTS[k])) for k, v in REVERB_KEYS.items()}
    m = law["rt60"][ty]
    rt = min(max(math.exp(float(np.dot(m["coef"], REVERB_FEATURES[m["features"]](f)))), 0.2), 19.0)
    dt = law["decay_table"]
    decay = int(round(float(np.interp(math.log(rt), [math.log(r) for _, r in dt], [d for d, _ in dt]))))
    width = 127 if ty != "none" else int(round(min(max(law["none_width_per_w"] * f["w"], 0.0), 127.0)))
    P.update(rev_mix=int(round(min(127.0, 127.0 * law["mix_per_wet"] * wet / 100.0))), rev_decay=decay, rev_damp=law["damp"].get(ty, 120), rev_width=width)
    notes = [f"Reverb carried by rule from Serum's settings ({ty[1:] if ty.startswith('k') else 'default type'}, wet {wet:.0f} %, tail about {rt:.1f} s)"]
    if len(cands) > 1:
        notes.append(f"Reverb: {len(cands)} in the rack, the one with the most wet is carried")
    return P, notes


def map_wide_static(nodes: list[dict]) -> tuple[dict, list[str]]:
    """The engine's width from a HyperD node's Wet and Dimension Wet (calibration/dev/fit_fx_laws.py), for a preset with no Serum fingerprint."""
    P = {"fx_wide": 0, "fx_wrate": 40, "fx_wdepth": 64}
    law = fx_laws().get("wide")
    cands = [n for n in nodes if kind_of(n) == "HyperD" and enabled(n)]
    if not law or not cands:
        return P, []
    best = None
    for n in cands:
        pp = plain(n)
        s = law["a"] * (float(pp.get("kParamWet", 25.0)) / 100.0) ** law["p"] + law["b"] * (float(pp.get("kParamDimEWet", 0.0)) / 100.0) ** law["q"]
        if float(pp.get("kParamUnison", 4.0)) < 0.5 and float(pp.get("kParamDimEWet", 0.0)) < 1.0:
            s = 0.0
        best = s if best is None else max(best, s)
    t = 20.0 * math.log10(best) if best and best > 0 else -200.0
    if t < law["floor_db"]:
        return P, []
    tab = law["table"]
    v = int(round(float(np.interp(t, [d for _, d in tab], [k for k, _ in tab]))))
    P["fx_wide"] = min(max(v, 1), 127)
    return P, [f"Width carried by rule from the Hyper/Dimension settings (about {t:.0f} dB of side added)"]


# ------------------------------------------------------------------------------ top level
_fingerprints: dict | None = None
_cache: dict | None = None


def fingerprint_for(name: str) -> dict | None:
    global _fingerprints
    if os.environ.get("TH_NO_FINGERPRINTS"):           # (dev) map as the Move / browser importer does: no Serum fingerprints, the static laws
        return None
    if _fingerprints is None:
        _fingerprints = {norm_name(k): v for k, v in json.loads(FINGERPRINTS.read_text(encoding="utf-8")).items()} if FINGERPRINTS.exists() else {}
    return _fingerprints.get(norm_name(name))


def hyperd_params(nodes: list[dict]) -> tuple[dict, list[str]]:
    """A HyperD in front of a hard-driven Distortion is the engine's Hyper stage (it runs ahead of the distortion, which then clips the moving voices together: the steady
    square-like tone the plain chain gives, 12 dB too bright and flat in level, becomes Serum's breathing one). Serum's own values carry across: voices, Detune, Rate and Wet
    in percent become the 0..127 pots. Only when the HyperD has real voices, detune and wet and the distortion behind it is driven hard (a HyperD that only widens the sound
    stays the Width stage's job); a value the file leaves at its default is not guessed at."""
    for i, n in enumerate(nodes):
        if kind_of(n) != "HyperD" or not enabled(n):
            continue
        pp = plain(n)
        uni, wet, det, rate = (pp.get(k) for k in ("kParamUnison", "kParamWet", "kParamDetune", "kParamRate"))
        if None in (uni, wet, det, rate) or uni < 1.5 or wet < 10.0 or det <= 0.0:
            continue
        hard = [m for m in nodes[i + 1:] if kind_of(m) == "Distortion" and enabled(m) and str(plain(m).get("kParamMode")) != "kDownsample"
                and plain(m).get("kParamWet", 100.0) >= 50.0 and plain(m).get("kParamDrive", DIST_DEFAULT_DRIVE) >= 50.0]
        if not hard:
            continue
        P = {"hyd_uni": int(min(round(uni), 8)), "hyd_det": int(round(min(det, 100.0) * 1.27)), "hyd_rate": int(round(min(rate, 100.0) * 1.27)), "hyd_wet": int(round(min(wet, 100.0) * 1.27))}
        return P, [f"HyperD ({uni:.0f} voices, detune {det:.0f} %, rate {rate:.0f} %, wet {wet:.0f} %) ahead of a hard distortion carried as the Hyper stage"]
    return {}, []


def fx_defaults() -> dict:
    P = {"fx_space": 100}
    P.update(map_eq([])[0])
    P.update({"dist_drive": 0, "dist_mode": 0, "dist_mix": 127, "dist_cal": 0, "dist_out": 64, "dist_level": 64, "dist_pre": 0, "dist_pre_freq": 64, "dist_pre_q": 40, "dist_pre_morph": 0, "dist2_mix": 0, "dist2_mode": 0, "dist2_pos": 0, "dist2_drive": 16, "dist2_out": 64, "dist2_level": 64, "dist2_pre": 0, "dist2_pre_freq": 64, "dist2_pre_q": 40, "dist2_pre_morph": 0, "fx_wide": 0, "fx_wrate": 40, "fx_wdepth": 64, "dly_mix": 0, "dly_sync": 0, "dly_time": 94, "dly_timer": 94, "dly_fb": 50,
              "dly_lo": 0, "dly_hi": 127, "dly_mode": 0, "dly2_mix": 0, "dly2_time": 94, "dly2_timer": 94, "dly2_fb": 50, "dly2_lo": 0, "dly2_hi": 127, "dly2_mode": 0, "rev_mix": 0, "rev_decay": 70, "rev_damp": 110, "rev_lo": 0, "rev_width": 127, "conv_mix": 0,
              "comp_on": 1, "comp_thresh": 127, "comp_ratio": 0, "comp_attack": 40, "comp_release": 60, "comp_makeup": 0, "comp_mix": 0, "comp_knee": 32,
              "comp_multi": 0, "comp_thresh2": 127, "comp_thresh3": 127, "comp_gain1": 64, "comp_gain2": 64, "comp_gain3": 64, "comp_below": 0,
              "chor_on": 0, "chor_mix": 0, "chor_rate": 37, "chor_d1": 21, "chor_d2": 22, "chor_depth": 64, "chor_fb": 0, "chor_filt": 127, "chor_fmode": 0,
              "flan_on": 0, "flan_mix": 0, "flan_rate": 37, "flan_depth": 64, "flan_fb": 0, "flan_phase": 0,
              "phas_on": 0, "phas_mix": 0, "phas_rate": 37, "phas_depth": 64, "phas_depth2": 0, "phas_freq": 50, "phas_fb": 0, "phas_phase": 0, "phas_poles": 4,
              "fxf_on": 0, "fxf_type": 0, "fxf_freq": 127, "fxf_res": 0, "fxf_env": 64, "fxf_wet": 127,
              "hyd_uni": 1, "hyd_det": 0, "hyd_rate": 40, "hyd_wet": 0, "split_band": 0, "split_freq": 64, "split_stages": 0, "util_out": 0})
    return P


def map_fx(name: str, nodes: list[dict], cli: Path = CLI, ctx: dict | None = None) -> tuple[dict, list[str], dict]:
    """Everything the FX block needs for one preset: pot values, notes for the report, and the
    measurements behind them."""
    global _cache
    if _cache is None:
        _cache = json.loads(TABLOR_CACHE.read_text(encoding="utf-8")) if TABLOR_CACHE.exists() else {}
    nodes = fold_macro_wets(nodes, (ctx or {}).get("mods", []), (ctx or {}).get("macros", []))
    nodes = fold_macro_knobs(nodes, (ctx or {}).get("mods", []), (ctx or {}).get("macros", []))
    fb_notes: list[str] = []
    if os.environ.get("TH_FILTER_FALLBACK"):
        nodes, fb_notes = filter_fx_fallback(nodes)
    nodes, hoist = hoist_branch(tag_dynamic_wet(nodes, ctx))
    fp = fingerprint_for(name)
    # A fingerprint is keyed by preset name, so it must not outlive its effects: a rack with no
    # reverb (or width effect) gets none, whatever was measured for the name.
    inside = branch_nodes(nodes)
    kinds = {kind_of(x) for i, x in enumerate(nodes) if i not in inside}      # an effect in a Split branch works on one band, not the master signal
    stray = sorted({kind_of(nodes[i]) for i in inside if kind_of(nodes[i]) in ("Reverb", "Conv", "HyperD", "Chorus", "Flanger", "Phaser") and enabled(nodes[i]) and not idle_effect(nodes[i])} - kinds)
    # (No rule on the stored Wet here: each effect kind is measured on its own, so one that does nothing measures as doing nothing, and Wet 0 does
    # not mean off for a flanger: Keys - Loop's, at Wet 0, still adds -15 dB of side.)
    if fp:
        fp = {k: v for k, v in fp.items()
              if k != "reverb" or kinds & {"Reverb", "Conv"}
              if k != "wide" or kinds & {"HyperD"}}
    FALLBACK_NOTES.clear()
    P, notes, info = fx_defaults(), list(fb_notes), {}
    if stray:
        notes.append(f"{', '.join(stray)} in a Split branch (one frequency band only) not carried")
    p, n, i = map_eq(nodes, ctx)
    P.update(p); notes += n; info.update(i)
    notes += list(FALLBACK_NOTES)
    p, n = conv_plan(name, nodes, info.get("conv_handled", ()), fp, cli)
    P.update(p); notes += n
    if fp and "reverb" in fp and (name in CONV_PLANS or info.get("conv_handled")):
        # A Conv the engine carries itself (its convolver, or the EQ stand-in) must not be counted again by the reverb stage: the fingerprint's reverb holds its tail unless it was measured
        # on the Reverb nodes alone (fx_fingerprint.py: reverb_noconv). Without that, a rack that also holds a Reverb needs measuring again; a rack with only the Conv has no reverb left.
        fp = dict(fp)
        if "reverb_noconv" in fp:
            fp["reverb"] = fp["reverb_noconv"]
        else:
            fp.pop("reverb")
            if any(kind_of(x) == "Reverb" and enabled(x) for i, x in enumerate(nodes) if i not in inside):
                notes.append("Reverb not carried: the stored fingerprint includes the Conv's tail (measure the fingerprint again)")
    p, n, i = map_delay(nodes, fp)
    P.update(p); notes += n; info.update(i)
    if fp is None and any(kind_of(x) in ("Reverb", "Conv", "HyperD") for i, x in enumerate(nodes) if i not in inside):
        # No fingerprint (a preset Serum was never run on: a user's own): the static laws read the same pots off the node's own settings (calibration/dev/fit_fx_laws.py)
        outer = [x for i, x in enumerate(nodes) if i not in inside]
        p, n = map_reverb_static(outer)
        P.update(p); notes += n
        p, n = map_wide_static(outer)
        P.update(p); notes += n
        conv_moved = any(m.get("dest_type") == "FXConv" and m.get("dest_param") == "kParamWet" and not foldable_source(m, (ctx or {}).get("macros", []))      # an envelope / LFO into its Wet
                         for m in (ctx or {}).get("mods", []))
        left = [x for x in outer if kind_of(x) == "Conv" and enabled(x) and not any(x is nodes[j] for j in info.get("conv_handled", ())) and name not in CONV_PLANS
                and not (float(plain(x).get("kParamWet", WET_DEFAULT["Conv"])) < 1.0 and not conv_moved)]          # a Conv at Wet 0 that nothing moves does nothing: not a gap
        if left and not any(x.startswith("Convolution reverb") for x in notes):
            notes.append("Convolution reverb not carried" + (f" ({'; '.join(info['conv_why'])})" if info.get("conv_why") else ""))
    elif not cli.exists():
        if fp and ("reverb" in fp or "wide" in fp):
            notes.append("Reverb and width not carried: calibration/tablor_cli.exe is not built")
    else:
        p, n, i = map_reverb(fp, _cache, cli)
        P.update(p); notes += n; info.update(i)
        p, n, i = map_wide(fp, _cache, cli)
        P.update(p); notes += n; info.update(i)
        TABLOR_CACHE.write_text(json.dumps(_cache, indent=1), encoding="utf-8")
    hyp = [x for x in nodes if x.get("_hoisted") and kind_of(x) == "HyperD"]
    if hyp and not P.get("fx_wide"):                 # a HyperD in a Split band: the width its settings give, on the band only (split_stages bit 32); the fingerprint holds no branch effects
        p, n = map_wide_static(hyp)
        P.update(p); notes += n
    mp, mn = modfx_params(nodes)
    P.update(mp); notes += mn
    dp, dn = dist_params(nodes)
    P.update(dp); notes += [x for x in dn if x.startswith("Distortion carried")]
    d2p, d2n = dist2_params(nodes)
    P.update(d2p); notes += d2n
    sp, sn = split_pots(nodes, hoist)
    P.update(sp); notes += sn
    if any(not x.startswith("Distortion carried") for x in dn):
        notes.append("Distortion not carried: " + "; ".join(x for x in dn if not x.startswith("Distortion carried")))
    hy, hn = hyperd_params(nodes)
    P.update(hy); notes += hn
    cp, cn = comp_params(nodes, comp_wet_dynamic(nodes, ctx))
    P.update(cp); notes += [x for x in cn if x.startswith("Comp carried")]
    if any(not x.startswith("Comp carried") for x in cn):
        notes.append("Comp not carried: " + "; ".join(x for x in cn if not x.startswith("Comp carried")))
    bal = [1.0, 1.0]
    width, mono, uwhy = utils_stereo(nodes, ctx, bal)
    P["mwidth"] = int(round(min(max(64.0 * width, 0.0), 127.0)))
    if utils_balance_pot(*bal) != 64:
        P["mbal"] = utils_balance_pot(*bal)
        notes.append(f"Utils Balance carried (left {20 * math.log10(max(bal[0], 1e-4)):+.1f} dB, right {20 * math.log10(max(bal[1], 1e-4)):+.1f} dB)")
    P["monohz"] = 0 if mono is None else int(round(min(max(1.0 + 126.0 * math.log(max(mono, 40.0) / 40.0) / math.log(12.5), 1.0), 127.0)))
    if width != 1.0 or mono is not None:
        notes.append(f"Utils carried as master width {width * 100:.0f} %" + (f" and mono below {mono:.0f} Hz" if mono is not None else ""))
    if uwhy:
        notes.append("Utils not carried: " + "; ".join(sorted(set(uwhy))))
    notes += utils_level_why(nodes, ctx)
    if "rack_nodes" in (ctx or {}):
        pumped, _ = util_out_plan(ctx["rack_nodes"], ctx.get("mods", []), ctx.get("macros", []), ctx.get("rack", 0))
        if pumped:           # the stored knob goes to the engine as the base of the gain its routes move (0 is "no routes", so a knob at 0 is stored as 1)
            lo = float(plain(ctx["rack_nodes"][pumped[0]["dest_id"] % 100]).get("kParamLevelOut", UTIL_OUT_UNITY))
            P["util_out"] = max(1, int(round(min(max(lo, 0.0), 1.0) * 127)))
            notes.append(f"Utils Level Out moved by {len(pumped)} envelope/LFO route(s) carried as a gain on the rack's output (stored knob {lo:.2f})")
    carried_utils = (width != 1.0 or mono is not None) and not uwhy
    # A Distortion / Comp / Bode / Filter / Utils / Split node with a stored Wet under 1 % and no envelope / LFO / velocity route to its Wet passes the signal untouched
    # (macro routes are already folded into the Wet above), so it has nothing to carry. Modulation effects are not covered: a flanger at Wet 0 still adds side.
    wet_mod = {m.get("dest_type") for m in (ctx or {}).get("mods", []) if (m.get("dest_param") == "kParamWet" and not foldable_source(m, (ctx or {}).get("macros") or [None])) or m.get("dest_param") == "kParamDimEWet"}
    # A Bode that stores nothing that shifts, delays or blurs (no Shift, Feedback, Blur, DelayTime, OutputMix or width: a stored LevelOut / Range / sync flag only) is a frequency shift of 0 Hz
    # through an empty delay: transparent (calibration/dev/probe_bode_default.py, a Bode with no stored params: band differences +-0.1 dB, the render's own floor). A stored Blur alone, with no
    # Shift, Feedback or DelayTime to smear, is the same (calibration/dev/probe_bode_blur.py / probe_bode_blur2.py: Blur 99 at Wet 100 changes the level by -0.04 dB; the attack and the faint tail after release,
    # -57 dB, are those of any Bode node).
    bode_idle = lambda x: kind_of(x) == "Bode" and set(plain(x)) <= (BODE_IDLE_KEYS | {"kParamBlur"})
    dry = lambda x: ((kind_of(x) in DRY_KINDS and (float(plain(x).get("kParamWet", 100.0)) < 1.0 or bode_idle(x))) or idle_effect(x)) and "FX" + kind_of(x) not in wet_mod
    # A SplitMS whose branches hold nothing but EQs is carried (their bands are the engine's mid / side EQs: map_eq); one with another effect in a branch is not.
    ms_idx = ms_branches(nodes)
    ms_plain = bool(ms_idx) and all(kind_of(nodes[j]) == "EQ" or not enabled(nodes[j]) or dry(nodes[j]) for j in ms_idx) and all(
        kind_of(nodes[j]) not in ("Split", "Split3") or not enabled(nodes[j]) for j in branch_nodes(nodes))
    # A Utils is carried when its width / mono-below / Balance went to the master stage and its HPF / LPF to the EQ (utils_filter_bands); LevelOut is a uniform gain (the loudness fit).
    utils_ok = lambda i, x: i in info.get("filter_fx_handled", ()) and not uwhy
    # A Split / SplitMS whose branches hold nothing that does anything (every module off or dry) is transparent: a frequency split with dry modules in either branch, or with none, is
    # within 0.1 dB of no split (calibration/dev/probe_split_plain.py; probe_splitms.py found the same for the mid / side split).
    def split_clear(i, x):
        pp = plain(x)
        k = sum(int(round(pp.get(f"kParamModuleCount{b}", 0))) for b in (1, 2, 3))
        return all(nodes[j].get("_hoisted") or not enabled(nodes[j]) or dry(nodes[j]) or (kind_of(nodes[j]) == "Delay" and branch_delay_ok(nodes, j, branch_of(nodes)))
                   for j in range(i + 1, min(i + 1 + k, len(nodes))))
    ignored = sorted({kind_of(x) for i, x in enumerate(nodes) if kind_of(x) in ("Distortion", "Comp", "Bode", "Split", "Split3", "SplitMS", "Utils") and enabled(x) and not dry(x)
                      and not (kind_of(x) == "Utils" and utils_ok(i, x)) and not (kind_of(x) == "Distortion" and dp) and not (kind_of(x) == "Comp" and cp)
                      and not (kind_of(x) == "SplitMS" and ms_plain) and not (kind_of(x) in ("Split", "Split3", "SplitMS") and split_clear(i, x))})
    dyn_i = (dynamic_filter(nodes, ctx, folded=True) or {}).get("index")
    if any(kind_of(x) == "Filter" and enabled(x) and not dry(x) and i not in info.get("filter_fx_handled", ()) and i != dyn_i for i, x in enumerate(nodes)):
        ignored = sorted(set(ignored) | {"Filter"})
    if ignored:
        notes.append("not carried: " + ", ".join(ignored))
    if not any(P.get(f"eq{t}{n}_type", 0) for t in "ms" for n in range(1, EQ_SLOTS + 1)):
        for t in "ms":                               # no SplitMS branch EQ: leave the keys out, so a preset without one is saved as it was
            for n in range(1, EQ_SLOTS + 1):
                for f in ("type", "freq", "gain", "q"):
                    P.pop(f"eq{t}{n}_{f}", None)
    return P, notes, info


# ------------------------------------------------------------------------------ remembered fits
# The band fits (a Filter FX's curve, an EQ reduced to four bands) are pure: the same target gives the same bands, and they take most of the time a preset needs to map
# (about 4 s of a preset's 4 s in a census). They are remembered on disk (calibration/fit_memo.pkl, not committed), keyed by their inputs and by the source of the
# functions that make them, so a changed fit is computed afresh and nothing else is. A second census, or a re-import, finds nearly all of them already done.
import hashlib
import inspect
import pickle

FIT_MEMO_PATH = ROOT / "calibration/fit_memo.pkl"
_FIT_MEMO: dict | None = None
_FIT_MEMO_DIRTY = False


def _fit_memo() -> dict:
    global _FIT_MEMO
    if _FIT_MEMO is None:
        try:
            _FIT_MEMO = pickle.loads(FIT_MEMO_PATH.read_bytes()) if FIT_MEMO_PATH.exists() else {}
        except Exception:
            _FIT_MEMO = {}
    return _FIT_MEMO


def save_fit_memo() -> None:
    """Write the remembered fits if any are new (a script that ends with os._exit calls this itself)."""
    global _FIT_MEMO_DIRTY
    if _FIT_MEMO_DIRTY and _FIT_MEMO is not None:
        tmp = FIT_MEMO_PATH.with_suffix(".tmp")
        tmp.write_bytes(pickle.dumps(_FIT_MEMO, protocol=4))
        tmp.replace(FIT_MEMO_PATH)
        _FIT_MEMO_DIRTY = False


def disk_memo(fn, *deps):
    """fn with its results remembered across runs. The key holds the source of fn and of the functions it calls (deps) and the frequency grid."""
    code = hashlib.sha1(("".join(inspect.getsource(f) for f in (fn,) + deps) + hashlib.sha1(FGRID.tobytes()).hexdigest()).encode()).hexdigest()[:16]

    def wrapper(*a, **k):
        global _FIT_MEMO_DIRTY
        key = code + hashlib.sha1(pickle.dumps((a, sorted(k.items())), protocol=4)).hexdigest()
        memo = _fit_memo()
        hit = memo.get(key)
        if hit is None:
            hit = memo[key] = pickle.dumps(fn(*a, **k), protocol=4)
            _FIT_MEMO_DIRTY = True
        return pickle.loads(hit)
    wrapper.__name__ = fn.__name__
    wrapper.__doc__ = fn.__doc__
    return wrapper


fit_filter_curve = disk_memo(fit_filter_curve, fit_one, biquad_db_rows, refine_bands, biquad_db, curve)
_reduce_bands = disk_memo(_reduce_bands, fit_one, biquad_db_rows, curve, biquad_db)
