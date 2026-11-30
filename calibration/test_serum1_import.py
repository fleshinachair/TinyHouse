# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 Mathew Taylor. This file is part of TinyHouse's Serum 1 import, which uses the Serum 1 reader of serum2vital
# (https://github.com/btesser/serum2vital, GPL-3.0-or-later, vendored in converter/s1reader/). See THIRD-PARTY.md and LICENSE-GPL-3.0.
"""Checks of the Serum 1 (.fxp) front end that need no plugin and no third-party preset: the .fxp files are built here, in the layout the reader documents.
python -m pytest calibration/test_serum1_import.py (or run it directly)."""
from __future__ import annotations

import json
import math
import random
import struct
import sys
import tempfile
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "converter"))
import deephouse2move as d2m                                       # noqa: E402
import import_web as IW                                             # noqa: E402
import serum1_import as S                                           # noqa: E402
from s1reader import serum1 as S1                                   # noqa: E402
import sample_export as SE                                          # noqa: E402
from s1reader import serum_tables as ST                             # noqa: E402
from s1reader.serum_params import PARAMS, normalised_default        # noqa: E402

IDX = {p[0]: i for i, p in enumerate(PARAMS)}


def _fxp(set_params: dict, table_a: str = "", frames_a: int = 0, noise: int = 0, mods=(), path: Path | None = None, track: bool = True, one_shot: bool = False) -> Path:
    """A Serum 1 preset file: the settings blob (classic layout) with the given normalised parameters, osc A's table name, and `frames_a` table frames and a
    `noise`-sample stereo noise kept in the preset's audio stream. mods: (slot, source, dest name, amount)."""
    blob = bytearray(0x5600)
    vals = [normalised_default(i) for i in range(len(PARAMS))]
    for k, v in set_params.items():
        vals[IDX[k]] = v
    struct.pack_into("<228f", blob, S1.OFF_PARAMS_LOW, *vals[:228])
    struct.pack_into(f"<{len(PARAMS) - 228}f", blob, S1.OFF_PARAMS_HIGH, *vals[228:])
    blob[S1.OFF_WT_A:S1.OFF_WT_A + len(table_a)] = table_a.encode()
    base = S1.SETTINGS_BASES[0]                                     # the global switches block, found by its landmarks
    struct.pack_into("<f", blob, base, 0.5)
    struct.pack_into("<f", blob, base + 0x20, 0.5)
    struct.pack_into("<f", blob, base + 0x30, 1.0)
    struct.pack_into("<f", blob, base + S1.SET_POLYPHONY, 7 / 31)
    struct.pack_into("<f", blob, base + S1.SET_NOISE_PITCH_TRACK, float(track))
    struct.pack_into("<f", blob, base + S1.SET_NOISE_ONE_SHOT, float(one_shot))
    for slot, src, dest, amt in mods:
        b = slot * S1.MOD_RECORD_SIZE
        struct.pack_into("<2f", blob, b + S1.MOD_OFF_AMOUNT, amt, 1.0)
        struct.pack_into("<2H", blob, b + S1.MOD_OFF_SOURCE, src, 0)
        struct.pack_into("<H", blob, b + S1.MOD_OFF_DEST, IDX[dest])
        blob[b + 0x21:b + 0x24] = bytes([0x80, slot, 0xFF])
    frames = [math.sin(2 * math.pi * (i % 2048) / 2048) for i in range(2048 * frames_a)]
    left = [0.25 * math.sin(i / 7.0) for i in range(noise)]
    audio = struct.pack(f"<{len(frames)}f", *frames) + struct.pack(f"<{2 * noise}f", *(left + left))
    struct.pack_into("<II", blob, 0x4968, 4 * len(frames), 0)
    struct.pack_into("<I", blob, 0x553C, noise)
    struct.pack_into("<I", blob, 0x5544, 8 * noise)
    chunk = zlib.compress(bytes(blob)) + zlib.compress(audio)
    head = b"FPCh" + struct.pack(">I", 1) + b"XfsX" + struct.pack(">II", 1, 1) + b"Test".ljust(28, b"\0") + struct.pack(">I", len(chunk))
    data = b"CcnK" + struct.pack(">I", len(head) + len(chunk)) + head + chunk
    path = path or Path(tempfile.mkdtemp()) / "Test Preset.fxp"
    path.write_bytes(data)
    return path


