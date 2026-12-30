#!/usr/bin/env python3
"""Build a MIDI file from Hooktheory TheoryTab (Hookpad) JSON data.

Data source (one request per TheoryTab section):
    https://www.hooktheory.com/v1/songs/public/<section-hash>?fields=ID,xmlData,song,jsonData

The Hookpad `jsonData` holds:
  * `keys`    - tonic / scale (e.g. C# minor)
  * `tempos`  - BPM (123)
  * `meters`  - 4/4
  * `chords`  - chord events as roman-numeral degrees (root, applied, type, inversion)
  * `notes`   - the melody line as scale degrees: sd, octave, beat, duration

This tool turns that into a type-1 MIDI with three tracks:
  track 1 : melody  (MIDI channel 0)
  track 2 : chords  (MIDI channel 1)
  track 3 : bass    (MIDI channel 2, chord bass note an octave lower)

Mapping conventions (checked against the page's stated melody range):
  pitch = 60 + tonic_pc + 12*octave + scale_degree_semitone  (C#=Db -> tonic pc 1)
  C# minor : 1,2,3,4,5,6,7 -> 0,2,3,5,7,8,10
  Db major : 1,2,3,4,5,6,7 -> 0,2,4,5,7,9,11
  # raises / b lowers the degree by one semitone (e.g. b7 = A# in C# minor).

Hookpad chord semantics used:
  * `root`    = target scale degree ("denominator")
  * `applied` = the chord's own degree when it is a secondary chord (0 = none)
  * `type`    5 = triad, 7 = seventh chord
  * `inversion` 0..3
  The `rel` string lists the roman numeral of each chord event in order.
"""
from __future__ import annotations

import argparse
import json
import re
import sys

import mido

PPQ = 480
BEAT = PPQ

SCALE = {"major": [0, 2, 4, 5, 7, 9, 11],
         "minor": [0, 2, 3, 5, 7, 8, 10]}
TONIC_PC = {"C": 0, "C#": 1, "Db": 1, "D": 2, "D#": 3, "Eb": 3, "E": 4, "F": 5,
            "F#": 6, "Gb": 6, "G": 7, "G#": 8, "Ab": 8, "A": 9, "A#": 10,
            "Bb": 10, "B": 11}
ROMAN = {"i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6, "vii": 7}

NOTE_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]


def midi_name(p: int) -> str:
    return f"{NOTE_NAMES[p % 12]}{p // 12 - 1}"


# --------------------------------------------------------------------------
# scale degrees / roman numerals
# --------------------------------------------------------------------------

def degree_to_semitone(sd, scale) -> int:
    s = str(sd).strip()
    acc = 0
    while s and s[0] in "#b":
        acc += 1 if s[0] == "#" else -1
        s = s[1:]
    return scale[int(s) - 1] + acc


def parse_roman(token: str) -> dict:
    """'viio/VII' -> numeral 'vii', dim True, target 'VII'."""
    left, _, target = token.strip().partition("/")
    dim = "o" in left or "°" in left
    left = left.replace("o", "").replace("°", "")
    m = re.match(r"^([ivIV]+)(.*)$", left)
    if not m:
        raise ValueError(f"cannot parse roman numeral {token!r}")
    numeral, rest = m.group(1), m.group(2)
    inversion, seventh = 0, False
    if rest == "6":
        inversion = 1
    elif rest == "65":
        inversion, seventh = 1, True
    elif rest == "43":
        inversion, seventh = 2, True
    elif rest == "42":
        inversion, seventh = 3, True
    elif rest == "7":
        seventh = True
    elif rest:
        raise ValueError(f"unknown figure {rest!r} in {token!r}")
    return {"numeral": numeral, "dim": dim, "inversion": inversion,
            "seventh": seventh, "target": target or None}


def chord_pitch_classes(tonic_pc: int, scale_name: str, token: str):
    """Return ([root, third, fifth, (seventh)] pitch classes, inversion)."""
    info = parse_roman(token)
    numeral = info["numeral"]
    degree = ROMAN[numeral.lower()]
    if info["target"]:
        t = parse_roman(info["target"])
        t_degree = ROMAN[t["numeral"].lower()]
        t_tonic = (tonic_pc + SCALE[scale_name][t_degree - 1]) % 12
        t_scale = "major" if t["numeral"].isupper() else "minor"
        if info["dim"]:
            root = (t_tonic - 1) % 12          # leading tone of the target
        else:
            root = (t_tonic + SCALE[t_scale][degree - 1]) % 12
    else:
        root = (tonic_pc + SCALE[scale_name][degree - 1]) % 12
        if info["dim"] and scale_name == "minor" and degree == 7:
            root = (tonic_pc - 1) % 12          # leading tone (B# in C# minor)

    if info["dim"]:
        intervals = [0, 3, 6] + ([9] if info["seventh"] else [])
    elif numeral.isupper():
        intervals = [0, 4, 7] + ([10] if info["seventh"] else [])
    else:
        intervals = [0, 3, 7] + ([10] if info["seventh"] else [])
    return [(root + i) % 12 for i in intervals], info["inversion"]


# --------------------------------------------------------------------------
# chord / note extraction
# --------------------------------------------------------------------------

