#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 Mathew Taylor. This file is part of TinyHouse's Serum 1 import and uses the Serum 1 reader of serum2vital
# (https://github.com/btesser/serum2vital, GPL-3.0-or-later, vendored in converter/s1reader/). See THIRD-PARTY.md and LICENSE-GPL-3.0.
"""Serum 1 presets (.fxp) -> the tree a Serum 2 preset decodes to, so the Serum 2 converter (deephouse2move.physical / map_to_tablor) takes them as they are.

    header, tree, notes = serum1_import.tree_from_fxp("Bass - Foo.fxp")

Serum 2 is Serum 1 grown: the same oscillators, envelopes, LFOs, matrix and effects, kept in Serum 1's display units, so most of this is renaming. The reader
(s1reader/serum1.py) gives each of Serum 1's 299 parameters normalised 0..1, the matrix, the LFO shapes and switches; serum_params / serum_tables give the
display ranges and menu orders read back from the Serum 1 plugin. Laws not stored the same way in the two formats are taken from s1reader's measured curves
(envelope times 32 n^5 s, LFO rate 100 n^4 Hz, compressor times 1000 n^2 ms, ...). What has no place in a Serum 2 tree is listed in `notes`.

Audio kept inside the .fxp: after the settings comes one more zlib stream holding oscillator A's table frames, then B's (2048-sample float frames), then the noise
sample (float, planar left / right, 44.1 kHz); their byte counts are at 0x4968 (A), 0x496C (B) and 0x5544 (noise, 0x553C its length in samples), which add up to the
stream in all 269 Serum 1 presets checked. A table name that is blank or not on this machine plays the frames kept in the preset (Serum 2's embeddedWTData).

A noise slot that follows the keyboard (Serum 1's noise pitch tracking: a piano or guitar sample in the noise slot) is Serum 2's Sample oscillator, put on oscillator C,
which Serum 1 does not have; one that does not follow it stays the noise slot.

The Noise Pitch knob shifts the sample's spectrum before the noise standing in for it is fitted (header "noisePitchSt", import_web).
Not carried yet: Note-on Alt / Fixed modulation sources, a route into another route's amount.
"""
from __future__ import annotations

import array
import math
import struct
import zlib
from pathlib import Path

import fxmap

from s1reader import serum1 as S1
from s1reader import serum_tables as ST
from s1reader.serum_params import PARAMS, denormalise

IDX = {p[0]: i for i, p in enumerate(PARAMS)}
DEFAULT_TABLE = "S2 Tables/Default Shapes.wav"           # what an oscillator with no table name plays (Serum's built-in default shapes)

# Serum 1 filter menu (serum_tables.FILTER_NAMES order) -> Serum 2's model names (the same filters, Serum 2's "legacy" models)
FILTERS = {
    "MG Low 6": "MgL6", "MG Low 12": "MgL12", "MG Low 18": "MgL18", "MG Low 24": "MgL24",
    "Low 6": "L6", "Low 12": "L12", "Low 18": "L18", "Low 24": "L24", "High 6": "H6", "High 12": "H12", "High 18": "H18", "High 24": "H24",
    "Band 12": "B12", "Band 24": "B24", "Peak 12": "P12", "Peak 24": "P24", "Notch 12": "N12", "Notch 24": "N24",
    "LH 6": "LH6", "LH 12": "LH12", "LB 12": "LB12", "LP 12": "LP12", "LN 12": "LN12", "HB 12": "HB12", "HP 12": "HP12", "HN 12": "HN12",
    "BP 12": "BP12", "BN 12": "BN12", "PP 12": "PP12", "PN 12": "PN12", "NN 12": "NN12",
    "L/B/H 12": "LBH12", "L/B/H 24": "LBH24", "L/P/H 12": "LPH12", "L/P/H 24": "LPH24", "L/N/H 12": "LNH12", "L/N/H 24": "LNH24", "B/P/N 12": "BPN12", "B/P/N 24": "BPN24",
    **{f"Cmb {v}{s}": f"Comb{v}{'P' if s == '+' else 'N'}" for v in ("", "L6", "H6", "HL6") for s in "+-"},
    **{f"Flg {v}{s}": f"Flange{v}{'P' if s == '+' else 'N'}" for v in ("", "L6", "H6", "HL6") for s in "+-"},
    **{f"Phs {n}{s}": f"Phase{n}{'P' if s == '+' else 'N'}" for n in ("12", "24", "36", "48", "48L6", "48H6", "48HL6") for s in "+-"},
    "FPhs 12HL6+": "FlangePhase12HL6P", "FPhs 12HL6-": "FlangePhase12HL6N",
    "Low EQ 6": "LEQ6", "Low EQ 12": "LEQ12", "Band EQ 12": "BEQ12", "High EQ 6": "HEQ6", "High EQ 12": "HEQ12",
    "Ring Mod": "RM", "Ring Modx2": "RMT", "SampHold": "SNH1", "SampHold-": "SNH2", "Combs": "Combs", "Allpasses": "Allpasses", "Reverb": "Reverb1",
    "French LP": "FrenchLP", "German LP": "GermanLP", "Add Bass": "ADD_BASS", "Formant-I": "FormantONE", "Formant-II": "FormantTWO", "Formant-III": "FormantTWB",
    "Bandreject": "BandReject", "Dist.Comb 1 LP": "DistComb1LP", "Dist.Comb 1 BP": "DistComb1BP", "Dist.Comb 2 LP": "DistComb2LP", "Dist.Comb 2 BP": "DistComb2BP",
    "Scream LP": "Scream3LP", "Scream BP": "Scream3BP",
}
FILTER_GUESSED = {"LEQ6", "LEQ12", "BEQ12", "SNH2", "FrenchLP", "GermanLP"}      # Serum 2 names not seen in a Serum 2 preset yet