def test_reader_reads_the_built_file():
    s = S1.read(str(_fxp({"Osc A On": 1.0, "A Vol": 0.6}, table_a="\\Analog\\Basic Shapes.wav")))
    assert abs(s.params[IDX["A Vol"]] - 0.6) < 1e-6 and s.wavetable_a == "\\Analog\\Basic Shapes.wav" and s.settings.known


def test_master_keeps_serum_1s_gain():
    """Serum 1's master is 60 log10(n) dB; the stored Serum 2 value must play at that gain through the converter's measured Serum 2 law."""
    for n in (0.4, 0.7, 1.0):
        m = S._master(n)
        assert abs(d2m.CAL["master_db0"] + d2m.CAL["master_slope"] * math.log10(m) - ST.master_db(n)) < 1e-6


def test_tree_shape_names_and_routes():
    p = _fxp({"Osc A On": 1.0, "Filter On": 1.0, "Fil Type": 3 / 95, "Comp Enable": 1.0, "Rev Enable": 1.0, "Dist Enable": 0.0},
             table_a="\\Analog\\Basic Shapes.wav", mods=[(0, 5, "Fil Cutoff", 0.5), (1, 24, "Verb Wet", -0.25), (2, 5, "Dist_Drv", 0.3)])
    h, t, notes = S.tree_from_fxp(p)
    assert t["VoiceFilter0"]["plainParams"]["kParamType"] == "MgL24"
    assert t["Oscillator0"]["WTOsc0"]["relativePathToWT"] == "Analog/Basic Shapes.wav"
    kinds = [next(k for k in fx if k.startswith("FX")) for fx in t["FXRack0"]["FX"]]
    assert "FXComp" in kinds and "FXReverb" in kinds and "FXDistortion" not in kinds        # enabled effects only, in rack order
    routes = [t[k] for k in t if k.startswith("ModSlot")]
    assert len(routes) == 2                                                                 # the route into the switched-off distortion does nothing
    cut = next(r for r in routes if r["destModuleTypeString"] == "VoiceFilter")
    assert cut["source"] == [6] and cut["destModuleParamName"] == "kParamFreq" and abs(cut["plainParams"]["kParamAmount"] - 50.0) < 1e-4    # LFO 1 is Serum 2's source 6
    rev = next(r for r in routes if r["destModuleTypeString"] == "FXReverb")
    assert rev["source"] == [25] and rev["destModuleID"] == kinds.index("FXReverb")          # Macro 1 is 25; an effect is addressed by its place in the rack


def test_audio_kept_in_the_preset_is_used():
    p = _fxp({"Osc A On": 1.0, "Osc N On": 1.0, "Noise Level": 0.5}, frames_a=3, noise=4410)
    a, b, n = S._embedded(p)
    assert len(a) == 3 * 2048 and b is None and len(n) == 2 and len(n[0]) == 4410
    h, t, notes = S.tree_from_fxp(p)
    wt = t["Oscillator0"]["WTOsc0"]
    assert "relativePathToWT" not in wt and len(wt["embeddedWTData"]) == 3 * 2048         # no table name: the frames in the preset play
    smp = t["Oscillator2"]                                                                  # a keyboard-tracked noise sample: a sample oscillator on C
    assert smp["plainParams"]["kParamType"] == "kOsc_Sample" and smp["SampleOsc2"]["embedded_audio"]["data"][0][:3] == n[0][:3]
    assert t["Oscillator3"]["plainParams"]["kParamEnable"] == 0.0


