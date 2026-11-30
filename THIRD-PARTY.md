# Third-party code

## Vital (the Vital import path)

The Vital preset importer is a derivative of [Vital](https://github.com/mtytel/vital), Copyright 2013-2019 Matt Tytel, licensed under the GNU General Public
License version 3 or later. Where it helps accuracy or speed, the importer's algorithms (spectral morph, wavetable keyframe interpolation and others) are
implemented from Vital's source, then checked against the plugin's own output.

These files are therefore **GPL-3.0-or-later** (each carries an SPDX header), and the full licence text is in [LICENSE-GPL-3.0](LICENSE-GPL-3.0):

- `converter/vital_import.py`, `converter/vital_morph.py` and the data file `converter/vital_pd_table.npz`

Nothing else in the repository imports these files (the remote page's importer, `converter/import_web.py`, loads them only when they are present). Everything else stays BSD-3-Clause (see [LICENSE](LICENSE)). A build or a pack that includes the Vital
importer together with other code is subject to the GPL for the combined work; the Serum importer, the engine and the remote page do not depend on it. The one exception is the remote page's import bundle: `import_bundle.zip` contains the Vital importer (with this file and the licence text under `licenses/`) so the page can convert `.vital` files; build it with `--no-vital` for a bundle that is not GPL.

"Vital" is a trademark of its owner and is named here only to identify the origin of the plugin format and algorithms. TinyHouse is not endorsed by, affiliated
with or supported by Matt Tytel or Vital Audio. This repository contains no Vital presets, wavetables or renders.

The engine's Warp Chain option (an oscillator that is a warp source keeps its own warps, and ring modulation at Vital's depth) is BSD-3-Clause code written from behaviour measured on the plugin; it contains no Vital source code. It is off in every Serum preset.

**Engine code derived from Vital.** Seven parts of the engine are ports of Vital's own algorithms, written with Vital's source in front of us (Copyright 2013-2019 Matt Tytel, GPL-3.0-or-later): the comb filter law (`CombFilter::processVital` in `schwung-tablor/src/dsp/comb.h`, from `synthesis/filters/comb_filter.cpp`), the formant voice filter (`vitalFormantSet` and `FormantBank` in `schwung-tablor/src/dsp/formant.h`, from `synthesis/filters/formant_filter.cpp`, `formant_manager.cpp` and `digital_svf.cpp`), the compressor law (`Fx::processCompVital` and its helpers in `schwung-tablor/src/dsp/fx.h`, from `synthesis/effects/compressor.cpp` and the Linkwitz-Riley crossover) the chorus (`ModFx::processChorusVital` in `fx.h`, from `synthesis/modules/chorus_module.cpp` and the mono delay line of `synthesis/effects/delay.cpp`), the flanger (`processFlangerVital`, from `synthesis/modules/flanger_module.cpp` and `delay.cpp`) the phaser (`processPhaserVital`, from `synthesis/effects/phaser.cpp` and `synthesis/filters/phaser_filter.cpp`) and the reverb (`Fx::processReverbVital`, from `synthesis/effects/reverb.cpp`). All are off unless a preset sets them (Serum presets never do), but they are in the source, so a built engine (`dsp.so`) that includes them is **GPL-3.0-or-later** as a combined work. Release that build, or a pack containing it, under the GPL.

## serum2vital (the Serum 1 import path)

Serum 1 presets (`.fxp`) are read by the Serum 1 reader of [serum2vital](https://github.com/btesser/serum2vital) (a Serum-to-Vital preset converter by its author,
licensed under the GNU General Public License version 3 or later). Its reader and the Serum 1 parameter and menu tables it ships are vendored, unmodified apart from
a licence header, as `converter/s1reader/serum1.py`, `serum_params.py` and `serum_tables.py` (from commit b67d9d3d0b8e). serum2vital credits
[0xdevalias' reverse-engineering notes](https://gist.github.com/0xdevalias/135a18e979ac8e302ebbc700a50a8d74) for Serum 1's parameter list. TinyHouse's own Serum 1
translation, `converter/serum1_import.py`, and its test, `calibration/test_serum1_import.py`, use that reader and two laws serum2vital measured on Serum 1
(the compressor gain and the noise pitch knob), so they are **GPL-3.0-or-later** as well. Like the Vital importer they ship in `import_bundle.zip` and the module's
converter folder with the licence text, and `--no-vital` leaves both out.

"Serum" is a trademark of Xfer Records and is named here only to identify the preset format. TinyHouse is not endorsed by or affiliated with Xfer Records or
serum2vital's author. This repository contains no Serum 1 presets.

## The module's converter folder (convert on load)

The released module carries a `converter/` folder, so the Move can convert an imported preset again when an update brings a newer converter. Besides
TinyHouse's own converter (and the Vital importer, above) it holds:

- **NumPy** 2.2.6 (the manylinux aarch64 wheel for CPython 3.10), BSD-3-Clause, Copyright NumPy Developers, with the libraries the wheel bundles
  (OpenBLAS and the GCC runtime, under their own permissive licences). The full texts are in `converter/lib/numpy-2.2.6.dist-info/LICENSE.txt`.
- **serum2-preset-loader** (MIT, by its author), to read `.SerumPreset` files, with its licence in `converter/serum2_preset_loader/LICENSE`, as in the
  remote page's import bundle.