WARPS = {
    "Sync": "kSync", "Sync 1/2 Win.": "kSync", "Sync Window": "kSync",
    "Bend +": "kBendPos", "Bend -": "kBendNeg", "Bend +/-": "kBendPosNeg", "PWM": "kPWM",
    "Asym +": "kASYMPos", "Asym -": "kASYMNeg", "Asym +/-": "kASYMPosNeg", "Flip": "kFlip", "Mirror": "kMirror",
    "Remap 1": "kRemap_1", "Remap 2": "kRemap_2", "Remap 3": "kRemap_3", "Remap 4": "kRemap_4", "Quantize": "kQuantize",
    "FM (from B)": "kFM_OSC", "AM (from B)": "kAM_OSC", "RM (from B)": "kRM_OSC", "FM (Noise)": "kFM_NOISE", "FM (Sub)": "kFM_SUB",
}
STACKS = {"12 (1x)": "kOctave1", "12 (2x)": "kOctave2", "12 (3x)": "kOctave3", "12+7(1x)": "kOctaveFifth1", "12+7(2x)": "kOctaveFifth2",
          "12+7(3x)": "kOctaveFifth3", "Center-12": "kCenter12", "Center-24": "kCenter24"}
DETUNE_MODES = {"Super": "kDetuneSuper", "Exp": "kDetuneExp", "Inv": "kDetuneInv", "Random": "kDetuneRandom"}
SUB_SHAPES = {"RoundRect": "kRoundRect", "Saw": "kSaw", "Square": "kSquare", "Pulse": "kPulse"}
DIST_MODES = {"SoftClip": "kSoftClip", "HardClip": "kHardClip", "Diode 1": "kDiode1", "Diode 2": "kDiode2", "Lin.Fold": "kLinFold", "Sin Fold": "kSinFold",
              "Zero-Square": "kZeroSquare", "Downsample": "kDownsample", "Asym": "kAsym", "Rectify": "kRectify", "X-Shaper": "kXShaper",
              "X-Shaper (Asym)": "kXShaperAsym", "Sine Shaper": "kSineShaper", "Stomp Box": "kStompBox", "Tape Sat.": "kTapeSat"}       # Tube is Serum 2's unwritten default

# Serum 1 matrix sources -> Serum 2's source numbers (the chaos generators ride on Serum 2's LFO 9 and 10)
LFO_BUS_FIRST = 299                      # the first matrix destination past Serum 1's 299 parameters (s1reader.serum_params)
SOURCES = {1: 1, 2: 2, 3: 3, 4: 4, **{5 + i: 6 + i for i in range(8)}, 13: 16, 14: 17, 15: 18, 16: 19, 17: 14, 18: 15, 19: 20, 20: 21, 21: 22, 22: 23, 23: 24,
           **{24 + i: 25 + i for i in range(4)}, 28: 33, 29: 34, 30: 35, 31: 36, 32: 37, 33: 38}

# Serum 2 effect types (FXRack entries' "type") and the Serum 1 rack names (s1reader FX_ORDER_NAMES)
FX_TYPE = {"distortion": (0, "FXDistortion"), "flanger": (1, "FXFlanger"), "phaser": (2, "FXPhaser"), "chorus": (3, "FXChorus"), "delay": (4, "FXDelay"),
           "compressor": (5, "FXComp"), "reverb": (6, "FXReverb"), "eq": (7, "FXEQ"), "filter": (8, "FXFilter"), "hyper": (9, "FXHyperD")}
FX_ENABLE = {"distortion": "Dist Enable", "flanger": "Flg Enable", "phaser": "Phs Enable", "chorus": "Cho Enable", "delay": "Dly Enable", "compressor": "Comp Enable",
             "reverb": "Rev Enable", "eq": "EQ Enable", "filter": "FX Fil Enable", "hyper": "Hyp Enable"}

# Serum 2's LFO sync bands as the converter reads them (deephouse2move.LFO_SYNC_BANDS: stored Rate -> beats); a Serum 1 division is stored inside its band
SYNC_RATE_FOR_BEATS = [(16.0, 0.3), (8.0, 0.9), (4.0, 2.2), (2.0, 4.3), (1.0, 7.5), (0.5, 12.5), (0.25, 19.0), (0.125, 30.0)]
DIVISION_BEATS = {"32 bar": 128.0, "16 bar": 64.0, "8 bar": 32.0, "4 bar": 16.0, "2 bar": 8.0, "bar": 4.0, "1/2": 2.0, "1/4": 1.0, "1/8": 0.5, "1/16": 0.25,
                  "1/32": 0.125, "1/64": 0.0625, "1/128": 0.03125, "1/256": 0.015625, "fast": 0.0078125}
# Serum 2's synced delay time knob (fxmap.DELAY_STEPS: stored value -> ms at 120 BPM); a Serum 1 division is stored inside its step
DELAY_POS_FOR_BEATS = [(0.125, 0.002), (0.25, 0.02), (0.5, 0.05), (1.0, 0.09), (2.0, 0.15), (4.0, 0.25)]


def _n(patch, name: str) -> float:
    return patch.params[IDX[name]]


def _d(patch, name: str) -> float:
    i = IDX[name]
    return denormalise(i, patch.params[i])


def _on(patch, name: str) -> bool:
    return _n(patch, name) > 0.5


def _menu(patch, name: str, names: list, counts: tuple) -> str | None:
    i = ST.indexed(_n(patch, name), counts)
    return names[i] if i is not None and 0 <= i < len(names) else None


def _env_s(n: float) -> float:
    return ST.env_seconds(max(0.0, min(1.0, n)))


def _pp(**kw) -> dict:
    return {"plainParams": {k: v for k, v in kw.items() if v is not None}}


def _table(ref: str) -> str:
    """Serum 1's stored table name ("\\Analog\\Foo.wav", "User\\Bar") -> Serum 2's relativePathToWT ("Analog/Foo.wav")."""
    r = ref.replace("\\", "/").lstrip("/")
    return r if not r or r.lower().endswith((".wav", ".aif", ".aiff", ".flac")) else r + ".wav"


