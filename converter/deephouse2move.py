#!/usr/bin/env python3
"""Serum 2 pack -> Tablor presets for Ableton Move (Schwung).

    pip install serum2-preset-loader
    python converter/deephouse2move.py "Loopsy - DEEP HOUSE.SerumPack" -o out \
        [--serum-tables "<your Serum 2 Presets>/Tables"] [--wt-subdir "Deep House"]

Stages
  1. extract  unzip the .SerumPack (or read a folder of .SerumPreset files),
              decode each preset, copy every packaged wavetable (.wav).
  2. wrap     read each preset into the physical units stage 3 works in (Hz, seconds,
              semitones, percent): the "serum2move" block of `wrap_preset`.
  3. tablor   map each preset to Tablor's 71 controls, write
              out/move/data/UserData/schwung/presets/tinyhouse/<name>.json and the
              wavetables to out/move/data/UserData/UserLibrary/Wavetables/.
              Copy out/move/data/UserData/ onto the Move. A fidelity report
              (report.md / report.json) lists everything Tablor cannot do.

Decoding uses the real `serum2-preset-loader`, whose measured unit curves are reused below.

These presets target the patched Tablor 1.5.0-dh (branch deephouse-engine of
schwung-tablor): three oscillators, unison to 16, hard sync, tune to +/-48, filter
drive. Stock 1.3.3 ignores the keys it does not know and caps unison at 4, so they
would load but thin out.

Tablor facts (keys, ranges, curves, TBLR2 blob, preset path) come from
schwung-tablor (CONTROLS.md, param_map.h, voice.h, tablor_plugin.cpp). Serum unit
curves were measured by serum2-preset-loader on
Serum 2.1.5; this pack is 2.0.24, so treat absolute values as close, not exact.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import zipfile
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parent                       # the repository (the converter lives in converter/); the browser bundle has calibration/ beside the modules
if not (REPO / "calibration").is_dir(): REPO = REPO.parent

import fxmap
import sample_export as SE

try:
    from serum2_preset_loader.codec import decode_preset_file
    from serum2_preset_loader.params import PARAMS
except ImportError:
    sys.exit("Missing dependency: pip install serum2-preset-loader")

MOVE_WT_ROOT = "/data/UserData/UserLibrary/Wavetables"
MOVE_SAMPLE_ROOT = "/data/UserData/UserLibrary/Samples"
MOVE_PRESET_DIR = "UserData/schwung/presets/tinyhouse"

# ---------------------------------------------------------------------------
# Serum 2 curves (from serum2-preset-loader.params) and defaults
# ---------------------------------------------------------------------------
CUTOFF_NOTES = 12 * math.log2(2697.0)        # knob span in semitones (~136.7)
FILTER_WIDTH = 12 * math.log2(20000 / 440) + 69   # Tablor's filterWidth (~135.3)


def serum_cutoff_hz(norm: float) -> float:
    return 8.18 * 2697.0 ** norm


DEFAULTS = {
    "detune": PARAMS["osc_a_detune"].default_stored,     # absent => 0.25
    "reso": PARAMS["filter1_reso"].default_stored,       # absent => 10.0
    "cutoff": PARAMS["filter1_cutoff"].default_stored,   # absent => 0.5
    "env": [{k: PARAMS[f"env{n}_{k}"].default_stored
             for k in ("attack", "decay", "sustain", "release")} for n in (1, 2, 3, 4)],
    "osc_level": 0.75,    # assumption: not in the loader's table
}


def _pp(node) -> dict:
    p = node.get("plainParams") if isinstance(node, dict) else None
    return p if isinstance(p, dict) else {}


def _clamp(x, lo, hi):
    return max(lo, min(hi, x))


def ascii_name(s: str) -> str:
    s = s.replace("\u2019", "'").replace("\u2018", "'")
    s = s.encode("ascii", "replace").decode().replace("?", "")
    s = re.sub(r'[\\/:*?"<>|;=\r\n]', " ", s)
    return re.sub(r"\s+", " ", s).strip(" .") or "Untitled"


# ---------------------------------------------------------------------------
# Stage 1: extract + decode
# ---------------------------------------------------------------------------
def extract(src: Path, out: Path) -> tuple[list[Path], dict[str, Path]]:
    if src.is_file():
        raw = out / "_extracted"
        raw.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(src) as z:
            z.extractall(raw)             # zipfile strips absolute/.. members
        root = raw
    else:
        root = src
    presets = sorted(root.rglob("*.SerumPreset"))
    tables: dict[str, Path] = {}
    for wav in sorted(root.rglob("*.wav")):
        tables[wav.name.lower()] = wav
    return presets, tables


def _noise_click(node: dict) -> bool:
    n = node.get("NoiseOsc3", {})
    return bool(_pp(n).get("kParamOneShot", 0)) and 0 < (n.get("numFrames") or 10 ** 9) < 11025


def route_curve(slot: dict):
    """A route's own curve (kParamMainCurveData on, the points in flex[0]) as 33 samples of the value it maps the source to, or None for a straight route."""
    flex = slot.get("flex") or []
    cv = flex[0] if flex and isinstance(flex[0], dict) else {}
    if _pp(slot).get("kParamMainCurveData", 0.0) < 0.5 or not cv.get("xVals") or len(cv["xVals"]) != len(cv.get("yVals") or []):
        return None
    return [curve_value(cv["xVals"], cv["yVals"], cv.get("curveVals") or [], k / 32.0) for k in range(33)]


def aux_curve(slot: dict):
    """A route's aux curve (kParamAuxCurveData on, the points in flex[1]) as 33 samples of the scale it gives the depth for an aux value x = k / 32, or None for a straight route.
    Measured (calibration/dev/probe_aux_curve.py): the depth is amount x curve(x), the curve read as 1 - y like every Serum curve, and it REPLACES the straight x: a macro at 0 / .25 / .5 / .75 / 1
    on a curve (0.8 -> 0.2) gave 0.20 / .35 / .50 / .66 / .79, velocity and note number (x = value / 127) on (0.43 -> 0) gave 0.64 / .77 / .90 / 1.0 at 20 / 60 / 100 / 127, and a random aux
    (21, 22: uniform 0..1 per note) on (0.274 -> 0.166) gave 0.73..0.81, mean 0.78."""
    flex = slot.get("flex") or []
    cv = flex[1] if len(flex) > 1 and isinstance(flex[1], dict) else {}
    if _pp(slot).get("kParamAuxCurveData", 0.0) < 0.5 or not cv.get("xVals") or len(cv["xVals"]) != len(cv.get("yVals") or []):
        return None
    return [curve_value(cv["xVals"], cv["yVals"], cv.get("curveVals") or [], k / 32.0) for k in range(33)]


def aux_scale(aux: int, curve, macros: list, inverted: bool = False) -> float:
    """The factor a route's aux source gives its depth in a static preset: the aux's value x (a macro at its saved value, velocity VELOCITY_NOMINAL / 127, note 60 / 127, a random aux or an
    envelope / LFO gate at its mean) through the route's aux curve when it has one (probe_aux_curve.py), else x itself."""
    if 25 <= aux <= 32:
        x = macros[aux - 25] / 100.0
    elif aux == 1:
        x = macros[8] / 100.0 if len(macros) > 8 else 0.0         # the mod wheel at its saved position
    elif aux == 16:
        x = VELOCITY_NOMINAL / 127.0
    elif aux == 17:
        x = 60 / 127.0
    else:
        x = None                                         # random per note (21, 22) or an envelope / LFO gate: the mean over x
    # kParamAuxInverted: the aux works as 1 - its value (calibration/dev/probe_aux_inverted.py: macro 0 / .5 / 1 gave -29 / -41 / silent dB, the plain route the reverse). With an aux curve
    # as well the curve comes first and the inversion after it, scale = 1 - curve(x) (BA - Analog Classics 3: macro 0 / 50 / 100 on a curve 0 -> 0.72 inverted gave the full depth /
    # 0.64 / 0.28, matched against plain routes of those depths; inverting x first gave 0.72 / 0.36 / 0 and held its filter route 14 dB too shut).
    if curve is None:
        scale = 0.5 if x is None else x
    elif x is None:
        scale = (sum(curve) - 0.5 * (curve[0] + curve[-1])) / (len(curve) - 1)
    else:
        pos = _clamp(x, 0.0, 1.0) * 32.0
        i = min(int(pos), 31)
        scale = curve[i] + (curve[i + 1] - curve[i]) * (pos - i)
    return 1.0 - scale if inverted else scale


def clip_from_tree(tree: dict):
    """The note pattern Serum's Clip Player plays when a key goes down, as the engine's "clip" value ("len[:m]|tick,dur,note,vel|...", ticks of 1/96 beat), or
    None: the player is off, or no clip spans the keyboard (measured: only a clip set to "span keyboard", kParamSpanKeyboardClip = its index, plays on every key;
    the others sit on their own trigger keys)."""
    cp = _pp(tree.get("ClipPlayer0", {}))
    if not cp.get("kParamEnabled", 0):
        return None
    if "kParamSpanKeyboardClip" not in cp:
        return active_clips(tree)
    node = tree.get(f"MidiClip{int(cp['kParamSpanKeyboardClip'])}", {})
    if not (isinstance(node.get("clip"), dict) and node["clip"].get("notes")):
        return None
    nodes = [node]
    c = nodes[0]["clip"]
    notes = c["notes"]
    if len(notes) > 128:                      # a recorded performance, longer than the engine's pattern holds: carried whole or not at all
        return None
    end = max(n["timeStamp"] + n["length"] for n in notes)
    region = c.get("regionEndBeats")
    length = float(region) if region else max(math.ceil(end - 1e-6), 1)
    mono = _pp(nodes[0]).get("kParamSpanKeyboardMode") == "Mono"          # the clip's own setting: one pattern at a time, from the last key held
    out = [str(int(round(length * 96))) + (":m" if mono else "")]
    for n in sorted(notes, key=lambda n: (n["timeStamp"], n["noteNum"])):
        out.append("%d,%d,%d,%d" % (round(n["timeStamp"] * 96), max(1, round(n["length"] * 96)), n["noteNum"], max(1, round((n.get("attributes") or [0.787])[0] * 127))))
    return "|".join(out)