def test_short_one_shot_noise_is_a_click_not_a_hiss():
    p = _fxp({"Osc A On": 1.0, "Osc N On": 1.0, "Noise Level": 0.5, "Noise Pitch": 0.625}, frames_a=2, noise=4410, track=False, one_shot=True)
    r = IW.convert_any(p, "Test Preset", "Tests", None, {}, Path(tempfile.mkdtemp()))
    assert not r["error"], r["error"]
    state = json.loads(r["json"])["state"]
    assert "smp_set=" in state and "noise_level=" not in state.replace("noise_level=0;", "")      # the sample plays once; no continuous noise
    assert "smp_fixed=1" in state and "smp_tune=12" in state                                     # at its own pitch, an octave up by the knob
    assert "Noise: pitch knob not carried" not in r["not_carried"]


def test_noise_pitch_moves_the_stand_ins_spectrum():
    p = _fxp({"Osc A On": 1.0, "Osc N On": 1.0, "Noise Level": 0.5, "Noise Pitch": 0.75}, noise=4410, track=False)
    h, t, notes = S.tree_from_fxp(p)
    assert abs(h["noisePitchSt"] - 24.0) < 0.01 and "Noise: pitch knob not carried" not in notes
    rnd, y, dark = random.Random(1), 0.0, []
    for _ in range(1 << 16):                                    # a dull noise (low-passed near 700 Hz): two octaves up, the filter that shapes the stand-in moves up too
        y += 0.1 * (rnd.uniform(-1, 1) - y)
        dark.append(y)
    name = SE._embed({"embedded_audio": {"data": [dark, dark], "sampleRate": 44100, "table_name": "dull"}, "numChannels": 2})
    flat, up = SE.noise_standin(name), SE.noise_standin(name, 24.0)
    assert up[1] > flat[1] and up[2] > flat[2]               # the stand-in's high-pass and low-pass pots both go up


def test_whole_import_converts_it():
    p = _fxp({"Osc A On": 1.0, "Filter On": 1.0}, frames_a=2)
    r = IW.convert_any(p, "Test Preset", "Tests", None, {}, Path(tempfile.mkdtemp()))
    assert not r["error"] and r["json"] and '"src": "Tests/Test Preset.fxp"' in r["json"] and not r["missing_tables"]


def test_copy_around_audio_is_a_json_round_trip():
    big = [i / 7.0 for i in range(4096)]
    v = {"a": [1, 2.5, "x", None, True], "b": (3, 4), 5: {"embedded": big, "short": [0.5] * 10}, "c": [big, []]}
    c = IW._copy_around_audio(v)
    assert c == json.loads(json.dumps(v))
    assert c["5"]["embedded"] is big and c["c"][0] is big                                   # the audio is handed over, not written out and read back


def test_tables_kept_in_a_preset_are_written_once():
    p = _fxp({"Osc A On": 1.0, "Macro 1": 0.2}, frames_a=3, mods=[(0, 24, "A Vol", 0.5)])      # a routed macro: the preset is mapped a second time
    calls, real = [], d2m.write_embedded_table
    d2m.write_embedded_table = lambda *a: calls.append(1) or real(*a)
    try:
        r = IW.convert_any(p, "Test Preset", "Tests", None, {}, Path(tempfile.mkdtemp()))
        assert d2m.write_embedded_table is not real                                          # put back as it was (the counting stand-in)
    finally:
        d2m.write_embedded_table = real
    assert not r["error"] and len(calls) == 1, (r["error"], calls)


def test_converting_leaves_no_audio_in_the_temp_folder():
    import reconvert
    name = SE._embed({"embedded_audio": {"data": [[0.1] * 100] * 2, "sampleRate": 44100, "table_name": "left behind"}, "numChannels": 2})
    assert (SE.EMBED_DIR / (name.split("/", 1)[1] + ".dec")).is_file()
    reconvert._drop_work()                                                                  # what the Move runs after every preset it checks or converts
    assert not SE.EMBED_DIR.exists()


def test_another_plugins_fxp_is_refused_with_its_reason():
    p = _fxp({})
    d = bytearray(p.read_bytes())
    d[16:20] = b"syl1"
    p.write_bytes(bytes(d))
    r = IW.convert_any(p, "Other", "Tests", None, {}, Path(tempfile.mkdtemp()))
    assert r["json"] is None and "another plugin" in r["error"]


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