def _master(n: float) -> float:
    """Serum 1's Master knob -> Serum 2's stored Master Volume at the same gain. Serum 1's knob is cubic in amplitude, 60 log10(n) dB (100 % unity, 70 % -9.3 dB:
    serum_tables.master_db); Serum 2's stored value is linear, 9.38 + 19.91 log10(m) dB (deephouse2move CAL master_db0 / master_slope, measured on Serum 2).
    Copied as it is, a Serum 1 master of 0.65 played 17 dB louder than in Serum 1."""
    import deephouse2move as d2m
    db = ST.master_db(max(n, 1e-4))
    return 10 ** ((db - d2m.CAL["master_db0"]) / d2m.CAL["master_slope"])


def _plain_noise_changes(sample: str | None, semitones: float) -> bool:
    """Whether the pitch knob changes the sound of a slot the engine plays with its own noise (no sample spectrum to shift): White pitched down loses its top, and
    the high-passed pinks (HP12 Pink, the unwritten slot) have a corner that moves. Pink, and White pitched up, sound the same. Any other sample is shifted."""
    import deephouse2move as d2m
    kind, stands_in = d2m.noise_type_for(sample)
    return not stands_in and (kind in (2, 3) or (kind == 0 and semitones < 0))


def _noise_frames(sample: str | None, embedded) -> int:
    """The length of the noise slot's sample in frames, 0 when its audio is not here (the page converts the preset again once it has found the file).
    Serum 2's presets store it; the converter takes a one-shot under a quarter of a second for a click (deephouse2move._noise_click)."""
    if embedded:
        return len(embedded[0])
    import sample_export as SE
    path = SE.find_sample(sample) if sample else None
    return len(SE._read(path)[0]) if path else 0


def _noise_semitones(n: float) -> float:
    """Serum 1's noise Pitch knob in semitones, as serum2vital measured it on the plugin: +48 at the top, (n - 0.5) x 96 above the centre; below it the rate falls much
    faster, about 100 log2(2n) (-35 at 40 %, -100 at 25 %), held at -48 here."""
    if n >= 0.5:
        return (n - 0.5) * 96.0
    return max(-48.0, 100.0 * math.log2(max(2.0 * n, 1e-3)))