def active_clips(tree: dict):
    """The Clip Player's active clips (ClipPlayer0 "activeClips") when none spans the keyboard, as one fixed engine clip ("len:f|..."), or None. Measured in Serum
    (KIT - Machine Basic Kit, BA - 303 Dirty Macros, LOOP - Ancient Breakdown): any key starts them, the notes play as written (keys 48 and 60 give the same
    pattern), a chord plays them once, the held key itself does not sound, and several active clips play together, each looping over its own length. Merged
    over the common loop length; None if that needs more notes than the engine's pattern holds (the keys then play as usual)."""
    ids = (tree.get("ClipPlayer0") or {}).get("activeClips") or []
    if any(_pp(tree.get(f"Oscillator{i}", {})).get("kParamSlicingEnabled", "Off") != "Off" for i in range(3)):
        return None                           # the clip's notes pick slices of a sliced sample, which the engine does not have: each would restart the whole sample
                                              # (LOOP - Auto Scratch: 5.9 dB with the key playing as usual, 18.9 with the clip)
    clips = []
    for i in ids:
        c = (tree.get(f"MidiClip{int(i)}") or {}).get("clip")
        if isinstance(c, dict) and c.get("notes"):
            end = max(n["timeStamp"] + n["length"] for n in c["notes"])
            region = c.get("regionEndBeats")
            clips.append((max(1, round((float(region) if region else max(math.ceil(end - 1e-6), 1)) * 96)), c["notes"]))
    if not clips:
        return None
    total = 1
    for ln, _ in clips:
        total = total * ln // math.gcd(total, ln)
    notes = []
    for ln, ns in clips:
        for k in range(total // ln):
            for n in ns:
                if n["timeStamp"] * 96 < ln:
                    notes.append((k * ln + round(n["timeStamp"] * 96), max(1, round(n["length"] * 96)), int(n["noteNum"]), max(1, round((n.get("attributes") or [0.787])[0] * 127))))
    if not notes or len(notes) > 128:
        return None
    return "|".join([f"{total}:f"] + ["%d,%d,%d,%d" % n for n in sorted(notes)])

# Serum's arpeggiator step by its Rate value (swept in steps of 0.005 with a sine patch, 2026-11-09): the value is quantised into bands 0.115 wide, each half the length
# of the one below, with 1/16 at 0.4425..0.5575 (1/16 when unset). A Pattern clip has its own, narrower bands (0.07 wide) and its 1/16 cells are stretched to the step.
ARP_UP_EDGES = [(0.0, 4.0), (0.0975, 2.0), (0.2125, 1.0), (0.3275, 0.5), (0.4425, 0.25), (0.5575, 0.125), (0.6725, 0.0625), (0.7875, 0.03125), (0.9025, 0.015625)]
ARP_PATTERN_EDGES = [(0.0, 4.0), (0.275, 2.0), (0.35, 1.0), (0.42, 0.5), (0.49, 0.25), (0.56, 0.125), (0.635, 0.0625), (0.705, 0.03125), (0.775, 0.015625)]
ARP_TRANSPOSE_SHAPES = {"Up": 0, "Down": 1, "UpDown": 2, "DownUp": 3}
ARP_SHAPES = {"Up": 0, "Down": 1, "UpDown": 2, "Played": 3, "Pattern": 4, "RandOnce": 5, "RandDrift": 5, "RandNoDup": 6}


def arp_from_tree(tree: dict):
    """Serum's arpeggiator as the engine's "arp" value ("shape,step,gate,trRange,trShift,transpose,wrapRange,wrapSemis,zoneMin,zoneMax,len|tick,dur,idx,vel|...",
    ticks of 1/96 beat), or None: it is off, or it asks for something the engine does not play."""
    a = _pp(tree.get("Arp0", {}))
    if not a.get("kParamEnabled", 0):
        return None
    node = tree.get(f"ArpClip{int(a.get('kParamActiveClipID', 0))}", {})
    p = _pp(node)
    shape = p.get("kParamShape", "Up")
    if shape not in ARP_SHAPES:
        return None
    sh = ARP_SHAPES[shape]
    rate = p.get("kParamRate")
    if "kParamBeatSync" in p and not p["kParamBeatSync"]:
        # a free-running rate (Beat Sync off), measured: 1 Hz at 0, 1.5 at 0.1, 3.1 at 0.25, 7.4 at 0.4, 10 at 0.5, 17 at 0.6, 40 at 0.75, 100 at 0.9 (log10 Hz ~ 1.72 r + 0.56 r^2);
        # the engine's clock is the beat, so it is held at 120 BPM
        r = rate or 0.0
        beats = 2.0 / (10.0 ** (1.722 * r + 0.5556 * r * r))
    elif rate is None:
        beats = 0.25
    elif sh == 4:
        beats = [b for e, b in ARP_PATTERN_EDGES if rate >= e][-1]
    else:
        beats = [b for e, b in ARP_UP_EDGES if rate >= e][-1]
    # Dotted / Triplets move the bands (measured with Dotted on, Up: ..0.445 3/4 of 1/8, 0.445..0.485 1/16, 0.485..0.555 3/4 of 1/16, 0.555.. 1/32): they are not applied; the three
    # presets that set Dotted (Fifth DMension 0.4595, Harmonic Twist and 303 Die Treppe 0.4912) land on the plain 1/16 grid in Serum.
    gate = int(round(p.get("kParamGate", 100.0)))
    head = [sh, int(round(beats * 96)), gate, int(p.get("kParamTransposeRange", 0)), int(round(p.get("kParamTransposeShift", 0.0))), int(round(p.get("kParamTranspose", 0.0))),
            int(p.get("kParamWrapRange", 0)), int(round(p.get("kParamWrapTranspose", 12.0))), int(a.get("kParamKeyZoneMin", 0)), int(a.get("kParamKeyZoneMax", 127)), 0]
    if head[3] and head[4] and sh == 0:
        head[0] += 8 * ARP_TRANSPOSE_SHAPES.get(p.get("kParamTransposeShape", "Up"), 0)          # the order of the transposed passes (probed): only with the Up note order, the other combinations play as Up
    if not head[4]:
        head[3] = 0                               # the repeats of the held keys are shifted by the Transpose Shift (default 0): without a shift they are the same notes (measured: no repeat is heard)
    if sh == 4:
        c = node.get("clip") if isinstance(node, dict) else None
        notes = c.get("notes") if isinstance(c, dict) else None
        if not notes or len(notes) > 128:
            return None
        head[3] = head[4] = 0
        scale = beats / 0.25
        region = c.get("regionEndBeats")
        head[10] = int(round((float(region) if region else 4.0) * 96 * scale))
        parts = [",".join(str(v) for v in head)]
        for n in sorted(notes, key=lambda n: (n["timeStamp"], n["noteNum"])):
            parts.append("%d,%d,%d,%d" % (round(n["timeStamp"] * 96 * scale), max(1, round(n["length"] * 96 * scale)), n["noteNum"],
                                          max(1, round((n.get("attributes") or [0.787])[0] * 127))))
        return "|".join(parts)
    return ",".join(str(v) for v in head)


def ratio_semitones(p: dict) -> float:
    """An oscillator in Serum 2's Ratio pitch mode plays the note times its Ratio: Ratio r >= 1 multiplies by r, under 1 by 2^(r - 1), held at a quarter
    (r <= -1); an unwritten Ratio is 1. Octave, Coarse (Pitch) and Fine do nothing in this mode. Measured on a saw at notes 48 and 60 (r = -4 .. 24), the same with the
    RM-from-Sub and Sync warps on. Hz Offset acts only in this mode and adds Hz after the Ratio: the oscillator plays f x mult + offset (calibration/dev/probe_hz_offset.py:
    track on, offset 50: 115.41 Hz at note 36, 311.63 at 60; ratio 2, -26.3 Hz played 235.3 Hz at note 48). With Pitch Track off f is MIDI note 0 (8.18 Hz) at every key, the Ratio
    still multiplies it and the offset still adds (ratio -1, offset 50: 52.04 Hz; ratio 4: 82.70; ratio 1, offset 100: 108.18), so a fixed oscillator's pitch is exact as
    semitones over note 0, the engine's fixed pitch (DR - Kick Synth 2's body: 50 Hz offset, ratio -1, played at 8.18 Hz before). With Pitch Track on an offset in Hz is a
    different interval at every note and is not carried."""
    r = float(p.get("kParamPitchRatio", 1.0))
    mult = r if r >= 1.0 else 2.0 ** (max(r, -1.0) - 1.0)
    if float(p.get("kParamPitchTrack", 1.0)) == 0.0:
        f = NOTE0_HZ * mult + float(p.get("kParamHzOffset", 0.0))
        return 12.0 * math.log2(max(f, 0.1) / NOTE0_HZ)
    return 12.0 * math.log2(mult)


NOTE0_HZ = 440.0 * 2.0 ** (-69 / 12.0)      # MIDI note 0, where Serum's and the engine's fixed-pitch oscillators sit


def harmonics_semitones(p: dict) -> float:
    """An oscillator in Serum 2's Harmonics pitch mode plays the note times the harmonic 1 + 4 x Pitch (the Pitch knob value as stored: 0.25 -> 2nd, 1 -> 5th,
    2 -> 9th, 8 -> 33rd, held at the 48th), a negative Pitch the matching subharmonic (-1 -> a fifth of the note). The whole waveform moves, its own harmonics
    keep their ratios. Octave, Fine and a legacy Coarse (kParamCoarsePit, in semitones) act as in the normal mode. Measured on a saw at notes 36 and 48,
    Pitch -8 .. 30 (calibration probe, 2026-11-22)."""
    h = float(p.get("kParamPitch", 0.0))
    n = min(1.0 + 4.0 * abs(h), 48.0)
    return (12.0 if h >= 0 else -12.0) * math.log2(n) + float(p.get("kParamCoarsePit", 0.0))


def physical(tree: dict, header: dict) -> dict:
    """Decode a Serum tree into plain physical units."""
    g = _pp(tree.get("Global0", {}))
    oscs = []
    for i in range(3):
        node = tree.get(f"Oscillator{i}", {})
        p = _pp(node)
        wt = tree.get(f"Oscillator{i}", {}).get(f"WTOsc{i}", {})
        wtp = _pp(wt)
        kind = p.get("kParamType", "kOsc_WT")
        oscs.append({
            "id": i,
            "enabled": bool(p.get("kParamEnable", 1.0 if i == 0 else 0.0)),
            "kind": kind,
            "sample": SE.sample_osc(tree, i) or SE.granular_osc(tree, i),      # a Sample / Multisample oscillator's file and settings, or a Granular one's file (sample_export.py)
            "gran": ({"osc": p, "gran": _pp(tree.get(f"Oscillator{i}", {}).get(f"GranularOsc{i}", {})), "node": {k: v for k, v in tree.get(f"Oscillator{i}", {}).get(f"GranularOsc{i}", {}).items() if k in ("gain", "trimHead", "edgeFadeMs", "baseDetune")}}
                     if kind == "kOsc_Granular" else None),          # the grain settings, read by granular_pots
            "level": p.get("kParamVolume", DEFAULTS["osc_level"]),
            "ratio": p.get("kParamPitchMode") == "Ratio",           # Serum 2's Ratio pitch mode: the Ratio sets the pitch, the Octave / Pitch / Fine knobs are ignored (ratio_semitones)
            "octave": 0.0 if p.get("kParamPitchMode") == "Ratio" else p.get("kParamOctave", 0.0),
            "harm": p.get("kParamPitchMode") == "Harmonics",        # Harmonics pitch mode: the Pitch knob picks a harmonic (harmonics_semitones)
            "semitone": (ratio_semitones(p) if p.get("kParamPitchMode") == "Ratio" else harmonics_semitones(p) if p.get("kParamPitchMode") == "Harmonics"
                         else float(p.get("kParamPitch", 0.0)) + float(p.get("kParamCoarsePit", 0.0))),      # Pitch and the legacy Coarse ADD (calibration/dev/probe_coarse_pitch.py: -7 and +12 play +5)
            "fine_cents": 0.0 if p.get("kParamPitchMode") == "Ratio" else p.get("kParamFine", 0.0),
            "pan": p.get("kParamPan", 0.0),
            "track": p.get("kParamPitchTrack", 1.0),
            "unison": int(p.get("kParamUnison", 1)),
            "detune": p.get("kParamDetune", DEFAULTS["detune"]),
            "detune_wid": p.get("kParamDetuneWid"),      # how far the stack spreads, not stereo
            "uni_range": float(p.get("kParamUnisonRange", 2.0)),      # semitones: the detune spread scales with Range / 2 (calibration/dev/probe_unison_range.py: default 2; 1 halves it, 12 is 6x)
            "stereo_pct": p.get("kParamUnisonStereo"),
            "table": wt.get("relativePathToWT"),
            "embedded": wt.get("embeddedWTData") or None,        # a table stored in the preset itself: the only copy when it was edited in Serum, the fallback when the file named in table is not on this machine
            "table_pos": wtp.get("kParamTablePos", 1.0),            # 1..256
            "init_phase": float(wtp.get("kParamInitialPhase", 180.0)),   # degrees, Serum's default 180 (calibration/dev/probe_osc_phase.py)
            "rand_phase": float(wtp.get("kParamRandomPhase", 100.0)),    # percent of a cycle, ONE draw per voice shared by every oscillator
            "xfade": float(wtp.get("kParamXfadeMode", 0.0)),        # 1 / 2: frames sit 256 / N apart (table_pos_norm)
            "frames": (int(wt.get("numFrames", 0)) // 2048) if int(wt.get("numFrames", 0) or 0) % 2048 == 0 else 0,
            "warp": [{"mode": wtp.get(m), "amount": wtp.get(a, 0.0), "slot": si}
                     for si, (m, a) in enumerate((("kParamWarpMenu", "kParamWarp"),
                                                  ("kParamWarpMenu2", "kParamWarp2"))) if wtp.get(m)],
        })
    sub_node = tree.get("Oscillator4", {})
    noise_node = tree.get("Oscillator3", {})
    flt = _pp(tree.get("VoiceFilter0", {}))
    envs = []
    for n in range(4):
        p = _pp(tree.get(f"Env{n}", {}))
        d = DEFAULTS["env"][n]
        envs.append({k: p.get(f"kParam{k.capitalize()}", d[k])
                     for k in ("attack", "decay", "sustain", "release")}
                    | {f"curve{c}": p.get(f"kParamCurve{c}") for c in (1, 2, 3)} | {"hold": float(p.get("kParamHold", 0.0))})
    mods = []
    for i in range(64):
        s = tree.get(f"ModSlot{i}", {})
        if "source" in s and s.get("destModuleTypeString"):
            mods.append({"source": s["source"][0], "aux": s["source"][1] if len(s["source"]) > 1 else 0, "dest_type": s["destModuleTypeString"],
                         "dest_id": s.get("destModuleID"), "dest_param": s.get("destModuleParamName"),
                         # kParamOut, when saved, is the route's output scale in percent (default 100): depth = amount x Out / 100 on every destination
                         # (calibration/dev/probe_route_out.py: coarse pitch swing 11 st at 10 % with no Out, 0.1 st at Out 1, 2.1 st at Out 20; a filter route's
                         # centroid swing 63 / 30 / 6 Hz at Out none / 50 / 10). Lead - Let It Go's sine into pitch at Out 0.86 does nothing in Serum. Not for a velocity or note-number aux (16, 17): Lead - Can't Find You's
                         # Out 38-46 routes render the same in Serum with or without it, and the scale made the engine's match worse).
                         "amount_pct": _pp(s).get("kParamAmount", 0.0) * (1.0 if (s["source"][1:] or [0])[0] in (16, 17) else _pp(s).get("kParamOut", 100.0) / 100.0),
                         "bipolar": bool(_pp(s).get("kParamBipolar", 0.0)),
                         "curve": route_curve(s), "aux_curve": aux_curve(s), "curve_in": float(_pp(s).get("kParamCurveIn", 0.0)),
                         "aux_inverted": bool(_pp(s).get("kParamAuxInverted", 0.0))})
    macros = [_pp(tree.get(f"Macro{i}", {})).get("kParamValue", 0.0) for i in range(8)]
    # The mod wheel is stored in the preset (Global0 kParamModWheel, percent) and Serum plays the preset with it where it was saved (calibration scratch: BA - Donk's wheel at 97 % drives
    # Macro 7 by +100 %, and that macro drives the amp envelope's Sustain; with the route dropped Serum's note died away, with it the note held). It rides at macros[8] so every consumer of
    # `macros` sees it as the source 1. A route from the wheel into a macro moves that macro (unipolar by amount x wheel, bipolar by amount x (wheel - 0.5), in macro percent).
    wheel = _clamp(float(_pp(tree.get("Global0", {})).get("kParamModWheel", 0.0)) / 100.0, 0.0, 1.0)
    for m in mods:
        if m["source"] == 1 and not m["aux"] and m["dest_type"] == "Macro" and isinstance(m["dest_id"], int) and 0 <= m["dest_id"] < 8:
            macros[m["dest_id"]] = _clamp(macros[m["dest_id"]] + m["amount_pct"] * ((wheel - 0.5) if m["bipolar"] else wheel), 0.0, 100.0)
    macros.append(wheel * 100.0)
    # A route's second source (source = [main, aux]) scales its depth by the aux's value x: a macro at its saved value (a route gated by a macro at 0 does nothing: Pad - MIND's filter
    # envelope, which left its filter closed in Serum while the engine opened it), velocity (x = velocity / 127) and note number (x = note / 127) at their nominal values
    # (calibration/dev/probe_aux_source.py), a random aux (21, 22: uniform per note) at its mean, and when the slot has an aux curve (kParamAuxCurveData) the curve's value in place
    # of x (calibration/dev/probe_aux_curve.py; it explains Lead - Tonic Walter's route, which at velocity 100 is almost the unscaled one: a plain 100/127 made it 25 dB too dark, and the
    # old fix left every velocity / note aux at full depth). 1 (the mod wheel), 18, 19 and 24 are closed at rest (the route is off), 20 and 23 constant (left).
    for m in mods:
        aux = m.get("aux") or 0
        if aux in (18, 19, 24):
            # the sources closed at rest (probe_aux_source.py): the route does nothing in a static preset. An inverted aux works as 1 - its value (kParamAuxInverted), so a closed source
            # leaves an inverted route at its full depth (SY - Env LPF Seq, SY - Heavy Motion Synth: two LFO routes into the cutoff, aux 18 inverted, were being dropped).
            if not m.get("aux_inverted", False):
                m["amount_pct"] = 0.0
        elif 25 <= aux <= 32 or aux in (1, 16, 17, 21, 22) or 2 <= aux <= 15:
            # a macro at its saved value, velocity / note at their nominal values, a random aux or an envelope / LFO gate at its mean (two vibrato routes: Keys - Billboard's
            # random-gated vibrato was carried at full depth), each through the route's aux curve when it has one (aux_scale)
            m["amount_pct"] *= aux_scale(aux, m.get("aux_curve"), macros, m.get("aux_inverted", False))
    # An envelope's Sustain is a plain 0..1 knob, so a macro, velocity or note route into it is folded in at the saved macro value or the nominal velocity / note
    # (Bass - Let It Go: velocity into the filter envelope's sustain, +73 %, which at velocity 100 holds the filter at 0.57 where the preset's own value is 0).
    # Attack, Decay and Release are stored in seconds but a route moves them in the knob's own domain, norm = (seconds / 32) ** 0.2 (the loader's time law): measured in
    # calibration/dev/probe_env_route.py (a 0.3 s decay with a macro at 100 % routed at +10 / +20 / -20 %: 0.9 / 2.4 / 0.009 s, the norm 0.395 + amount). 49 of the 91 factory presets
    # in the trial set route something into an envelope time; before this they were left as stored.
    for m in mods:
        if m["dest_type"] == "Env" and isinstance(m["dest_id"], int) and 0 <= m["dest_id"] < len(envs) and m["dest_param"] in ("kParamSustain", "kParamAttack", "kParamDecay", "kParamRelease"):
            src = m["source"]
            x = fxmap.macro_value(m, macros) if (25 <= src <= 32 or src in (1, 16, 17)) else None      # through the route's curve (velocity and note too)
            if x is not None:
                d = m["amount_pct"] / 100.0 * ((x - 0.5) if m["bipolar"] else x)
                key = m["dest_param"][6:].lower()
                if key == "sustain":
                    envs[m["dest_id"]][key] = min(max(envs[m["dest_id"]][key] + d, 0.0), 1.0)
                else:
                    norm = min(max((max(envs[m["dest_id"]][key], 0.0) / 32.0) ** 0.2 + d, 0.0), 1.0)
                    envs[m["dest_id"]][key] = 32.0 * norm ** 5
    # A macro, velocity, note or mod-wheel route into an oscillator's pitch or warp knobs is folded in at the saved macro position / nominal velocity and note (before this the knobs
    # kept their stored values: 31 of the 40 factory presets the sound gate dropped for their tone had such a route, DR - Kick Minimal's PITCH macro sat an octave off). Laws measured on
    # Serum with a macro at 50 / 100 % (calibration/dev/probe_macro_osc.py): a route adds depth x source to a Warp knob (0..1, clamped); coarse pitch 128 semitones per unit (bipolar
    # after the source minus a half, as everywhere), the Pitch knob 25 semitones per unit in whole semitones, the Octave knob 10 octaves per unit in whole octaves, Fine 2 semitones per
    # unit, the knob stopping at +-1 semitone.
    for m in mods:
        oid, src = m.get("dest_id"), m["source"]
        if m["dest_type"] not in ("Oscillator", "WTOsc") or not isinstance(oid, int) or not 0 <= oid < len(oscs) or not isinstance(src, int):
            continue
        if not (25 <= src <= 32 or src in (1, 16, 17)):
            continue
        x = fxmap.macro_value(m, macros)
        eff = m["amount_pct"] / 100.0 * ((x - 0.5) if m["bipolar"] else x)
        o, par = oscs[oid], m["dest_param"]
        if o.get("ratio") and par in ("kParamCoarsePit", "kParamPitch", "kParamOctave", "kParamFine"):
            continue                                  # the knobs a Ratio-mode oscillator ignores
        if o.get("harm") and par == "kParamPitch":
            continue                                  # picks a harmonic in Harmonics mode, not semitones (not measured under modulation)
        if m["dest_type"] == "WTOsc" and par in ("kParamWarp", "kParamWarp2"):
            for w in o["warp"]:
                if w.get("slot") == (1 if par == "kParamWarp2" else 0):
                    w["amount"] = _clamp(w["amount"] + eff, 0.0, 1.0)
        elif m["dest_type"] == "Oscillator" and par == "kParamCoarsePit":
            o["semitone"] += 128.0 * eff
        elif m["dest_type"] == "Oscillator" and par == "kParamPitch":
            o["semitone"] += round(25.0 * eff)
        elif m["dest_type"] == "Oscillator" and par == "kParamOctave":
            o["octave"] += round(10.0 * eff)
        elif m["dest_type"] == "Oscillator" and par == "kParamFine":
            o["fine_cents"] = _clamp(o["fine_cents"] + 200.0 * eff, -100.0, 100.0)
    lfos = []
    for i in range(10):
        node = tree.get(f"LFO{i}", {}) or {}
        pp, cv = _pp(node), (node.get("curveData") or {})
        lfos.append({"rate": pp.get("kParamRate"), "sync": pp.get("kParamBeatSync"), "triplets": pp.get("kParamTriplets"), "dotted": pp.get("kParamDotted"), "rise": pp.get("kParamRise"), "smooth": pp.get("kParamSmooth"), "mode": pp.get("kParamDefaultMode"), "env": pp.get("kParamMode") == "Envelope", "type": pp.get("kParamType"),
                     "x": cv.get("xVals"), "y": cv.get("yVals"), "c": cv.get("curveVals"), "name": node.get("curveDisplayName")})
    # A macro, velocity, note or mod-wheel route into an LFO's Rate is folded in at the saved macro position / nominal velocity and note. The stored Rate is the knob's value in Hz,
    # 100 x knob ** 4, and a route adds depth x source to the knob (calibration/dev/probe_lfo_rate_route.py: from Rate 0 a route of 30 / 50 / 70 / 100 % ran the LFO at 0.81 / 6.24 /
    # 23.96 / 99.8 Hz; Rate 2 + 25 % at 15.3 Hz, 0.5 - 10 % at 0.17). A synced LFO reads the same knob through its note bands (Rate 2 synced + 25 %: 4.0 Hz at 120 BPM, the 15.4 band).
    # A Rate left unwritten (the default knob) is left as it is.
    for m in mods:
        lid, src = m.get("dest_id"), m["source"]
        if m["dest_type"] != "LFO" or m["dest_param"] != "kParamRate" or not isinstance(lid, int) or not 0 <= lid < len(lfos) or not isinstance(src, int):
            continue
        if not (25 <= src <= 32 or src in (1, 16, 17)) or lfos[lid]["rate"] is None:
            continue
        x = fxmap.macro_value(m, macros)
        knob = (max(float(lfos[lid]["rate"]), 0.0) / LFO_RATE_MAX_HZ) ** 0.25 + m["amount_pct"] / 100.0 * ((x - 0.5) if m["bipolar"] else x)
        lfos[lid]["rate"] = LFO_RATE_MAX_HZ * _clamp(knob, 0.0, 1.0) ** 4
    # Serum's routing slots 0..4 are osc A, B, C, noise, sub. Measured with a closed filter:
    # only A reaches the filter by default, the others bypass it unless routed there.
    routed, balance, none, out, bus = {}, {}, {}, {}, {}
    for slot, source in enumerate((0, 1, 2, 3, 4)):
        rs = _pp(tree.get(f"RoutingSlot{slot}", {}))
        dest = rs.get("kParamRoutingDest")
        routed[source] = dest == "kRoutingDestFilter" if dest else source == 0
        # the balance between the two voice filters, -1 (Filter 1 only, what an unwritten one means) to +1 (Filter 2 only); stored in percent with 0 the
        # middle, and each filter gets (1 -/+ t) / 2 of the source (calibration/dev/probe_filter2.py)
        balance[source] = _clamp(rs.get("kParamFilterBalance", -100.0) / 100.0, -1.0, 1.0)
        none[source] = dest == "kRoutingDestNone"
        out[source] = dest == "kRoutingDestDirect"                       # Direct goes past the effects racks as well; Master is only past the voice filter (the rack-0 Filter probe)
        bus[source] = [rs.get("kParamFXBus1Level", 0.0), rs.get("kParamFXBus2Level", 0.0)]       # the send to FX Bus 1 / 2, percent (an unwritten one is 0: probe_bus.py)
    # Slots 5 and 6 are the outputs of Voice Filter 1 and 2 (probe: slot 5 = None silences a source routed through Filter 1): Master (unwritten) sends the filtered signal to the main
    # rack, Direct past the racks, None nowhere, Filter into the other filter in series; each has sends to the buses of its own.
    fdest = {}
    for slot in (5, 6):
        rs = _pp(tree.get(f"RoutingSlot{slot}", {}))
        d = rs.get("kParamRoutingDest")
        fdest[slot] = {"kRoutingDestNone": 1, "kRoutingDestDirect": 2, "kRoutingDestFilter": 3}.get(d, 0)
        bus[slot] = [rs.get("kParamFXBus1Level", 0.0), rs.get("kParamFXBus2Level", 0.0)]
    # A macro, velocity or note route into a send level moves it by that fraction of the full range (folded in at the saved macro / nominal velocity, as the
    # other static folds); another source on a send level is left at the stored level.
    for m in mods:
        if m["dest_type"] == "RoutingSlot" and m["dest_param"] in ("kParamFXBus1Level", "kParamFXBus2Level") and m["dest_id"] in bus:
            src = m["source"]
            x = fxmap.macro_value(m, macros) if (25 <= src <= 32 or src in (16, 17)) else None
            if x is not None:
                b = int(m["dest_param"][-6]) - 1
                bus[m["dest_id"]][b] = _clamp(bus[m["dest_id"]][b] + m["amount_pct"] * ((x - 0.5) if m["bipolar"] else x), 0.0, 100.0)
    flt2 = _pp(tree.get("VoiceFilter1", {}))
    # A voice filter's Wet (percent, an unwritten one is fully wet) is a dry / wet mix of the filter: at 0 the signal goes past it untouched (calibration scratch
    # vf_wet_ab.py: Serum with such a filter on against the same render with it disabled, octave bands within 2 dB; the Factory's "filter on / off" macros store Wet 0
    # and a +100 % macro route). The routes into it are folded at the saved macro position, the nominal velocity and note, and the mod wheel at 0; an envelope or LFO route
    # leaves the filter as it is (dynamic). Only a filter whose Wet ends under 1 % and stays there is treated as off.
    def vf_wet(i, node):
        wet, dynamic = float(node.get("kParamWet", 100.0)), False
        for m in mods:
            if m["dest_type"] == "VoiceFilter" and m["dest_param"] == "kParamWet" and m["dest_id"] == i:
                src = m["source"]
                x = fxmap.macro_value(m, macros) if (25 <= src <= 32 or src in (1, 16, 17)) else None
                if x is None:
                    dynamic = True
                else:
                    wet += m["amount_pct"] * ((x - 0.5) if m["bipolar"] else x)
        return _clamp(wet, 0.0, 100.0), dynamic
    wet1, dyn1 = vf_wet(0, flt)
    wet2, dyn2 = vf_wet(1, flt2)
    off1, off2 = wet1 < 1.0 and not dyn1, wet2 < 1.0 and not dyn2
    fx = [k[2:] for r in (tree.get("FXRack0", {}).get("FX", []) or [])
          for k in r if k.startswith("FX")]
    # The main rack's nodes as stored, for fxmap.py. The two bus racks are the sources' sends (bus_nodes below).
    fx_nodes = [dict(n) for n in (tree.get("FXRack0", {}).get("FX", []) or [])]
    bus_fx = sum(len(tree.get(f"FXRack{i}", {}).get("FX", []) or []) for i in (1, 2))
    # The Global Transpose (semitones) moves every oscillator, the same as each one's Pitch knob (GTR - Intimate Andalusian Pluck, +12: Serum's El Nero multisample
    # at Octave -1 sounded 12.9 st above its SFZ mapping, 0.9 st with the transpose's octave taken off; five factory presets set it). The engine has no
    # global transpose, so it goes into each oscillator's tune.
    gtr = float(g.get("kParamTranspose", 0.0))
    if gtr:
        for o in oscs:
            o["semitone"] += gtr
    return {
        "name": header.get("presetName", ""), "tags": header.get("tags", []), "clip": clip_from_tree(tree), "arp": arp_from_tree(tree),
        "serum_version": header.get("productVersion"),
        "mono": bool(g.get("kParamMonoToggle", 0)) or g.get("kParamPolyCount") == 1.0, "legato": bool(g.get("kParamLegato", 0)),
        "poly": int(g["kParamPolyCount"]) if isinstance(g.get("kParamPolyCount"), (int, float)) and g["kParamPolyCount"] >= 1 else None,
        "master": g.get("kParamMasterVolume"),
        "bus_vol": [g.get("kParamFXBus1Vol"), g.get("kParamFXBus2Vol")],
        "porta_s": g.get("kParamPortamentoTime") if (g.get("kParamPortaAlways") or g.get("kParamMonoToggle")) else None,
        "oscs": oscs,
        "sub": {"enabled": bool(_pp(sub_node).get("kParamEnable", 0)),
                "level": _pp(sub_node).get("kParamVolume", DEFAULTS["osc_level"]),
                "octave": _pp(sub_node).get("kParamOctave", 0.0) + gtr / 12.0,
                "shape": _pp(sub_node.get("SubOsc4", {})).get("kParamShape", "kSine"),
                "init_phase": float(_pp(sub_node.get("SubOsc4", {})).get("kParamInitialPhase", 0.0))},     # degrees, default 0, no random part (calibration/dev/probe_osc_phase.py)
        # A noise slot can hold any sample. One played once and shorter than a quarter of a second is a click (a kick attack), not a
        # noise: the engine's continuous noise at that level would drown the sound in hiss, so it is left out.
        "noise": {"enabled": bool(_pp(noise_node).get("kParamEnable", 0)) and not _noise_click(noise_node),
                  "click": bool(_pp(noise_node).get("kParamEnable", 0)) and _noise_click(noise_node),
                  "sample": SE.noise_sample(tree),
                  "sample_name": (noise_node.get("NoiseOsc3") or {}).get("relativePathToNoiseSample") if isinstance(noise_node.get("NoiseOsc3"), dict) else noise_node.get("relativePathToNoiseSample"),
                  "type": (_pp(noise_node.get("NoiseOsc3", {})) or {}).get("kParamNoiseType") if isinstance(noise_node.get("NoiseOsc3"), dict) else None,
                  "color": (_pp(noise_node.get("NoiseOsc3", {})) or {}).get("kParamColor") if isinstance(noise_node.get("NoiseOsc3"), dict) else None,
                  "level": _pp(noise_node).get("kParamVolume", DEFAULTS["osc_level"])},
        "filter": {"enabled": bool(flt.get("kParamEnable", 0)) and not off1, "wet": wet1,
                   "model": flt.get("kParamType", DEFAULT_VOICE_FILTER),
                   "cutoff_norm": flt.get("kParamFreq", DEFAULTS["cutoff"]),
                   "cutoff_hz": serum_cutoff_hz(flt.get("kParamFreq", DEFAULTS["cutoff"])),
                   "reso_pct": flt.get("kParamReso", DEFAULTS["reso"]),
                   "drive_pct": flt.get("kParamDrive", 0.0),
                   "keytrack": flt.get("kParamKeyTrack", 0.0),
                   "var": flt.get("kParamVar"), "stereo": flt.get("kParamStereo", 50.0), "level_out": float(flt.get("kParamLevelOut", 0.5))},
        "filter2_enabled": bool(flt2.get("kParamEnable", 0)) and not off2,
        "filter2": {"enabled": bool(flt2.get("kParamEnable", 0)) and not off2, "wet": wet2,
                    "model": flt2.get("kParamType", DEFAULT_VOICE_FILTER),
                    "cutoff_norm": flt2.get("kParamFreq", DEFAULTS["cutoff"]),
                    "reso_pct": flt2.get("kParamReso", DEFAULTS["reso"]),
                    "drive_pct": flt2.get("kParamDrive", 0.0),
                    "keytrack": flt2.get("kParamKeyTrack", 0.0),
                    "var": flt2.get("kParamVar"), "stereo": flt2.get("kParamStereo", 50.0), "level_out": float(flt2.get("kParamLevelOut", 0.5))},
        "balance": balance,
        "envs": envs, "mods": mods, "macros": macros, "macro_names": [str(tree.get(f"Macro{i}", {}).get("name", "") or "") for i in range(8)],
        "lfos": lfos, "fx": fx, "routed": routed,
        "fx_nodes": fx_nodes, "bus_fx": bus_fx,
        "route_none": none, "route_out": out, "bus": bus, "filter_dest": fdest, "bus_nodes": [[dict(n) for n in (tree.get(f"FXRack{i}", {}).get("FX", []) or [])] for i in (1, 2)],
    }


# ---------------------------------------------------------------------------
# Stage 2: the preset in physical units
# ---------------------------------------------------------------------------
def wrap_preset(ph: dict) -> dict:
    """What stage 3 and the calibration scripts take: the physical preset under "serum2move", with its name."""
    return {"preset_name": ph["name"], "serum2move": ph}


# ---------------------------------------------------------------------------
# Stage 3: physical preset -> Tablor
# ---------------------------------------------------------------------------
CARRY_BUSES = True                        # the sources' sends to the two FX buses and the buses' racks (engine: Voice sends, Engine::fxBus); off: the old rack-0-only conversion
def serum_pan_balance(pan_pct):
    """Serum's oscillator Pan (percent; measured on the wavetable and the granular oscillator alike): t = pan / 50 with hard left / right at +-50, left gain (1 - t)(1 + 0.172 t) and right gain
    (1 + t)(1 - 0.172 t). The engine's wavetable pan is gains (1 -+ x), so this returns the x with the same left : right ratio (the overall level is left to the loudness fit)."""
    t = max(-1.0, min(1.0, float(pan_pct) / 50.0))
    gl, gr = (1.0 - t) * (1.0 + 0.172 * t), (1.0 + t) * (1.0 - 0.172 * t)
    return (gr - gl) / (gr + gl)


TABLOR_DEFAULTS = {
    "flt1_out": 0, "flt2_out": 0, "flt1_bus1": 0, "flt1_bus2": 0, "flt2_bus1": 0, "flt2_bus2": 0,
    "wt1_bus1": 0, "wt1_bus2": 0, "wt2_bus1": 0, "wt2_bus2": 0, "wt3_bus1": 0, "wt3_bus2": 0, "sub_bus1": 0, "sub_bus2": 0, "noise_bus1": 0, "noise_bus2": 0, "smp_bus1": 0, "smp_bus2": 0, "smp2_bus1": 0, "smp2_bus2": 0, "smp3_bus1": 0, "smp3_bus2": 0,
    "wt1_post": 0, "wt2_post": 0, "wt3_post": 0, "sub_post": 0, "noise_post": 0,
    "wt1_bal": 0, "wt2_bal": 0, "wt3_bal": 0, "sub_bal": 0, "noise_bal": 0, "smp_bal": 0, "smp2_bal": 0, "smp3_bal": 0,
    "flt2_type": 1, "flt2_freq": 127, "flt2_res": 0, "flt2_env": 64, "flt2_drive": 0, "flt2_key": 0, "flt_gain": 0, "flt2_gain": 0,
    "smp_set": "", "smp_level": 0, "smp_tune": 0, "smp_fine": 0, "smp_post": 0, "smp_fixed": 0, "smp_uni": 1, "smp_det": 0, "smp_spread": 0, "smp_pan": 0,
    "smp2_set": "", "smp2_level": 0, "smp2_tune": 0, "smp2_fine": 0, "smp2_post": 0, "smp2_fixed": 0, "smp2_uni": 1, "smp2_det": 0, "smp2_spread": 0, "smp2_pan": 0,
    "smp3_set": "", "smp3_level": 0, "smp3_tune": 0, "smp3_fine": 0, "smp3_post": 0, "smp3_fixed": 0, "smp3_uni": 1, "smp3_det": 0, "smp3_spread": 0, "smp3_pan": 0,
    "conv_set": "",
    "wt1_pos": 0, "wt2_pos": 0, "wt1_level": 100, "wt2_level": 0, "wt1_tune": 0, "wt2_tune": 0,
    "wt1_uni": 1, "wt1_detune": 0, "wt1_spread": 0, "wt1_pan": 64,
    "wt2_uni": 1, "wt2_detune": 0, "wt2_spread": 0, "wt2_pan": 64,
    "wt3_pos": 0, "wt3_level": 0, "wt3_tune": 0, "wt3_uni": 1, "wt3_detune": 0, "wt3_spread": 0, "wt3_pan": 64,
    "wt1_sync": 0, "wt2_sync": 0, "wt3_sync": 0,
    "wt1_bend": 64, "wt1_formant": 64, "wt2_bend": 64, "wt2_formant": 64, "sub_tune": -12,
    "flt_freq": 127, "flt_res": 0, "flt_type": 1, "flt_drive": 0, "sub_level": 0, "sub_wave": 0,
    "noise_level": 0, "noise_type": 2, "noise_hp": 0, "noise_lp": 127,
    "vca_a": 51, "vca_d": 64, "vca_s": 102, "vca_r": 64, "flt_a": 51, "flt_d": 64, "flt_s": 102, "flt_r": 64,
    "me1_a": 0, "me1_d": 64, "me1_s": 0, "me1_r": 64, "me2_a": 0, "me2_d": 64, "me2_s": 0, "me2_r": 64,
    "vca_vel": 0, "vca_vlaw": 1, "flt_key": 0, "flt_vel": 0, "flt_env": 64,
    "me1_dst": 0, "me1_amt": 64, "me2_dst": 0, "me2_amt": 64,
    **{f"lfo{n}_{k}": v for n in range(1, 5) for k, v in ({"rate": 60, "mode": 0, "smooth": 0} | {f"s{j}": round(127 * (0.5 + 0.5 * math.sin(2 * math.pi * j / 16))) for j in range(16)}).items()},
    **{f"lr{r}_{k}": v for r in range(1, 9) for k, v in (("src", 0), ("dst", 0), ("amt", 64), ("bip", 0))},
    "voice_mode": 0, "voices": 8, "glide": 0, "glide_mode": 0, "legato": 0, "pb_range": 2, "volume": 100,
}
# A voice filter whose Type is not written plays a 12 dB/octave low-pass (noise through it, probe_filter2_default.py: the same slope as MgL12 to within
# 0.3 dB at 12.8 kHz, where MgL24 is 60 dB lower); the converter had assumed MgL24.
DEFAULT_VOICE_FILTER = "MgL12"
VELOCITY_NOMINAL = 100                    # the velocity a static preset's velocity routes are taken at (the engine's vca_vel default is the same 100)
# Serum's noise oscillator (calibration/dev/probe_noise_color.py, fitted: every White / Pink / Brown at Color 0.1 .. 0.8 within 0.4-1.6 dB): Type is the spectrum (White 3 dB per
# octave up in an octave band, Pink flat, Brown 3 dB down), Color 0.5 is neutral, below it a 12 dB/octave low-pass whose corner is 460 Hz at 0.2 and x4.5 per 0.1, above it
# a 12 dB/octave high-pass with the same corners from 0.7 (0.6: 100 Hz, 0.8: 2 kHz). (Color 0.9 and up adds a rising tilt that this leaves out; 1.0 is silent.) The unwritten type
# is a noise that is flat to 1.6 kHz and rises 3-5 dB/octave above (+14 dB at 12.8 kHz re 800 Hz): White stands in. Geiger is sparse clicks, left as before.
NOISE_COLOR_NEUTRAL, NOISE_CORNER_AT = 0.5, 460.0
def noise_color_pots(color: float | None) -> tuple[int, int]:
    """(noise_hp, noise_lp) pots for a Serum noise Color."""
    if color is None or abs(color - NOISE_COLOR_NEUTRAL) < 0.04:
        return 0, 127
    pot = lambda hz: int(round(_clamp(127.0 * math.log(max(hz, 20.0) / 20.0) / math.log(1000.0), 0, 127)))
    if color < NOISE_COLOR_NEUTRAL:
        hz = NOISE_CORNER_AT * 4.5 ** ((color - 0.2) / 0.1)
        return 0, (127 if hz >= 19000 else pot(hz))
    hz = NOISE_CORNER_AT * 4.5 ** ((color - 0.7) / 0.1)
    return (0 if hz <= 24 else max(pot(hz), 1)), 127


def _interp(x, xs, ys):
    if x <= xs[0]: return ys[0]
    for i in range(1, len(xs)):
        if x <= xs[i]: return ys[i - 1] + (ys[i] - ys[i - 1]) * (x - xs[i - 1]) / (xs[i] - xs[i - 1])
    return ys[-1]


NOISE_TYPE_ENGINE = {"White": 0, "Pink": 1, "Brown": 4}


def noise_type_for(sample: str | None) -> tuple[int, str | None]:
    """The engine's noise type for the noise slot's sample. Unwritten is pink noise through a 12 dB high-pass near 950 Hz (measured on Serum,
    probe_noise_default.py), the HP12 Pink samples the same near 1.2 kHz; a plain White/Pink sample is that noise. Any other sample (a hum, a
    breath, a crackle) is not noise: pink stands in for it."""
    if not sample:
        return 2, None
    name = sample.replace("\\", "/").rsplit("/", 1)[-1].lower()
    if "hp12 pink" in name:
        return 3, None
    if "white" in name:
        return 0, None
    if "pink" in name:
        return 1, None
    return 1, f"noise osc plays '{sample.rsplit('/', 1)[-1]}' in Serum, which is not noise; pink noise stands in"


ME_DST = {"WT1 Pos": 1, "WT2 Pos": 2, "WT1 Level": 3, "WT2 Level": 4, "WT1 Tune": 5, "WT2 Tune": 6, "WT1 Pan": 11, "WT2 Pan": 12,
          "Filter Freq": 13, "Sub Level": 15, "Noise Level": 16,
          "WT3 Pos": 18, "WT3 Level": 19, "WT1 Sync": 20, "WT2 Sync": 21, "WT3 Sync": 22, "Filter 2 Freq": 23, "FX Filter Freq": 24, "Dist Wet": 25, "Comp Wet": 26,
          "Smp1 Density": 27, "Smp1 Length": 28, "Smp1 Scan": 29, "Smp2 Density": 30, "Smp2 Length": 31, "Smp2 Scan": 32, "Smp3 Density": 33, "Smp3 Length": 34, "Smp3 Scan": 35, "Util Out": 36, "Bus1 Out": 37, "Bus2 Out": 38,
          "Smp1 Level": 39, "Smp2 Level": 40, "Smp3 Level": 41, "FX Filter Wet": 42, "WT1 Pitch": 43, "WT2 Pitch": 44, "WT3 Pitch": 45, "WT1 Warp": 46, "WT2 Warp": 47, "WT3 Warp": 48,
          "EQ1 Freq": 49, "EQ1 Gain": 50, "EQ2 Freq": 51, "EQ2 Gain": 52, "EQ3 Freq": 53, "EQ3 Gain": 54, "EQ4 Freq": 55, "EQ4 Gain": 56,
          **{f"Smp{n} {k}": 86 + 3 * (n - 1) + i for n in (1, 2, 3) for i, k in enumerate(("Start", "Position", "RandPitch"))}}      # a granular slot's Start / Position / Random Pitch knobs
PITCH_ROUTE_ST = {"kParamCoarsePit": 128.0, "kParamPitch": 25.0, "kParamOctave": 120.0}      # semitones per unit of a route's depth (calibration/dev/probe_macro_osc.py, probe_lfo_pitch.py)
MOD_ENVS = 4               # routable envelopes in the engine (kModEnvs in voice.h: 1 and 2 on the pages, 3 and 4 hidden; 2 used to be the limit here, which dropped a kick's pitch drop)
STREAM_BUDGET = 64         # kStreamBudget in voice.h
MIN_POLY_VOICES = 4        # a poly preset still has to play a chord
SILENT_LEVEL = 0.02        # a stored level below this is off
MOD_LEVEL_HOLD = 0.7       # assumption: where a level modulator sits on average

# Serum-to-Tablor scaling laws. test_render_calibration.py measures these against
# Serum 2 itself and rewrites this table; see calibration/ for how each was fitted.
# master_db0 None means the preset's master volume is not mapped at all.
CAL = {
    "level_exp": 0.4995,
    "master_db0": 9.3763,
    "master_slope": 19.9112,
    "master_default_db": -2.4186,
    "cutoff_scale": 1.0,
    "cutoff_offset": -4.0,
    "res_exp": 0.3,
    "res_scale": 1.0,
    "attack_scale": 0.7551,
    "decay_scale": 1.7993,
    "release_scale": 1.6903,
    "sustain_exp": 1.9,
    "flt_env_scale": 1.0,
    "detune_scale": 3.5,
    "detune_exp": 1.2,
    "detune_wid": [[0.0, 0.163], [25.0, 0.4], [50.0, 0.822], [75.0, 1.002], [100.0, 1.052]],
    "width_scale": 1.1,
    "stereo_default": 100.0,
    "unison_gain_exp": 0.0,
    "sub_scale": 0.8,
    "key_scale": 1.0,
    "key_pivot": 31.5,
    "smp_scale": 1.0,
    "attack_curve": [[30.0, 1.4733], [40.0, 1.4146], [50.0, 1.3125], [62.0, 0.7551], [75.0, 0.367]],
    "decay_curve": [[30.0, 2.1034], [40.0, 2.1034], [50.0, 1.9576], [60.0, 1.5731], [67.0, 1.2642], [75.0, 1.0191], [85.0, 0.57], [96.0, 0.3188]],
    "release_curve": [[30.0, 2.1034], [40.0, 2.1034], [50.0, 1.9576], [60.0, 1.5731], [67.0, 1.2642], [75.0, 0.8799], [85.0, 0.5305], [96.0, 0.3188]],
    "drive_exp": 1.0,
    "drive_scale": 1.0,
}
SUB_WAVE = {"kSine": 0, "kTriangle": 1, "kSaw": 2, "kSquare": 3, "kRoundRect": 0, "kPulse": 4}
# Serum filter model -> (Tablor flt_type index, exact?)
# Serum's comb and flanger models are the engine's own filter types 8..11 (comb.h; laws measured on noise in calibration/dev/probe_comb.py, the Comb2 / Combs / L6 / H6 / Dist / Phase variants are not carried)
COMB_MODELS = {"CombP": 8, "CombN": 9, "FlangeP": 10, "FlangeN": 11, "Phase12P": 12, "Phase24P": 13, "Phase36P": 14, "Phase48P": 15}
# the L6 / H6 / HL6 variants (a one-pole low-pass / high-pass / band-pass in the comb's loop, comb.h): the same engine type as the plain model, with the engine's loop mode and Var set
SPECTRAL_SCAN_MAX = 5.0         # % Scan Rate up to which a Spectral oscillator counts as not scanning (default: not stored)
COMB_LOOP_MODELS = {f"{fam}{lp}{sg}": (base + off, {"L6": 1, "H6": 2, "HL6": 3}[lp]) for fam, base in (("Comb", 8), ("Flange", 10)) for lp in ("L6", "H6", "HL6") for sg, off in (("P", 0), ("N", 1))}
FILTER_MAP = {
    **{m: (i, True) for m, i in COMB_MODELS.items()},
    **{m: (i, True) for m, (i, _) in COMB_LOOP_MODELS.items()},
    "MgL24": (1, True), "L24": (1, True),
    "MgL18": (1, False), "L18": (1, False), "DirtyMg": (1, False), "LadderAcid": (1, False), "ZDF_A": (1, False),
    "MgL12": (0, False), "L12": (0, True), "MgL6": (0, False), "L6": (0, False),
    "H24": (3, True), "H12": (2, True), "H6": (2, False), "B24": (5, True), "B12": (4, True),
    "LadderMg": (1, False), "LadderEMS": (1, False), "LN12": (0, False),     # ladders and a 12 dB low-pass: the nearest engine filter
    "FormantONE": (16, True), "FormantTWO": (17, True), "FormantTWB": (18, True),     # the engine's own formant types (formant.h: parallel band-pass resonators from the measured Freq x Var tables)
    "Reverb1": (19, True),          # the engine's Reverb1 model (comb.h processReverb1: a delay network fitted to Serum's measured response, calibration/dev/probe_reverb1.py, fit_reverb1.py)
}
# Serum's Reverb1 Drive is a plain gain (the response's shape does not move; calibration/dev/probe_reverb1.py at Freq 0.4): carried by the gain stage after the filter, the saturating pot left at 0
REVERB1_DRIVE_DB = [(0.0, 0.0), (25.0, 7.72), (50.0, 13.92), (75.0, 18.83), (100.0, 22.27)]
# Voice filter laws, measured by probe_vfilter.py / probe_vreso.py: a held saw through each Serum filter model at several cutoffs and
# resonances, and the engine's cutoff and resonance pots searched for the pair whose harmonic transfer matches. Cutoff: the pots to add
# to the closed-form law (by the cutoff knob, linear between the points) - an 18 dB model needs an open 24 dB engine filter to match, a
# 6 dB model an open 12 dB one. Resonance: Serum's Moog-type ladders show no peak up to 40 %, the band-pass types need a lot.
FILTER_CUTOFF_DELTA = {
    "MgL24": [(0.35, 1.5), (0.7, 1.5)], "L24": [(0.35, 1.5), (0.7, 1.5)],
    "MgL18": [(0.35, 7.0), (0.7, 7.0)], "L18": [(0.35, 7.0), (0.7, 7.0)],
    "L12": [(0.35, 3.0), (0.7, 2.0)], "MgL12": [(0.35, 3.0), (0.7, 2.0)],
    "MgL6": [(0.35, 31.0), (0.45, 25.0), (0.55, 20.0), (0.7, 12.0)], "L6": [(0.35, 31.0), (0.45, 25.0), (0.55, 20.0), (0.7, 12.0)],
    "H24": [(0.3, -1.5), (0.4, 0.8), (0.5, 1.6), (0.6, -0.1), (0.7, -1.7), (0.8, 1.6)],       # noise through the filter (calibration/dev/probe_hp24_low.py, fits within 0.5-1.5 dB);
    "H12": [(0.3, -1.5), (0.4, 0.8), (0.5, 1.6), (0.6, -0.1), (0.7, -1.7), (0.8, 1.6)],       # the saw-harmonic fit these replace (+7) read the first harmonics, too few points
    "B24": [(0.35, 0.0), (0.45, 3.0), (0.55, 4.0), (0.7, 4.0)], "B12": [(0.35, 0.0), (0.45, 3.0), (0.55, 4.0), (0.7, 4.0)],
}
FILTER_RES_POT = {            # resonance percentage -> engine resonance pot, by Serum model (default: no resonance)
    "L12": [(0.0, 0), (12.0, 12), (20.0, 0)], "L24": [(0.0, 0), (12.0, 12), (20.0, 0)],
    "B24": [(0.0, 48), (5.0, 60), (12.0, 72), (20.0, 80), (30.0, 88), (40.0, 96)],
    "B12": [(0.0, 48), (5.0, 60), (12.0, 72), (20.0, 80), (30.0, 88), (40.0, 96)],
}


# Models fitted one by one against the engine's filter types (calibration/dev/fit_filter_model.py): {model: {"type", "delta": [[cutoff, pots]], "poor", "rms_db"}}
FILTER_MODELS_FILE = REPO / "calibration/filter_models.json"
FILTER_MODELS: dict = json.loads(FILTER_MODELS_FILE.read_text(encoding="utf-8")) if FILTER_MODELS_FILE.exists() else {}
FLAT_FILTER_DB = 1.5     # a model whose harmonic levels are within this of no filter at all (Serum's own noise is about 1 dB) is left open


def filter_model_key(model: str, var) -> str:
    """The fitted entry for a filter: models with a Var knob (LH6, comb, formant) are fitted at the Var values in use, 'LH6@80'."""
    if var is None:
        return model
    near = [(abs(float(k.partition("@")[2]) - var), k) for k in FILTER_MODELS if k.partition("@")[0] == model and "@" in k]
    near = [x for x in near if x[0] <= 15]
    return min(near)[1] if near else model


def filter_cutoff_delta(model: str, cut: float, reso: float | None = None) -> float:
    """Cutoff pots to add to the closed-form law. A fitted model can also carry "res_delta" [[resonance %, pots]]: its passband corner and its resonant peak do not sit at one cutoff (the
    Acid ladder), so the offset follows the resonance too."""
    if model in FILTER_MODELS:
        extra = interp([tuple(x) for x in FILTER_MODELS[model]["res_delta"]], reso) if (reso is not None and FILTER_MODELS[model].get("res_delta")) else 0.0
        return interp(_measured_delta(model), cut) + extra
    return interp(FILTER_CUTOFF_DELTA.get(model, [(0.0, 0.0)]), cut)


_DELTA_CACHE: dict = {}


def _measured_delta(model: str) -> list:
    """A model's fitted cutoff offsets without the points the fit could not measure. fit_filter_model.py searches the engine's pot from 0; where its best pot is 0 the
    engine's filter could not close further, so the point says only "pot 0 or lower", not where Serum's corner is (LadderMg / DirtyMg at cutoff 0.2: -15.4 pots, then
    +1.0 / -2.0 at 0.3). Such a point takes the offset of the nearest measured cutoff instead. BA - Club - Muted (LadderMg, cutoff 0.2 from velocity and macros):
    pot 1 scored 19.3 dB off Serum's voice, pot 16 (the 0.3 offset held) 2.2 dB. A model with no measured point keeps its table as it is."""
    if model not in _DELTA_CACHE:
        pts = [tuple(x) for x in FILTER_MODELS[model]["delta"]]
        closed = lambda c: max(c * CUTOFF_NOTES * CAL["cutoff_scale"] + CAL["cutoff_offset"] - 8, 0)      # the fit's own closed form (fit_filter_model.py)
        floor = [closed(c) + d < 0.5 for c, d in pts]
        meas = [i for i, f in enumerate(floor) if not f]
        if meas and len(meas) < len(pts):
            pts = [(c, d if not floor[i] else pts[min(meas, key=lambda j: abs(j - i))][1]) for i, (c, d) in enumerate(pts)]
        _DELTA_CACHE[model] = pts
    return _DELTA_CACHE[model]


FILTER_RES_FILE = REPO / "calibration/filter_res.json"
FILTER_RES: dict = json.loads(FILTER_RES_FILE.read_text(encoding="utf-8")) if FILTER_RES_FILE.exists() else {}      # calibration/dev/fit_filter_res.py


def filter_res_pot(model: str, pct: float) -> int:
    if model in FILTER_RES:                                       # measured against Serum, model by model
        return round(_clamp(interp([tuple(x) for x in FILTER_RES[model]["table"]], pct), 0, 127))
    return round(_clamp(interp(FILTER_RES_POT.get(model, [(0.0, 0)]), pct), 0, 127))


# Serum's Bend amount (0..1) against the engine's bend pot above its centre 64, from the harmonics of a sine bent in both (calibration/bend probe:
# the engine's bend is gentle near 0 and steep near 1; the straight line 64 + 63 x amount put 3x too many harmonics on small amounts).
# Serum's filter Drive (percent) against the engine's flt_drive pot, from the harmonics a bass sine and a saw gain through an open MgL24 in both
# (calibration/dev/probe_drive.py). The straight line pot = 1.27 x percent had the engine distorting 2-4x too hard up to 50 %: AVAION's 10 % drive put a
# -24 dB third harmonic on a 16 Hz sine where Serum's is below -140 dB.
FILTER_DRIVE_POT = [(0.0, 0.0), (10.0, 4.0), (25.0, 8.0), (50.0, 30.0), (75.0, 65.0), (100.0, 90.0)]
# What the voice filter's Drive does in Serum: a plain gain, every harmonic by the same amount, no distortion at ordinary levels (calibration/dev/probe_vdrive_gain.py
# and probe_vdrive_saw.py). On a quiet noise it is +3.4 / 7.6 / 14.1 / 19.6 / 24 dB at 10 / 25 / 50 / 75 / 100 %; on a loud saw it stops near +13 dB. The table is
# the saw's (oscillator levels are loud); the engine's gain stage after the filter supplies it and its saturating Drive pot stays at 0 (FILTER_DRIVE_POT is no longer used).
FILTER_DRIVE_GAIN_DB = [(0.0, 0.0), (10.0, 3.3), (25.0, 7.6), (50.0, 12.5), (75.0, 13.0), (100.0, 13.0)]
# The engine's saturating Drive pot (FILTER_DRIVE_POT) stays: it is what puts the harmonics a loud low note gets from Serum's ladder (Bass - AVAION's 320 Hz band
# is 12 dB short without it). Its gain is a little under Serum's, so the gain stage after the filter supplies the difference: Serum's gain above (on a loud saw)
# minus the engine's with that pot on a noise at volume 0.75 (calibration/dev/probe_vdrive_gain.py).
FILTER_DRIVE_MAKEUP_DB = [(0.0, 0.0), (10.0, 2.8), (25.0, 5.7), (50.0, 10.6), (75.0, 11.1), (100.0, 11.1)]
# Serum's drive makes no harmonics on a saw at 50-100 % (every harmonic moves by the same dB), so the engine's saturating pot stops at its 25 % value.
FILTER_DRIVE_POT_USED = [(0.0, 0.0), (10.0, 4.0), (25.0, 8.0), (100.0, 8.0)]
# Drive is not one law across the models (calibration/dev/probe_model_drive.py, a saw at cutoff 0.5, the gain of harmonics 1-3 re Drive 0, model_drive.json): the MG / standard
# models stop near +13 dB (the tables above), the ladders and FormantTWO keep rising to +24 dB, DirtyMg stops near +5, Wsp and ExpBPF near +8..11. The engine's gain stage gives the
# difference over the saturating pot's own gain, as FILTER_DRIVE_MAKEUP_DB does for the standard models. Models not measured keep the standard tables.
FILTER_DRIVE_GAIN_BY_MODEL = {
    "LadderAcid": [(0.0, 0.0), (25.0, 7.8), (50.0, 14.1), (75.0, 18.5), (100.0, 20.5)],
    "LadderEMS": [(0.0, 0.0), (25.0, 7.8), (50.0, 14.1), (75.0, 19.4), (100.0, 24.1)],
    "LadderMg": [(0.0, 0.0), (25.0, 7.8), (50.0, 14.1), (75.0, 19.4), (100.0, 24.1)],
    "FormantTWO": [(0.0, 0.0), (25.0, 7.7), (50.0, 13.9), (75.0, 19.3), (100.0, 23.9)],
    "DirtyMg": [(0.0, 0.0), (25.0, 3.1), (50.0, 4.4), (75.0, 4.6), (100.0, 4.1)],
    "Wsp": [(0.0, 0.0), (25.0, 4.8), (50.0, 7.8), (75.0, 10.0), (100.0, 11.2)],
    "ExpBPF": [(0.0, 0.0), (25.0, 4.9), (50.0, 7.8), (75.0, 8.4), (100.0, 7.9)],
}


# LadderAcid saturates above Drive 50 (harmonics 8-12 up 11 dB at 75, 17 at 100 against 1-3): the engine's saturating pot gives +4 / +7.5 / +8.6 dB of that tilt at pot 60 / 80 / 127
# (the converted LadderAcid, the same saw), so it rises to the top there. ENGINE_DRIVE_POT_GAIN is that pot's own gain on harmonics 1-3.
FILTER_DRIVE_POT_BY_MODEL = {"LadderAcid": [(0.0, 0.0), (25.0, 8.0), (50.0, 30.0), (62.5, 60.0), (75.0, 127.0), (100.0, 127.0)]}
ENGINE_DRIVE_POT_GAIN = [(0.0, 0.0), (8.0, 1.4), (20.0, 3.8), (40.0, 7.2), (60.0, 9.4), (80.0, 10.1), (100.0, 9.5), (127.0, 8.9)]


def filter_drive_pot(model: str, drive_pct: float) -> int:
    return round(_clamp(interp(FILTER_DRIVE_POT_BY_MODEL.get(model, FILTER_DRIVE_POT_USED), drive_pct), 0, 127))


def filter_drive_makeup_db(model: str, drive_pct: float) -> float:
    """The engine gain stage's dB for a voice filter's Drive: the model's measured gain less the saturating pot's own (the standard tables' difference)."""
    if model not in FILTER_DRIVE_GAIN_BY_MODEL:
        return interp(FILTER_DRIVE_MAKEUP_DB, drive_pct)
    pot_gain = (interp(ENGINE_DRIVE_POT_GAIN, filter_drive_pot(model, drive_pct)) if model in FILTER_DRIVE_POT_BY_MODEL
                else interp(FILTER_DRIVE_GAIN_DB, drive_pct) - interp(FILTER_DRIVE_MAKEUP_DB, drive_pct))
    return max(0.0, interp(FILTER_DRIVE_GAIN_BY_MODEL[model], drive_pct) - pot_gain)
BEND_POT = [(0.0, 64.0), (0.03, 65.0), (0.12, 65.0), (0.2, 66.0), (0.3, 67.0), (0.4, 70.0), (0.5, 74.0), (0.7, 86.0), (0.85, 100.0), (1.0, 116.0)]
BEND_WARPS = {"kBendPos": +1, "kBendNeg": -1, "kASYMPos": +1, "kASYMNeg": -1, "kPWM": +1}
# The "PosNeg" warps are one bipolar knob (calibration/dev/probe_warp_phase.py: BendPosNeg 0.25 is BendPos 0.5 to the sample, 0.75 is BendNeg 0.5, 0.5 is the table as it is; the same for ASYMPosNeg):
# below the middle the Pos warp at 2 (0.5 - a), above it the Neg warp at 2 (a - 0.5).
BIPOLAR_WARPS = {"kBendPosNeg": ("kBendPos", "kBendNeg"), "kASYMPosNeg": ("kASYMPos", "kASYMNeg")}
# Serum's PWM warp on a saw (calibration/dev/probe_pwm.py): the harmonics 2..9 match the engine's Bend at these pots to within 1-2.5 dB (amount 0.2: pot 90 or 38,
# 0.4: 104 or 24, 0.6: 122 or 6; 0.8 is beyond the engine's range). A pulse-width warp and a bend are both an asymmetric phase map; the phases differ, the magnitudes do not.
# Serum's Sync warp on a saw (calibration/dev/probe_sync.py): the engine's sync pot whose harmonics are closest, 0.2 to 0.7 within 0.3-2.2 dB. Amounts under 0.15 are no sync.
SYNC_POT = [(0.0, 0.0), (0.15, 0.0), (0.2, 6.0), (0.3, 20.0), (0.4, 44.0), (0.5, 64.0), (0.6, 88.0), (0.7, 108.0), (0.8, 124.0), (1.0, 127.0)]
PWM_BEND_POT = [(0.0, 64.0), (0.2, 90.0), (0.4, 104.0), (0.6, 122.0), (0.8, 127.0), (1.0, 127.0)]
WARP_NOISE_FLOOR = 0.02    # a warp mode with ~0 amount is not audible
# Warps whose modulator is a noise or a filter do nothing up to an amount, then switch on (calibration/dev/probe_warp_noise.py, probe_warp_filt.py: the carrier of a sine is within 0.3 dB and the
# skirt under -17 dB up to there): FM / FMX from the Noise 0.45 (carrier -1.1 dB at 0.5, -10 dB at 0.6), PD from the Noise 0.55 (-0.25 dB at 0.6, -14 dB at 0.8), FM from Filter 1 0.16.
WARP_DEADZONE = {"kFM_NOISE": 0.45, "kFMX_NOISE": 0.45, "kPD_NOISE": 0.55, "kFM_FILT1": 0.16}
# Serum's Filter LP / HP warps and its FM / PD / RM warps from the Sub, which the engine carries as one more warp per oscillator (wtN_xw, wtN_xa = Serum's amount in
# thousandths; the laws are in wt_oscillator.h: calibration/dev/probe_filterwarp.py, probe_warp_fm.py). One per oscillator: a second one stays unsupported.
XWARP_MODES = {"kFilterLPF": 1, "kFilterHPF": 2, "kFM_SUB": 3, "kPD_SUB": 4, "kRM_SUB": 5, "kSelfPD": 7}
# Serum's Bend+ / Bend- as the engine's warp kinds 8 / 9 (calibration/dev/probe_bend_map.py: a phase map symmetric about the middle of the cycle, Bend- the inverse of Bend+;
# wt_oscillator.h serumBend). The engine's own Bend pot is gin's one-sided curve, whose + and - are mirror images: on a saw that gave Bend- the harmonics of Bend+ (the
# fundamental 15 dB off at amount 1, calibration/dev/validate_static_warps.py CASES=bend). The pot stays the fallback when both warp slots are taken.
SERUM_BEND_XW = {"kBendPos": 8, "kBendNeg": 9}
SELFPD_LIMIT = 0.4          # SelfPD is the implicit y = x(p + z y), z = 0.62 a^2 cycles: fitted to a sine to 0.01 rms up to there (out/scratch/fit_selfpd.py), not beyond
# The same warps with another oscillator as the modulator (calibration/dev/probe_warp_osc.py): the menu's "Osc" is the first of the other two oscillators (A for B and C, B for A),
# "Osc 2" the second (C for A and B, B for C); a modulator that is switched off gives no modulation at all. PD_OSC was a Bend stand-in before this. {mode: (warp kind, which of the other two)}; the engine's xs value is that oscillator's index + 1. AM (kind 6) is the Osc-only one.
XWARP_NOISE_MODES = {"kFM_NOISE": 3, "kFMX_NOISE": 3, "kPD_NOISE": 4, "kRM_NOISE": 5}     # driven by the Noise: engine source 4 (calibration/dev/probe_noise_warp_law.py)
XWARP_OSC_MODES = {"kPD_OSC": (4, 0), "kFM_OSC": (3, 0), "kFM_OSC2": (3, 1), "kPD_OSC2": (4, 1), "kRM_OSC": (5, 0), "kRM_OSC2": (5, 1), "kAM_OSC": (6, 0), "kAM_OSC2": (6, 1)}
WARP_DIST_FILE = REPO / "calibration/warp_dist_curves.json"


def WARP_SHAPERS() -> dict:
    """Serum's Dist* oscillator warps the engine can shape (calibration/warp_dist_curves.json: curve family, pre-gain G and output gain K per amount)."""
    return json.loads(WARP_DIST_FILE.read_text(encoding="utf-8"))


WARP_CURVE_FILE = REPO / "calibration/warp_curve_modes.json"


def WARP_CURVES() -> dict:
    """Serum's static waveshaper warps the engine carries as measured transfer curves (wtN_wshape 5; schwung-tablor/tools/gen_warp_curves.py from calibration/dev/probe_warp_curves.py):
    the mode order (= the engine's curve index), the largest amount each was measured to follow Serum (10 % rms on a second waveform) and the amount up to which it is the identity."""
    return json.loads(WARP_CURVE_FILE.read_text(encoding="utf-8"))


def warp_curve_pots(k: str, mode: str, amount: float) -> dict:
    """wtN_wshape 5 with the curve's index in wtN_sgain and Serum's amount over 0..127 in wtN_sout (voice.h)."""
    return {f"{k}_wshape": 5, f"{k}_sgain": WARP_CURVES()["modes"].index(mode), f"{k}_sout": int(round(_clamp(amount, 0.0, 1.0) * 127))}


def warp_shaper_pots(k: str, mode: str, amount: float) -> dict:
    """The engine's per-oscillator shaper pots (wtN_wshape / _sgain / _sout) for a Dist* warp at an amount: G and K interpolated in the log between the measured amounts
    (an amount of 0 is an identity for every mode but SoftSat, whose first row already shapes), pots the inverse of voice.h's G = 0.02 * 15000^(pot/127), K = 0.5 * 120^(pot/127)."""
    c = WARP_SHAPERS()[mode]
    am = c["amounts"]
    j = max(1, min(len(am) - 1, next((i for i, a in enumerate(am) if a >= amount), len(am) - 1)))
    f = _clamp((amount - am[j - 1]) / (am[j] - am[j - 1]), 0.0, 1.0)
    lg = (1 - f) * math.log(c["G"][j - 1]) + f * math.log(c["G"][j])
    lk = (1 - f) * math.log(c["K"][j - 1]) + f * math.log(c["K"][j])
    pot = lambda v, lo, span: int(round(_clamp(127.0 * (v - math.log(lo)) / math.log(span), 0, 127)))
    return {f"{k}_wshape": int(c["engine_curve"]), f"{k}_sgain": pot(lg, 0.02, 15000.0), f"{k}_sout": pot(lk, 0.5, 120.0)}


def pot_time(t: float) -> int:        # Tablor potEnvTime inverse: 1 ms .. 10 s
    return round(_clamp((math.log10(_clamp(t, 0.001, 10.0)) + 3) / 4 * 127, 0, 127))


def pot_attack(t: float) -> int:      # Tablor potAttackTime inverse: 0.5 ms + 10 s * x^5
    return round(127 * min(1.0, max(0.0, (t - 0.0005) / 10.0) ** 0.2))


def table_pos_norm(o: dict, x: float) -> float:
    """A Serum table position (0..1 over its 1..256 knob) as the engine's, which spreads a table's N frames evenly over 0..1 and crossfades between neighbours.
    With no Xfade Mode stored Serum does the same (snapping such presets to a frame scored worse: Fretless Bass 7.4 -> 9.8 dB). With Xfade Mode 1 or 2 stored it
    still crossfades linearly, but frame k sits at knob 1 + 256 k / N, so the last frame is reached early and held (calibration/dev/probe_xfade_mode.py, Default
    Shapes, 9 frames: knob 5 / 17 / 25 is 86 / 43 / 16 % of frame 0 by the saw's harmonics, the law's 86 / 44 / 16 %; knob 29.33 already plays frame 1 alone).
    DR - Kick Synth 1 (knob 29.33, mode 1) played 11 % saw over its sine body: 21.0 -> 6.5 dB."""
    n = o.get("frames", 0)
    if o.get("xfade", 0.0) >= 1.0 and n > 1:
        x = min(_clamp(x, 0, 1) * 255.0 / 256.0 * n, n - 1) / (n - 1)
    return _clamp(x, 0, 1)


def pot_hold(e: dict) -> int:
    """An envelope's Hold as the engine's hidden hold pot (voice.h potEnvStage: 4 x (pot / 127)^4 s). Serum's Hold is in seconds at full level before the decay
    (calibration/dev/probe_env_hold.py: hold 0.5 moved the whole decay 0.5 s later). It was not carried: DR - Kick Synth 1 / 2 hold their body 77 / 90 ms, and without
    it the engine's kick decayed from the first sample."""
    return round(_clamp(127.0 * (max(e.get("hold", 0.0), 0.0) / 4.0) ** 0.25, 0, 127))


def interp(table: list, x: float) -> float:
    """Piecewise-linear lookup in a measured [[x, y], ...] table, flat past its ends."""
    if x <= table[0][0]:
        return table[0][1]
    for (x0, y0), (x1, y1) in zip(table, table[1:]):
        if x <= x1:
            return y0 + (y1 - y0) * (x - x0) / (x1 - x0)
    return table[-1][1]


def env_time(seconds: float, curve, table: list, absent: float) -> float:
    """Serum's curve moves a stage's real length a long way: a 1 s decay falls 20 dB in
    1.04 s at curve 30 and 0.04 s at curve 100. Tablor has one shape, so length is
    what can be matched. A curve the preset does not store is Serum's default."""
    return seconds * (interp(table, curve) if table and curve is not None else absent)


def pot_env(e: dict, decay_mult: float = 1.0) -> tuple[int, int, int, int]:    # every Tablor envelope reads attack this way
    return (pot_attack(env_time(e["attack"], e.get("curve1"), CAL["attack_curve"], CAL["attack_scale"])),
            pot_time(env_time(e["decay"], e.get("curve2"), CAL["decay_curve"], CAL["decay_scale"]) * decay_mult),
            round(127 * _clamp(e["sustain"], 0, 1) ** CAL["sustain_exp"]),
            pot_time(env_time(e["release"], e.get("curve3"), CAL["release_curve"], CAL["release_scale"]) * decay_mult))


FILTER_FITS = REPO / "calibration/filter_fits.json"
WIDTH_FITS = REPO / "calibration/width_fits.json"
CHAIN_FITS = REPO / "calibration/chain_fits.json"
TUNE_FITS = REPO / "calibration/tune_fits.json"
STEREO_FITS = REPO / "calibration/stereo_fits.json"
LEVEL_FITS = REPO / "calibration/level_fits.json"
# FAITHFUL: the preset is translated from Serum's own settings and nothing is tuned per preset against a loss function.
# What is calibrated is the engine's unit conversions (global constants, measured by playing test patches through Serum:
# CAL, calibration/lfo_scales.json) and each preset's loudness (APPLY_LEVEL_FITS). The per-preset fits (filter cutoff and
# envelope, FX width, amp envelope, shelves, stereo width) stay on disk for comparison and are applied only with FAITHFUL = False.
FAITHFUL = True
# HYBRID_DRY_FITS: the one per-preset correction kept on top of the faithful translation. The closed-form translation of the VOICE
# filter (cutoff, envelope depth and decay) is off per patch, and the dry fits of exactly those knobs, and of the unison spread,
# were validated on notes they were not fitted on (filter spectrum error 18.9 -> 8.6 dB; width 4.9 -> 1.5 dB). They touch no
# effect, LFO or distortion: structure is still translated unconditionally. Retire this when the voice filter's cutoff law and
# envelope curves are calibrated by probe instead.
HYBRID_DRY_FITS = False
APPLY_FILTER_FITS = (not FAITHFUL) or HYBRID_DRY_FITS    # the fit scripts in calibration/ turn these off to see the mapper's own values
APPLY_WIDTH_FITS = (not FAITHFUL) or HYBRID_DRY_FITS
APPLY_CHAIN_FITS = not FAITHFUL
APPLY_TUNE_FITS = not FAITHFUL
APPLY_STEREO_FITS = not FAITHFUL
APPLY_LEVEL_FITS = True
_fits: dict = {}


def _fit_for(path: Path, name: str):
    if path not in _fits:
        _fits[path] = ({fxmap.norm_name(k): v for k, v in json.loads(path.read_text(encoding="utf-8")).items()}
                       if path.exists() else {})
    fit = _fits[path].get(fxmap.norm_name(name))
    return fit if fit and fit.get("kept") else None


def apply_filter_fit(name: str, P: dict) -> list:
    """The cutoff, envelope depth and envelope decay measured for this preset against Serum
    (calibration/dev/fit_filter.py), in place of the mapper's closed-form ones. The closed form is right
    on average and wrong for any one patch: it cannot see the envelope's curve, which decides how
    fast and how far the filter closes. A fit is only used if the mapper still produces the values
    it started from, so a changed mapper or table cannot apply a stale one."""
    fit = _fit_for(FILTER_FITS, name) if APPLY_FILTER_FITS else None
    if not fit:
        return []
    if any(P[k] != v for k, v in fit["start"].items()):
        return ["filter fit not applied: the mapper no longer gives the values it was fitted from"]
    P.update(fit["fit"])
    return ["filter fitted against Serum: " + ", ".join(
        f"{k[4:]} {fit['start'][k]}->{fit['fit'][k]}" for k in ("flt_freq", "flt_env", "flt_d", "flt_res") if k in fit["fit"])]


def apply_width_fit(name: str, P: dict) -> list:
    """The unison spread measured for this preset against Serum (calibration/dev/fit_width.py): the
    side/mid of a stack is not a function of voice count alone, so a per-preset scale on the
    spread knobs matches what a law cannot. Same staleness guard as the filter fit."""
    fit = _fit_for(WIDTH_FITS, name) if APPLY_WIDTH_FITS else None
    if not fit:
        return []
    if any(P[k] != v for k, v in fit["start"].items()):
        return ["width fit not applied: the mapper no longer gives the values it was fitted from"]
    P.update(fit["fit"])
    return [f"unison width fitted against Serum (spread x{fit['scale']:.2f}, side/mid {fit['before_db']:+.1f} -> {fit['after_db']:+.1f} dB, Serum {fit['serum_db']:+.1f})"]


def apply_chain_fit(name: str, P: dict) -> list:
    """Filter and stereo-FX knobs measured against Serum's FULL chain (calibration/fit_chain.py),
    after the FX block has set its own: the dry fits above matched the oscillators alone, and a patch
    is balanced as a whole. Replaces the dry filter and width fits for the knobs it covers. Same
    staleness guard: it only applies if the mapper still produces the values it started from."""
    fit = _fit_for(CHAIN_FITS, name) if APPLY_CHAIN_FITS else None
    if not fit:
        return []
    if any(P[k] != v for k, v in fit["start"].items()):
        return ["full-chain fit not applied: the mapper no longer gives the values it was fitted from"]
    P.update(fit["fit"])
    return ["fitted against Serum's full chain: " + ", ".join(f"{k} {fit['start'][k]}->{fit['fit'][k]}" for k in fit["fit"])]


def apply_tune_fit(name: str, P: dict) -> list:
    """The amp envelope (decay, sustain, release), the two shelves and, for a sound whose Serum rack has a
    Distortion, Drive, measured against Serum's full chain (calibration/dev/fit_tune.py). Runs last of the fits,
    on top of everything above, with the same stale-fit guard."""
    fit = _fit_for(TUNE_FITS, name) if APPLY_TUNE_FITS else None
    if not fit:
        return []
    if any(P[k] != v for k, v in fit["start"].items()):
        return ["tune fit not applied: the mapper no longer gives the values it was fitted from"]
    P.update(fit["fit"])
    return ["tuned against Serum's full chain: " + ", ".join(f"{k} {fit['start'][k]}->{fit['fit'][k]}" for k in fit["fit"])]


def apply_stereo_fit(name: str, P: dict) -> list:
    """The Master Width that puts this preset's side/mid where Serum's full chain has it (calibration/dev/fit_stereo.py).
    Runs after the tune fit, with the same stale-fit guard."""
    fit = _fit_for(STEREO_FITS, name) if APPLY_STEREO_FITS else None
    if not fit:
        return []
    if any(P[k] != v for k, v in fit["start"].items()):
        return ["stereo fit not applied: the mapper no longer gives the values it was fitted from"]
    P.update(fit["fit"])
    return [f"stereo width matched to Serum's side/mid (master width {fit['start']['mwidth']}->{fit['fit']['mwidth']}, side/mid {fit['before_db']:+.1f} -> {fit['after_db']:+.1f} dB, Serum {fit['target_db']:+.1f})"]


SIG_NEW_ZERO = {f"{k}_bus{b}" for k in ("wt1", "wt2", "wt3", "sub", "noise", "smp", "smp2", "smp3", "flt1", "flt2") for b in (1, 2)} | {"flt1_out", "flt2_out"}


def params_sig(P: dict) -> str:
    """Everything that decides a preset's loudness except the volume itself."""
    skip = {"volume", "fx_on", "eq_on", "wide_on", "dly_on", "rev_on",       # the switches follow from the other values
            "decay"}                                                          # and the Decay macro is neutral in every preset
    if not P.get("dist_cal", 0) and P.get("dist_drive", 0) == 0:       # a distortion that is off does not change the level
        skip = skip | {k for k in P if k.startswith("dist_")}
    skip = skip | {"comp_on"}                                     # the switch follows from the others
    if not any(P.get(k, 0) for k in ("wt1_post", "wt2_post", "wt3_post", "sub_post", "noise_post")):
        skip = skip | {"wt1_post", "wt2_post", "wt3_post", "sub_post", "noise_post"}
    for pre in ("chor", "flan", "phas"):                        # a modulated effect that is off (no mix) does not change the level
        if not P.get(f"{pre}_on", 0) or not P.get(f"{pre}_mix", 0):
            skip = skip | {k for k in P if k.startswith(pre + "_")}
    if not P.get("smp_set"):                                    # no sample set: its other controls do nothing
        skip = skip | {k for k in P if k.startswith("smp_")}
    if not P.get("smp2_set"):
        skip = skip | {k for k in P if k.startswith("smp2_")}
    if not P.get("smp3_set"):
        skip = skip | {k for k in P if k.startswith("smp3_")}
    if not P.get("conv_set"):
        skip = skip | {"conv_set", "conv_mix"}
    if not P.get("fxf_on", 0):
        skip = skip | {k for k in P if k.startswith("fxf_")}
    if not any(P.get(k, 0) for k in ("wt1_bal", "wt2_bal", "wt3_bal", "sub_bal", "noise_bal", "smp_bal", "smp2_bal", "smp3_bal")):      # no source reaches Filter 2
        skip = skip | {k for k in P if k.startswith("flt2_")}
    if P.get("comp_mix", 0) == 0 or P.get("comp_ratio", 0) == 0:  # a compressor that is off does not change the level
        skip = skip | {k for k in P if k.startswith("comp_")}
    if not any(P.get(f"lr{r}_src", 0) for r in range(1, 9)):      # nor does an LFO block with no route
        skip = skip | {k for k in P if k.startswith(("lfo", "lr"))}
    skip = skip | {k for k, v in P.items() if k in SIG_NEW_ZERO and not v}      # keys added after the fits were measured count only when they are set
    return hashlib.md5(json.dumps({k: v for k, v in sorted(P.items()) if k not in skip}).encode()).hexdigest()


def apply_level_fit(name: str, P: dict) -> list:
    """The volume that puts the preset's full-chain RMS where Serum's is (calibration/fit_level.py),
    capped so the output limiter never takes more than a couple of dB. Replaces the clip guard's
    volume. Only used if every other parameter is what it was measured with."""
    fit = _fit_for(LEVEL_FITS, name) if APPLY_LEVEL_FITS else None
    if not fit:
        return []
    if fit["sig"] != params_sig(P):
        return ["level fit not applied: other parameters changed since it was measured"]
    P["volume"] = fit["volume"]
    return [f"volume matched to Serum's full-chain RMS ({fit['start_rms_db']:+.1f} -> {fit['rms_db']:+.1f} dB vs Serum {fit['serum_rms_db']:+.1f}"
            + ((f"; volume is at maximum, {fit['shortfall_db']:.1f} dB short" if fit["volume"] >= 127 else f"; limiter-capped, {fit['shortfall_db']:.1f} dB short")
               if fit['shortfall_db'] > 1.5 else "") + ")"]


UNISON_LEVEL_FIT = False                     # the oscillator-level correction below (osc_survey.py level residuals). Off: refitting twelve mixed presets with it made the chain loss worse
                                             # (14.8 -> 15.3, 1-3 kHz error 3.8 -> 4.9 dB); the residual is against the master law, which is itself a mean over presets


def unison_level_db(unison: int) -> float:
    """How much louder an oscillator of this unison count has to be made in the engine to match Serum (calibration/dev/osc_survey.py: each oscillator alone, level against the master law,
    148 oscillators): a single voice comes out 2.7 dB quiet, and a stack's level falls 1.6 dB per doubling of the count faster than Serum's (4.6 dB high at 2 voices, 1.9 low at 16)."""
    return 2.7 if unison <= 1 else -4.61 + 1.61 * math.log2(unison)


def pot_level(v: float, unison: int = 1, wt: bool = False) -> int:
    # the engine's level pot is squared, so a gain of g dB is a pot factor of 10^(g / 40); the correction is for the wavetable oscillators (sub, noise and sample have their own laws)
    fix = 10 ** (unison_level_db(unison) / 40.0) if (wt and UNISON_LEVEL_FIT) else 1.0
    return round(_clamp(127 * _clamp(v, 0, 1) ** CAL["level_exp"] * unison ** CAL["unison_gain_exp"] * fix, 0, 127))


MASTER_MAX = 0.8 * 10 ** (18 / 20)         # engine kMasterMax: 0.8 as before, times the +18 dB the range was extended by
POT_SCALE = math.sqrt(10 ** (18 / 20))     # a pot of the old range is this many times a pot of the new one


def master_vs_default_db(m) -> float:
    """How far a preset's Master Volume (0..1; None is unwritten, the default) is above the master the effects were measured at, in dB at the output."""
    if m is None or CAL["master_db0"] is None:
        return 0.0
    m_default = 10 ** ((CAL["master_default_db"] - CAL["master_db0"]) / CAL["master_slope"])
    return 20 * math.log10(max(m, 1e-4) / m_default)


def pot_volume(gain_db: float) -> int:                # engine: master = (pot / 127)^2 * MASTER_MAX
    return round(_clamp(127 * math.sqrt(10 ** (gain_db / 20) / MASTER_MAX), 0, 127))


def fit_unison(unison: list[int], budget: int) -> list[int]:
    """Tablor's fitUnison (voice.h): the stacks each voice actually gets."""
    want = sum(unison)
    if want <= budget:
        return list(unison)
    out = [max(1, u * budget // want) for u in unison]
    while sum(out) > budget and max(out) > 1:
        out[out.index(max(out))] -= 1
    return out


def s1_table_name(rel: str) -> str:
    """A preset made from Serum 1's tables names them under "Analog S1/" or "Digital S1/"; the same files sit in "Analog/" and "Digital/"."""
    head, _, tail = rel.partition("/")
    return (head[:-3] + "/" + tail) if head in ("Analog S1", "Digital S1") and tail else rel


def resolve_table(ref, pack: dict[str, Path], serum_tables: Path | None,
                  wt_out: Path, subdir: str) -> tuple[str | None, str | None]:
    """Return (Move path or None, normalised ref). Copies the file into wt_out."""
    if not ref:
        return None, None
    rel = ref.replace("\\", "/").lstrip("/")
    for pre in ("S2 Tables/", "Tables/"):
        if rel.startswith(pre):
            rel = rel[len(pre):]
    # The path Serum stores names the file: a pack may ship a table with the same name as a factory one ("Basic Shapes.wav" is a sine
    # first in Analog/, something else in the Deep House pack), so the exact path under Serum's Tables folder wins over a name match.
    src = None
    if serum_tables:
        for cand in (serum_tables / rel, serum_tables / "S2 Tables" / rel, serum_tables / s1_table_name(rel)):
            if cand.is_file():
                src = cand
                break
    if src is None:
        src = pack.get(Path(rel).name.lower())
        dest_rel = Path(rel).name if src else rel
    else:
        dest_rel = rel
    if src is None:
        return None, rel
    dest = wt_out / subdir / dest_rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not dest.exists():
        shutil.copyfile(src, dest)
    return f"{MOVE_WT_ROOT}/{subdir}/{Path(dest_rel).as_posix()}", rel


# A wavetable edited in Serum is stored inside the preset (WTOsc `embeddedWTData`, a flat list of 2048-sample frames) and the oscillator has no table path; 34 oscillators of the
# 626 factory presets (BA - 303 Reality's saw, ...) did, and played the engine's "Init" table (a pulse) instead. It is written out as a float WAV in Serum's own layout (a `clm `
# chunk, frame size 2048, stepped: the interpolation digit of Serum's Default Shapes) and loaded like any other table.
EMBEDDED_FRAME = 2048


def write_embedded_table(data: list, wt_out: Path, subdir: str) -> str:
    arr = [float(x) for x in data]
    n = len(arr) // EMBEDDED_FRAME * EMBEDDED_FRAME
    arr = arr[:n] if n else arr
    digest = hashlib.md5(struct.pack(f"<{len(arr)}f", *arr)).hexdigest()[:12]
    name = f"embedded_{digest}.wav"
    dest = wt_out / subdir / "embedded" / name
    if not dest.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        clm = b"<!>2048 01000000 wavetable (www.xferrecords.com)"
        pcm = struct.pack(f"<{len(arr)}f", *arr)
        fmt = struct.pack("<HHIIHH", 3, 1, 44100, 44100 * 4, 4, 32)
        body = b"WAVE" + b"fmt " + struct.pack("<I", len(fmt)) + fmt + b"clm " + struct.pack("<I", len(clm)) + clm + (bytes(1) if len(clm) % 2 else b"") + b"data" + struct.pack("<I", len(pcm)) + pcm
        dest.write_bytes(b"RIFF" + struct.pack("<I", len(body)) + body)
    return f"{MOVE_WT_ROOT}/{subdir}/embedded/{name}"


FLIP_TOLERANCE = 0.01      # Serum's Flip warp is a morph that repeats: amount 0 and 1 are the table as it is, 0.5 is the table read BACKWARDS (a time reversal, every
#                            harmonic's phase negated, magnitudes unchanged) at every table position (calibration/dev/probe_flip.py: at 0.5 and 0.5034 the magnitudes agree to 0.03 dB and the
#                            phases exactly; 0.05 away it is already 1.9 dB / 70 deg off, and 0.15-0.35 is a different, noisy shape). So only those two ends are carried.


def reverse_table(move_path: str, wt_out: Path) -> str | None:
    """A copy of a wavetable with every frame read backwards (sample i takes the sample at N - i, so sample 0 stays where it is), next to the original, and its Move path. The frame
    size is the table's own `clm ` chunk (Serum's layout); a table without one, a stereo one, or one that is not a plain PCM / float WAV gives None."""
    if not move_path.startswith(MOVE_WT_ROOT + "/"):
        return None
    src = wt_out / move_path[len(MOVE_WT_ROOT) + 1:]
    if not src.is_file():
        return None
    raw = src.read_bytes()
    if raw[:4] != b"RIFF" or raw[8:12] != b"WAVE":
        return None
    pos, width, chans, frame, data = 12, 0, 0, 0, None
    while pos + 8 <= len(raw):
        cid, size = raw[pos:pos + 4], struct.unpack("<I", raw[pos + 4:pos + 8])[0]
        body = raw[pos + 8:pos + 8 + size]
        if cid == b"fmt " and len(body) >= 16:
            tag, chans, _, _, _, bits = struct.unpack("<HHIIHH", body[:16])
            width = bits // 8 if tag in (1, 3) else 0
        elif cid == b"clm ":
            m = re.match(rb"<!>(\d+)", body)
            frame = int(m.group(1)) if m else 0
        elif cid == b"data":
            data = (pos + 8, size)
        pos += 8 + size + (size & 1)
    if not (width and chans == 1 and 32 <= frame <= 4096 and data):
        return None
    start, size = data
    size = min(size, len(raw) - start)
    step = frame * width
    out = bytearray(raw)
    for f in range(size // step):
        base = start + f * step
        cells = [raw[base + i * width: base + (i + 1) * width] for i in range(frame)]
        out[base:base + step] = b"".join(cells[(frame - i) % frame] for i in range(frame))
    dest = src.with_name(src.stem + "_flipped" + src.suffix)
    if not dest.exists():
        dest.write_bytes(bytes(out))
    return move_path[:len(move_path) - len(src.name)] + dest.name


EVENODD_TOLERANCE = 0.01   # Serum's Even/Odd warp is y(p) = x(p) + (2 a - 1) x(p + 1/2) (calibration/dev/probe_evenodd.py: exact on two tables, every amount 0..1); at 0.5 it is the table as it is
LTI_WARPS = ("kFilterLPF", "kFilterHPF", "kFlip", "kEvenOdd")   # a warp that is a filter or a time shift of the whole cycle commutes with the half-cycle mix, so the baked table may come before it


def evenodd_table(move_path: str, amount: float, wt_out: Path) -> str | None:
    """A copy of a mono wavetable (float32 or 16-bit) with Even/Odd baked in: every frame x becomes x(p) + (2 a - 1) x(p + 1/2) (half a frame later), written as float32 with the
    other chunks kept (the sum can reach twice full scale), the amount in whole percent in the name. It is linear, so it holds at every table position (frames interpolate); a table
    without a frame size (`clm ` chunk), a stereo one or any other format gives None."""
    from array import array
    if not move_path.startswith(MOVE_WT_ROOT + "/"):
        return None
    src = wt_out / move_path[len(MOVE_WT_ROOT) + 1:]
    if not src.is_file():
        return None
    raw = src.read_bytes()
    if raw[:4] != b"RIFF" or raw[8:12] != b"WAVE":
        return None
    pos, tag, bits, chans, frame, chunks = 12, 0, 0, 0, 0, []
    while pos + 8 <= len(raw):
        cid, size = raw[pos:pos + 4], struct.unpack("<I", raw[pos + 4:pos + 8])[0]
        body = raw[pos + 8:pos + 8 + size]
        if cid == b"fmt " and len(body) >= 16:
            tag, chans, _, _, _, bits = struct.unpack("<HHIIHH", body[:16])
        elif cid == b"clm ":
            m = re.match(rb"<!>(\d+)", body)
            frame = int(m.group(1)) if m else 0
        chunks.append([cid, body])
        pos += 8 + size + (size & 1)
    data = next((c for c in chunks if c[0] == b"data"), None)
    fmt = next((c for c in chunks if c[0] == b"fmt "), None)
    if not (chans == 1 and 32 <= frame <= 4096 and frame % 2 == 0 and data and fmt and (tag, bits) in ((3, 32), (1, 16))):
        return None
    if (tag, bits) == (3, 32):
        x = array("f")
        x.frombytes(data[1][:len(data[1]) // 4 * 4])
        if sys.byteorder == "big":
            x.byteswap()
    else:
        h = array("h")
        h.frombytes(data[1][:len(data[1]) // 2 * 2])
        if sys.byteorder == "big":
            h.byteswap()
        x = array("f", (v / 32768.0 for v in h))
    n = len(x) // frame * frame
    c, half = 2.0 * amount - 1.0, frame // 2
    y = array("f", bytes(4 * n))
    for f0 in range(0, n, frame):
        for i in range(frame):
            y[f0 + i] = x[f0 + i] + c * x[f0 + (i + half) % frame]
    if sys.byteorder == "big":
        y.byteswap()
    rate = struct.unpack("<I", fmt[1][4:8])[0]
    fmt[1] = struct.pack("<HHIIHH", 3, 1, rate, rate * 4, 4, 32) + fmt[1][16:]
    data[1] = y.tobytes()
    # the engine's loader normalises a table to its own peak: the mix can reach twice that, so a "tbpk" chunk tells it the peak of the table this was made from
    chunks = [c for c in chunks if c[0] != b"tbpk"] + [[b"tbpk", struct.pack("<f", max(abs(v) for v in x) or 1.0)]]
    body = b"WAVE" + b"".join(cid + struct.pack("<I", len(bd)) + bd + (b"\x00" if len(bd) & 1 else b"") for cid, bd in chunks)
    dest = src.with_name(f"{src.stem}_eo{int(round(amount * 100)):03d}{src.suffix}")
    if not dest.exists():
        dest.write_bytes(b"RIFF" + struct.pack("<I", len(body)) + body)
    return move_path[:len(move_path) - len(src.name)] + dest.name


LFO_RATE_MAX_HZ = 100.0    # Serum's LFO Rate knob: Hz = 100 x knob ** 4 (calibration/dev/probe_lfo_rate_route.py)
LFO_DEFAULT_HZ = 2.0       # measured on Serum (calibration/dev/probe_lfo2.py): a default LFO runs at 1.85-2 Hz and is a sine
AFTERTOUCH_SOURCES = (18, 19)      # Serum's modulation sources 18 (channel aftertouch) and 19 (poly aftertouch); the Move's pads send either, the engine reads both (calibration/dev/probe_aftertouch.py)
AFTERTOUCH_ROUTE_SRC = 10          # the engine's route source number for Aftertouch (voice.h: 9 velocity, 10 aftertouch)
LFO_MIN_ROUTE = 0.003      # a route weaker than this (a fraction of the destination's range) is not worth a slot
# A Serum LFO whose kParamBeatSync is not written is SYNCED to the host tempo (measured, calibration/dev/probe_lfo_sync.py: Lead - Loop's LFO 1, Rate 14.69, no BeatSync, ran at
# half a beat, 4 Hz at 120 BPM, where the converter had it at 14.69 Hz). A synced LFO's stored Rate is not a frequency: it picks a note division, one per band of the Rate
# knob. Edges and divisions (in beats) as swept on Serum at 120 BPM (the 16-beat band 0.2 .. 0.45 and its lower edge near 0.16: 8.00 s periods at 0.17 .. 0.45, none measurable at 0.15 and under; PD - Depth Opens' Env-mode LFO, Rate 0.4, ran at 0.4 Hz here against Serum's 8 s); with Triplets on, the top quarter of each band plays the division's 2/3 length.
LFO_SYNC_BANDS = [(0.16, 0.5, 16.0), (0.5, 1.25, 8.0), (1.25, 3.15, 4.0), (3.15, 5.5, 2.0), (5.5, 9.5, 1.0), (9.5, 15.8, 0.5), (15.8, 22.5, 0.25), (22.5, 1e9, 0.125)]
# Serum's LFO Smooth (0..100) is a one-pole low-pass on the LFO's output of the same absolute time constant at any rate (calibration/dev/probe_lfo_smooth.py, Lead - Loop's own
# tree: tau 6-8 ms at Smooth 8-25, 10 ms at 40, 15 at 55, 28 at 70, 73-91 at 85, over 150 at 100); tau = 14 ms * s / (102 - s) follows it. The engine's pot is log, 2 ms .. 0.7 s.
LFO_SMOOTH_TAU_MS = 14.0


def lfo_smooth_pot(smooth) -> int:
    """The engine's lfoN_smooth pot for a Serum Smooth value (0 when unwritten or too small to matter: under 2.5 ms)."""
    if not smooth or smooth <= 0:
        return 0
    tau = LFO_SMOOTH_TAU_MS * smooth / (102.0 - min(smooth, 100.0)) / 1000.0
    if tau < 0.0025:
        return 0
    return int(round(_clamp(127 * math.log(tau / 0.002) / math.log(350.0), 1, 127)))


LFO_SYNC_BPM = 120.0       # the tempo of every other measurement here (the engine's LFO is free-running: it has no host tempo)


def lfo_sync_hz(rate: float, triplets: bool, dotted: bool = False) -> float | None:
    """Hz at LFO_SYNC_BPM of a synced LFO with this stored Rate, or None below the swept range (the caller keeps the stored value). With Dotted on, the upper two thirds of
    each band play 3/4 of its division (calibration/dev/probe_lfo_dotted.py: 1.00x up to 0.30 of the 1- and 1/2-beat bands, 0.74-0.76x from 0.35 to the top; the arp's Dotted splits its bands the same way)."""
    for lo, hi, beats in LFO_SYNC_BANDS:
        if lo <= rate < hi:
            if triplets and rate >= lo + 0.75 * (hi - lo) and hi < 1e8:
                beats *= 2.0 / 3.0
            elif dotted and rate >= lo + (hi - lo) / 3.0 and hi < 1e8:
                beats *= 0.75
            return LFO_SYNC_BPM / 60.0 / beats
    return None


LFO_SCALES = REPO / "calibration/lfo_scales.json"
LFO_SCALE: dict = json.loads(LFO_SCALES.read_text(encoding="utf-8")) if LFO_SCALES.exists() else {}


# ---------------------------------------------------------------------------
# Serum's Granular oscillator (docs/GRANULAR_PROBE_NOTES.md, docs/GRANULAR_DESIGN.md): a mode of the engine's sample slots. Density and Grain Length are held as Serum's KNOB
# positions k (plain Density = 1000 k^4, Free-mode length = 10 k^4 seconds), so a route adds to k. Scan Rate is -200..200 % and a route of a adds 400 a %, Start 0..100 %.
GRAN_ROUTE_KEYS = {("GranularOsc", "kParamDensity"), ("GranularOsc", "kParamGrainLength"), ("Oscillator", "kParamScanRate"),
                   ("Oscillator", "kParamStart"), ("Oscillator", "kParamPosition"), ("GranularOsc", "kParamRandomPitch")}
GRAN_ROUTE_NAME = {"kParamDensity": "Density", "kParamGrainLength": "Length", "kParamScanRate": "Scan", "kParamStart": "Start", "kParamPosition": "Position", "kParamRandomPitch": "RandPitch"}      # the engine's destination names are "Smp<slot> <name>"
GRAN_WINDOW = {"kWindowTukey": 0, "kWindowExpDec": 1, "kWindowTriangle": 2, "kWindowBlackmanHarris": 3, "kWindowGaussian": 4}
GRAN_DENSITY_KNOB, GRAN_LENGTH_KNOB = 0.25, 0.5          # Serum's defaults when the preset does not store them (Density 3.9, Length 0.625 s)
# The settings the engine does not carry yet, each a sound gap until its probe (name in the message, then the keys). The probe numbers are in docs/GRANULAR_DESIGN.md section 6.
GRAN_OSC_GAPS = (("random start (P5)", ("kParamRandomStart",)),
                 ("key / velocity zone", ("kParamKeyZoneMin", "kParamKeyZoneMax", "kParamVelocityZoneMin", "kParamVelocityZoneMax")))
# The Random settings the engine carries (engine param, Serum key, top of its range); a static route into one is folded in (percent = 100 x the route's share of the knob).
GRAN_RANDOM = (("grdir", "kParamRandomDir"), ("grgain", "kParamRandomGain"), ("groff", "kParamRandomOffset"), ("grlen", "kParamRandomGrainLength"), ("grpan", "kParamRandomPan"))
GRAN_FOLDED_PARAMS = ("kParamStart", "kParamPosition", "kParamRandomPitch") + tuple(k for _, k in GRAN_RANDOM)           # a macro, wheel, velocity or note route into one of these is folded in; an LFO or envelope route is a gap


def granular_pots(sk: str, g: dict, oid: int, unison: int, fold) -> tuple[dict, list, list]:
    """(engine params, sound gaps, approximations) for one Granular oscillator carried in sample slot `sk` ("smp", "smp2", "smp3"). g is physical()'s "gran" record, oid the
    oscillator's id, fold the static route offsets (a macro, wheel, velocity or note route into a knob is added to it at its saved value; fractions of the knob's range)."""
    osc, gr, node = g["osc"], g["gran"], g["node"]
    gaps, appr = [], []
    kd = (max(float(gr["kParamDensity"]), 0.0) / 1000.0) ** 0.25 if "kParamDensity" in gr else GRAN_DENSITY_KNOB      # a stored 0 stays 0: silent, as in Serum (unless a route lifts it)
    kd = _clamp(kd + fold[("GranularOsc", "kParamDensity", oid)], 0.0, 1.0)
    kl = (max(float(gr["kParamGrainLength"]), 0.0) / 10.0) ** 0.25 if "kParamGrainLength" in gr else GRAN_LENGTH_KNOB
    kl = _clamp(kl + fold[("GranularOsc", "kParamGrainLength", oid)], 0.0, 1.0)
    scan = _clamp(float(osc.get("kParamScanRate", 100.0)) + 400.0 * fold[("Oscillator", "kParamScanRate", oid)], -200.0, 200.0)
    start = _clamp(float(osc.get("kParamStart", 0.0)) + 100.0 * fold[("Oscillator", "kParamStart", oid)], 0.0, 100.0)
    shape = gr.get("kParamWindowShape", "kWindowTukey")
    if shape not in GRAN_WINDOW:
        gaps.append(f"window {shape[7:]}")
    if osc.get("kParamReverse", 0.0):
        scan = -scan                                      # Reverse runs the scan backwards from the end (measured: the same as a scan rate of -100 % at 100 %)
    pots = {f"{sk}_kind": 1, f"{sk}_gdens": round(127.0 * kd, 2), f"{sk}_glen": round(127.0 * kl, 2), f"{sk}_gscan": round(scan, 2), f"{sk}_gstart": round(start, 2),
            f"{sk}_gwin": GRAN_WINDOW.get(shape, 0), f"{sk}_gwinp": round(_clamp(float(gr.get("kParamWindowParam", 100.0)), 0.0, 100.0), 2),
            f"{sk}_gskew": round(_clamp(float(gr.get("kParamWindowSkew", 0.0)), -100.0, 100.0), 2)}
    mode = osc.get("kParamLoopMode")                      # Forward and PingPong loop the scan (P4); Off, Tailed and an unwritten mode play the file once
    if mode in ("kForward", "kPingPong"):
        pots[f"{sk}_gloop"] = 1 if mode == "kForward" else 2
        pots[f"{sk}_gloops"] = round(_clamp(float(osc.get("kParamLoopStart", 0.0)), 0.0, 100.0), 2)
        pots[f"{sk}_gloope"] = round(_clamp(float(osc.get("kParamLoopEnd", 100.0)), 0.0, 100.0), 2)
    elif mode == "kTailed":
        appr.append("loop mode Tailed plays the file once (its tail behaviour is not measured)")
    if "kParamLoopCrossfade" in osc and mode in ("kForward", "kPingPong"):
        appr.append("the loop crossfade is not carried")
    if "kParamEnd" in osc:
        pots[f"{sk}_gend"] = round(_clamp(float(osc["kParamEnd"]), 0.0, 100.0), 2)
    if osc.get("kParamManualPositionMode", 0.0):
        pots[f"{sk}_gman"] = 1
        pots[f"{sk}_gpos"] = round(_clamp(float(osc.get("kParamPosition", 0.0)) + 100.0 * fold[("Oscillator", "kParamPosition", oid)], 0.0, 100.0), 2)
    for pk, key in GRAN_RANDOM:                           # Random Direction / Gain / Offset / Grain Length / Pan, percent (P5)
        v = _clamp(float(gr.get(key, 0.0)) + 100.0 * fold[("GranularOsc", key, oid)], 0.0, 100.0)
        if v > 0.0:
            pots[f"{sk}_{pk}"] = round(v, 2)
    rp = float(gr.get("kParamRandomPitch", 0.0))
    rf = fold[("GranularOsc", "kParamRandomPitch", oid)]
    if rf:                                                # a route moves the KNOB: stored semitones p = 12 (e^(4.4 x) - 1) / (e^4.4 - 1) for the knob position x (measured, docs/GRANULAR_PROBE_NOTES.md)
        x = math.log1p(max(rp, 0.0) * (math.exp(4.4) - 1.0) / 12.0) / 4.4
        rp = 12.0 * (math.exp(4.4 * _clamp(x + rf, 0.0, 1.0)) - 1.0) / (math.exp(4.4) - 1.0)
    if rp > 0.0:
        pots[f"{sk}_grpitch"] = round(min(rp, 12.0), 2)    # semitones, Serum stops at 12
    if osc.get("kParamPitchTrack", 1.0) == 0.0:
        pots[f"{sk}_fixed"] = 1                           # the pitch does not follow the key
    for label, keys in GRAN_OSC_GAPS:
        if any(k in osc for k in keys):
            gaps.append(label)
    if "kParamLoopMode" in osc and mode not in ("kForward", "kPingPong", "kTailed", "kOff"):
        gaps.append(f"loop mode {mode}")
    # ScanRange 1 runs the scan at twice the speed; Tempo lock scales it by host / base tempo; a BPM Divide makes it a fraction of the file per beat pattern; BPM Length and Density snap
    # to note grids (all measured, docs/GRANULAR_PROBE_NOTES.md "Tempo")
    if osc.get("kParamScanRange", 0.0):
        pots[f"{sk}_gscx"] = 1
    if osc.get("kParamScanBPMDivide", 0.0) > 0.0:
        pots[f"{sk}_gscm"] = 2
        pots[f"{sk}_gsbr"] = round(_clamp(float(osc.get("kParamScanBPMRate", 3.0)), 0.0, 8.0))
        pots[f"{sk}_gscan"] = -100.0 if osc.get("kParamReverse", 0.0) else 100.0
    elif osc.get("kParamScanTempoLock", 0.0):
        pots[f"{sk}_gscm"] = 1
        pots[f"{sk}_gbase"] = round(_clamp(float(osc.get("kParamBaseTempo", 120.0)), 20.0, 400.0), 2)
    if gr.get("kParamLengthMode") == "kLengthBPM":
        pots[f"{sk}_glenm"] = 1
    if gr.get("kParamDensityMode") == "kDensityBPM":
        pots[f"{sk}_gdenm"] = 1
    rnd = [k[12:] for k, v in gr.items() if k in ("kParamRandomWindowSkew", "kParamRandomWindowAmount", "kParamRandomWarp") and isinstance(v, (int, float)) and v > 0]
    if rnd:
        gaps.append("Random " + " / ".join(rnd) + " (not measured)")
    # A warp type on the grains is a gap only when it does something. Measured (calibration/dev warp0 probe, noise and tone files): at Warp 0 or absent the FM, AM and PD types, Dist SoftSat /
    # Tube / Diode and the HPF type leave the grain untouched (SoftSat to -51 dB, HPF to -25 dB), so a preset that names one without an amount has no gap. DistAsym (+1.4 dB) and LPF (closed) do change.
    def _grain_warp_acts(menu_key, amount_key):
        menu = gr.get(menu_key)
        if not menu or menu == "kNone":
            return False
        amount = gr.get(amount_key, 0.0)
        if isinstance(amount, (int, float)) and amount > 0.0:
            return True
        return not (str(menu).startswith(("kFM_", "kAM_", "kPD_")) or menu in ("kDistSoftSat", "kDistTube", "kDistDiode1", "kFilterHPF"))
    if _grain_warp_acts("kParamWarpMenu", "kParamWarp") or _grain_warp_acts("kParamWarpMenu2", "kParamWarp2"):
        gaps.append("warp on the grains (P8)")
    if unison > 1:                                        # carried by the caller (the slot's unison, detune and spread); what the granular oscillator adds to it is not
        extra = [k[6:] for k in ("kParamUnisonWarp", "kParamUnisonStack") if osc.get(k) not in (None, 0.0, "kOff", "kNone", "kNormal", "kNoStack")]
        if extra:
            gaps.append("unison " + " / ".join(extra))
    if "gain" in node or "trimHead" in node:
        gaps.append("sample gain / trim")
    if "edgeFadeMs" in node or "baseDetune" in node:
        appr.append("the sample's edge fade / base detune is not carried")
    return pots, gaps, appr


def lfo_class(dest_name: str) -> str:
    """Which engine calibration constant governs a destination: a route's depth is converted from Serum's fraction of the
    destination's range into the engine's units, and the units differ by kind."""
    if dest_name in ("Filter Freq", "Filter 2 Freq", "FX Filter Freq"):
        return "cutoff"
    if dest_name.endswith("Level"):
        return "level"
    if dest_name.endswith("Pos"):
        return "pos"
    if dest_name.endswith("Tune"):
        return "tune"
    return "pan" if dest_name.endswith("Pan") else "other"


# Serum LFO curves, measured by playing constant/ramp/bent curves through Serum (probe in the transcript of calibration/dev/probe_lfo_level.py):
# a point's stored y is measured down from the top, so the LFO's value there is 1 - y; a segment from y0 to y1 travels the fraction x**p of
# the way at x (0..1) along it, with p set by the segment's stored bend c (0.5 is straight, higher stays near y0 longer, lower leaves at once).
LFO_BEND_C = [0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8]
LFO_BEND_LOGP = [math.log(v) for v in (0.133, 0.230, 0.430, 1.0, 1.984, 3.495, 5.983)]


def lfo_bend_exponent(c: float) -> float:
    c = _clamp(c, 0.02, 0.98)
    xs, ys = LFO_BEND_C, LFO_BEND_LOGP
    if c <= xs[0]:
        return math.exp(ys[0] + (c - xs[0]) * (ys[1] - ys[0]) / (xs[1] - xs[0]))
    if c >= xs[-1]:
        return math.exp(ys[-1] + (c - xs[-1]) * (ys[-1] - ys[-2]) / (xs[-1] - xs[-2]))
    for j in range(len(xs) - 1):
        if xs[j] <= c <= xs[j + 1]:
            return math.exp(ys[j] + (c - xs[j]) / (xs[j + 1] - xs[j]) * (ys[j + 1] - ys[j]))
    return 1.0


def curve_value(xs: list, ys: list, cs: list, xq: float) -> float:
    """A Serum curve (the points joined by segments whose bend is stored) at x = xq, as the value 0..1 it gives: the stored y is measured down from the top, so the value is 1 - y.
    Used for LFO shapes and for a route's own curve (a macro route into a send level: probe on Keys - Loop, whose reverb send at macro 35 % is 0.82, not 0.35)."""
    pts = sorted(range(len(xs)), key=lambda i: (xs[i], i))
    seg = 0
    for j in range(len(pts) - 1):                               # the last segment that starts at or before xq
        if xs[pts[j]] <= xq:
            seg = j
    a, b = pts[seg], pts[min(seg + 1, len(pts) - 1)]
    w = xs[b] - xs[a]
    t = 0.0 if w <= 1e-9 else _clamp((xq - xs[a]) / w, 0, 1)
    c = cs[a] if a < len(cs) else 0.5
    if abs(c - 0.5) > 1e-6 and t > 0:
        t = t ** lfo_bend_exponent(c)
    return _clamp(1.0 - (ys[a] + (ys[b] - ys[a]) * t), 0.0, 1.0)


def lfo_shape_pots(l: dict) -> list:
    """16 points (0..127) of one cycle of a Serum LFO shape: its points joined by segments whose bend is stored, or a sine when it has none. An Envelope-mode LFO (plays once and
    holds, engine mode 2) has its 16 points spread over 0..1 inclusive, so the last one is the held end value."""
    xs, ys, cs = l.get("x") or [], l.get("y") or [], l.get("c") or []
    one_shot = bool(l.get("env"))
    if len(xs) < 2 or len(xs) != len(ys):
        return [round(127 * (0.5 + 0.5 * math.sin(2 * math.pi * k / 16))) for k in range(16)]
    if len(xs) >= 3 and xs[0] == xs[1] and abs(ys[0] - ys[-1]) > 0.05:
        # a shape whose first point sits on the second's x (a vertical edge at the start) and whose first y is not the last's: Serum's value comes back to the FIRST point's, not to the
        # last stored y (calibration/dev/probe_lfo_env.py on Synth_Pierre's LFO 1: 1.0 falling to 0.5 = 1 - y0, in Trig mode as well as Envelope; one shape measured)
        ys = list(ys[:-1]) + [ys[0]]
    return [round(127 * curve_value(xs, ys, cs, k / (15 if one_shot else 16))) for k in range(16)]


def map_lfos(ph: dict, P: dict, other: list, slot_of: dict, appr: list, note: list, gslot: dict | None = None, sslot: dict | None = None, note_routes: list | None = None) -> list:
    """Serum LFO routes onto the engine's four LFOs and eight routes. Returns the routes that were NOT carried. gslot: Serum id of a carried Granular oscillator -> sample slot. sslot: Serum id of every carried Sample / Granular oscillator -> sample slot."""
    eq_dest = fxmap.eq_mod_plan(ph.get("fx_nodes", []), ph["mods"], ph["macros"], 0)["dest"]
    def dest(key):
        slot = slot_of.get(key[2])
        if key[:2] in GRAN_ROUTE_KEYS and gslot and key[2] in gslot:        # a Granular oscillator's Density / Grain Length / Scan Rate: whole-knob depth (a route of a adds a to the knob; Scan 4a x 100 %, the engine's 400 x offset)
            return f"Smp{gslot[key[2]]} {GRAN_ROUTE_NAME[key[1]]}", 1.0
        if key[0] == "FXFilter" and key[1] == "kParamFreq":              # the effects block's Filter FX (fxmap.dynamic_filter): same cutoff units as the voice filter
            return "FX Filter Freq", CUTOFF_NOTES / FILTER_WIDTH * CAL["flt_env_scale"]
        if key[0] == "FXFilter" and key[1] == "kParamWet":               # the Filter FX's Wet knob: moves by 1.0 x the depth, as the Distortion's
            return "FX Filter Wet", 1.0
        if key[0] == "FXDistortion" and key[1] == "kParamWet":           # the effects block's Distortion Wet (fxmap.dist_dynamic): Serum's route moves the Wet knob, 1.0 x the depth
            return "Dist Wet", 1.0
        if key[0] == "FXUtils" and key[1] == "kParamLevelOut":            # the Level Out knob of the Utils that ends a rack (fxmap.util_out_plan): the knob moves by 1.0 x the depth
            return ("Util Out", "Bus1 Out", "Bus2 Out")[key[2]], 1.0
        if key[0] == "FXEQ" and (key[2], key[1]) in eq_dest:                # a master EQ band's Freq (a fraction of the log scale) or Gain (of 48 dB): the knob moves by 1.0 x the depth (fxmap.eq_mod_plan)
            return eq_dest[(key[2], key[1])], 1.0
        if key[0] == "FXComp" and key[1] == "kParamWet":                  # the effects block's Comp Wet (fxmap.comp_dynamic): the parallel mix, 1.0 x the depth
            return "Comp Wet", 1.0
        if key[0] == "VoiceFilter" and key[1] == "kParamFreq":
            return ("Filter 2 Freq" if key[2] == 1 else "Filter Freq"), CUTOFF_NOTES / FILTER_WIDTH * CAL["flt_env_scale"]
        if key[0] == "WTOsc" and key[1] == "kParamTablePos" and slot:
            return f"WT{slot} Pos", 1.0
        if key[0] == "WTOsc" and key[1] == "kParamWarp" and slot and P.get(f"wt{slot}_xw") and f"wt{slot}" not in ph.get("xw_fixed", ()):          # an FM / PD / RM / AM / filter warp's amount: the warp knob moves by 1.0 x the depth
            return f"WT{slot} Warp", 1.0
        if key[0] == "Oscillator" and key[1] == "kParamVolume" and sslot and key[2] in sslot:        # a Sample / Granular oscillator's volume: the sample slot's level knob, moved by 1.0 x the depth like a wavetable's
            return f"Smp{sslot[key[2]]} Level", 1.0
        if key[0] == "Oscillator" and key[1] == "kParamVolume":
            return (f"WT{slot} Level" if slot else {3: "Noise Level", 4: "Sub Level"}.get(key[2])), 1.0
        # measured (probe_lfo_pitch.py, a constant LFO): a unipolar route moves coarse pitch 128 semitones per 100 %, fine pitch 2 (it stops
        # at +-1), the octave knob 120 (in whole octaves); the engine's tune unit is an octave (12 semitones)
        if key[0] == "Oscillator" and key[1] == "kParamFine" and slot in (1, 2):
            return f"WT{slot} Tune", 2.0 / 12.0
        if key[0] == "Oscillator" and key[1] == "kParamCoarsePit" and slot in (1, 2):
            return f"WT{slot} Tune", 128.0 / 12.0
        if key[0] == "Oscillator" and key[1] == "kParamOctave" and slot in (1, 2):
            return f"WT{slot} Tune", 120.0 / 12.0
        if key[0] == "Oscillator" and key[1] == "kParamPan" and slot in (1, 2):
            return f"WT{slot} Pan", 1.0
        o = ph["oscs"].get(key[2], {}) if isinstance(ph.get("oscs"), dict) else (ph["oscs"][key[2]] if isinstance(key[2], int) and key[2] < len(ph.get("oscs", [])) else {})
        if key[0] == "Oscillator" and slot and not o.get("ratio") and ((key[1] == "kParamPitch" and not o.get("harm")) or (slot == 3 and key[1] in ("kParamCoarsePit", "kParamOctave"))):
            return f"WT{slot} Pitch", PITCH_ROUTE_ST[key[1]] / 48.0      # the Pitch knob (25 st per unit) and osc C's coarse knobs: the linear Pitch destination, 48 st per unit, as a pitch envelope's
        return None, 1.0
    routes, left, at_routes = [], [], []
    for item in other:
        src, key, a = item[:3]
        bip = item[3] if len(item) > 3 else False
        at = isinstance(src, int) and src in AFTERTOUCH_SOURCES      # the pads' pressure: a live route source of its own (the engine's Aftertouch), not an LFO
        if not isinstance(src, int) or not (6 <= src <= 15 or at):        # envelopes that did not get a slot are in here as "envN"
            left.append(item)
            continue
        if abs(a) < LFO_MIN_ROUTE:
            left.append(item)
            continue
        d, k = dest(key)
        if d in ME_DST:
            cls = lfo_class(d)
            # measured on Serum with a constant LFO (probe_lfo_level.py, probe_vcutoff_mod.py, probe_lfo_pitch.py): a unipolar route moves its
            # destination by 1.0 x amount at LFO value 1 (in the knob domain: the square root of the amplitude for level, the cutoff knob,
            # whole-range for the others), a bipolar one by 0.5 x amount at +1 and -0.5 at -1
            k *= LFO_SCALE.get(cls, 1.0)
            if bip:
                k *= 0.5
            v = a * k
            if cls == "tune":                                     # the engine squares a tune route's amount (up to 4 octaves)
                if abs(v) * 12 < 0.25:
                    left.append(item)                             # under a quarter of a semitone: inaudible
                    continue
                amt = math.copysign(math.sqrt(min(abs(v) / 4.0, 1.0)), v)
            else:
                amt = _clamp(v, -1, 1)
            if at:
                at_routes.append((abs(amt), d, amt, bip, item))
                continue
            fine_b = float(ph["oscs"][key[2]]["fine_cents"]) if (key[0] == "Oscillator" and key[1] == "kParamFine" and not bip) else None
            routes.append((abs(amt), src - 6, d, amt, bip, fine_b, a))
        else:
            left.append(item)
    routes.sort(key=lambda r: -r[0])
    weight = Counter()
    for w, l, d, a, _bip, *_ in routes:
        weight[l] += w
    chosen = [l for l, _ in weight.most_common(4)]
    taken = [r for r in routes if r[1] in chosen][:8]
    left += [(r[1] + 6, ("dropped", r[2], 0), r[3]) for r in routes if r not in taken]
    # Serum's Fine knob stops at +-100 cents, and the stop is applied to the knob's value with the modulation added (probe_lfo_pitch.py: "it stops at +-1"; Lynnic's LFO3 at -100 % into
    # both oscillators' Fine holds the pitch a semitone down from the time the LFO passes half its height, where a linear route would carry on to two). The engine's route has no stop,
    # so an LFO whose routes are all unipolar Fine routes of one base and depth gets the stop built into its table and a depth that ends at the clipped swing.
    clipped = {}
    for l in chosen:
        mine = [r for r in taken if r[1] == l]
        if ph["lfos"][l].get("type") in ("RandomSH",) or not mine or any(r[5] is None for r in mine) or max(r[6] for r in mine) - min(r[6] for r in mine) > 0.05:
            continue                                      # a route to something else, or routes of different depth: left linear
        fa = sum(r[6] for r in mine) / len(mine)
        fb = _clamp(sum(r[5] for r in mine) / len(mine), -100.0, 100.0)       # the oscillators' base Fine values differ by a few cents at most
        e = [_clamp(fb + 200.0 * fa * s / 127.0, -100.0, 100.0) - fb for s in lfo_shape_pots(ph["lfos"][l])]     # the pitch offset in cents at each table point
        peak = max(abs(x) for x in e)
        if peak < 25.0:                                   # under a quarter of a semitone: nothing to reshape
            continue
        v = math.copysign(peak / 1200.0, fa)              # octaves at the table's top
        clipped[l] = ([round(127 * abs(x) / peak) for x in e], math.copysign(math.sqrt(min(abs(v) / 4.0, 1.0)), v))
    for n, l in enumerate(chosen, 1):
        d = ph["lfos"][l]
        hz = LFO_DEFAULT_HZ
        if d.get("rate") is not None:
            hz = d["rate"]
            if d.get("sync") is None or d.get("sync"):         # an unwritten BeatSync is ON: the Rate picks a note division (LFO_SYNC_BANDS)
                sync_hz = lfo_sync_hz(d["rate"], bool(d.get("triplets")), bool(d.get("dotted")))
                if sync_hz:
                    hz = sync_hz
                    P[f"lfo{n}_tempo"] = 1                     # that is the rate at 120 BPM; the engine scales it by the host tempo
        P[f"lfo{n}_rate"] = round(_clamp(127 * math.log(max(hz, 0.05) / 0.05) / math.log(2400), 0, 127))
        P[f"lfo{n}_mode"] = 2 if d.get("env") else 0 if d.get("mode") in (None, 0, 0.0) else 1          # Envelope: plays the shape once and holds its end (calibration/dev/probe_lfo_env.py)
        P[f"lfo{n}_smooth"] = lfo_smooth_pot(d.get("smooth"))
        if d.get("rise"):
            P[f"lfo{n}_fade"] = int(round(_clamp(float(d["rise"]) / 8.0 * 127.0, 0, 127)))      # Rise: the LFO scaled up from 0 over that many seconds (calibration/dev/probe_lfo_rise.py; the engine's Fade In, 8 s over the pot)
        # a Random S&H LFO has no period, so a sine table puts a tone on its destination that Serum does not have (Lead - Other Side:
        # its 26 Hz Random S&H into an oscillator's level was a steady tremolo against Serum's flute-like note). Built flat at its mid level instead: a
        # bipolar route then adds nothing and a unipolar one a steady half-depth offset, the random LFO's average.
        flat = d.get("type") in ("RandomSH",)
        if flat:
            note.append(f"LFO {l + 1} ({d.get('type')}) built as its steady mid level: a sine's tone is not in Serum's note")
        for k, v in enumerate([64] * 16 if flat else clipped[l][0] if l in clipped else lfo_shape_pots(d)):
            P[f"lfo{n}_s{k}"] = v
    for r, (_, l, d, a, bip, *_) in enumerate(taken, 1):
        if l in clipped:
            a = clipped[l][1]
        P[f"lr{r}_src"], P[f"lr{r}_dst"], P[f"lr{r}_amt"] = chosen.index(l) + 1, ME_DST[d], round(_clamp(64 + 63 * a, 0, 127))
        P[f"lr{r}_bip"] = 1 if bip else 0
    if taken:
        note.append(f"{len(taken)} LFO route(s) carried from {len(chosen)} LFO(s), each with Serum's own polarity")
    # Pad pressure (aftertouch) routes: Serum's source reads 0 at rest and the pad's pressure while it is held (calibration/dev/probe_aftertouch.py: channel pressure is source 18,
    # poly pressure source 19, closed at rest, linear in the value), the same 0..1 range as an LFO, so the route is an LFO route whose source is the engine's Aftertouch (lr source 10).
    # A bipolar one adds depth x (pressure - 1/2), which the engine's bipolar route gives as well (the rest offset of minus half included).
    at_routes.sort(key=lambda r: -r[0])
    at_taken = at_routes[:max(8 - len(taken), 0)]
    left += [r[4] for r in at_routes[len(at_taken):]]
    for r, (_, d, amt, bip, _item) in enumerate(at_taken, len(taken) + 1):
        P[f"lr{r}_src"], P[f"lr{r}_dst"], P[f"lr{r}_amt"], P[f"lr{r}_bip"] = AFTERTOUCH_ROUTE_SRC, ME_DST[d], round(_clamp(64 + 63 * amt, 0, 127)), 1 if bip else 0
    if at_taken:
        note.append(f"{len(at_taken)} pad-pressure (aftertouch) route(s) carried live")
    # A note-number route into an oscillator's volume (BA - Goa Pepper fades oscillator B out above middle C through a curved route): the base already holds its value at middle C,
    # so a spare LFO in Key mode (the engine reads point note / 2 of its Hi-Res table) adds the rest, value(note) - value(60), through a bipolar route (2u - 1 times the amount).
    nl, nr = len(chosen), len(taken) + len(at_taken)
    for key, a, bip, m in (note_routes or []):
        if nl >= 4 or nr >= 8:
            break
        d, k = dest(key)
        if d not in ME_DST or lfo_class(d) != "level":
            continue
        k *= LFO_SCALE.get("level", 1.0)
        lut = m.get("curve")
        val = (lambda x: interp([(i / (len(lut) - 1), v) for i, v in enumerate(lut)], x)) if lut else (lambda x: x)
        v0 = val(fxmap.NOTE_NOMINAL / 127.0)
        dev = [a * k * (val(min(2 * j + 0.5, 127.0) / 127.0) - v0) for j in range(64)]
        peak = max(abs(x) for x in dev)
        if peak < 0.02:
            continue
        nl += 1; nr += 1
        P[f"lfo{nl}_mode"] = 3
        P[f"lfo{nl}_hr"] = 1
        for j, x in enumerate(dev):
            P[f"lfo{nl}_h{j}"] = int(round(127 * (0.5 + 0.5 * x / peak)))
        P[f"lr{nr}_src"], P[f"lr{nr}_dst"], P[f"lr{nr}_amt"], P[f"lr{nr}_bip"] = nl, ME_DST[d], round(_clamp(64 + 63 * peak, 0, 127)), 1
        note.append(f"note route into {d} carried by the keyboard (a Key-mode LFO)")
    return left


def map_to_tablor(wrapped: dict, pack, serum_tables, wt_out, subdir, _macros: bool = True) -> dict:
    m = _map_to_tablor(wrapped, pack, serum_tables, wt_out, subdir)
    if _macros and MAP_MACROS:
        attach_macros(m, wrapped, (pack, serum_tables, wt_out, subdir))
    return m


# ---------------------------------------------------------------------------
# Macros. The converter folds every macro at its saved position (above). To let the macro knobs still move the sound, each macro a preset routes is mapped a
# second time at the far end of its range; the integer parameters that differ become that macro's routes, as the parameter's travel over the macro's whole range.
# Moving the macro in the engine then moves those parameters by travel x change / 127 (Engine::macroMoved), so the sound at the saved position is untouched.
# Linear between the two mappings: a law that bends (an oscillator's volume, a cutoff) is followed only on average.
MAP_MACROS = True
MACRO_POT = re.compile(
    r"^(wt[123]_(pos|level|tune|detune|spread|pan|bend|formant|sync|sgain|sout|bal|bus[12])|sub_(level|bal|bus[12])|noise_(level|hp|lp|bal|bus[12])|smp[23]?_(level|tune|fine|bal|bus[12])"
    r"|flt[12]?_(freq|res|drive|env|key|gain|lvl|bus[12])|vca_[adsr]|flt_[adsr]|me[12]_[adsr]|me[12]_amt|vca_vel|flt_vel|fxf_(freq|res|env)|lr[1-8]_amt"
    r"|dly2?_(mix|time|timer|fb|lo|hi)|rev_(mix|decay|damp|width|lo)|fx_(space|wide|wrate|wdepth)|dist_(drive|mix|out|level|pre_freq|pre_q)"
    r"|comp_(thresh|thresh2|thresh3|ratio|attack|release|makeup|mix|knee|gain[123]|below)|chor_(mix|rate|depth|d1|d2|fb|filt)|flan_(mix|rate|depth|fb|phase)"
    r"|phas_(mix|rate|depth|depth2|freq|fb|phase)|hyd_(det|rate|wet)|eq[1-4]_(freq|gain|q)|eq[ms][1-4]_(freq|gain|q)|glide|mwidth|monohz|lo_shelf|hi_shelf)$")
# An effect's on-switch and the parameters that go with it: a macro that raises a wet from 0 turns the effect on, and the effect's other settings are the preset's.
MACRO_FX_GROUPS = {"rev_on": ("rev_",), "dly_on": ("dly_", "dly2_"), "chor_on": ("chor_",), "flan_on": ("flan_",), "phas_on": ("phas_",), "comp_on": ("comp_",),
                   "wide_on": ("fx_wide", "fx_wrate", "fx_wdepth"), "eq_on": ("eq1_", "eq2_", "eq3_", "eq4_")}
MACRO_WET = re.compile(r"(_mix|_wet)$|^fx_wide$")
# Groups with no wet knob: turned on all along with the far end's settings, they played at the saved position (MDL - Slimy Swaying: a macro at 2 % that opens a high-pass
# Filter FX stored the far end's 24 dB high-pass in the EQ, 20 dB off the preset; BA - Super 8, PN - Piano and Strings and three more). Left off instead.
MACRO_NO_WET = {"eq_on"}
MAX_MACRO_ROUTES = 96


def _macro_name(s: str) -> str:
    return re.sub(r"[;=|,:\x00-\x1f]", " ", s).strip()[:14]


def macro_travel(P0: dict, P1: dict, paths0: dict, paths1: dict, span: float):
    """What a macro does, from the preset mapped at its saved position (P0) and at the far end of its range (P1, `span` of the range away, signed):
    ([(key, travel over the whole range)], {key: value to store}, reason or None when the macro changes the sound's structure)."""
    if paths0 != paths1:
        return [], {}, "it changes which wavetable an oscillator plays"
    flips = {k: g for k, g in MACRO_FX_GROUPS.items() if P0.get(k) != P1.get(k)}
    routes, store = [], {}
    for key, a in P0.items():
        b = P1.get(key, a)
        if a == b or key == "volume":
            continue
        flag = next((f for f, gs in flips.items() for g in gs if key.startswith(g)), None)
        grp = key if key in flips else flag
        if grp in MACRO_NO_WET and P1[grp] > P0[grp]:
            continue                                     # an EQ the macro turns on stays off: its bands have no wet to keep them silent at the saved position
        if key in flips:
            if P1[key] > a:                              # the macro turns the effect on: it is on all along, its wet at the saved position is what the preset has
                store[key] = P1[key]
            continue
        if flag is not None and not MACRO_WET.search(key):
            if P1[flag] > P0[flag]:                      # an effect that was off: the preset's own settings for it are the far end's
                store[key] = b
            continue
        if not MACRO_POT.match(key):
            return [], {}, f"it changes {key}"
        if abs(b - a) >= 1:
            routes.append((key, (b - a) / span))
    return routes, store, None


def attach_macros(m: dict, wrapped: dict, args: tuple) -> None:
    """Map each routed macro again at the far end of its range, add the routes and the macro positions to `m` (m["macro"]) and its params (mac1..mac8)."""
    ph = wrapped["serum2move"]
    stored = list(ph["macros"][:8])
    used = sorted({s - 25 for md in ph["mods"] for s in (md["source"], md.get("aux") or 0) if isinstance(s, int) and 25 <= s <= 32})
    names = list(ph.get("macro_names") or [""] * 8)
    for k in range(8):
        m["params"][f"mac{k + 1}"] = round(_clamp(stored[k], 0, 100) * 127 / 100)
    routes, moved_names, notes = [], [""] * 8, []
    for k in used:
        far = 100.0 if stored[k] < 50.0 else 0.0
        v2 = dict(wrapped); p2 = dict(ph); p2["macros"] = list(ph["macros"]); p2["macros"][k] = far; v2["serum2move"] = p2
        m1 = map_to_tablor(v2, *args, _macros=False)
        label = names[k] or f"Macro {k + 1}"
        found, store, why = macro_travel(m["params"], m1["params"], m["paths"], m1["paths"], (far - stored[k]) / 100.0)
        if why:
            notes.append(f"{label} (macro {k + 1}) is left at its saved position: {why}")
            continue
        if not found:
            continue
        m["params"].update(store)
        routes += [(k + 1, key, travel) for key, travel in found]
        moved_names[k] = _macro_name(names[k]) or f"Macro {k + 1}"
    routes.sort(key=lambda r: -abs(r[2]))
    routes = sorted(routes[:MAX_MACRO_ROUTES])
    m["macro"] = {"routes": routes, "names": moved_names, "stored": stored}
    m["notes"] += notes
    if any(moved_names):
        m["notes"].append("macros: " + "; ".join(f"{n} moves {', '.join(key for mk, key, _ in routes if mk == i + 1)}" for i, n in enumerate(moved_names) if n))


def _map_to_tablor(wrapped: dict, pack, serum_tables, wt_out, subdir) -> dict:
    ph = wrapped["serum2move"]
    P = dict(TABLOR_DEFAULTS)
    crit: list[str] = []      # audibly changes the sound -> tier C
    appr: list[str] = []      # close but not exact        -> tier B
    note: list[str] = []
    paths = {"wt1_table": "Init", "wt2_table": "Init", "wt3_table": "Init"}
    if ph.get("clip"):
        paths["clip"] = ph["clip"]
        note.append("clip player: the pattern is played by the engine's note player (looped at the host tempo, transposed from C3)")
    if ph.get("arp"):
        paths["arp"] = ph["arp"]
        note.append("arpeggiator: played by the engine's arpeggiator (held keys one at a time, or the clip's pattern of key indexes, at the host tempo)")
    missing: list[str] = []

    # ---- static macro offsets are folded into the base values --------------
    fold = Counter()
    bipfold = Counter()                          # an oscillator id -> semitones its base sits lower for a bipolar envelope route into its coarse pitch (the envelope minus a half)
    keyfold = Counter()                          # a note-number route to a filter's cutoff, as semitones of cutoff per semitone of pitch
    routes = []                                  # envelope routes
    note_routes = []                             # note-number routes into an oscillator's volume (a key lookup carries them live)
    other = []                                   # LFO/velocity/etc: not representable
    mod_wheel_idle = 0
    bip_env = 0
    fxf_dyn = fxmap.dynamic_filter(ph.get("fx_nodes", []), {"mods": ph["mods"], "macros": ph["macros"], "fxf_lfo": True})
    dyn_dist = fxmap.dist_dynamic(ph.get("fx_nodes", []), {"mods": ph["mods"], "macros": ph["macros"], "fxf_lfo": True})
    dyn_comp = fxmap.comp_dynamic(ph.get("fx_nodes", []), {"mods": ph["mods"], "macros": ph["macros"]})
    eq_plan = fxmap.eq_mod_plan(ph.get("fx_nodes", []), ph["mods"], ph["macros"], 0)           # envelope / LFO routes into a master EQ band's Freq or Gain (the engine's EQ1..4 destinations)
    util_out_carried = []
    for rack, rnodes in enumerate([ph.get("fx_nodes", [])] + list(ph.get("bus_nodes", [[], []]))):
        util_out_carried += fxmap.util_out_plan(rnodes, ph["mods"], ph["macros"], rack)[0]
    for m in ph["mods"]:
        src, a = m["source"], m["amount_pct"] / 100.0
        key = (m["dest_type"], m["dest_param"], m["dest_id"])
        if dyn_comp is not None and m["dest_type"] == "FXComp" and m["dest_param"] == "kParamWet" and m["dest_id"] == dyn_comp and isinstance(src, int) and 2 <= src <= 15                 and not (src <= 5 and m.get("bipolar")):
            if src <= 5:
                routes.append((src - 2, ("FXComp", "kParamWet", 0), a))
            else:
                other.append((src, ("FXComp", "kParamWet", 0), a, bool(m.get("bipolar"))))
            continue
        if dyn_dist is not None and m["dest_type"] == "FXDistortion" and m["dest_param"] == "kParamWet" and m["dest_id"] == dyn_dist and isinstance(src, int) and 2 <= src <= 15                 and not (src <= 5 and m.get("bipolar")):
            if src <= 5:
                routes.append((src - 2, ("FXDistortion", "kParamWet", 0), a))
            else:
                other.append((src, ("FXDistortion", "kParamWet", 0), a, bool(m.get("bipolar"))))
            continue
        if fxf_dyn and fxf_dyn["lfos"] and m["dest_type"] == "FXFilter" and m["dest_param"] == "kParamFreq" and 6 <= src <= 15 and m["dest_id"] == fxf_dyn["index"]:
            other.append((src, ("FXFilter", "kParamFreq", 0), a, bool(m.get("bipolar"))))
            continue
        if fxf_dyn and (fxf_dyn["wet_envs"] or fxf_dyn["wet_lfos"]) and m["dest_type"] == "FXFilter" and m["dest_param"] == "kParamWet" and m["dest_id"] == fxf_dyn["index"]                 and isinstance(src, int) and 2 <= src <= 15 and not (src <= 5 and m.get("bipolar")):
            if src <= 5:
                routes.append((src - 2, ("FXFilter", "kParamWet", 0), a))
            else:
                other.append((src, ("FXFilter", "kParamWet", 0), a, bool(m.get("bipolar"))))
            continue
        if m in eq_plan["carried"]:                 # an EQ band's Freq or Gain (fxmap.eq_mod_plan): an LFO route (map_lfos) or an envelope route (the spare envelopes)
            ekey = ("FXEQ", m["dest_param"], m["dest_id"])
            if src <= 5:
                routes.append((src - 2, ekey, a))
            else:
                other.append((src, ekey, a, bool(m.get("bipolar"))))
            continue
        if m in util_out_carried:                  # the Level Out of a Utils that ends a rack (fxmap.util_out_plan): an LFO route (map_lfos) or an envelope route (the spare envelopes)
            ukey = ("FXUtils", "kParamLevelOut", m["dest_id"] // 100)
            if src <= 5:
                routes.append((src - 2, ukey, a))
            else:
                other.append((src, ukey, a, bool(m.get("bipolar"))))
            continue
        if m["dest_type"].startswith("FX") or m["dest_type"] in ("Env", "Global", "LFOPointModBus"):
            continue
        if 25 <= src <= 32:
            mv = fxmap.macro_value(m, ph["macros"])
            fold[key] += a * ((mv - 0.5) if m.get("bipolar") else mv)       # a bipolar route is the source minus one half (calibration/dev/probe_macro_bipolar.py, probe_note_route.py), not 2x - 1
        elif src in (16, 17):
            # Velocity and note number are x / 127 (calibration/dev/probe_aux_source.py, the same sources as an aux). They move with every note; the preset is static, so
            # a velocity is taken at the nominal velocity (the engine's own default) and a note at middle C, which is where the engine's key tracking pivots. A note
            # route to the filter cutoff is carried exactly as key tracking as well (voice_filter_pots: the part per semitone), so only the value at middle C is here.
            # Through the route's own curve, like a macro (fxmap.macro_value): GTR - Twelve String Guitar's velocity layers are three curved velocity routes into the
            # oscillators' volumes; read straight, the main layer folded to silence and a layer the curve shuts at velocity 100 played.
            x = fxmap.macro_value(m, ph["macros"])
            fold[key] += a * ((x - 0.5) if m.get("bipolar") else x)
            if src == 17 and key[:2] == ("Oscillator", "kParamVolume") and not m.get("aux"):
                note_routes.append((key, a, bool(m.get("bipolar")), m))     # folded at middle C here; map_lfos adds the rest live when an LFO slot is free
            if src == 17 and key[:2] == ("VoiceFilter", "kParamFreq"):
                keyfold[key[2]] += a / 127.0 * CUTOFF_NOTES          # notes of cutoff per semitone of pitch (the same slope unipolar or bipolar)
        elif src == 1:
            # The mod wheel sits where the preset saved it (ph["macros"][8], percent; 0 when unwritten, the wheel at rest): a unipolar route adds depth x wheel, a bipolar one
            # depth x (wheel - 0.5). The Move has none, so the saved position is folded in like a macro.
            w = fxmap.curve_in(ph["macros"][8] / 100.0 if len(ph["macros"]) > 8 else 0.0, m.get("curve_in", 0.0))
            fold[key] += a * ((w - 0.5) if m.get("bipolar") else w)
            mod_wheel_idle += 1
        elif 2 <= src <= 5:                      # measured: modulation source ids 2..5 are Env1..Env4 (probe in the notes of calibration/dev/probe_venv.py)
            routes.append((src - 2, key, a))
            if m.get("bipolar") and key[:2] in GRAN_ROUTE_KEYS:
                fold[key] += a * -0.5                     # the same rule for a granular knob: the engine's route adds the envelope x depth, a bipolar Serum route the envelope minus a half
            if m.get("bipolar") and key[0] == "Oscillator" and key[1] in PITCH_ROUTE_ST and isinstance(key[2], int):
                # a pitch drop (DR - Kick Minimal: Env 2 into coarse pitch, bipolar 18.75 %): once the envelope has fallen the pitch sits half the depth below the stored one.
                # The same for the Pitch and Octave knobs (808 - Diesel: Env 3 into both oscillators' Pitch, bipolar 100 %, sustain 0.42, played 12.5 semitones sharp held)
                bipfold[key[2]] += a * -0.5 * PITCH_ROUTE_ST[key[1]]
            if m.get("bipolar") and key == ("VoiceFilter", "kParamFreq", 0):
                # A bipolar route is the source minus one half, so once the envelope has fallen the cutoff sits half the depth below the stored one and the
                # engine's unipolar envelope only gets the depth: fold the offset into the base (Lead - Let It Go: Env2 -> cutoff +17 % bipolar, sustain 0)
                fold[key] += a * -0.5
                bip_env += 1
        else:
            other.append((src, key, a, bool(m.get("bipolar"))))
    if fold:
        note.append(f"{len(fold)} macro-driven target(s) folded in at the saved macro position")
    if bip_env:
        note.append(f"{bip_env} bipolar envelope route(s) to the cutoff: the base sits half their depth lower")
    if mod_wheel_idle:
        note.append(f"{mod_wheel_idle} mod-wheel route(s) folded in at the wheel's saved position {ph['macros'][8] if len(ph['macros']) > 8 else 0:.0f} % (no wheel on the Move)")

    # ---- oscillators --------------------------------------------------------
    # Many of these presets store an oscillator's level as 0 and supply all of it
    # from a modulator. A route Tablor cannot carry (LFO, velocity) must not mute
    # the oscillator, so its level is held at a representative fixed value.
    held = Counter()
    for item in other:
        src, key, a = item[:3]
        if isinstance(src, int) and (6 <= src <= 15 or src in (16, 17) or src in AFTERTOUCH_SOURCES):       # an LFO route is carried (map_lfos), velocity and note are folded in at their nominal value, pressure is live (and 0 at rest)
            continue
        if key[0] == "Oscillator" and key[1] == "kParamVolume" and a > 0:
            held[key[2]] += a * MOD_LEVEL_HOLD

    def level_of(osc_id, base):
        level = base + fold[("Oscillator", "kParamVolume", osc_id)]
        if level < SILENT_LEVEL and held[osc_id]:
            level += held[osc_id]
            appr.append(f"osc {'ABCNS'[osc_id]} level comes from an LFO/velocity route, held fixed")
        return _clamp(level, 0, 1)

    def eff_level(o):
        return levels[o["id"]]

    levels = {o["id"]: level_of(o["id"], o["level"]) for o in ph["oscs"] if o["enabled"]}

    wt_oscs = [o for o in ph["oscs"] if o["enabled"] and o["kind"] == "kOsc_WT"]
    odd = [o for o in ph["oscs"] if o["enabled"] and o["kind"] != "kOsc_WT"]
    # The engine's three sample oscillators carry the loudest Sample / Multisample oscillators whose files are on this machine.
    smps = []
    # An oscillator whose level is stored near 0 and comes from an LFO or an envelope (a tremolo or a swell on a sample) still sounds: the slot is carried and the route moves its level knob.
    mod_vol = Counter()
    for item in other:
        if isinstance(item[0], int) and (6 <= item[0] <= 15 or item[0] in AFTERTOUCH_SOURCES) and item[1][:2] == ("Oscillator", "kParamVolume") and item[2] > 0:
            mod_vol[item[1][2]] += item[2]
    for e_, k_, a_ in routes:
        if k_[:2] == ("Oscillator", "kParamVolume") and a_ > 0:
            mod_vol[k_[2]] += a_
    def sel_level(o):
        return max(eff_level(o), min(mod_vol[o["id"]], 1.0) ** 2)            # a route adds to the level KNOB and the gain is its square
    for o in sorted((o for o in odd if o.get("sample") and sel_level(o) > 0.02), key=lambda o: -sel_level(o)):
        got = SE.export_info(o["sample"], wt_out.parent / "Samples" / subdir)
        if got:
            smps.append((o, got[0], got[1]))
            if len(smps) == 3:
                break
    sslot = {s_[0]["id"]: n for n, s_ in enumerate(smps, 1) if not s_[0].get("noise")}              # Serum id of each carried Sample / Granular oscillator -> the engine's sample slot (1..3)
    gslot = {s_[0]["id"]: n for n, s_ in enumerate(smps, 1) if s_[0].get("gran")}         # Serum id of each carried Granular oscillator -> the engine's sample slot (1..3)
    if len(smps) < 3 and ph["noise"].get("click") and ph["noise"].get("sample"):
        # a one-shot click or hit in the noise slot (a kick attack): the sample oscillator plays it once, at its own pitch
        nz0 = ph["noise"]
        got = SE.export_info(nz0["sample"], wt_out.parent / "Samples" / subdir)
        if got:
            smps.append(({"id": 3, "noise": True, "level": nz0["level"]}, got[0], got[1]))
    for o in odd:
        if any(o is s[0] for s in smps):
            continue
        if eff_level(o) <= 0.02:
            continue                                   # an oscillator that is on but silent adds nothing
        if o["kind"] in ("kOsc_Sample", "kOsc_MultiSample", "kOsc_Granular") and o.get("sample") and not o["sample"].get("file") and not o["sample"].get("embedded"):
            continue                                   # no file loaded (an empty samplePath, BA - Bubba's Granular): Serum has no audio to play there either
        crit.append(f"osc {'ABC'[o['id']]} is a {o['kind'][5:]} oscillator (Tablor has three sample oscillators and no other kind)")
    def bent(o):
        return any((w["mode"] in BEND_WARPS and w["amount"] >= WARP_NOISE_FLOOR) or (w["mode"] in BIPOLAR_WARPS and abs(1.0 - 2.0 * w["amount"]) >= WARP_NOISE_FLOOR) for w in o["warp"])

    wt_oscs.sort(key=lambda o: -eff_level(o))
    keep = wt_oscs[:3]                     # Serum has three wavetable oscs, so did the fork
    if len(keep) == 3 and bent(keep[2]):   # WT3 has no Bend: give it an osc that needs none
        for i in (1, 0):
            if not bent(keep[i]):
                keep[i], keep[2] = keep[2], keep[i]
                break
    slot_of = {o["id"]: n for n, o in enumerate(keep, 1)}

    # Voices sets each voice's share of the stream budget, so a preset that wants
    # wide stacks asks for fewer voices, down to enough for a chord. Mono has it all.
    wanted = [o["unison"] for o in keep]
    if ph["mono"]:
        P["voice_mode"], P["voices"] = 1, 1
        P["legato"] = int(ph["legato"])
    elif wanted:
        P["voices"] = _clamp(STREAM_BUDGET // max(sum(wanted), 1), MIN_POLY_VOICES, 8)
        if ph.get("poly") and ph["poly"] < 8:
            P["poly_max"] = int(ph["poly"])               # Serum's Polyphony: a chord of more notes drops its oldest (BA - Goa Pepper plays 3 of a 4-note chord); the engine holds 8
            P["voices"] = min(P["voices"], int(ph["poly"]))
    fitted = fit_unison(wanted, STREAM_BUDGET // P["voices"])
    for o, got in zip(keep, fitted):
        if got < o["unison"]:
            (crit if got * 2 < o["unison"] else appr).append(
                f"osc {'ABC'[o['id']]} unison {o['unison']} fits as {got} "
                f"({P['voices']} voices share {STREAM_BUDGET} streams)")

    unsup_warps = []           # the warps no stage carries: which oscillator (Serum's id) and which of its two warp slots, for the importer's audibility test
    for n, o in enumerate(keep, 1):
        k = f"wt{n}"
        pos = table_pos_norm(o, (o["table_pos"] - 1) / 255 + fold[("WTOsc", "kParamTablePos", o["id"])])
        P[f"{k}_pos"] = round(pos * 127)
        P[f"{k}_level"] = pot_level(eff_level(o), o["unison"], wt=True)
        tune = o["octave"] * 12 + o["semitone"] + o["fine_cents"] / 100.0 + bipfold[o["id"]]
        P[f"{k}_tune"] = round(_clamp(tune, -72, 72), 3)        # semitones, fractional: the loader keeps the fraction, so Fine (cents) and a Ratio pitch are carried
        if abs(tune) > 72:
            appr.append(f"{k} tune {tune:+.0f} st clamped to +/-72")
        if o.get("track", 1.0) == 0.0:
            P[f"{k}_fixed"] = 1          # Pitch Track off: the oscillator plays one pitch whatever key is held
        P[f"{k}_uni"] = _clamp(o["unison"], 1, 16)
        detune = _clamp(o["detune"] + fold[("Oscillator", "kParamDetune", o["id"])], 0.0, 1.0) ** CAL["detune_exp"] * CAL["detune_scale"]     # macro-driven detune at the saved position
        if CAL["detune_wid"] and o["detune_wid"] is not None:
            detune *= interp(CAL["detune_wid"], o["detune_wid"])
        detune *= o["uni_range"] / 2.0                   # the detune law is calibrated at Serum's default Range of 2 semitones; the engine's knob stops at one semitone across the stack
        P[f"{k}_detune"] = round(_clamp(detune, 0, 1) * 127)
        stereo = o["stereo_pct"] if o["stereo_pct"] is not None else CAL["stereo_default"]
        P[f"{k}_spread"] = (round(_clamp(stereo / 100 * CAL["width_scale"], 0, 1) * 127)
                            if P[f"{k}_uni"] > 1 else 0)
        P[f"{k}_pan"] = round(_clamp(64 + 63 * serum_pan_balance(o["pan"]), 0, 127))
        # Start phase (calibration/dev/probe_osc_phase.py): Serum draws the random start ONCE per voice and shifts every oscillator by it times its own Random amount, so two
        # oscillators at one pitch keep the phase their Initial Phase knobs give (A at 0 and B at 180 degrees cancel on every note; OR - House Organ cancels its fundamental 30 dB
        # that way). The engine's Phase Draw Per Voice does the same (a stack's other unison voices keep their own draws); the engine's Phase pot is Serum's Initial Phase / 360
        # (a saw at IP 180 against the engine at 64 / 127: correlation +0.997 at lag 0).
        P["osc_phd"] = 1
        P[f"{k}_rph"] = int(round(_clamp(o["rand_phase"] / 100.0, 0.0, 1.0) * 127.0))
        P[f"{k}_phs"] = int(round((o["init_phase"] % 360.0) / 360.0 * 127.0)) % 127
        flip_rev = None                  # the Flip warp at 0.5: the table is read backwards (reverse_table, once the table's path is known)
        eo_bake = None                    # the Even/Odd warp: baked into a copy of the table (evenodd_table)
        curves = WARP_CURVES()
        # An LFO / envelope route into a warp's amount (the engine's "WTn Warp" destination moves the FM / PD / RM / AM / filter warps' amount): its base amount stays even when it is 0
        w_moved = {m["dest_param"] for m in ph["mods"] if m["dest_type"] == "WTOsc" and m["dest_id"] == o["id"] and m["dest_param"] in ("kParamWarp", "kParamWarp2")
                   and 2 <= m["source"] <= 15 and abs(m["amount_pct"]) >= 5.0}
        for wi, w in enumerate(o["warp"]):
            bipolar_menu = w["mode"] in BIPOLAR_WARPS
            if w["mode"] in BIPOLAR_WARPS:
                w = {**w, "mode": BIPOLAR_WARPS[w["mode"]][0 if w["amount"] < 0.5 else 1], "amount": abs(1.0 - 2.0 * w["amount"])}
            if w["mode"] == "kFlip" and w["amount"] >= 1 - FLIP_TOLERANCE:
                continue                  # Flip at its end is the table as it is
            if w["mode"] in WARP_DEADZONE and WARP_NOISE_FLOOR <= w["amount"] <= WARP_DEADZONE[w["mode"]]:
                appr.append(f"{k} warp {w['mode'][1:]} at {w['amount']:.2f} left out (Serum's effect there is below -17 dB: measured, the carrier is unchanged to 0.3 dB)")
                continue
            if w["mode"] in curves["modes"]:
                if curves["noop_below"].get(w["mode"]) is not None and w["amount"] <= curves["noop_below"][w["mode"]]:
                    continue              # the measured curve is the identity there
            elif (w["mode"] != "kEvenOdd" and w["amount"] < WARP_NOISE_FLOOR
                  and not (w.get("slot", wi) == 0 and "kParamWarp" in w_moved and (w["mode"] in XWARP_MODES or w["mode"] in XWARP_OSC_MODES or w["mode"] in XWARP_NOISE_MODES
                                                                                   or (w["mode"] in SERUM_BEND_XW and not bipolar_menu)))):
                continue                  # (the measured waveshapers and Even/Odd act at amount 0 too: Rectify is a full-wave rectifier there, Even/Odd keeps only the odd harmonics)
            if w["mode"] == "kFlip" and abs(w["amount"] - 0.5) <= FLIP_TOLERANCE and not any(
                    v["amount"] >= WARP_NOISE_FLOOR for v in o["warp"][:wi]):       # only as the first warp: a warp after it reads the reversed table, as it does in Serum
                flip_rev = {"osc": o["id"], "index": w.get("slot", wi), "mode": w["mode"], "amount": w["amount"]}
            elif w["mode"] == "kEvenOdd":
                if abs(w["amount"] - 0.5) <= EVENODD_TOLERANCE:
                    continue              # Even/Odd at 0.5 is the table as it is
                if all(v["mode"] in LTI_WARPS or v["amount"] < WARP_NOISE_FLOOR for v in o["warp"][:wi]):
                    eo_bake = {"osc": o["id"], "index": w.get("slot", wi), "mode": w["mode"], "amount": w["amount"]}
                else:
                    crit.append(f"{k} warp EvenOdd unsupported (it follows a warp that is not a filter or a time shift, which the half-cycle mix does not commute with)")
                    unsup_warps.append({"osc": o["id"], "index": w.get("slot", wi), "mode": w["mode"], "amount": w["amount"]})
            elif w["mode"] in curves["modes"] and not P.get(f"{k}_wshape"):
                if w["amount"] > curves["limit"][w["mode"]]:
                    crit.append(f"{k} warp {w['mode'][1:]} unsupported above amount {curves['limit'][w['mode']]:g} (measured only up to there)")
                    unsup_warps.append({"osc": o["id"], "index": w.get("slot", wi), "mode": w["mode"], "amount": w["amount"]})
                else:
                    P.update(warp_curve_pots(k, w["mode"], w["amount"]))
                    note.append(f"{k} warp {w['mode'][1:]} carried as Serum's measured waveshaper curve (amount {w['amount']:.2f})")
            elif w["mode"] in WARP_SHAPERS() and not P.get(f"{k}_wshape"):
                P.update(warp_shaper_pots(k, w["mode"], _clamp(w["amount"], 0, 1)))
                appr.append(f"{k} warp {w['mode'][1:]} carried as a static waveshaper (fitted to Serum's harmonics, a few dB)")
            elif w["mode"] == "kSelfPD" and w["amount"] > SELFPD_LIMIT:
                crit.append(f"{k} warp SelfPD unsupported above amount {SELFPD_LIMIT:g} (measured only up to there)")
                unsup_warps.append({"osc": o["id"], "index": w.get("slot", wi), "mode": w["mode"], "amount": w["amount"]})
            elif (w["mode"] in XWARP_MODES or w["mode"] in XWARP_OSC_MODES or w["mode"] in XWARP_NOISE_MODES) and not (P.get(f"{k}_xw") and P.get(f"{k}_xw2")):
                slot = "xw2" if P.get(f"{k}_xw") else "xw"
                sfx = "2" if slot == "xw2" else ""
                if w["mode"] in XWARP_NOISE_MODES:
                    kind = XWARP_NOISE_MODES[w["mode"]]
                    P[f"{k}_xs{sfx}"] = 4
                    appr.append(f"{k} warp {w['mode'][1:]} carried with the Noise as the modulator (random, so matched in power: the carrier's share and the spread, not the waveform)")
                elif w["mode"] in XWARP_OSC_MODES:
                    kind, which = XWARP_OSC_MODES[w["mode"]]
                    target = [i for i in range(3) if i != o["id"]][which]        # the Serum oscillator (A, B, C = 0, 1, 2) that modulates this one
                    if target not in slot_of:
                        appr.append(f"{k} warp {w['mode'][1:]} left out: its modulator, oscillator {'ABC'[target]}, is off in Serum (so the warp does nothing there) or not a wavetable oscillator")
                        continue
                    P[f"{k}_xs{sfx}"] = slot_of[target]
                else:
                    kind = XWARP_MODES[w["mode"]]
                P[f"{k}_{slot}"] = kind
                P[f"{k}_xa{sfx}"] = int(round(_clamp(w["amount"], 0, 1) * 1000))
            elif w["mode"] in SERUM_BEND_XW and not (P.get(f"{k}_xw") and P.get(f"{k}_xw2")):
                slot = "xw2" if P.get(f"{k}_xw") else "xw"
                P[f"{k}_{slot}"] = SERUM_BEND_XW[w["mode"]]
                P[f"{k}_xa{'2' if slot == 'xw2' else ''}"] = int(round(_clamp(w["amount"], 0, 1) * 1000))
                if slot == "xw" and (bipolar_menu or w.get("slot", wi) != 0):
                    ph.setdefault("xw_fixed", set()).add(k)          # a route into Serum's Warp 1 knob is not this bend's amount (another warp's, or a Bend+/- knob that crosses the middle)
            elif w["mode"] == "kSync":
                P[f"{k}_sync"] = round(interp(SYNC_POT, _clamp(w["amount"], 0, 1)))
            elif w["mode"] in BEND_WARPS and n == 3:
                appr.append(f"{k} warp {w['mode'][1:]} dropped (WT3 has no Bend)")
            elif w["mode"] in BEND_WARPS:
                table = PWM_BEND_POT if w["mode"] == "kPWM" else BEND_POT
                P[f"{k}_bend"] = round(_clamp(64 + BEND_WARPS[w["mode"]] * (interp(table, _clamp(w["amount"], 0, 1)) - 64), 0, 127))
                if w["mode"] != "kPWM" and not w["mode"].startswith("kBend"):
                    appr.append(f"{k} warp {w['mode'][1:]} approximated with Tablor Bend")
            else:
                crit.append(f"{k} warp {w['mode'][1:]} unsupported (no FM/RM/fold in Tablor)")
                unsup_warps.append({"osc": o["id"], "index": w.get("slot", wi), "mode": w["mode"], "amount": w["amount"]})
        path, ref = resolve_table(o["table"], pack, serum_tables, wt_out, subdir)
        if path is None and o.get("embedded"):
            path = write_embedded_table(o["embedded"], wt_out, subdir)
            note.append(f"{k}: the preset's own embedded wavetable ({len(o['embedded']) // EMBEDDED_FRAME} frames)")
            ref = None
        if flip_rev and path:
            rev = reverse_table(path, wt_out)
            if rev:
                path = rev
                appr.append(f"{k} warp Flip carried as the table read backwards (measured: the same magnitudes, every harmonic's phase negated)")
            else:
                crit.append(f"{k} warp Flip unsupported (the wavetable could not be reversed: no frame size in the file)")
                unsup_warps.append(flip_rev)
        if eo_bake and path:
            eo = evenodd_table(path, eo_bake["amount"], wt_out)
            if eo:
                path = eo
                note.append(f"{k} warp EvenOdd carried exactly: the table copy holds x(p) {2 * eo_bake['amount'] - 1:+.2f} x(p + 1/2) (measured law)")
            else:
                crit.append(f"{k} warp EvenOdd unsupported (the wavetable could not be rewritten: not a float mono table with a frame size)")
                unsup_warps.append(eo_bake)
        elif eo_bake:
            crit.append(f"{k} warp EvenOdd unsupported (no wavetable file to rewrite)")
            unsup_warps.append(eo_bake)
        paths[f"{k}_table"] = path or "Init"
        if path is None and ref:
            missing.append(ref)
    if not keep:
        P["wt1_level"] = 0

    # ---- sub + noise --------------------------------------------------------
    sub = ph["sub"]
    if sub["enabled"]:
        P["sub_level"] = round(_clamp(pot_level(level_of(4, sub["level"])) * CAL["sub_scale"], 0, 127))
        P["sub_wave"] = SUB_WAVE.get(sub["shape"], 0)
        P["sub_tune"] = round(_clamp(sub["octave"] * 12, -48, 48))
        P["sub_phs"] = int(round(((sub["init_phase"] + 180.0) % 360.0) / 360.0 * 127.0)) % 127          # the Sub's start: Serum's Initial Phase / 360, half a cycle on from the engine's 0 (measured against the oscillators)
    nz = ph["noise"]
    if nz.get("click"):
        if any(s[0].get("noise") for s in smps):
            note.append("noise osc plays a short one-shot click in Serum; a sample oscillator plays it")
        else:
            note.append("noise osc plays a short one-shot click in Serum; not carried")
    noise_db = 0.0                    # the slot's level against the engine's White at the same volume, for a route into its volume as well
    if nz["enabled"]:
        P["noise_level"] = pot_level(level_of(3, nz["level"]))
        P["noise_type"], kind = noise_type_for(nz.get("sample_name"))
        if kind:
            standin = SE.noise_standin(nz["sample_name"], nz.get("pitch_st", 0.0))
            if standin:
                # not noise: a noise with the sample's own octave spectrum and level stands in (sample_export.noise_standin)
                P["noise_type"], P["noise_hp"], P["noise_lp"] = standin[0], standin[1], standin[2]
                noise_db = standin[3]
                P["noise_level"] = pot_level(level_of(3, nz["level"]) * 10 ** (noise_db / 20))
                kind = f"noise osc plays '{nz['sample_name'].rsplit('/', 1)[-1]}' in Serum, which is not noise; a noise with that sample's octave spectrum stands in"
            note.append(kind)
        elif nz.get("sample_name"):
            # a White / Pink / HP12 sample is that noise and Serum's Color still acts on it (calibration/dev/probe_noise_hp12.py)
            P["noise_hp"], P["noise_lp"] = noise_color_pots(nz.get("color"))
            if P["noise_type"] == 3 and nz.get("color") is not None:
                # HP12 Pink with a Color above neutral: pink through one 12 dB/octave high-pass whose corner is 1.1 kHz at no Color, 1.9 kHz at 0.6, 5.3 kHz at 0.79, 12 kHz at 1.0
                c = nz["color"]
                if c >= 0.55:
                    P["noise_type"], P["noise_lp"] = 1, 127
                    P["noise_hp"] = round(_interp(c, [0.55, 0.6, 0.79, 1.0], [75, 84, 103, 119]))
                else:
                    P["noise_hp"] = 0               # the type's own 1.2 kHz high-pass; a low Color is a low-pass on top
        if not nz.get("sample_name"):
            # the noise oscillator itself: its Type is the spectrum and its Color two 12 dB/octave filters (NOISE_COLOR above)
            typ = nz.get("type")
            if typ in NOISE_TYPE_ENGINE or typ is None:
                P["noise_type"] = NOISE_TYPE_ENGINE.get(typ, 0)
                P["noise_hp"], P["noise_lp"] = noise_color_pots(nz.get("color"))
                if typ is None:                        # the unwritten type is 2.2 dB under White at the same volume (probe_noise_color.py)
                    noise_db = -2.2
                    P["noise_level"] = pot_level(level_of(3, nz["level"]) * 10 ** (-2.2 / 20))
            else:
                note.append(f"noise type {typ} (sparse clicks in Serum) approximated by pink noise through a high-pass")

    # ---- filter -------------------------------------------------------------
    # Everything goes through Tablor's one filter. In Serum a source can bypass it, so a
    # patch whose body bypasses must not be strangled by a filter it never went through.
    routed = {int(k): v for k, v in ph["routed"].items()}
    sources = [(o["id"], levels.get(o["id"], 0.0)) for o in keep]
    for s_ in smps:
        if not s_[0].get("noise"):
            sources.append((s_[0]["id"], levels.get(s_[0]["id"], 0.0)))
    if sub["enabled"]:
        sources.append((4, level_of(4, sub["level"])))       # the level after the macro / velocity folds: SY - Whispers stores its noise at 0 and a macro lifts it,
    if nz["enabled"]:
        sources.append((3, level_of(3, nz["level"])))        # and the noise is the only source through the filters (at the stored 0 both filters were dropped as bypassed)
    none = {int(k): v for k, v in ph.get("route_none", {}).items()}
    out = {int(k): v for k, v in ph.get("route_out", {}).items()} if CARRY_BUSES else {}
    bus_of = {int(k): v for k, v in ph.get("bus", {}).items()}                  # (the preset has been through JSON: keys are strings)
    fdest_of = {int(k): v for k, v in ph.get("filter_dest", {}).items()}
    post_of = lambda src, on=True: 0 if not on else 2 if none.get(src) else 3 if out.get(src) else int(not routed.get(src))
    through = sum(v ** 2 for i, v in sources if routed.get(i))
    around = sum(v ** 2 for i, v in sources if not routed.get(i) and not none.get(i))

    f = ph["filter"]
    # Each source goes where Serum sends it: through the filter or direct to the amp (the engine's per-source Route).
    bypassed = f["enabled"] and through == 0 and around > 0
    for fl, label, mk in ((f, "filter", "flt1_mix"), (ph["filter2"], "filter 2", "flt2_mix")):
        if fl["enabled"] and 1.0 <= fl.get("wet", 100.0) < 99.0:
            # Serum's voice filter Wet is a linear crossfade of the unfiltered and the filtered signal, (1 - w) dry + w filtered (calibration/dev/probe_vfilter_wet.py: the stop band
            # of a low-pass sits at 0.74 / 0.50 / 0.24 of the dry level at Wet 25 / 50 / 75); the engine's hidden filter Mix (Vital's) is that mix.
            P[mk] = int(round(127.0 * _clamp(fl["wet"], 0.0, 100.0) / 100.0))
            note.append(f"{label} Wet {fl['wet']:.0f} %: the unfiltered signal mixed back in (the engine's filter Mix)")
    if bypassed:
        appr.append("every source bypasses the filter in Serum, so Tablor's is left open")
    for oid, slot in slot_of.items():
        P[f"wt{slot}_post"] = post_of(oid)
    P["sub_post"] = post_of(4, sub["enabled"])
    P["noise_post"] = post_of(3, nz["enabled"])
    for sk, (so, spath, sinfo) in zip(("smp", "smp2", "smp3"), smps):
        P[f"{sk}_set"] = f"{MOVE_SAMPLE_ROOT}/{subdir}/{spath.name}"
        slevel = level_of(3, so["level"]) if so.get("noise") else eff_level(so)
        P[f"{sk}_level"] = round(_clamp(pot_level(slevel) * CAL["smp_scale"], 0, 127))
        P[f"{sk}_fixed"] = int(bool(so.get("noise")))
        # the oscillator's Octave / Pitch / Fine with the macro, velocity and wheel routes into them folded in (the same fold as a wavetable oscillator's tune; a noise stand-in has none)
        st = _clamp(so.get("octave", sinfo["octave"]) * 12 + so.get("semitone", sinfo["pitch"]) + so.get("fine_cents", sinfo["fine"]) / 100.0, -48, 48)
        P[f"{sk}_tune"] = round(st)
        P[f"{sk}_fine"] = round(_clamp((st - round(st)) * 100.0, -100, 100))      # the part under a semitone (Fine, and a Ratio pitch between semitones)
        P[f"{sk}_post"] = post_of(so["id"])
        if not so.get("noise"):
            P[f"{sk}_pan"] = int(round(_clamp(so["pan"], -50, 50)))          # the slot's own Pan, applied by the engine with Serum's law
        if so.get("gran"):                                  # a Granular oscillator: the slot's granular mode (granular_pots); no unison in granular mode yet
            gp, ggaps, gappr = granular_pots(sk, so["gran"], so["id"], so["unison"], fold)
            P.update(gp)
            if ggaps:
                crit.append(f"osc {'ABC'[so['id']]} (granular): {', '.join(ggaps)} not carried")
            appr.extend(f"osc {'ABC'[so['id']]} (granular): {x}" for x in gappr)
        if so.get("gran") and so["unison"] > 1:
            # Serum's Unison on a Granular oscillator: a copy of every grain per voice, detuned across 4 d^1.25 semitones (d = the Detune knob; Detune Width does nothing here), alternating to
            # the two sides by the stereo width, 1/sqrt(n) in level (measured, docs/GRANULAR_PROBE_NOTES.md)
            P[f"{sk}_uni"] = _clamp(so["unison"], 1, 8)
            P[f"{sk}_det"] = round(_clamp(so["detune"] + fold[("Oscillator", "kParamDetune", so["id"])], 0.0, 1.0) * 127)
            sst = so["stereo_pct"] if so["stereo_pct"] is not None else CAL["stereo_default"]
            P[f"{sk}_spread"] = round(_clamp(sst / 100 * CAL["width_scale"], 0, 1) * 127)
            if so["unison"] > 8:
                appr.append(f"granular unison {so['unison']} fits as 8")
        if not so.get("noise") and not so.get("gran") and so["unison"] > 1:
            # Serum's Unison on a Sample / Multisample oscillator: the same stack as a wavetable's (detune across the stack, stereo spread), up to the engine's 8 streams
            P[f"{sk}_uni"] = _clamp(so["unison"], 1, 8)
            sdet = _clamp(so["detune"] + fold[("Oscillator", "kParamDetune", so["id"])], 0.0, 1.0) ** CAL["detune_exp"] * CAL["detune_scale"]
            if CAL["detune_wid"] and so["detune_wid"] is not None:
                sdet *= interp(CAL["detune_wid"], so["detune_wid"])
            sdet *= so.get("uni_range", 2.0) / 2.0
            P[f"{sk}_det"] = round(_clamp(sdet, 0, 1) * 127)
            sst = so["stereo_pct"] if so["stereo_pct"] is not None else CAL["stereo_default"]
            P[f"{sk}_spread"] = round(_clamp(sst / 100 * CAL["width_scale"], 0, 1) * 127)
            if so["unison"] > 8:
                appr.append(f"sample unison {so['unison']} fits as 8")
        # A Spectral oscillator is played as the sample it holds. That is close only while it hardly scans (the engine has no spectral resynthesis, so a scanning oscillator's movement is
        # lost, auditioned 2026-11-20): Scan Rate at its default (not stored) or up to SPECTRAL_SCAN_MAX, or an oscillator that is silent, is let through; a scanning one still blocks
        # (--spectral-as-sample lets every one through, the gate then judges the result).
        spec_ok = bool(sinfo.get("spectral")) and bool(os.environ.get("TH_SPECTRAL_OK") or abs(sinfo.get("scan") or 0.0) <= SPECTRAL_SCAN_MAX or slevel < 1e-3)
        note.append(f"{'granular' if so.get('gran') else 'sample'} oscillator carried: {sinfo['file']} ({'granular, the file read by grains' if so.get('gran') else 'multisample' if sinfo['multi'] else ('spectral oscillator played as a sample: scan and spectral filter left out' if spec_ok else 'spectral oscillator played as a sample: scan and spectral filter not carried') if sinfo.get('spectral') else 'sample'})")
    # ---- FX buses: each source's send to Bus 1 / Bus 2 (Serum's level cubed is the gain, probe_bus.py) ----
    send_keys = {**{oid: f"wt{slot}" for oid, slot in slot_of.items()}, 4: "sub", 3: "noise"}
    for sk, s_ in zip(("smp", "smp2", "smp3"), smps):
        send_keys[s_[0]["id"]] = sk
    for k in send_keys.values():
        P[f"{k}_bus1"] = P[f"{k}_bus2"] = 0
    if CARRY_BUSES:
        for src, key in send_keys.items():
            if (src == 4 and not sub["enabled"]) or (src == 3 and not nz["enabled"]):
                continue
            for b in (0, 1):
                lvl = bus_of.get(src, [0.0, 0.0])[b]
                P[f"{key}_bus{b + 1}"] = int(round(127.0 * (_clamp(lvl, 0.0, 100.0) / 100.0) ** 3))
    serial = False                                  # Filter 1's output goes into Filter 2
    serial2 = False                                 # Filter 2's output goes into Filter 1
    if CARRY_BUSES:
        for slot, fk, fl_on in ((5, "flt1", ph["filter2"]["enabled"]), (6, "flt2", ph["filter"]["enabled"])):       # (in series: into the other filter, which has to be on)
            d = fdest_of.get(slot, 0)
            if d == 3 and fl_on and slot == 5:
                P["flt1_out"] = 3
                serial = True
            elif d == 3 and fl_on and not serial:          # Filter 2 into Filter 1 (the engine runs Filter 2 first); both ways at once is a loop and is not carried
                P["flt2_out"] = 3
                serial2 = True
            elif d == 3 and fl_on:
                crit.append("Voice Filter 2 routed into Filter 1 in series (not carried)")
            elif d in (1, 2):
                P[f"{fk}_out"] = d
            for b in (0, 1):
                P[f"{fk}_bus{b + 1}"] = int(round(127.0 * (_clamp(bus_of.get(slot, [0.0, 0.0])[b], 0.0, 100.0) / 100.0) ** 3))
    under = {}                                                    # voice filter key id -> how far (knob units) its base sits below zero once the static routes are folded in
    flat_filters = set()                                          # voice filters (by key id) whose model leaves the harmonics' levels alone: left open
    def voice_filter_pots(fl, key_id, prefix, label):
        """The engine pots for one Serum voice filter (cutoff law, model, resonance, drive, key tracking)."""
        # Level Out (calibration/dev/probe_vfilter_levelout.py): 40 log10(2 x) dB, 0.5 unity, the engine pot x 128 squared; macro / velocity / note routes folded in
        lo = _clamp(float(fl.get("level_out", 0.5)) + fold[("VoiceFilter", "kParamLevelOut", key_id)], 0.0, 1.0)
        P[f"{prefix}_lvl"] = int(round(_clamp(lo * 128.0, 0, 127)))
        idx, exact = FILTER_MAP.get(fl["model"], (None, False))
        fkey = None if fl["model"] in COMB_LOOP_MODELS else filter_model_key(fl["model"], fl.get("var"))          # the engine's own L6 / H6 comb replaces the older nearest-filter entries
        if fkey in FILTER_MODELS and FILTER_MODELS[fkey].get("bypass_rms_db", 99.0) <= FLAT_FILTER_DB:
            # Diffuser, PZ_SVF and the like: a held saw through the model comes out at the same harmonic levels as with no filter (the fit
            # script's "filter open" distance is within Serum's own noise), so no engine filter is closer than none; the model's phase / time
            # effect is not carried and the importer's A/B gate judges whether that matters.
            flat_filters.add(key_id)
            appr.append(f"{label} {fl['model']} does not change the harmonics' levels in Serum; the engine's filter is left open")
            return
        if fkey in FILTER_MODELS:                                # measured against Serum: the engine filter type that matches, however it is named
            fm = FILTER_MODELS[fkey]
            idx, exact = int(fm["type"]), False
            if fm.get("poor"):
                appr.append(f"{label} {fl['model']}: the nearest engine filter is still {fm['rms_db']:.1f} dB off")
        fallback_ok = bool(os.environ.get("TH_FILTER_FALLBACK"))                    # opt-in: let the importer's Serum gate judge a nearest-filter fallback (a note, not a blocker)
        if idx is None and prefix == "flt2" and fallback_ok:
            appr.append(f"{label} model {fl['model']} unsupported; left open (the gate judges it)")
            return
        if idx is None and prefix == "flt2":
            crit.append(f"{label} model {fl['model']} unsupported; left open")       # half a source through a low-pass that is not that filter is worse than none
            return
        if idx is None and fallback_ok:
            appr.append(f"{label} model {fl['model']} unsupported; LP24 used (the gate judges it)")
            idx = 1
        elif idx is None:
            crit.append(f"{label} model {fl['model']} unsupported; LP24 used")
            idx = 1
        elif not exact and fkey not in FILTER_MODELS:
            appr.append(f"{label} {fl['model']} approximated by {['LP12','LP24','HP12','HP24','BP12','BP24'][idx]}")
        P[f"{prefix}_type"] = idx
        cut_raw = fl["cutoff_norm"] + fold[("VoiceFilter", "kParamFreq", key_id)]
        cut = _clamp(cut_raw, 0, 1)
        if cut_raw < 0:
            under[key_id] = -cut_raw          # the knob sits below zero before the envelope lifts it (a bipolar route's half-depth offset): see the envelope stage
        # A stored key track of 1.0 is full tracking. Serum's filter pivots near the bottom of
        # the keyboard and Tablor's at note 60, so the base cutoff has to move to match.
        key = _clamp(abs(fl["keytrack"]), 0, 1) * CAL["key_scale"]
        pivot = (60 - CAL["key_pivot"]) * key
        reso_pct = _clamp(fl["reso_pct"] + 100.0 * fold[("VoiceFilter", "kParamReso", key_id)], 0, 100)
        if idx == 19:
            # Serum's Reverb1: every delay in it is a multiple of 1 / fc, fc the knob's own cutoff law (no calibration offset), so the knob's note exactly like a comb, the rest to the cents pot;
            # Reso is the loop gain, Var closes the loop's low-pass, Stereo stretches the sides apart (the engine's pots for each; see comb.h processReverb1)
            note_pot = _clamp(cut * CUTOFF_NOTES + pivot - 8, 0, 127)
            P[f"{prefix}_freq"] = int(round(note_pot))
            P[f"{prefix}_cfine"] = int(_clamp(64 + round((note_pot - round(note_pot)) * 100), 0, 127))
            P[f"{prefix}_res"] = round(reso_pct / 100.0 * 127)
            P[f"{prefix}_var"] = round(_clamp(float(fl.get("var") or 0.0) / 100.0 * 127.0, 0, 127))          # Serum's default Var is 0 (measured)
            P[f"{prefix}_rvst"] = round(_clamp(float(fl.get("stereo", 50.0)) / 100.0 * 127.0, 0, 127))
        elif 16 <= idx < 19:
            # Serum's Formant models (engine types 16..18, formant.h): the resonators sit where the measured Freq x Var tables put them and Reso narrows them (bandwidth / (1 + 2 Reso)); the knob's note exactly,
            # like a comb (no calibration offset; the pot is whole semitones, so the rest goes to the cents pot)
            note_pot = _clamp(cut * CUTOFF_NOTES + pivot - 8, 0, 127)
            P[f"{prefix}_freq"] = int(round(note_pot))          # to the nearest semitone: the cents pot spans -64..+63 only (the remainder was up to 99 cents and clamped, a comb up to 36 cents out of tune)
            P[f"{prefix}_cfine"] = int(_clamp(64 + round((note_pot - round(note_pot)) * 100), 0, 127))
            P[f"{prefix}_var"] = round(_clamp(float(fl.get("var") or 0.0) / 100.0 * 127.0, 0, 127))
            P[f"{prefix}_res"] = round(reso_pct / 100.0 * 127)
        elif 8 <= idx < 16:
            # a comb is tuned to the cutoff itself: the knob's note, no calibration offset; the pot is whole semitones, so the rest goes to the cents pot (64 = 0)
            note_pot = _clamp(cut * CUTOFF_NOTES + pivot - 8, 0, 127)
            P[f"{prefix}_freq"] = int(round(note_pot))          # to the nearest semitone: the cents pot spans -64..+63 only (the remainder was up to 99 cents and clamped, a comb up to 36 cents out of tune)
            P[f"{prefix}_cfine"] = int(_clamp(64 + round((note_pot - round(note_pot)) * 100), 0, 127))
            P[f"{prefix}_res"] = round(reso_pct / 100.0 * 127)
            if fl["model"] in COMB_LOOP_MODELS:
                P[f"{prefix}_loop"] = COMB_LOOP_MODELS[fl["model"]][1]
                P[f"{prefix}_var"] = round(_clamp(float(fl.get("var") or 0.0) / 100.0 * 127.0, 0, 127))          # Serum's default Var is 0 (measured)
        else:
            P[f"{prefix}_freq"] = round(_clamp(cut * CUTOFF_NOTES * CAL["cutoff_scale"] + CAL["cutoff_offset"] + pivot - 8 + filter_cutoff_delta(fkey, cut, reso_pct), 0, 127))
            P[f"{prefix}_res"] = filter_res_pot(fl["model"], reso_pct)
            if idx >= 20 and reso_pct > 20.0:
                appr.append(f"{label} {fl['model']}: carried by the engine's one-pole LP 6 / HP 6 (the shape to 0.2 dB without resonance); its resonance ({reso_pct:.0f} %) is not carried")
        P[f"{prefix}_key"] = round(_clamp(key + keyfold[key_id], 0, 1) * 127)
        if fl["keytrack"] < 0:
            note.append(f"negative {label} key tracking not representable")
        drive_pct = _clamp(fl["drive_pct"] + 100.0 * fold[("VoiceFilter", "kParamDrive", key_id)], 0, 100)      # macro, velocity and note routes at their nominal value
        P[f"{prefix}_drive"] = 0 if idx == 19 else filter_drive_pot(fl["model"], drive_pct)
        P[f"{prefix}_gain"] = round(_clamp((interp(REVERB1_DRIVE_DB, drive_pct) if idx == 19 else filter_drive_makeup_db(fl["model"], drive_pct)) / 24.0 * 127.0, 0, 127))

    if f["enabled"] and not bypassed:
        voice_filter_pots(f, 0, "flt", "filter")
    # The second filter: each source has a balance between the two (the engine's per-source Filter Balance); Filter 2 has its own type, cutoff, resonance,
    # drive and key tracking, and follows the filter envelope by its own amount.
    f2 = ph["filter2"]
    reaches2 = {}
    if f2["enabled"] and not bypassed:
        bal = {int(k): v for k, v in ph["balance"].items()}       # (the preset has been through JSON: keys are strings; an int lookup found none and sent every source to Filter 1)
        # A macro, velocity or note route into a source's Filter Balance moves it by that fraction of the balance's whole -100..+100 range, so 2 x the amount on the
        # -1..+1 scale (scratch probe on PD - Early Morning Sunrays: the wavetable layer's balance +100 pulled by a -100 % route on a macro at 83 %; the engine at 2 x
        # (balance 22 of 127) matched Serum's level and octave bands within 1.5 dB, at 1 x (74) it was 5 dB too loud and 20 dB too dark). Folded in at the saved macro position.
        for oid_ in list(bal):
            bal[oid_] = _clamp(bal[oid_] + 2.0 * fold[("RoutingSlot", "kParamFilterBalance", oid_)], -1.0, 1.0)
        pot_bal = lambda src: round(_clamp((bal.get(src, -1.0) + 1.0) * 63.5, 0, 127)) if routed.get(src) else 0
        for oid, slot in slot_of.items():
            P[f"wt{slot}_bal"] = pot_bal(oid)
        if sub["enabled"]:
            P["sub_bal"] = pot_bal(4)
        if nz["enabled"]:
            P["noise_bal"] = pot_bal(3)
        for sk, s_ in zip(("smp", "smp2", "smp3"), smps):
            P[f"{sk}_bal"] = pot_bal(s_[0]["id"])
        reaches2 = {k: P[k] for k in ("wt1_bal", "wt2_bal", "wt3_bal", "sub_bal", "noise_bal", "smp_bal", "smp2_bal", "smp3_bal") if P[k] > 0}
        if reaches2 or serial or serial2:
            voice_filter_pots(f2, 1, "flt2", "filter 2")
            note.append("second voice filter carried (" + ", ".join(f"{k[:-4]} {v / 63.5 - 1:+.1f}" for k, v in reaches2.items()) + (", " if reaches2 else "") + ("in series after filter 1" if serial else "in series before filter 1" if serial2 else "") + ")")
        elif ph["filter2_enabled"]:
            note.append("second voice filter is on but no source is sent to it")

    # ---- envelopes ----------------------------------------------------------
    def under_fold(key_id, depth, env):
        """cutoff(t) = max(0, depth * env(t) - u) where the folded base sits u below zero (a bipolar route's half-depth offset on a low knob: Synth Bass, cutoff 0.20,
        Env2 +100 % bipolar). The engine's base cannot go below zero, so the offset moves into the envelope: depth' = depth - u and every level of the envelope is
        (level - u/depth) / (1 - u/depth), which is exact for the exponential decay to the sustain (the time constant is unchanged); the sustain pot follows."""
        u = under.get(key_id, 0.0)
        if u <= 0 or depth <= 0:
            return depth, env
        if depth <= u:
            note.append(f"filter {key_id + 1}: the envelope never lifts the cutoff above zero (base {-u:.2f} + depth {depth:.2f})")
            return 0.0, env
        r = u / depth
        note.append(f"filter {key_id + 1}: the cutoff base is {-u:.2f} below the knob's range, taken out of the envelope (depth {depth:.2f} -> {depth - u:.2f}, sustain {env['sustain']:.2f} -> {max(0.0, (env['sustain'] - r) / (1 - r)):.2f})")
        return depth - u, dict(env, sustain=max(0.0, (env["sustain"] - r) / (1 - r)))

    P["vca_a"], P["vca_d"], P["vca_s"], P["vca_r"] = pot_env(ph["envs"][0])
    P["vca_hold"] = pot_hold(ph["envs"][0])
    flt_routes = [r for r in routes if r[1] == ("VoiceFilter", "kParamFreq", 0) and 0 not in flat_filters]
    if flt_routes and not bypassed:
        tot = Counter()
        for e, _, a in flt_routes:
            tot[e] += a
        feg = max(tot, key=lambda e: abs(tot[e]))
        depth, env_u = under_fold(0, tot[feg], ph["envs"][feg])
        P["flt_a"], P["flt_d"], P["flt_s"], P["flt_r"] = pot_env(env_u, CAL.get("flt_decay_mult", 1.0))
        P["flt_hold"] = pot_hold(env_u)
        P["flt_env"] = round(_clamp(64 + 63 * depth * CUTOFF_NOTES / FILTER_WIDTH * CAL["flt_env_scale"], 0, 127))
        if len(tot) > 1:
            appr.append("only the strongest of several envelope->cutoff routes kept")
    else:
        P["flt_env"] = 64                     # no filter envelope depth
    f2_routes = [r for r in routes if r[1] == ("VoiceFilter", "kParamFreq", 1) and 1 not in flat_filters]
    f2_me = None
    if (reaches2 or serial or serial2) and f2_routes:
        tot2 = Counter()
        for e, _, a in f2_routes:
            tot2[e] += a
        e2 = max(tot2, key=lambda e: abs(tot2[e]))
        depth2, env2_u = under_fold(1, tot2[e2], ph["envs"][e2])
        P["flt2_env"] = round(_clamp(64 + 63 * depth2 * CUTOFF_NOTES / FILTER_WIDTH * CAL["flt_env_scale"], 0, 127))
        if not flt_routes:
            P["flt_a"], P["flt_d"], P["flt_s"], P["flt_r"] = pot_env(env2_u, CAL.get("flt_decay_mult", 1.0))     # the one filter envelope is Filter 2's
            P["flt_hold"] = pot_hold(env2_u)
            feg = e2
        elif e2 != feg:
            # Filter 2 has its own envelope: a spare modulation envelope pointed at "Filter 2 Freq" (same units as flt2_env, its own ADSR); if it loses its place below,
            # Filter 2 follows the filter envelope as before
            f2_me = (e2, tot2[e2] * CUTOFF_NOTES / FILTER_WIDTH * CAL["flt_env_scale"])
    synced = {o["id"] for o in keep if any(w["mode"] == "kSync" for w in o["warp"])}
    # Routes into a carried Granular oscillator's knobs that the engine cannot move (an unsupported setting, or a source it has no route for) are a sound gap, like the
    # setting itself. Density / Grain Length / Scan Rate are carried: macro, wheel, velocity and note routes folded in, LFO and envelope routes through the slot's destinations.
    for m in ph["mods"]:
        gid = m["dest_id"]
        if gid in gslot and abs(m["amount_pct"]) >= 5.0 and ((m["dest_type"] == "GranularOsc" and m["dest_param"] not in ("kParamDensity", "kParamGrainLength", "kParamRandomPitch"))
                                                            or (m["dest_type"] == "Oscillator" and m["dest_param"] in ("kParamScanRange", "kParamLoopStart", "kParamLoopEnd"))):
            if not (m["dest_param"] in GRAN_FOLDED_PARAMS and (25 <= m["source"] <= 32 or m["source"] in (1, 16, 17))):         # a static route into Start / Position / a Random amount is folded in
                msg = f"osc {'ABC'[gid]} (granular): a route into {m['dest_param'][6:]} not carried"
                if msg not in crit:
                    crit.append(msg)
    mod_routes = []
    for e, key, a in routes:
        # Serum addresses oscillators by id, and they may sit in any Tablor slot.
        slot, dest = slot_of.get(key[2]), None
        if key[0] == "WTOsc" and key[1] == "kParamTablePos" and slot:
            dest = f"WT{slot} Pos"
        elif key[0] == "WTOsc" and key[1] == "kParamWarp" and slot and key[2] in synced:
            dest = f"WT{slot} Sync"
        elif key[0] == "WTOsc" and key[1] == "kParamWarp" and slot and P.get(f"wt{slot}_xw") and f"wt{slot}" not in ph.get("xw_fixed", ()):
            dest = f"WT{slot} Warp"
        elif key[0] == "Oscillator" and key[1] == "kParamVolume" and key[2] in sslot:
            dest = f"Smp{sslot[key[2]]} Level"
        elif key[0] == "Oscillator" and key[1] == "kParamVolume":
            dest = f"WT{slot} Level" if slot else {3: "Noise Level", 4: "Sub Level"}.get(key[2])
        elif key[0] == "Oscillator" and key[1] in PITCH_ROUTE_ST and slot:
            dest, a = f"WT{slot} Pitch", a * PITCH_ROUTE_ST[key[1]] / 48.0          # a pitch envelope (a kick's drop): semitones, 48 per unit of the route
        elif key[0] == "FXDistortion" and key[1] == "kParamWet":
            dest = "Dist Wet"
        elif key[0] == "FXFilter" and key[1] == "kParamWet":
            dest = "FX Filter Wet"
        elif key[0] == "FXComp" and key[1] == "kParamWet":
            dest = "Comp Wet"
        elif key[0] == "FXUtils" and key[1] == "kParamLevelOut":
            dest = ("Util Out", "Bus1 Out", "Bus2 Out")[key[2]]
        elif key[0] == "FXEQ":
            dest = fxmap.eq_mod_plan(ph.get("fx_nodes", []), ph["mods"], ph["macros"], 0)["dest"].get((key[2], key[1]))
        elif key[:2] in GRAN_ROUTE_KEYS and key[2] in gslot:
            dest = f"Smp{gslot[key[2]]} {GRAN_ROUTE_NAME[key[1]]}"
        if dest:
            mod_routes.append((abs(a), e, dest, a))
        elif key not in (("VoiceFilter", "kParamFreq", 0), ("VoiceFilter", "kParamFreq", 1)):
            other.append((f"env{e+1}", key, a))

    # An envelope that is an oscillator's only level comes first: losing a filter
    # sweep changes a sound, losing this silences part of it.
    def level_pot(dest):
        pot = {"Sub Level": "sub_level", "Noise Level": "noise_level"}.get(dest)
        if not pot and dest.startswith("Smp") and dest.endswith(" Level"):
            pot = "smp_level" if dest[3] == "1" else f"smp{dest[3]}_level"
        elif not pot and dest.endswith(" Level"):
            pot = f"wt{dest[2]}_level"
        return pot

    def needed(route):
        pot = level_pot(route[2])
        return route[3] > 0 and pot is not None and P[pot] == 0

    if f2_me:
        mod_routes.append((abs(f2_me[1]), f2_me[0], "Filter 2 Freq", f2_me[1]))
    mod_routes.sort(key=lambda r: (needed(r), r[0]), reverse=True)
    if f2_me and any(r[2] == "Filter 2 Freq" for r in mod_routes[:MOD_ENVS]):
        P["flt2_env"] = 64                                    # its own envelope carries the sweep
    elif f2_me:
        P["flt2_env"] = round(_clamp(64 + 63 * f2_me[1], 0, 127))
        appr.append("Filter 2 follows the envelope Filter 1 uses, not its own (the spare envelopes are taken)")
    for n, (_, e, dest, a) in enumerate(mod_routes[:MOD_ENVS], 1):
        P[f"me{n}_a"], P[f"me{n}_d"], P[f"me{n}_s"], P[f"me{n}_r"] = pot_env(ph["envs"][e])
        P[f"me{n}_hold"] = pot_hold(ph["envs"][e])
        if dest == "Noise Level":
            a *= 10 ** (noise_db / 40)           # the route moves the knob and the gain is its square (calibration/dev/probe_noise_route.py): the level offset is half in dB
        P[f"me{n}_dst"], P[f"me{n}_amt"] = ME_DST[dest], round(_clamp(64 + 63 * a, 0, 127))
    if len(mod_routes) > MOD_ENVS:
        appr.append(f"{len(mod_routes) - MOD_ENVS} extra envelope route(s) dropped (the engine has {MOD_ENVS})")
        for _, _, dest, a in mod_routes[MOD_ENVS:]:
            if a > 0 and level_pot(dest) and P[level_pot(dest)] == 0:
                P[level_pot(dest)] = round(127 * _clamp(a * MOD_LEVEL_HOLD, 0, 1))

    other = map_lfos(ph, P, other, slot_of, appr, note, gslot, sslot, note_routes)   # the LFO routes the engine's LFOs can carry
    audible = [o for o in other if abs(o[2]) >= 0.25 and o[1][0] in ("VoiceFilter", "WTOsc", "Oscillator")]
    if audible:
        appr.append(f"{len(audible)} velocity/LFO route(s) >=25% not carried (an LFO beyond the engine's four, or a destination it lacks)")

    # ---- velocity -> amplitude ---------------------------------------------------
    # Serum's loudness does not depend on the velocity unless a route puts it there (a plain saw is flat from velocity 20 to 127), and a velocity -> Voice Amp route is linear in
    # the velocity (20 log10(vel / 127) at 100 %). The engine's "Serum" velocity law is that, anchored at velocity 100; VCA Velocity is the route's depth.
    for m in ph["mods"]:
        if m["dest_type"] == "Global" and m["dest_param"] == "kParamVoiceAmp" and m["source"] == 16 and m["amount_pct"] > 0:
            P["vca_vel"] = max(P["vca_vel"], round(_clamp(m["amount_pct"] / 100.0, 0.0, 1.0) * 127))
    # ---- master -------------------------------------------------------------
    if CAL["master_db0"] is not None:
        m = ph.get("master")
        want = (CAL["master_db0"] + CAL["master_slope"] * math.log10(max(m, 1e-4))
                if m is not None else CAL["master_default_db"])
        P["volume"] = pot_volume(want)
        short = want - 20 * math.log10((P["volume"] / 127) ** 2 * MASTER_MAX + 1e-9)
        if short > 3:
            appr.append(f"about {short:.0f} dB quieter than Serum (Tablor volume is at maximum)")

    # ---- voice --------------------------------------------------------------
    if ph["porta_s"] is not None and ph["porta_s"] > 0.002:
        P["glide_mode"] = 2
        P["glide"] = round(_clamp(math.log(ph["porta_s"] / 0.001) / math.log(2000) * 127, 0, 127))
    # ---- filter fit -----------------------------------------------------------
    note += apply_filter_fit(ph["name"], P)
    note += apply_width_fit(ph["name"], P)
    # ---- FX block -------------------------------------------------------------
    fx_p, fx_notes, fx_info = fxmap.map_fx(ph["name"], ph.get("fx_nodes", []), ctx={"mods": ph["mods"], "macros": ph["macros"], "fxf_lfo": True, "rack": 0, "rack_nodes": ph.get("fx_nodes", [])})
    t_out = fx_p.pop("comp_thresh_out_db", None)
    cplan = fxmap.CONV_PLANS.pop(ph["name"], None)
    if cplan is not None:                                  # the Convolution reverb's impulse response, written as a set beside the samples (sample_export.write_ir)
        digest = hashlib.sha1(cplan["audio"].round(6).tobytes() + repr((cplan["rate"], round(cplan["gain_db"], 3))).encode()).hexdigest()[:10]
        cdest = wt_out.parent / "Samples" / subdir / f"conv_{digest}.tbs"
        if not cdest.exists():
            SE.write_ir(cplan["audio"], cplan["rate"], cplan["gain_db"], cdest)
        fx_p["conv_set"] = f"{MOVE_SAMPLE_ROOT}/{subdir}/{cdest.name}"
    fx_p_extra = {k: fx_p.pop(k) for k in ("comp_thresh2_out_db", "comp_thresh3_out_db") if k in fx_p}
    P.update(fx_p)
    if fx_info.get("eq_pins_dropped"):                     # the EQ bands moved by routes stayed static (fxmap.map_eq): take the routes to them off the matrix
        for pre in ("me", "lr"):
            for n in range(1, 9):
                if P.get(f"{pre}{n}_dst", 0) in range(ME_DST["EQ1 Freq"], ME_DST["EQ4 Gain"] + 1):
                    P[f"{pre}{n}_dst"], P[f"{pre}{n}_amt"] = 0, 64
    if fx_info.get("conv_level_db") and CAL["master_db0"] is not None:
        # a short Convolution IR carried as EQ bands (its shape, mean removed) also changes the level (IpTrim and the IR's gain): take it off the closed-form master
        P["volume"] = pot_volume(20 * math.log10((P["volume"] / 127) ** 2 * MASTER_MAX + 1e-9) - fx_info["conv_level_db"])
    if t_out is not None:
        # the threshold was measured at Serum's output; the engine's compressor sits before the master gain, so take that gain (at the volume the
        # closed-form law gives, before any loudness fit) off it
        g_db = 20 * math.log10((P["volume"] / 127) ** 2 * MASTER_MAX + 1e-9)
        # The thresholds were measured at the probe preset's default master; Serum's master comes after its effects, so a preset with another master has
        # the compressor working at a level that many dB lower or higher at the output (the output is proportional to the master: calibration/dev/stage_audit.py)
        m_db = master_vs_default_db(ph.get("master"))
        P["comp_thresh"] = int(round(_clamp((t_out + m_db - g_db + 90.0) / 120.0, 0.0, 1.0) * 127))
        for k, key in (("comp_thresh2_out_db", "comp_thresh2"), ("comp_thresh3_out_db", "comp_thresh3")):
            if k in fx_p_extra:
                P[key] = int(round(_clamp((fx_p_extra[k] + m_db - g_db + 90.0) / 120.0, 0.0, 1.0) * 127))
    note += fx_notes
    dyn = fxmap.dynamic_filter(ph.get("fx_nodes", []), {"mods": ph["mods"], "macros": ph["macros"], "fxf_lfo": True})
    if dyn:
        note += apply_filter2(P, dyn, ph, feg if (flt_routes and not bypassed) else None)
    note += apply_chain_fit(ph["name"], P)
    # The FX switches are part of the preset: On for the stages this sound uses, Off for the rest, and the
    # whole block On. A preset load only sets the keys its state holds, so writing all five resets them
    # whenever another preset is chosen. A stage that is Off here has no mix or no bands, so the sound is
    # the same either way (params_sig leaves them out for that reason).
    P["fx_on"] = 1
    P["eq_on"] = int(any(P[f"eq{n}_type"] for n in range(1, 5)) or any(P.get(f"eq{t}{n}_type", 0) for t in "ms" for n in range(1, 5)))
    P["wide_on"] = int(P["fx_wide"] > 0)
    P["dly_on"] = int(P["dly_mix"] > 0 or P.get("dly2_mix", 0) > 0)
    P["rev_on"] = int(P["rev_mix"] > 0 or (P.get("conv_mix", 0) > 0 and bool(P.get("conv_set"))))      # the Convolution reverb shares the reverb stage's switch
    if CARRY_BUSES:
        note += map_bus_racks(ph, P, feg if (flt_routes and not bypassed) else None)
    # The performance knobs (Decay macro, Drive, the two shelves) are neutral in every preset, written out
    # so that loading a preset puts them back.
    P.update({"decay": 64, "drive": 0, "lo_shelf": 64, "hi_shelf": 64})
    note += apply_tune_fit(ph["name"], P)
    note += apply_stereo_fit(ph["name"], P)
    if ph.get("bus_fx") and not CARRY_BUSES:
        note.append(f"{ph['bus_fx']} FX in the two bus racks not carried")
    tier = "C" if crit else "B" if appr else "A"
    return {"name": ph["name"], "tier": tier, "critical": crit, "approx": appr, "notes": note,
            "missing_tables": sorted(set(missing)), "fx": ph["fx"], "fx_info": fx_info, "params": P, "paths": paths, "unsupported_warps": unsup_warps}


BUS_KEYS = [k for k in fxmap.fx_defaults() if k != "fx_space"]


def map_bus_racks(ph: dict, P: dict, voice_env=None) -> list[str]:
    """The FX bus racks that some source sends to, as the engine's bus pots (state keys "b1." / "b2."): each rack mapped as the main one is (the importer measures its reverb,
    delay and width under the name '<preset>#busN'), its compressor thresholds taken to the engine's level the same way. A send into an empty rack is a plain copy of the source."""
    notes = []
    sends = [k for k in P if k.endswith(("_bus1", "_bus2")) and P[k] > 0]

    def bus_volume(b):
        # Serum's bus Volume (Global kParamFXBus1Vol / 2Vol, 0..2, unwritten = 0.5) is a linear gain on what the bus returns, after its rack: 2 x the knob against the default
        # (an oscillator sent only to bus 1 measured -13.8 / -19.8 / -33.8 / -55.0 dB at 1.0 / 0.5 / 0.1 / 0.0087). The engine's rack output gain (util_out: 4 x (pot / 127)^2,
        # 0 = unity) is that gain; KIT - Pitched Up Layer Kit returns its bus at 0.0087 (-35 dB), which played at full level.
        bv = (ph.get("bus_vol") or [None, None])[b - 1]
        if bv is None or abs(bv - 0.5) < 1e-3:
            return
        if P.get(f"b{b}.util_out", 0) > 0:
            notes.append(f"FX bus {b}: Volume {bv:.2f} not carried (the rack's output gain carries a moving Utils Level Out)")
            return
        bv = _clamp(bv, 0.0, 2.0)
        P[f"b{b}.util_out"] = max(1, int(round(127 * math.sqrt(bv / 2.0))))
        notes.append(f"FX bus {b}: Volume {bv:.2f} carried as {20 * math.log10(max(2 * bv, 1e-4)):+.1f} dB on what the bus returns")

    for b in (1, 2):
        nodes = ph.get("bus_nodes", [[], []])[b - 1]
        live = [k for k in sends if k.endswith(f"_bus{b}")]
        if live and any("FXReverb" in n and (n["FXReverb"].get("plainParams") or {}).get("kParamWet", 0.0) >= 99.9
                        and (n["FXReverb"].get("plainParams") or {}).get("kParamLevelOut", 1.0) <= 0.0005 for n in nodes):
            for k in live:                              # a reverb that is all wet with its Level Out at 0 makes no sound, and neither does the bus behind it (Bass - Gravity's)
                P[k] = 0
            notes.append(f"FX bus {b} is muted by an all-wet reverb with Level Out 0; its sends are dropped")
            continue
        if not live:
            if nodes:
                notes.append(f"FX bus {b} has {len(nodes)} FX but no source sends to it")
            continue
        if not nodes:
            notes.append(f"FX bus {b}: sent {', '.join(k.split('_')[0] for k in live)}, rack empty (a parallel copy)")
            bus_volume(b)
            continue
        fx_p, fx_notes, _ = fxmap.map_fx(f"{ph['name']}#bus{b}", nodes, ctx={"mods": ph["mods"], "macros": ph["macros"], "rack": b, "rack_nodes": nodes})
        t_out = fx_p.pop("comp_thresh_out_db", None)
        extra = {k: fx_p.pop(k) for k in ("comp_thresh2_out_db", "comp_thresh3_out_db") if k in fx_p}
        if t_out is not None:
            g_db = 20 * math.log10((P["volume"] / 127) ** 2 * MASTER_MAX + 1e-9)
            m_db = master_vs_default_db(ph.get("master"))
            fx_p["comp_thresh"] = int(round(_clamp((t_out + m_db - g_db + 90.0) / 120.0, 0.0, 1.0) * 127))
            for k, key in (("comp_thresh2_out_db", "comp_thresh2"), ("comp_thresh3_out_db", "comp_thresh3")):
                if k in extra:
                    fx_p[key] = int(round(_clamp((extra[k] + m_db - g_db + 90.0) / 120.0, 0.0, 1.0) * 127))
        # A Filter FX that the filter envelope moves is the engine's Filter stage in a rack, as in the main one (fxmap.filter_bands leaves it to that stage and
        # no static EQ band stands in for it): left out here, the EQs behind it, set to lift what it takes away, boost the whole distorted signal (Lead - Other
        # Side's bus 1: LP 24 -> +18 dB shelf at 15 kHz, +29 dB too much above 10 kHz).
        dyn = fxmap.dynamic_filter(nodes, {"mods": ph["mods"], "macros": ph["macros"], "rack": b})
        if dyn:
            scratch: dict = {}
            fnotes = apply_filter2(scratch, dyn, ph, voice_env if voice_env is not None else (-1 if P.get("fxf_on") else None))
            fx_p.update({k: v for k, v in scratch.items() if k.startswith("fxf_")})
            if voice_env is None and not P.get("fxf_on"):
                P.update({k: v for k, v in scratch.items() if k in ("flt_a", "flt_d", "flt_s", "flt_r")})      # no voice filter uses the envelope: the stage takes the Filter FX's
            notes += [f"FX bus {b}: {n}" for n in fnotes]
        fx_p["eq_on"] = int(any(fx_p.get(f"eq{n}_type", 0) for n in range(1, 5)) or any(fx_p.get(f"eq{t}{n}_type", 0) for t in "ms" for n in range(1, 5)))
        fx_p["wide_on"] = int(fx_p.get("fx_wide", 0) > 0)
        fx_p["dly_on"] = int(fx_p.get("dly_mix", 0) > 0 or fx_p.get("dly2_mix", 0) > 0)
        fx_p["rev_on"] = int(fx_p.get("rev_mix", 0) > 0)
        for k in BUS_KEYS + ["eq_on", "wide_on", "dly_on", "rev_on", "mwidth", "mbal"]:
            if k in fx_p:
                P[f"b{b}.{k}"] = fx_p[k]
        notes.append(f"FX bus {b} carried: {', '.join(k.split('_')[0] for k in live)} sent")
        notes += [f"FX bus {b}: {n}" for n in fx_notes if not n.startswith("Utils carried")]
        if fx_p.get("mwidth", 64) != 64:
            notes.append(f"FX bus {b}: Utils carried as the rack's own width {fx_p['mwidth'] / 64 * 100:.0f} %")
        if fx_p.get("monohz", 0):
            notes.append(f"FX bus {b}: Utils mono-below in a bus rack not carried (the engine's mono filter is for the whole mix)")
        bus_volume(b)
    return notes


# The Filter FX stage's cutoff against Serum's, measured model by model (calibration/dev/probe_fxf_static.py, merged by fit_fxf_cutoff.py): the engine model whose type stands in
# (Serum's default type is a 6 dB/octave low-pass, closer to an L12 than to the MgL24 it used to be given) and the semitones the formula below is short of putting the filter's
# -10 dB point where Serum's is: +2 to +4 for MgL18, about -2 for MgL24 and MgL12, +10 for the default. A model with no entry keeps the formula alone.
FXF_CUTOFF_FILE = REPO / "calibration/fxf_cutoff.json"
FXF_CUTOFF: dict = json.loads(FXF_CUTOFF_FILE.read_text(encoding="utf-8")) if FXF_CUTOFF_FILE.exists() else {}


def apply_filter2(P: dict, dyn: dict, ph: dict, feg1) -> list[str]:
    """The envelope-moved Filter FX as the engine's Filter FX stage (after the distortion; its cutoff follows the filter envelope), cutoff law and models as for the voice filter."""
    comb = dyn["model"] in fxmap.FX_COMB_MODELS
    fit = None if comb else FXF_CUTOFF.get(dyn["model"])
    model = fit["engine"] if fit else "MgL24" if dyn["model"] == "default" else dyn["model"]
    fkey = filter_model_key(model, None)
    idx, _ = FILTER_MAP.get(model, (None, False))
    if fkey in FILTER_MODELS:
        idx = int(FILTER_MODELS[fkey]["type"])
    if idx is None:
        return [f"Filter FX model {model} not carried"]
    cut = _clamp(dyn["norm"], 0, 1)
    P["fxf_on"] = 1
    if comb:
        # Serum's comb / flange / phaser Filter FX run the voice filter's laws (comb.h), tuned to the knob's note exactly: whole semitones on the pot, the remainder in cents (fxf_cfine, 64 = 0)
        note_pot = _clamp(cut * CUTOFF_NOTES - 8, 0, 127)
        P["fxf_type"] = 0
        P["fxf_vsk"] = 7 + fxmap.FX_COMB_MODELS.index(dyn["model"])
        P["fxf_freq"] = int(round(note_pot))
        P["fxf_cfine"] = int(_clamp(64 + round((note_pot - round(note_pot)) * 100), 0, 127))
        P["fxf_res"] = round(_clamp(dyn["reso"], 0.0, 100.0) / 100.0 * 127)
        P["fxf_drive"] = round(_clamp(dyn.get("drive", 0.0), 0.0, 100.0) / 100.0 * 127)       # a plain gain on these models (fx.h serumModelGain)
    else:
        P["fxf_type"] = {20: 8, 21: 9}.get(idx, min(idx, 7))    # the one-pole LP 6 / HP 6 are the FX filter's types 8 / 9; a voice comb index (8..19) is clamped to 7 as the 8-type enum always did
        corr = interp([tuple(x) for x in fit["corr"]], cut) if fit else 0.0
        P["fxf_freq"] = round(_clamp(cut * CUTOFF_NOTES * CAL["cutoff_scale"] + CAL["cutoff_offset"] - 8 + filter_cutoff_delta(fkey, cut) + corr, 0, 127))
        P["fxf_res"] = filter_res_pot(model, dyn["reso"])
    P["fxf_wet"] = round(_clamp(dyn["wet"] / 100.0, 0.0, 1.0) * 127)
    if not dyn["envs"]:
        out = [f"Filter FX carried as the effects block's filter: {model}"
               + (f", moved by LFO(s) {', '.join(str(s - 5) for s in sorted(set(dyn['lfos'])))} (route to FX Filter Freq)" if dyn["lfos"] else "")
               + (f", Wet {dyn['wet']:.0f} %" + (" moved by " + ", ".join([f"envelope {s - 1}" for s in sorted(set(dyn['wet_envs']))] + [f"LFO {s - 5}" for s in sorted(set(dyn['wet_lfos']))]) if dyn["wet_envs"] or dyn["wet_lfos"] else "") if dyn["wet"] < 99.0 or dyn["wet_envs"] or dyn["wet_lfos"] else "")]
    else:
        e = max(dyn["envs"], key=lambda k: abs(dyn["envs"][k]))
        P["fxf_env"] = round(_clamp(64 + 63 * dyn["envs"][e] * CUTOFF_NOTES / FILTER_WIDTH * CAL["flt_env_scale"], 0, 127))
        out = [f"Filter FX carried as the effects block's filter: {model}, envelope {e + 1} x{dyn['envs'][e]:.2f}" + (", and LFO route(s)" if dyn["lfos"] else "")]
        if feg1 is None:
            P["flt_a"], P["flt_d"], P["flt_s"], P["flt_r"] = pot_env(ph["envs"][e], CAL.get("flt_decay_mult", 1.0))
            P["flt_hold"] = pot_hold(ph["envs"][e])
        elif feg1 != e:
            out.append("the Filter FX follows the voice filter's envelope, not the one it uses in Serum")
        if len(dyn["envs"]) > 1:
            out.append("only the strongest of several envelopes on the Filter FX kept")
    if dyn["ignored"]:
        out.append("Filter FX moved by a source the engine does not have (velocity/aftertouch), left out")
    return out


def trim_for_headroom(m: dict, move_root: Path) -> None:
    """Matching Serum's level can push a chord past full scale. Tablor's output clipper
    rounds that off, which is the point, but its shoulder runs out about +4 dB over. Play
    the preset through the real engine and turn it down only if a full-velocity chord
    gets that far. Skipped, with a note in the report, if calibration/tablor_cli.exe has
    not been built."""
    cli = REPO / "calibration/tablor_cli.exe"
    if not cli.exists():
        m["notes"].append("not checked for clipping: calibration/tablor_cli.exe is not built")
        return
    chords = [[48], [60]] if m["params"]["voice_mode"] == 1 else [[48, 55, 60, 63], [60, 67, 72, 75]]
    start = m["params"]["volume"]
    with tempfile.TemporaryDirectory() as td:
        bf, rf = Path(td, "b.txt"), Path(td, "o.raw")
        for _ in range(16):
            bf.write_text(blob(m), encoding="utf-8", newline="\n")
            clipped = False
            for notes in chords:
                r = subprocess.run([str(cli), str(move_root), str(bf), str(rf), "1.5", "1.2", "127",
                                    ",".join(map(str, notes)), "1"], capture_output=True, timeout=120)
                if r.returncode:
                    m["notes"].append(f"clipping check failed: {r.stderr.decode(errors='replace')[:80]}")
                    return
                raw = rf.read_bytes()
                x = struct.unpack(f"<{len(raw) // 4}f", raw)
                clipped |= max(map(abs, x), default=0.0) >= 0.999
            if not clipped or m["params"]["volume"] < round(20 / POT_SCALE):
                break
            m["params"]["volume"] = max(0, m["params"]["volume"] - max(1, round(5 / POT_SCALE)))
    if m["params"]["volume"] != start:
        drop = 40 * math.log10(m["params"]["volume"] / start)
        m["notes"].append(f"volume trimmed {drop:.1f} dB so a chord at full velocity stays on the clipper's shoulder")


def blob(m: dict) -> str:
    parts = [f"{k}={v}" for k, v in m["params"].items()]
    parts += [f"{k}={v}" for k, v in m["paths"].items()]
    mc = m.get("macro")
    if mc and mc["routes"]:
        parts.append("mac=" + ",".join(f"{k}:{key}:{travel:.1f}" for k, key, travel in mc["routes"]))
        parts.append("macn=" + "|".join(mc["names"]))
    return "TBLR2;" + ";".join(parts) + ";"


def unsupported_reasons(m: dict) -> list:
    """What stops a converted preset being a whole translation: an audible gap (tier C), or an effect in its chain that TinyHouse has no
    stage for."""
    why = list(m["critical"])
    why += [x for x in m["notes"] if "not carried" in x]
    return why


# ---------------------------------------------------------------------------
def default_serum_tables():
    """Serum 2's own Tables folder, where the factory wavetables a preset names live (a pack holds only its own). Without it they fall back to Init."""
    try:
        import serum_paths
        return serum_paths.SERUM_TABLES if serum_paths.SERUM_TABLES.is_dir() else None
    except Exception:
        return None


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("src", type=Path, help=".SerumPack zip or folder of .SerumPreset files")
    ap.add_argument("-o", "--out", type=Path, default=Path("out"))
    ap.add_argument("--serum-tables", type=Path, help="Serum 2 'Tables' folder, to resolve factory wavetables")
    ap.add_argument("--wt-subdir", default="Deep House", help="folder under Wavetables/ on the Move")
    ap.add_argument("--bank", default="", help="bank (a folder under the module's presets) to put the presets in; default: loose files, the 'User' bank")
    ap.add_argument("--supported-only", action="store_true",
                    help="keep only presets TinyHouse can carry whole: no critical gap and every effect in the chain carried")
    a = ap.parse_args()

    out: Path = a.out
    wt_out = out / "move/data/UserData/UserLibrary/Wavetables"
    pre_out = out / "move/data" / MOVE_PRESET_DIR / a.bank
    for d in (wt_out, pre_out):
        d.mkdir(parents=True, exist_ok=True)

    presets, tables = extract(a.src, out)
    if not presets:
        sys.exit("No .SerumPreset files found")
    for t in tables.values():                                  # embedded wavetables
        dest = wt_out / a.wt_subdir / t.name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(t, dest)
    print(f"{len(presets)} presets, {len(tables)} packaged wavetables")

    # Stage 2
    used: set[str] = set()
    wrapped_presets = []
    for p in presets:
        header, tree = decode_preset_file(p)
        v = wrap_preset(physical(tree, header))
        # The file name is unique and is what the calibration files (FX fingerprints, fits) are keyed
        # by. Headers can repeat: "Pad - Nu Aspect 2.SerumPreset" is headed "Pad - Nu Aspect", and
        # naming by header swapped that pair, so each took the other's fingerprint and fit.
        name = ascii_name(p.stem)
        n = 2
        while name.lower() in used:
            name, n = f"{ascii_name(p.stem)} {n}", n + 1
        used.add(name.lower())
        v["preset_name"] = name
        v["serum2move"]["name"] = name
        wrapped_presets.append(v)

    # Stage 3
    results, skipped = [], []
    for v in sorted(wrapped_presets, key=lambda w: w["preset_name"]):
        m = map_to_tablor(v, tables, a.serum_tables or default_serum_tables(), wt_out, a.wt_subdir)
        trim_for_headroom(m, out / "move")
        m["notes"] += apply_level_fit(m["name"], m["params"])
        why = unsupported_reasons(m)
        if a.supported_only and why:
            skipped.append((m["name"], why))
            continue
        name = ascii_name(m["name"])[:40]
        (pre_out / f"{name}.json").write_text(
            json.dumps({"name": name, "module": "tinyhouse", "version": 1, "state": blob(m)}) + "\n",
            encoding="utf-8")
        results.append(m)

    # Report
    if a.supported_only:
        (out / "skipped.md").write_text("\n".join(["# Presets not imported (not fully supported)", ""] + [f"- {n}: {'; '.join(w)}" for n, w in skipped]), encoding="utf-8")
        print(f"--supported-only: kept {len(results)}, skipped {len(skipped)} (see {out / 'skipped.md'})")
    tiers = Counter(r["tier"] for r in results)
    gaps = Counter(re.sub(r"[\d.+-]+", "#", x).split(" (")[0] for r in results for x in r["critical"] + r["approx"])
    miss = Counter(t for r in results for t in r["missing_tables"])
    fx = Counter(f for r in results for f in set(r["fx"]))
    carried = {"EQ": sum(1 for r in results if r["params"]["eq1_type"] or r["params"]["eq2_type"]),
               "Delay": sum(1 for r in results if r["params"]["dly_mix"]),
               "Reverb": sum(1 for r in results if r["params"]["rev_mix"]),
               "Width": sum(1 for r in results if r["params"]["fx_wide"])}
    not_carried = Counter(k.strip() for r in results for x in r["notes"] if x.startswith("not carried: ") for k in x[13:].split(","))
    eq_err = [r["fx_info"]["eq_rms_db"] for r in results if "eq_rms_db" in r["fx_info"]]
    (out / "report.json").write_text(json.dumps(results, indent=1), encoding="utf-8")
    lines = [f"# Conversion report ({len(results)} presets)", "",
             f"Engine fidelity: A (faithful) {tiers['A']}, B (close) {tiers['B']}, C (compromised) {tiers['C']}", "",
             f"Presets with an unresolved wavetable (fall back to Init): {sum(1 for r in results if r['missing_tables'])}",
             f"Unique wavetables referenced but not found: {len(miss)} (pass --serum-tables to resolve)", "",
             "## Most common gaps", *[f"- {n}x {g}" for g, n in gaps.most_common(15)], "",
             "## FX: what the preset has, and what TinyHouse now does with it",
             "Carried by the engine's own FX block (presets where it is on): " + ", ".join(f"{k} {n}" for k, n in carried.items()),
             "Not carried (presets with each enabled): " + ", ".join(f"{k} {n}" for k, n in not_carried.most_common()),
             f"EQ bands reduced to the engine's four: {len(eq_err)} presets, worst rms error {max(eq_err, default=0):.1f} dB, median {sorted(eq_err)[len(eq_err) // 2] if eq_err else 0:.1f} dB",
             "All FX in the packs, for reference: " + ", ".join(f"{f} {n}" for f, n in fx.most_common()), "",
             "## Per preset", "| tier | preset | critical | approx | notes |", "|---|---|---|---|---|"]
    for r in sorted(results, key=lambda r: (r["tier"], r["name"])):
        lines.append(f"| {r['tier']} | {r['name']} | {'; '.join(r['critical'])} | {'; '.join(r['approx'])} | {'; '.join(r['notes'])} |")
    (out / "report.md").write_text("\n".join(lines), encoding="utf-8")
    print("\n".join(lines[:22]))
    print(f"\nCopy {out / 'move/data/UserData'} to /data/UserData on the Move. Report: {out / 'report.md'}")


if __name__ == "__main__":
    main()