def align_rel_with_chords(chord_objs, rel_tokens):
    """One roman token per chord object; a split chord (same root/applied/
    type/inversion as the previous event) reuses the previous token."""
    tokens = [t for t in rel_tokens.split() if t]
    out = []
    ti = 0
    for k, c in enumerate(chord_objs):
        same = False
        if k > 0:
            p = chord_objs[k - 1]
            same = all(c.get(f) == p.get(f) for f in
                       ("root", "applied", "type", "inversion"))
        if same:
            out.append(out[-1])
        else:
            if ti >= len(tokens):
                raise ValueError("more chord events than rel tokens")
            out.append(tokens[ti])
            ti += 1
    if ti != len(tokens):
        raise ValueError(f"{len(tokens)} rel tokens for {ti} chord groups")
    return out


def build_section(jd: dict, rel: str, offset_beats: float):
    key = jd["keys"][0]
    tonic_pc = TONIC_PC[key["tonic"]]
    scale_name = key["scale"]
    tempo = jd["tempos"][0]["bpm"]
    meter = jd["meters"][0]
    scale = SCALE[scale_name]

    melody = []
    for n in jd["notes"]:
        if n.get("isRest"):
            continue
        pitch = 60 + tonic_pc + 12 * n["octave"] + degree_to_semitone(n["sd"], scale)
        start = round((offset_beats + n["beat"] - 1) * BEAT)
        dur = max(1, round(n["duration"] * BEAT))
        melody.append((start, dur, pitch))

    chord_objs = [c for c in jd["chords"] if not c.get("isRest")]
    toks = align_rel_with_chords(chord_objs, rel)

    chords = []   # (start, dur, [pitches])
    bass = []     # (start, dur, pitch)
    for c, tok in zip(chord_objs, toks):
        pcs, inv = chord_pitch_classes(tonic_pc, scale_name, tok)
        inv = c.get("inversion", inv) or inv
        ordered = pcs[inv:] + pcs[:inv]           # rotate so bass is first
        notes = _voice(ordered, center=52)
        start = round((offset_beats + c["beat"] - 1) * BEAT)
        dur = max(1, round(c["duration"] * BEAT))
        chords.append((start, dur, notes))
        b = ordered[0]
        while b < 36:
            b += 12
        while b >= 48:
            b -= 12
        bass.append((start, dur, b))
    return tempo, meter, melody, chords, bass


def _voice(ordered_pcs, center=52):
    """Ascending voicing of pcs (first pc is the bass) near `center`."""
    first = ordered_pcs[0]
    start = first + 12 * ((center - first) // 12)
    notes = [start]
    for pc in ordered_pcs[1:]:
        n = pc
        while n <= notes[-1]:
            n += 12
        notes.append(n)
    return notes


# --------------------------------------------------------------------------
# MIDI writer
# --------------------------------------------------------------------------

def add_events(track: mido.MidiTrack, events, channel: int, velocity: int):
    """events: list of (start_tick, dur_tick, pitch) or (start, dur, [pitches])."""
    msgs = []
    for start, dur, pitch in events:
        pitches = pitch if isinstance(pitch, (list, tuple)) else [pitch]
        for p in pitches:
            msgs.append((start, 1, mido.Message("note_on", channel=channel,
                                                note=int(p), velocity=velocity)))
            msgs.append((start + dur, 0, mido.Message("note_off", channel=channel,
                                                      note=int(p), velocity=0)))
    msgs.sort(key=lambda x: (x[0], x[1]))
    prev = 0
    for tick, _, msg in msgs:
        msg.time = tick - prev
        track.append(msg)
        prev = tick


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--verse", required=True, help="verse JSON (hooktheory API response)")
    ap.add_argument("--verse-rel", required=True, help="roman numerals of the verse section")
    ap.add_argument("--outro", help="outro JSON (hooktheory API response)")
    ap.add_argument("--outro-rel", help="roman numerals of the outro section")
    ap.add_argument("-o", "--out", required=True, help="output .mid")
    args = ap.parse_args(argv)

    sections = [(args.verse, args.verse_rel)]
    if args.outro:
        sections.append((args.outro, args.outro_rel or ""))

    offset = 0.0
    tempo = None
    all_melody, all_chords, all_bass = [], [], []
    for path, rel in sections:
        jd = json.loads(json.load(open(path, encoding="utf-8"))["jsonData"])
        t, meter, melody, chords, bass = build_section(jd, rel, offset)
        tempo = tempo or t
        end = jd.get("endBeat") or (max([c[0] for c in chords] + [0]) + 4)
        offset += (end - 1)  # endBeat is 1-based inclusive
        # shift events produced with local offset (already offset) -> keep
        all_melody += melody
        all_chords += chords
        all_bass += bass

    mid = mido.MidiFile(type=1, ticks_per_beat=PPQ)
    conductor = mido.MidiTrack()
    conductor.append(mido.MetaMessage("set_tempo", tempo=mido.bpm2tempo(tempo), time=0))
    conductor.append(mido.MetaMessage("time_signature", numerator=4, denominator=4,
                                      time=0))
    conductor.append(mido.MetaMessage("track_name", name="conductor", time=0))
    mid.tracks.append(conductor)

    for name, ch, events, vel in (
            ("Melody", 0, all_melody, 100),
            ("Chords", 1, all_chords, 80),
            ("Bass", 2, all_bass, 100)):
        tr = mido.MidiTrack()
        tr.append(mido.MetaMessage("track_name", name=name, time=0))
        add_events(tr, events, ch, vel)
        mid.tracks.append(tr)

    mid.save(args.out)
    total_beats = offset
    print(f"wrote {args.out}: {total_beats:g} beats ({total_beats/4:g} bars), "
          f"tempo {tempo} BPM, melody {len(all_melody)} notes, "
          f"{len(all_chords)} chords, {len(all_bass)} bass notes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