def _embedded(path) -> tuple:
    """The audio kept in the .fxp: (osc A frames, osc B frames) as flat float lists and the noise sample as [left, right], each None when absent."""
    d = Path(path).read_bytes()
    chunk = d[S1.FXP_HEADER:S1.FXP_HEADER + struct.unpack_from(">I", d, 56)[0]]
    o = zlib.decompressobj()
    blob = o.decompress(chunk)
    rest = o.unused_data
    if len(blob) < 0x5548 or rest[:1] != bytes([0x78]):
        return None, None, None
    try:
        emb = zlib.decompressobj().decompress(rest)
    except zlib.error:
        return None, None, None
    a, b = struct.unpack_from("<II", blob, 0x4968)
    nb = struct.unpack_from("<I", blob, 0x5544)[0]
    if a + b + nb != len(emb):
        return None, None, None                       # not the layout every checked preset has: nothing is guessed

    def floats(lo, n):
        x = array.array("f")
        x.frombytes(emb[lo:lo + n // 4 * 4])
        return x.tolist() if len(x) else None
    noise = None
    if nb >= 16:
        half = nb // 8 * 4
        noise = [floats(a + b, half), floats(a + b + half, half)]
    return (floats(0, a) if a >= 8192 else None), (floats(a, b) if b >= 8192 else None), noise


def _osc(patch, letter: str, slot: int, notes: list, emb: list | None = None) -> dict:
    on = _on(patch, f"Osc {letter} On")
    p = {"kParamEnable": 1.0 if on else 0.0, "kParamVolume": _n(patch, f"{letter} Vol"), "kParamPan": _d(patch, f"{letter} Pan"),
         "kParamOctave": float(round(_d(patch, f"{letter} Octave"))), "kParamPitch": float(round(_d(patch, f"{letter} Semi"))),
         "kParamFine": _d(patch, f"{letter} Fine"), "kParamCoarsePit": round((_n(patch, f"{letter} CoarsePit") - 0.5) * 128.0, 4),
         "kParamUnison": float(max(1, round(_d(patch, f"{letter} Unison")))), "kParamDetune": _n(patch, f"{letter} UniDet"),
         "kParamDetuneWid": _d(patch, f"{letter} UniBlend"), "kParamUnisonStereo": _d(patch, f"{letter} Uni LR"),
         "kParamUnisonWarp": _d(patch, f"{letter} Uni Warp"), "kParamPitchTrack": 1.0 if _on(patch, f"Osc{letter}PitchTrack") else 0.0}
    s = patch.settings
    if s.known:
        p["kParamUnisonRange"] = s.unison_range[slot]
        if s.unison_tuning[slot] in DETUNE_MODES:
            p["kParamDetuneMode"] = DETUNE_MODES[s.unison_tuning[slot]]
    stack = _menu(patch, f"{letter} Uni Stack", ST.UNISON_STACK_NAMES, (8,))
    if stack in STACKS:
        p["kParamUnisonStack"] = STACKS[stack]
    w = {"kParamTablePos": _d(patch, f"{letter} WTPos"), "kParamInitialPhase": 360.0 * _n(patch, f"{letter} Phase"),
         "kParamRandomPhase": _d(patch, f"{letter} RandPhase"), "kParamUnisonWTPos": _d(patch, f"{letter} Uni WTPos")}
    warp = _menu(patch, f"WarpOsc{letter}", ST.WARP_NAMES, (23,))
    if warp in WARPS:
        w["kParamWarpMenu"] = WARPS[warp]
        w["kParamWarp"] = _n(patch, f"{letter} Warp")
        if on and warp in ("Sync 1/2 Win.", "Sync Window"):
            notes.append(f"Oscillator {letter}: warp '{warp}' played as plain Sync")
    ref = _table(patch.wavetable_a if letter == "A" else patch.wavetable_b)
    wt = {"plainParams": w}
    if ref or not emb:
        wt["relativePathToWT"] = ref or DEFAULT_TABLE
    if emb:
        wt["embeddedWTData"] = emb                    # the frames kept in the preset: what plays when the named table is not on this machine (or no table is named)
        wt["numFrames"] = len(emb)
    return {"plainParams": p, f"WTOsc{slot}": wt}


def _filter_name(patch, name: str, notes: list, what: str) -> str:
    f = _menu(patch, name, ST.FILTER_NAMES, (95, 89, 88))
    model = FILTERS.get(f or "")
    if model is None:
        notes.append(f"{what}: filter type not recognised; MG Low 12 stands in")
        return "MgL12"
    if model in FILTER_GUESSED:
        notes.append(f"{what}: Serum 1 filter '{f}' has no measured counterpart here")
    return model


def _lfo(patch, i: int) -> dict:
    """LFO i (0..7)."""
    shape = patch.lfo_shapes[i] if i < len(patch.lfo_shapes) else None
    st = shape.settings if shape else S1.LfoSettings()
    rate_name = f"LFO{i + 1}Rate"
    n = _n(patch, rate_name)
    p = {"kParamSmooth": _d(patch, f"LFO{i + 1} smooth") or None, "kParamRise": 4.0 * _n(patch, f"LFO{i + 1} Rise") or None,
         "kParamDelay": 4.0 * _n(patch, f"LFO{i + 1} Delay") or None}
    if st.hz_mode:
        p["kParamBeatSync"] = 0.0
        p["kParamRate"] = ST.lfo_hz(n)
    else:
        beats = DIVISION_BEATS.get(ST.lfo_division(int(round(n * 228))), 1.0)
        p["kParamRate"] = min(SYNC_RATE_FOR_BEATS, key=lambda b: abs(math.log2(b[0] / beats)))[1]
        if st.triplet:
            p["kParamTriplets"] = 1.0
        if st.dotted:
            p["kParamDotted"] = 1.0
    if st.mode == "off":
        p["kParamMode"] = "Free"
    elif st.mode == "env":
        p["kParamMode"] = "Envelope"
    if not st.anchor:
        p["kParamAnchored"] = 0.0
    node = _pp(**p)
    if shape and len(shape.xs) >= 2 and not shape.is_default:
        cv = list(shape.curves) + [0.5] * (len(shape.xs) - len(shape.curves))
        node["curveData"] = {"xVals": list(shape.xs), "yVals": list(shape.ys), "curveVals": cv[:len(shape.xs)], "numPoints": len(shape.xs) - 1}
    return node


def _chaos(patch, k: int) -> dict:
    """Chaos k (1, 2) as a random LFO (Serum 2 has no chaos source; the converter takes a random LFO's route at its average)."""
    n = _n(patch, f"Chaos{k} Rate")
    if _on(patch, f"Chaos{k} BPM"):
        beats = DIVISION_BEATS.get(ST.lfo_division(int(round(n * 228))), 1.0)
        rate = min(SYNC_RATE_FOR_BEATS, key=lambda b: abs(math.log2(b[0] / beats)))[1]
        return _pp(kParamType="RandomSH", kParamRate=rate)
    return _pp(kParamType="RandomSH", kParamBeatSync=0.0, kParamRate=min(100.0, ST.chaos_hz(n)))


def _fx(patch, name: str, notes: list) -> dict:
    """One enabled effect's plainParams, in Serum 2's units."""
    n, d = (lambda k: _n(patch, k)), (lambda k: _d(patch, k))
    if name == "distortion":
        mode = _menu(patch, "Dist_Mode", ST.DIST_MODE_NAMES, (15, 12))
        pre = ST.indexed(n("Dist_PrePost"), (2,)) or 0
        return dict(kParamMode=DIST_MODES.get(mode or ""), kParamDrive=d("Dist_Drv"), kParamWet=d("Dist_Wet"),
                    kParamPrePost=float(pre) if pre else None, kParamFreq=n("Dist_Freq"), kParamBW=0.075 + 7.5 * n("Dist_BW"), kParamLPHP=d("Dist_L/B/H"))
    if name in ("flanger", "phaser", "chorus"):
        pre = {"flanger": "Flg", "phaser": "Phs", "chorus": "Cho"}[name]
        synced = _on(patch, f"{pre}_BPM_Sync")
        rate = ST.fx_rate_hz(n(f"{pre}_Rate"))
        if synced:
            notes.append(f"{name.capitalize()}: tempo-synced rate read as its free rate")
        if name == "flanger":
            return dict(kParamWet=d("Flg_Wet"), kParamRate=rate, kParamDepth=d("Flg_Dep"), kParamFeedback=d("Flg_Feed"), kParamWidth=d("Flg_Stereo"))
        if name == "phaser":
            return dict(kParamWet=d("Phs_Wet"), kParamRate=rate, kParamDepth=d("Phs_Dpth"), kParamFreq=ST.log_hz(n("Phs_Frq"), 20.0, 18000.0),
                        kParamFeedback=d("Phs_Feed"), kParamWidth=d("Phs_Stereo"))
        return dict(kParamWet=d("Cho_Wet"), kParamRate=rate, kParamDelay=20.0 * n("Cho_Dly") ** 2, kParamDelay2=20.0 * n("Cho_Dly2") ** 2,
                    kParamDepth=100.0 * n("Cho_Dep"), kParamFeedback=100.0 * n("Cho_Feed"), kParamFilt=ST.log_hz(n("Cho_Filt"), 50.0, 20000.0))
    if name == "delay":
        mode = ST.indexed(n("Dly_Mode"), (2,)) or 0
        linked = _on(patch, "Dly_Link")
        p = dict(kParamWet=d("Dly_Wet"), kParamFeedback=d("Dly_Feed"), kParamFreq=ST.log_hz(n("Dly_Freq"), 40.0, 18000.0), kParamBW=d("Dly_BW"),
                 kParamMode=float(mode) if mode else None, kParamLink=1.0 if linked else None)
        for side, t, o in (("L", "Dly_TimL", "Dly_Off L"), ("R", "Dly_TimR", "Dly_Off R")):
            if linked:
                t, o = "Dly_TimL", "Dly_Off L"
            p[f"kParamOffset{side}"] = ST.delay_offset(n(o))
            if _on(patch, "Dly_BPM_Sync"):
                beats = DIVISION_BEATS.get(ST.delay_division(int(round(n(t) * 228))), 1.0)
                p[f"kParamTime{side}"] = min(DELAY_POS_FOR_BEATS, key=lambda b: abs(math.log2(b[0] / beats)))[1]
            else:
                p["kParamBeatSync"] = 0.0
                p[f"kParamTime{side}"] = ST.delay_seconds(n(t))
        if not _on(patch, "Dly_BPM_Sync"):
            notes.append("Delay: free (unsynced) delay time carried as the nearest synced step")
        return p
    if name == "compressor":
        r = n("Cmp_Rat")
        p = dict(kParamWet=d("Comp_Wet"), kParamThresh=n("Cmp_Thr"), kParamRatio=min(1e6, 1.0 / max(1e-6, 1.0 - r)),
                 kParamAttack=ST.comp_ms(n("Cmp_Att")), kParamRelease=ST.comp_ms(n("Cmp_Rel")), kParamMakeup=1.0 + 31.0 * n("CmpGain") ** 2)     # GAIN knob: 20 log10(1 + 31 n^2) dB (serum2vital, read from the plugin); Serum 2 keeps the linear factor
        if _on(patch, "CmpMBnd"):
            p["kParamMultiband"] = 1.0
            for b, k in enumerate(("CompMB L", "CompMB M", "CompMB H")):
                pct = d(k)
                p[f"kParamGain{b}"] = max(-24.0, min(24.0, 20.0 * math.log10(max(pct, 1e-3) / 100.0)))
        return p
    if name == "reverb":
        return dict(kParamType="kHall" if patch.settings.reverb_hall else None, kParamWet=d("Verb Wet"), kParamSize=d("VerbSize"),
                    kParamFeedback=100.0 * n("VerbDecay"), kParamFreq=d("VerbLoCt"), kParamFreqB=d("VerbHiCt"))
    if name == "eq":
        tl, th = ST.indexed(n("EQ TypL"), (2,)) or 0, ST.indexed(n("EQ TypH"), (2,)) or 0
        return dict(kParamFreq1=ST.log_hz(n("EQ FrqL"), 22.0, 20000.0), kParamFreq2=ST.log_hz(n("EQ FrqH"), 22.0, 20000.0), kParamGain1=d("EQ VolL"),
                    kParamGain2=d("EQ VolH"), kParamReso1=d("EQ Q L"), kParamReso2=d("EQ Q H"), kParamType1=float(tl) if tl else None, kParamType2=float(th) if th else None)
    if name == "filter":
        return dict(kParamType=_filter_name(patch, "FX Fil Type", notes, "Filter effect"), kParamFreq=n("FX Fil Freq"), kParamReso=d("FX Fil Reso"),
                    kParamDrive=d("FX Fil Drive"), kParamVar=d("FX Fil Var"), kParamWet=d("FX Fil Wet"), kParamStereo=d("FXFil Pan"))
    if name == "hyper":
        return dict(kParamWet=d("Hyp_Wet"), kParamRate=100.0 * n("Hyp_Rate"), kParamDetune=d("Hyp_Detune"),
                    kParamUnison=float(ST.indexed(n("Hyp_Unison"), (7,)) or 0), kParamRetrig=1.0 if _on(patch, "Hyp_Retrig") else None,
                    kParamDimESize=d("HypDim_Size"), kParamDimEWet=d("HypDim_Mix"))
    return {}


# Serum 1 parameter (by name) -> the Serum 2 module a matrix route lands on: (module type, id or an FX rack name, parameter)
def _dest_table() -> dict:
    t = {}
    for letter, o in (("A", 0), ("B", 1)):
        t.update({f"{letter} Vol": ("Oscillator", o, "kParamVolume"), f"{letter} Pan": ("Oscillator", o, "kParamPan"), f"{letter} Octave": ("Oscillator", o, "kParamOctave"),
                  f"{letter} Semi": ("Oscillator", o, "kParamPitch"), f"{letter} Fine": ("Oscillator", o, "kParamFine"), f"{letter} CoarsePit": ("Oscillator", o, "kParamCoarsePit"),
                  f"{letter} UniDet": ("Oscillator", o, "kParamDetune"), f"{letter} UniBlend": ("Oscillator", o, "kParamDetuneWid"),
                  f"{letter} Uni LR": ("Oscillator", o, "kParamUnisonStereo"), f"{letter} Uni Warp": ("Oscillator", o, "kParamUnisonWarp"),
                  f"{letter} Warp": ("WTOsc", o, "kParamWarp"), f"{letter} WTPos": ("WTOsc", o, "kParamTablePos"), f"{letter} Phase": ("WTOsc", o, "kParamInitialPhase"),
                  f"{letter} RandPhase": ("WTOsc", o, "kParamRandomPhase"), f"{letter} Uni WTPos": ("WTOsc", o, "kParamUnisonWTPos")})
    t.update({"Noise Level": ("Oscillator", 3, "kParamVolume"), "Noise Pan": ("Oscillator", 3, "kParamPan"), "Noise Fine": ("NoiseOsc", 3, "kParamFine"),
              "Sub Osc Level": ("Oscillator", 4, "kParamVolume"), "Sub Osc Pan": ("Oscillator", 4, "kParamPan"),
              "Fil Cutoff": ("VoiceFilter", 0, "kParamFreq"), "Fil Reso": ("VoiceFilter", 0, "kParamReso"), "Fil Driv": ("VoiceFilter", 0, "kParamDrive"),
              "Fil Var": ("VoiceFilter", 0, "kParamVar"), "Fil Mix": ("VoiceFilter", 0, "kParamWet"), "Fil Stereo": ("VoiceFilter", 0, "kParamStereo"),
              "MasterVol": ("Global", 0, "kParamMasterVolume"), "Mast.Tun": ("Global", 0, "kParamMasterTuning"), "Amp.": ("Global", 0, "kParamVoiceAmp"),
              "PortTime": ("Global", 0, "kParamPortamentoTime")})
    for e, names in ((0, ("Env1 Atk", "Env1 Hold", "Env1 Dec", "Env1 Sus", "Env1 Rel")), (1, ("Env2 Atk", "Env2 Hld", "Env2 Dec", "Env2 Sus", "Env2 Rel")),
                     (2, ("Env3 Atk", "Env3 Hld", "Env3 Dec", "Env3 Sus", "Env3 Rel"))):
        for nm, par in zip(names, ("kParamAttack", "kParamHold", "kParamDecay", "kParamSustain", "kParamRelease")):
            t[nm] = ("Env", e, par)
    for i in range(8):
        t[f"LFO{i + 1}Rate"] = ("LFO", i, "kParamRate")
        t[f"LFO{i + 1} smooth"] = ("LFO", i, "kParamSmooth")
    t["Chaos1 Rate"], t["Chaos2 Rate"] = ("LFO", 8, "kParamRate"), ("LFO", 9, "kParamRate")
    for i in range(4):
        t[f"Macro {i + 1}"] = ("Macro", i, "kParamValue")
    fx = {"distortion": {"Dist_Wet": "kParamWet", "Dist_Drv": "kParamDrive", "Dist_Freq": "kParamFreq", "Dist_BW": "kParamBW", "Dist_L/B/H": "kParamLPHP"},
          "reverb": {"Verb Wet": "kParamWet", "VerbSize": "kParamSize", "VerbDecay": "kParamFeedback", "VerbLoCt": "kParamFreq", "VerbHiCt": "kParamFreqB"},
          "eq": {"EQ FrqL": "kParamFreq1", "EQ FrqH": "kParamFreq2", "EQ Q L": "kParamReso1", "EQ Q H": "kParamReso2", "EQ VolL": "kParamGain1", "EQ VolH": "kParamGain2"},
          "flanger": {"Flg_Wet": "kParamWet", "Flg_Rate": "kParamRate", "Flg_Dep": "kParamDepth", "Flg_Feed": "kParamFeedback"},
          "phaser": {"Phs_Wet": "kParamWet", "Phs_Rate": "kParamRate", "Phs_Dpth": "kParamDepth", "Phs_Frq": "kParamFreq", "Phs_Feed": "kParamFeedback"},
          "chorus": {"Cho_Wet": "kParamWet", "Cho_Rate": "kParamRate", "Cho_Dep": "kParamDepth", "Cho_Feed": "kParamFeedback", "Cho_Dly": "kParamDelay", "Cho_Filt": "kParamFilt"},
          "delay": {"Dly_Wet": "kParamWet", "Dly_Feed": "kParamFeedback", "Dly_Freq": "kParamFreq", "Dly_BW": "kParamBW", "Dly_TimL": "kParamTimeL", "Dly_TimR": "kParamTimeR"},
          "compressor": {"Comp_Wet": "kParamWet", "Cmp_Thr": "kParamThresh", "Cmp_Rat": "kParamRatio", "Cmp_Att": "kParamAttack", "Cmp_Rel": "kParamRelease", "CmpGain": "kParamMakeup"},
          "filter": {"FX Fil Freq": "kParamFreq", "FX Fil Reso": "kParamReso", "FX Fil Drive": "kParamDrive", "FX Fil Var": "kParamVar", "FX Fil Wet": "kParamWet"},
          "hyper": {"Hyp_Wet": "kParamWet", "Hyp_Rate": "kParamRate", "Hyp_Detune": "kParamDetune", "HypDim_Size": "kParamDimESize", "HypDim_Mix": "kParamDimEWet"}}
    for name, keys in fx.items():
        for s1, par in keys.items():
            t[s1] = (FX_TYPE[name][1], name, par)
    return t


DESTS = _dest_table()
CLICK_FRAMES = 11025                                  # deephouse2move._noise_click's limit


def tree_from_patch(patch, name: str | None = None, embedded=(None, None, None)) -> tuple[dict, dict, list]:
    """A parsed Serum 1 patch -> (header, tree, notes) in the shape serum2_preset_loader's decode_preset_file returns. `embedded`: _embedded()'s audio."""
    notes: list[str] = []
    emb_a, emb_b, emb_noise = embedded
    s = patch.settings
    t: dict = {}
    # global
    g = {"kParamMasterVolume": _master(_n(patch, "MasterVol")), "kParamBendRangeUp": float(round(_d(patch, "Bend U"))), "kParamBendRangeDn": float(round(_d(patch, "Bend D"))),
         "kParamModWheel": _d(patch, "Mod Wheel") or None, "kParamPortamentoTime": ST.portamento_seconds(_n(patch, "PortTime")) or None}
    if s.known:
        g.update(kParamMonoToggle=1.0 if s.mono else None, kParamLegato=1.0 if s.legato else None, kParamPolyCount=float(s.polyphony),
                 kParamPortaAlways=1.0 if s.porta_always else None, kParamPortaScaled=1.0 if s.porta_scaled else None)
        if abs(s.a4_hz - 440.0) > 0.05:
            g["kParamGlobalTuning"] = s.a4_hz
    t["Global0"] = _pp(**g)
    # oscillators: A, B as Serum 2's A, B; C off; noise in slot 3, sub in slot 4
    t["Oscillator0"] = _osc(patch, "A", 0, notes, emb_a)
    t["Oscillator1"] = _osc(patch, "B", 1, notes, emb_b)
    t["Oscillator2"] = _pp(kParamEnable=0.0)
    noise_on = _on(patch, "Osc N On")
    one_shot = s.known and s.noise_one_shot
    sample_name = _table(patch.noise_sample)
    tracked = bool(noise_on and s.known and s.noise_pitch_track and (sample_name or emb_noise))
    if tracked:                                       # a noise slot that follows the keyboard: a Sample oscillator on C (Serum 1 has no third oscillator)
        sp = {"kParamType": "kOsc_Sample", "kParamEnable": 1.0, "kParamVolume": _n(patch, "Noise Level"), "kParamPan": _d(patch, "Noise Pan")}
        st = _noise_semitones(_n(patch, "Noise Pitch")) + _d(patch, "Noise Fine")        # the Pitch knob is how the author tuned the sample to the keyboard
        octave = math.trunc(st / 12.0)
        whole = math.trunc(st - 12.0 * octave)
        sp.update(kParamOctave=float(octave), kParamPitch=float(whole), kParamFine=round(100.0 * (st - 12.0 * octave - whole), 3))
        if not one_shot:
            sp["kParamLoopMode"] = "kForward"
        node = {"baseNote": 60}
        if emb_noise:
            node.update(embedded_audio={"data": emb_noise, "sampleRate": 44100, "table_name": Path(sample_name or "noise").stem}, numChannels=2)
        else:
            node["samplePathRelative"] = sample_name
        t["Oscillator2"] = {"plainParams": sp, "SampleOsc2": node}
        notes.append("Noise: a keyboard-tracked sample in the noise slot, carried as a sample oscillator")
    noise = {"kParamEnable": 1.0 if noise_on and not tracked else 0.0, "kParamVolume": _n(patch, "Noise Level"), "kParamPan": _d(patch, "Noise Pan")}
    nz = {"kParamInitialPhase": _d(patch, "Noise Phase"), "kParamRandomPhase": _d(patch, "Noise RandPhase"), "kParamFine": _d(patch, "Noise Fine")}
    if one_shot:
        nz["kParamOneShot"] = 1.0
    frames = _noise_frames(sample_name, emb_noise) if one_shot and noise_on and not tracked else 0
    if emb_noise and noise_on and not tracked:
        import sample_export as SE                    # the noise audio kept in the preset, written where the converter finds a sample stored in a preset
        sample_name = SE._embed({"embedded_audio": {"data": emb_noise, "sampleRate": 44100, "table_name": Path(sample_name or "noise").stem}, "numChannels": 2}) or sample_name
    t["Oscillator3"] = {"plainParams": noise, "NoiseOsc3": {"plainParams": nz, **({"relativePathToNoiseSample": sample_name} if sample_name and not tracked else {}),
                                                           **({"numFrames": frames} if frames else {})}}       # a short one-shot is a click: the converter plays the sample once
    pitch = _noise_semitones(_n(patch, "Noise Pitch")) + _d(patch, "Noise Fine") if noise_on and not tracked else 0.0
    if abs(pitch) < 1.0:
        pitch = 0.0
    click = 0 < frames < CLICK_FRAMES and bool(sample_name)                        # a click is played from its sample, tuned: nothing is left out
    if pitch and not click and _plain_noise_changes(sample_name, pitch):
        notes.append("Noise: pitch knob not carried")
    sub_shape = _menu(patch, "SubOscShape", ST.SUB_SHAPE_NAMES, (4,))
    t["Oscillator4"] = {"plainParams": {"kParamEnable": 1.0 if _on(patch, "Osc S On") else 0.0, "kParamVolume": _n(patch, "Sub Osc Level"),
                                        "kParamPan": _d(patch, "Sub Osc Pan"), "kParamOctave": float(round(_d(patch, "SubOscOctave")))},
                        "SubOsc4": _pp(kParamShape=SUB_SHAPES.get(sub_shape or ""))}
    # routing: each source to the filter or past it (Serum 1's OSC>FIL switches)
    for slot, key in enumerate(("OscA>Fil", "OscB>Fil", "OscN>Fil" if tracked else None, "OscN>Fil", "OscS>Fil")):
        if key:
            t[f"RoutingSlot{slot}"] = _pp(kParamRoutingDest="kRoutingDestFilter" if _on(patch, key) else "kRoutingDestMaster")
    # filter
    t["VoiceFilter0"] = _pp(kParamEnable=1.0 if _on(patch, "Filter On") else 0.0, kParamType=_filter_name(patch, "Fil Type", notes, "Filter"),
                            kParamFreq=_n(patch, "Fil Cutoff"), kParamReso=_d(patch, "Fil Reso"), kParamDrive=_d(patch, "Fil Driv"), kParamVar=_d(patch, "Fil Var"),
                            kParamWet=_d(patch, "Fil Mix"), kParamStereo=_d(patch, "Fil Stereo"), kParamKeyTrack=1.0 if (s.known and s.filter_keytrack) else None)
    # envelopes
    for e, (a, h, dd, su, r) in enumerate((("Env1 Atk", "Env1 Hold", "Env1 Dec", "Env1 Sus", "Env1 Rel"), ("Env2 Atk", "Env2 Hld", "Env2 Dec", "Env2 Sus", "Env2 Rel"),
                                           ("Env3 Atk", "Env3 Hld", "Env3 Dec", "Env3 Sus", "Env3 Rel"))):
        c = e + 1
        t[f"Env{e}"] = _pp(kParamAttack=_env_s(_n(patch, a)), kParamHold=_env_s(_n(patch, h)), kParamDecay=_env_s(_n(patch, dd)), kParamSustain=_n(patch, su),
                           kParamRelease=_env_s(_n(patch, r)), kParamCurve1=_d(patch, f"A curve{c}"), kParamCurve2=_d(patch, f"D curve{c}"), kParamCurve3=_d(patch, f"R curve{c}"))
    # LFOs 1-8, chaos 1-2 as LFO 9-10
    for i in range(8):
        t[f"LFO{i}"] = _lfo(patch, i)
    used = {m.source for m in patch.mod_slots if m.active}
    for k in (1, 2):
        if 16 + k in used:
            t[f"LFO{7 + k}"] = _chaos(patch, k)
            notes.append(f"Chaos {k}: carried as a random LFO (its average, not a live random signal)")
    # macros
    for i in range(4):
        t[f"Macro{i}"] = {"plainParams": {"kParamValue": _d(patch, f"Macro {i + 1}")}, "name": patch.macro_names[i] or ""}
    # effects, in rack order, enabled ones only
    rack, where = [], {}
    for fx_name in patch.fx_rack:
        if not _on(patch, FX_ENABLE[fx_name]):
            continue
        ty, key = FX_TYPE[fx_name]
        where[fx_name] = len(rack)
        rack.append({"type": ty, key: {"plainParams": {k: v for k, v in _fx(patch, fx_name, notes).items() if v is not None}}})
    # A Filter FX model the engine has no stage for is swapped for the nearest one it has (the comb / flanger / phaser family; Allpasses is left out as flat), here, so only
    # Serum 1 presets take it: Serum 2 and Vital presets, and their saved conversion records, are untouched. The notes say which model it was.
    rack, swaps = fxmap.filter_fx_fallback(rack, {k for k, v in fxmap.FX_MODEL_FALLBACK.items() if v in fxmap.FX_COMB_MODELS} | {"Allpasses"})
    notes += swaps
    # The same for a voice filter that is a comb / flanger / phaser model the engine has no type for: its Freq is a comb's pitch, not a cutoff, and the low-pass the converter
    # falls back to read it as one (BRASS Humble Style: a 24 dB low-pass near 100 Hz, 57 dB under Serum). Scored against Serum 2 playing the original model: -59 -> -13 dB.
    import deephouse2move as d2m
    vf = t["VoiceFilter0"]["plainParams"]
    vty, vto = vf.get("kParamType"), fxmap.FX_MODEL_FALLBACK.get(vf.get("kParamType"))
    if (vf.get("kParamEnable") and vty not in d2m.FILTER_MAP and vto in fxmap.FX_COMB_MODELS       # one the converter already has a measured filter for (FILTER_MODELS) is left to it
            and d2m.filter_model_key(vty, vf.get("kParamVar")) not in d2m.FILTER_MODELS):
        vf["kParamType"] = vto
        notes.append(f"Filter model {vty} not carried as such: {vto} used (close, not exact)")
    t["FXRack0"] = {"FX": rack}
    # the matrix
    k = 0
    for m in patch.mod_slots:
        if not m.active:
            continue
        src = SOURCES.get(m.source)
        dest = DESTS.get(m.dest_name or "")
        label = m.dest_name or f"parameter {m.dest}"
        if src is None:
            notes.append(f"Modulation from {m.source_name or m.source} into {label}: source not carried")
            continue
        if dest is None:
            if LFO_BUS_FIRST <= m.dest < LFO_BUS_FIRST + 4:      # Serum 2 names Serum 1's four parameters past the table "LFO Bus 1-4" (BA - Feel It loaded in Serum 2); a bus moves only
                notes.append(f"Modulation into LFO Bus {m.dest - LFO_BUS_FIRST + 1}: no LFO point is tied to a bus in a Serum 1 preset, so it moves nothing")      # the LFO points tied to it
                continue
            notes.append(f"Modulation into {label}: destination not carried")
            continue
        mtype, mid, par = dest
        if tracked and mtype == "Oscillator" and mid == 3:
            mid = 2                                   # the noise is the sample oscillator on C
        if isinstance(mid, str):
            if mid not in where:
                continue                                  # the effect is off: the route does nothing
            mid = where[mid]
        aux = SOURCES.get(m.aux_source, 0) if m.aux_source else 0
        slot = {"source": [src, aux] if aux else [src], "destModuleTypeString": mtype, "destModuleID": mid, "destModuleParamName": par,
                "plainParams": {"kParamAmount": 100.0 * max(-1.0, min(1.0, m.amount))}}
        if m.bipolar:
            slot["plainParams"]["kParamBipolar"] = 1.0
        if abs(m.out_range - 1.0) > 1e-4:
            slot["plainParams"]["kParamOut"] = 100.0 * max(0.0, min(1.0, m.out_range))
        t[f"ModSlot{k}"] = slot
        k += 1
    header = {"fileType": "SerumPreset", "presetName": name or patch.name, "presetAuthor": patch.author, "presetDescription": patch.menu,
              "product": "Serum", "productVersion": "1", "tags": [], "noisePitchSt": round(pitch, 2)}
    return header, t, notes


def tree_from_fxp(path, name: str | None = None) -> tuple[dict, dict, list]:
    """Read a Serum 1 .fxp file -> (header, tree, notes). Raises s1reader.serum1.NotASerumPreset for another plugin's .fxp."""
    return tree_from_patch(S1.read(str(path)), name or Path(path).stem, _embedded(path))


if __name__ == "__main__":                       # python converter/serum1_import.py preset.fxp: the tree it makes, for a look
    import json
    import sys
    for a in sys.argv[1:]:
        h, tr, nt = tree_from_fxp(a)
        print(json.dumps({"header": h, "notes": nt, "tree": tr}, indent=1, default=str)[:6000])
