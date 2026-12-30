#!/usr/bin/env python3
"""Convert a Standard MIDI File into a Yamaha SEQTRAK project over USB MIDI.

Protocol reference (verified on hardware):
https://github.com/jaeggerr/seqtrak-docs

Overview
--------
The SEQTRAK has no MIDI-file import for whole projects; its 8 project slots
are written through SysEx while the project is selected:

  * melodic tracks (SYNTH 1 / SYNTH 2 / DX / SAMPLER = parts 7-10) use the
    synth piano roll:  F0 43 10 7F 1C 0C 72 (local<<4) 00 eh el 00 nn vv 00 gh gl F7
  * drum tracks (KICK..PERC 2 = parts 0-6, type DRUM) use step record:
                      F0 43 10 7F 1C 0C 70 tt 00 ss nn vv gh gl F7

Limits of the hardware: 11 tracks, 6 patterns per track, at most 128 steps
(8 bars in 4/4) per pattern and 16 scenes in song mode.  The converter splits
the MIDI into 8-bar chunks, deduplicates identical chunks per track so a
repeating song fits the 6-pattern limit, and chains the chunks as scenes.

Usage
-----
    python midi2seqtrak.py song.mid                     # dry run: print the plan
    python midi2seqtrak.py song.mid --project 1 --write # write into project 1
    python midi2seqtrak.py --info                       # read current device state
    python midi2seqtrak.py --list                       # list MIDI ports

Only the Standard MIDI File timing of 4/4 is assumed (1 bar = 4 beats); the
notes are converted to the 480-tick / 120-tick-per-step sequencer grid.
"""
from __future__ import annotations

import argparse
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, field

try:
    import mido
except ImportError:  # pragma: no cover
    mido = None

SEQ_PPQ = 480               # SEQTRAK sequencer ticks per quarter note
STEP_TICKS = 120            # one 16th-note step
BAR_TICKS = 4 * SEQ_PPQ     # one 4/4 bar
MAX_STEPS = 128             # steps per pattern
MAX_BARS = 8                # bars per pattern
MAX_PATTERNS = 6            # pattern slots per track
MAX_SCENES = 16             # song-mode scenes per project
EVENT_TIME_OFFSET = 60      # eventTime = step*120 + 60 (neutral micro timing)

DRUM_PARTS = list(range(0, 7))
MELODIC_PARTS = [7, 8, 9, 10]
PART_NAMES = ["KICK", "SNARE", "CLAP", "HAT 1", "HAT 2", "PERC 1", "PERC 2",
              "SYNTH 1", "SYNTH 2", "DX", "SAMPLER"]
# Synth piano roll indexes the melodic block locally 0-3 (verified on hardware)
SYNTH_LOCAL = {7: 0, 8: 1, 9: 2, 10: 3}
DRUM_NOTE = 0x3C            # step record uses the fixed drum note C3
DRUM_GATE = 120             # one 16th step
# General MIDI percussion notes mapped to the SEQTRAK's named drum tracks
GM_DRUM_HINTS = {
    35: 0, 36: 0,       # bass drum     -> KICK
    38: 1, 40: 1,       # snare         -> SNARE
    39: 2,              # hand clap     -> CLAP
    42: 3, 44: 3,       # closed hi-hat -> HAT 1
    46: 4,              # open hi-hat   -> HAT 2
    41: 5, 43: 5, 45: 5, 47: 5, 48: 5, 50: 5,  # toms -> PERC 1
    37: 6, 49: 6, 51: 6, 54: 6, 56: 6, 57: 6, 59: 6,  # misc -> PERC 2
}
# When an un-hinted drum pitch still needs a slot, prefer percussion slots
# before falling back to hats/snare/kick.
DRUM_FILL_ORDER = [6, 4, 5, 2, 1, 3, 0]      # PERC 2, HAT 2, PERC 1, ...
DEST_PARTS = {
    "kick": 0, "snare": 1, "clap": 2, "hat1": 3, "hat2": 4, "perc1": 5, "perc2": 6,
    "synth1": 7, "synth2": 8, "dx": 9, "sampler": 10,
}

MFR = 0x43
GROUP = (0x7F, 0x1C)
MODEL = 0x0C
DEFAULT_PORT = "SEQTRAK"


# --------------------------------------------------------------------------
# SysEx framing (Parameter Change / Request; no checksum on these two forms)
# --------------------------------------------------------------------------

def pc(ah: int, am: int, al: int, data=()):
    """Parameter Change: F0 43 10 7F 1C 0C ah am al dd... F7"""
    return [0xF0, MFR, 0x10, *GROUP, MODEL, ah, am, al, *data, 0xF7]


def pr(ah: int, am: int, al: int):
    """Parameter Request: F0 43 30 7F 1C 0C ah am al F7"""
    return [0xF0, MFR, 0x30, *GROUP, MODEL, ah, am, al, 0xF7]


def enc14(value: int):
    """14-bit value split into two 7-bit bytes, MSB first."""
    return [(value >> 7) & 0x7F, value & 0x7F]


def dec14(data) -> int:
    v = 0
    for b in data:
        v = (v << 7) | (b & 0x7F)
    return v


def unpack7(data) -> str:
    """Decode a 7-into-8 packed name field (blocks of 8 MIDI bytes -> 7 bytes)."""
    raw = bytearray()
    i = 0
    while i + 8 <= len(data):
        h = data[i]
        grp = data[i + 1:i + 8]
        i += 8
        for k in range(7):
            raw.append(grp[k] | (((h >> (6 - k)) & 1) << 7))
    return bytes(raw).split(b"\0")[0].decode("utf-8", "replace").strip()


# --------------------------------------------------------------------------
# MIDI file -> notes
# --------------------------------------------------------------------------

@dataclass
class Note:
    track: int
    channel: int
    start: int      # SEQTRAK ticks
    dur: int
    pitch: int
    velocity: int


@dataclass
class MidiData:
    path: str
    ppq: int
    bpm: float
    tempo_changes: int
    track_names: dict
    notes: list
    total_bars: int


def load_midi(path: str) -> MidiData:
    if mido is None:
        raise SystemExit("mido is required: pip install mido")
    mid = mido.MidiFile(path)
    ppq = mid.ticks_per_beat or SEQ_PPQ
    scale = SEQ_PPQ / ppq
    bpm = 120.0
    got_tempo = False
    tempo_changes = 0
    track_names = {}
    notes = []
    for ti, track in enumerate(mid.tracks):
        tick = 0
        active = defaultdict(list)
        for msg in track:
            tick += msg.time
            if msg.type == "set_tempo":
                tempo_changes += 1
                if not got_tempo:
                    bpm = float(mido.tempo2bpm(msg.tempo))
                    got_tempo = True
            elif msg.type == "track_name":
                track_names[ti] = msg.name
            elif msg.type == "note_on" and msg.velocity > 0:
                active[(msg.channel, msg.note)].append((tick, msg.velocity))
            elif msg.type == "note_off" or (msg.type == "note_on" and msg.velocity == 0):
                stack = active.get((msg.channel, msg.note))
                if not stack:
                    continue
                start_t, vel = stack.pop(0)
                start = int(round(start_t * scale))
                end = int(round(tick * scale))
                notes.append(Note(ti, msg.channel, start, max(1, end - start),
                                  msg.note, vel))
    if not notes:
        raise SystemExit(f"no notes in {path}")
    end_tick = max(n.start + n.dur for n in notes)
    total_bars = max(1, (end_tick + BAR_TICKS - 1) // BAR_TICKS)
    return MidiData(path, ppq, round(bpm, 2), tempo_changes, track_names,
                    notes, total_bars)


# --------------------------------------------------------------------------
# MIDI notes -> SEQTRAK tracks
# --------------------------------------------------------------------------

@dataclass
class Track:
    part: int | None = None
    name: str = ""
    label: str = ""                # short source id, e.g. "t3" or "d35+d36"
    kind: str = "melodic"          # "melodic" | "drum"
    notes: list = field(default_factory=list)
    drum_pitch: int | None = None
    patterns: dict = field(default_factory=dict)   # slot -> events
    chunk_slot: list = field(default_factory=list)  # chunk -> slot
    pattern_steps: dict = field(default_factory=dict)  # slot -> steps

    def signature(self, events) -> tuple:
        return tuple(events)


def build_sources(md: MidiData):
    """Group notes into sources: drums by pitch, melodic by MIDI track."""
    drum_by_pitch = defaultdict(list)
    melodic_by_track = defaultdict(list)
    for n in md.notes:
        if n.channel == 9:
            drum_by_pitch[n.pitch].append(n)
        else:
            melodic_by_track[n.track].append(n)
    return melodic_by_track, drum_by_pitch


def build_tracks(md: MidiData, min_notes: int = 2):
    """Group the MIDI into sources: drums by pitch, melodic by MIDI track.

    A drum channel (MIDI channel 10, index 9) is split by note number: each
    distinct pitch becomes one SEQTRAK DRUM track (single sound).  Everything
    else is grouped per MIDI track, so the multi-channel "Effects" track of a
    GM file lands on one SEQTRAK synth track.

    Automatic curation (no --map needed):
      * drum pitches that share the exact same onset list are merged into one
        SEQTRAK track (e.g. a clap layered on another layer);
      * sources with fewer than `min_notes` notes are dropped.
    """
    melodic_by_track, drum_by_pitch = build_sources(md)

    tracks = []
    for ti in sorted(melodic_by_track):
        notes = melodic_by_track[ti]
        name = md.track_names.get(ti) or f"track {ti}"
        if len(notes) < min_notes:
            print(f"auto: dropped t{ti} ({name}): {len(notes)} note(s) < --min-notes {min_notes}")
            continue
        tracks.append(Track(name=f"{name} (track {ti})", label=f"t{ti}",
                            kind="melodic", notes=notes))

    # group drum pitches by identical onset list
    groups = {}
    for pitch in sorted(drum_by_pitch):
        onsets = tuple(n.start for n in drum_by_pitch[pitch])
        groups.setdefault(onsets, []).append(pitch)
    for pitches in groups.values():
        # the GM hint decides which pitch names the merged track
        by_hint = sorted(pitches, key=lambda p: (GM_DRUM_HINTS.get(p, 99), p))
        primary = by_hint[0]
        label = "+".join(f"d{p}" for p in sorted(pitches))
        notes = [n for p in pitches for n in drum_by_pitch[p]]
        if len(pitches) > 1:
            print(f"auto: merged {label} (identical onsets, {len(drum_by_pitch[primary])} hits)")
        if len(notes) < min_notes:
            print(f"auto: dropped {label}: {len(notes)} note(s) < --min-notes {min_notes}")
            continue
        tracks.append(Track(name=label, label=label, kind="drum", notes=notes,
                            drum_pitch=primary))
    return tracks


def _mean_pitch(notes) -> float:
    return sum(n.pitch for n in notes) / len(notes)


def unique_chunk_count(md: MidiData, notes, bars_per_pattern: int) -> int:
    """Distinct 8-bar (or bars_per_pattern) patterns of a melodic note list."""
    chunk = bars_per_pattern * BAR_TICKS
    n_chunks = max(1, (md.total_bars + bars_per_pattern - 1) // bars_per_pattern)
    tr = Track(kind="melodic", notes=notes)
    by = [[] for _ in range(n_chunks)]
    for n in notes:
        by[min(n.start // chunk, n_chunks - 1)].append(n)
    sigs = set()
    for c, cn in enumerate(by):
        ev = tuple(sorted(set(convert_events(tr, cn, c * chunk,
                                             bars_per_pattern * 16))))
        sigs.add(ev)
    return len(sigs)


def merge_melodic(md: MidiData, melodic, bars_per_pattern: int, capacity: int):
    """Merge melodic sources until <= capacity, staying <= MAX_PATTERNS patterns.

    Greedy: each round merge the pair with the closest mean pitch whose merged
    chunk pattern count still fits the 6-pattern limit.
    """
    clusters = [{"notes": list(t.notes), "labels": [t.label or t.name]}
                for t in melodic]
    while len(clusters) > capacity:
        best = None
        for i in range(len(clusters)):
            for j in range(i + 1, len(clusters)):
                notes = clusters[i]["notes"] + clusters[j]["notes"]
                if unique_chunk_count(md, notes, bars_per_pattern) > MAX_PATTERNS:
                    continue
                key = (abs(_mean_pitch(clusters[i]["notes"])
                           - _mean_pitch(clusters[j]["notes"])), len(notes))
                if best is None or key < best[0]:
                    best = (key, i, j)
        if best is None:
            raise SystemExit(
                "cannot merge melodic sources automatically within the "
                f"{MAX_PATTERNS}-pattern limit; use --map")
        _, i, j = best
        a, b = clusters[i], clusters[j]
        print(f"auto: merged melodic {'+'.join(a['labels'] + b['labels'])} "
              f"({len(clusters)} -> {len(clusters) - 1} sources, by pitch)")
        a["notes"] += b["notes"]
        a["labels"] += b["labels"]
        del clusters[j]
    return [Track(name="+".join(c["labels"]), label="+".join(c["labels"]),
                  kind="melodic", notes=c["notes"]) for c in clusters]


def merge_drums(drums, capacity: int):
    """Merge drum sources until <= capacity: same GM hint first, else nearest pitch."""
    items = list(drums)
    while len(items) > capacity:
        best = None
        for i in range(len(items)):
            for j in range(i + 1, len(items)):
                hi = GM_DRUM_HINTS.get(items[i].drum_pitch, 99)
                hj = GM_DRUM_HINTS.get(items[j].drum_pitch, 99)
                same_hint = 0 if (hi == hj and hi != 99) else 1
                dist = abs((items[i].drum_pitch or 0) - (items[j].drum_pitch or 0))
                key = (same_hint, dist)
                if best is None or key < best[0]:
                    best = (key, i, j)
        _, i, j = best
        a, b = items[i], items[j]
        labels = sorted([a.label or a.name, b.label or b.name])
        label = "+".join(labels)
        print(f"auto: merged drums {label} "
              f"({len(items)} -> {len(items) - 1} drum tracks)")
        ha = GM_DRUM_HINTS.get(a.drum_pitch, 99)
        hb = GM_DRUM_HINTS.get(b.drum_pitch, 99)
        primary = a.drum_pitch if ha <= hb else b.drum_pitch
        items[i] = Track(name=label, label=label, kind="drum",
                         notes=a.notes + b.notes, drum_pitch=primary)
        del items[j]
    return items


def reduce_sources(md: MidiData, tracks, bars_per_pattern: int,
                   melodic_capacity: int):
    melodic = [t for t in tracks if t.kind == "melodic"]
    drums = [t for t in tracks if t.kind == "drum"]
    if len(melodic) > melodic_capacity:
        melodic = merge_melodic(md, melodic, bars_per_pattern, melodic_capacity)
    if len(drums) > len(DRUM_PARTS):
        drums = merge_drums(drums, len(DRUM_PARTS))
    return melodic + drums


ROLE_KEYS = {
    "bass": ("bass", "sub"),
    "pad": ("pad", "string", "choir", "organ"),
    "melody": ("lead", "pluck", "arp", "solo"),
}


def guess_sound_role(name: str) -> str | None:
    n = (name or "").lower()
    for role, keys in ROLE_KEYS.items():
        if any(k in n for k in keys):
            return role
    return None


def melodic_role(notes) -> str | None:
    """Classify a melodic source from its notes: bass / pad / melody.

    Polyphony is tested before register: a low chord is still a pad.
    """
    if not notes:
        return None
    mean = sum(n.pitch for n in notes) / len(notes)
    order = sorted(notes, key=lambda n: n.start)
    poly = 0
    cur_end = -1
    for n in order:
        if n.start < cur_end:
            poly += 1
        cur_end = max(cur_end, n.start + n.dur)
    if poly / len(order) >= 0.30:
        return "pad"
    if mean <= 53:
        return "bass"
    return "melody"


def assign_parts(tracks, sound_names=None) -> None:
    melodic = [t for t in tracks if t.kind == "melodic"]
    drums = [t for t in tracks if t.kind == "drum"]
    if len(melodic) > len(MELODIC_PARTS):
        names = ", ".join(f"{t.name} ({len(t.notes)} notes)" for t in melodic)
        raise SystemExit(
            f"too many melodic sources ({len(melodic)}) for SYNTH 1/SYNTH 2/DX/SAMPLER:\n"
            f"  {names}\n"
            "Merge MIDI tracks in your editor, or re-type a drum track to SYNTH "
            "(destructive; see reference/seqtrak-docs/docs/13-track-types.md).")
    if len(drums) > len(DRUM_PARTS):
        names = ", ".join(t.name for t in drums)
        raise SystemExit(
            f"too many drum pitches ({len(drums)}) for the 7 drum tracks:\n  {names}\n"
            "Reduce the pitches, or map some to a DRUMKIT track by hand.")
    if sound_names:
        # put each melodic source on the part whose project sound matches
        # the source's role (bass / pad / melody)
        remaining = list(MELODIC_PARTS)
        pending = []
        for tr in melodic:
            role = melodic_role(tr.notes)
            match = next((p for p in remaining
                          if guess_sound_role(sound_names.get(p, "")) == role), None)
            if match is None:
                pending.append((tr, role))
            else:
                tr.part = match
                remaining.remove(match)
                print(f"fit: {tr.name} [{role}] -> {PART_NAMES[match]} "
                      f"({sound_names.get(match)})")
        for tr, role in pending:
            if not remaining:
                raise SystemExit("no free melodic part left (should not happen)")
            # prefer a part that has a sound; SAMPLER (10) last
            part = min(remaining, key=lambda p: (
                0 if sound_names.get(p) else 1, 1 if p == 10 else 0, p))
            remaining.remove(part)
            tr.part = part
            print(f"fit: {tr.name} [{role}] -> {PART_NAMES[part]} "
                  f"(fallback; sound={sound_names.get(part)!r})")
    else:
        for tr, part in zip(melodic, MELODIC_PARTS):
            tr.part = part
    # drums: honour the GM note -> named-track hints first, then fill the rest
    free = set(DRUM_PARTS)
    ordered = sorted(drums, key=lambda t: (GM_DRUM_HINTS.get(t.drum_pitch, 99),
                                           t.drum_pitch))
    for tr in ordered:
        hint = GM_DRUM_HINTS.get(tr.drum_pitch)
        if hint is not None and hint in free:
            tr.part = hint
            free.remove(hint)
    for tr in ordered:
        if tr.part is None:
            hint = GM_DRUM_HINTS.get(tr.drum_pitch)
            if hint is None:
                tr.part = next((p for p in DRUM_FILL_ORDER if p in free), min(free))
            else:
                # hint already taken: take the free part nearest to the hint,
                # preferring percussion slots on a tie
                tr.part = min(free, key=lambda p: (
                    abs(p - hint),
                    DRUM_FILL_ORDER.index(p) if p in DRUM_FILL_ORDER else 99))
            free.remove(tr.part)


def parse_mapping(spec: str):
    """Parse 'dest=src+src,dest=src,...' into [(dest, part, [src keys])].

    Source keys: 't<N>' = melodic MIDI track N, 'd<P>' = drum pitch P.
    Destination names: kick snare clap hat1 hat2 perc1 perc2 synth1 synth2 dx sampler.
    """
    out = []
    seen_dest = set()
    for item in spec.split(","):
        item = item.strip()
        if not item:
            continue
        if "=" not in item:
            raise SystemExit(f"--map: expected DEST=SRC, got {item!r}")
        dest, srcs = item.split("=", 1)
        dest = dest.strip().lower()
        if dest not in DEST_PARTS:
            raise SystemExit(
                f"--map: unknown destination {dest!r}; choose from "
                f"{', '.join(DEST_PARTS)}")
        if dest in seen_dest:
            raise SystemExit(f"--map: destination {dest!r} given twice")
        seen_dest.add(dest)
        keys = [s.strip().lower() for s in srcs.split("+") if s.strip()]
        if not keys:
            raise SystemExit(f"--map: no source for {dest!r}")
        out.append((dest, DEST_PARTS[dest], keys))
    return out


def tracks_from_mapping(md: MidiData, mapping):
    """Build tracks from an explicit --map: several sources can share a track."""
    melodic_by_track, drum_by_pitch = build_sources(md)
    used = set()
    tracks = []
    for dest, part, keys in mapping:
        kind = "drum" if part < 7 else "melodic"
        notes = []
        names = []
        for key in keys:
            if len(key) < 2 or key[0] not in "td" or not key[1:].isdigit():
                raise SystemExit(f"--map: bad source {key!r} (use t<N> or d<P>)")
            if key in used:
                raise SystemExit(f"--map: source {key} mapped more than once")
            if key[0] == "t":
                ti = int(key[1:])
                if ti not in melodic_by_track:
                    raise SystemExit(
                        f"--map: melodic source t{ti} has no notes; sources are "
                        + ", ".join(f"t{i}" for i in sorted(melodic_by_track)))
                if kind != "melodic":
                    raise SystemExit(
                        f"--map: t{ti} is melodic, cannot go to drum track {dest}")
                notes += melodic_by_track[ti]
            else:
                pitch = int(key[1:])
                if pitch not in drum_by_pitch:
                    raise SystemExit(
                        f"--map: drum pitch d{pitch} has no notes; sources are "
                        + ", ".join(f"d{p}" for p in sorted(drum_by_pitch)))
                if kind != "drum":
                    raise SystemExit(
                        f"--map: d{pitch} is a drum pitch, cannot go to {dest}")
                notes += drum_by_pitch[pitch]
            used.add(key)
            names.append(key)
        tracks.append(Track(part=part, name="+".join(names), kind=kind, notes=notes))

    all_sources = {f"t{i}" for i in melodic_by_track} | {
        f"d{p}" for p in drum_by_pitch}
    unused = sorted(all_sources - used)
    if unused:
        print("warning: --map leaves these sources out (dropped): "
              + ", ".join(unused))
    return tracks


def convert_events(tr: Track, notes, chunk_start: int, chunk_steps: int):
    """Events relative to the start of a chunk.

    melodic: list of (eventTime, pitch, velocity, gate)   -- piano roll
    drum:    list of (step, velocity)                     -- step record
    """
    if tr.kind == "melodic":
        events = []
        for n in notes:
            t_rel = n.start - chunk_start
            if t_rel < 0:
                continue
            event_time = t_rel + EVENT_TIME_OFFSET
            if event_time > 0x3FFF:
                continue
            gate = max(1, min(n.dur, 0x3FFF))
            events.append((event_time, n.pitch, max(1, min(n.velocity, 127)), gate))
        events.sort(key=lambda e: (e[0], e[1]))
        return events
    best = {}
    for n in notes:
        t_rel = n.start - chunk_start
        if t_rel < 0:
            continue
        step = (t_rel + STEP_TICKS // 2) // STEP_TICKS
        if step >= chunk_steps:
            continue
        vel = max(1, min(n.velocity, 127))
        if step not in best or vel > best[step]:
            best[step] = vel
    return [(step, best[step]) for step in sorted(best)]


@dataclass
class SongPlan:
    tracks: list
    total_bars: int
    bars_per_pattern: int
    chunk_bars: list
    n_chunks: int
    dedup: bool
    bpm: float


def plan_song(md: MidiData, bars_per_pattern: int = 8, dedup: bool = True,
              mapping=None, min_notes: int = 2, sound_names=None) -> SongPlan:
    if not 1 <= bars_per_pattern <= MAX_BARS:
        raise SystemExit(f"--bars-per-pattern must be 1..{MAX_BARS}")
    if mapping:
        tracks = tracks_from_mapping(md, mapping)
    else:
        tracks = build_tracks(md, min_notes=min_notes)
        melodic_capacity = len(MELODIC_PARTS)
        if sound_names:
            named = [p for p in MELODIC_PARTS if sound_names.get(p)]
            if named:
                melodic_capacity = len(named)
        tracks = reduce_sources(md, tracks, bars_per_pattern, melodic_capacity)
        assign_parts(tracks, sound_names=sound_names)
    total_bars = md.total_bars
    n_chunks = (total_bars + bars_per_pattern - 1) // bars_per_pattern
    if n_chunks > MAX_SCENES:
        raise SystemExit(f"{total_bars} bars need {n_chunks} scenes; the SEQTRAK has {MAX_SCENES}.")
    if not dedup and n_chunks > MAX_PATTERNS:
        raise SystemExit(
            f"{total_bars} bars need {n_chunks} patterns per track without dedup "
            f"(max {MAX_PATTERNS}); drop --no-dedup, or shorten the song to "
            f"{MAX_PATTERNS * bars_per_pattern} bars.")
    chunk_ticks = bars_per_pattern * BAR_TICKS
    chunk_bars = [min(bars_per_pattern, total_bars - c * bars_per_pattern)
                  for c in range(n_chunks)]

    for tr in tracks:
        by_chunk = [[] for _ in range(n_chunks)]
        for n in tr.notes:
            c = min(n.start // chunk_ticks, n_chunks - 1)
            by_chunk[c].append(n)
        sig_to_slot = {}
        slots = []
        tr.patterns = {}
        for c, cnotes in enumerate(by_chunk):
            steps = chunk_bars[c] * 16
            events = convert_events(tr, cnotes, c * chunk_ticks, steps)
            if tr.kind == "melodic":
                # The piano roll holds only one note per (eventTime, note): a
                # second add at the same instant and pitch is ignored.  Merging
                # sources can produce such pairs; keep the loudest / longest.
                best = {}
                for e in events:
                    key = (e[0], e[1])
                    cur = best.get(key)
                    if cur is None or (e[2], e[3]) > (cur[2], cur[3]):
                        best[key] = e
                events = sorted(best.values())
            if dedup:
                sig = tr.signature(events)
                if sig not in sig_to_slot:
                    if len(sig_to_slot) >= MAX_PATTERNS:
                        raise SystemExit(
                            f"{tr.name}: more than {MAX_PATTERNS} distinct patterns "
                            "after deduplication; shorten the song or increase "
                            "--bars-per-pattern.")
                    sig_to_slot[sig] = len(sig_to_slot)
                    tr.patterns[sig_to_slot[sig]] = events
                slot = sig_to_slot[sig]
            else:
                slot = c
                tr.patterns[slot] = events
            slots.append(slot)
            tr.pattern_steps[slot] = max(tr.pattern_steps.get(slot, 0), steps)
        tr.chunk_slot = slots
    return SongPlan(tracks, total_bars, bars_per_pattern, chunk_bars,
                    n_chunks, dedup, md.bpm)


def print_plan(plan: SongPlan, md: MidiData, project: int | None) -> None:
    print(f"MIDI : {md.path}")
    print(f"       ppq={md.ppq}  tempo={md.bpm:g} BPM"
          + (f"  ({md.tempo_changes} tempo changes; the first one is used)"
             if md.tempo_changes > 1 else ""))
    print(f"       {len(md.notes)} notes, {md.total_bars} bars "
          f"(1 bar = 4/4, 480 ticks)")
    mode = "dedup" if plan.dedup else "no dedup"
    print(f"plan : {plan.n_chunks} scene(s) of {plan.bars_per_pattern} bars "
          f"({mode})"
          + (f", target project {project}" if project else ", target project ?"))
    print()
    print(f"{'SEQTRAK track':<14} {'source':<26} {'notes':>6} {'patterns':>8}")
    print("-" * 60)
    for tr in plan.tracks:
        used = {}
        for slot, events in tr.patterns.items():
            used[slot] = len(events)
        pats = ", ".join(f"P{s}={n}" for s, n in sorted(used.items()))
        print(f"{PART_NAMES[tr.part]:<14} {tr.name[:26]:<26} "
              f"{len(tr.notes):>6}  {pats}")
    print()
    if plan.n_chunks > 1:
        print("scenes (chunk -> pattern slot per track):")
        for c in range(plan.n_chunks):
            slots = " ".join(f"{PART_NAMES[t.part]}={t.chunk_slot[c]}"
                             for t in plan.tracks)
            print(f"  scene {c:2d} (bars {c * plan.bars_per_pattern + 1}-"
                  f"{(c + 1) * plan.bars_per_pattern}): {slots}")
    print()


# --------------------------------------------------------------------------
# USB MIDI link
# --------------------------------------------------------------------------

class Link:
    PACE = 0.002  # the official app waits 2 ms after every MIDI message

    def __init__(self, port_sub: str = DEFAULT_PORT):
        try:
            import rtmidi
        except ImportError:
            raise SystemExit("python-rtmidi is required: pip install python-rtmidi")
        outs = rtmidi.MidiOut().get_ports()
        ins = rtmidi.MidiIn().get_ports()
        oi = next((i for i, n in enumerate(outs) if port_sub.lower() in n.lower()), None)
        ii = next((i for i, n in enumerate(ins) if port_sub.lower() in n.lower()), None)
        if oi is None or ii is None:
            raise SystemExit(
                f"no MIDI port matching {port_sub!r}\n  OUT: {outs}\n  IN : {ins}")
        self.name_out, self.name_in = outs[oi], ins[ii]
        self.mo = rtmidi.MidiOut()
        self.mi = rtmidi.MidiIn()
        self.mo.open_port(oi)
        self.mi.open_port(ii)
        self.mi.ignore_types(sysex=False, timing=True, active_sense=True)
        time.sleep(0.25)
        self.drain()

    def close(self):
        try:
            self.mo.close_port()
            self.mi.close_port()
        except Exception:
            pass

    def drain(self):
        while self.mi.get_message():
            pass

    def send(self, msg, pace: bool = True):
        self.mo.send_message(list(msg))
        if pace:
            time.sleep(self.PACE)

    def write(self, ah: int, am: int, al: int, data=()):
        self.send(pc(ah, am, al, data))

    def request(self, ah: int, am: int, al: int, attempts: int = 6,
                timeout: float = 0.4):
        """Parameter Request -> reply data (may be [] for an empty reply) or None."""
        for _ in range(attempts):
            self.drain()
            self.mo.send_message(pr(ah, am, al))
            deadline = time.time() + timeout
            while time.time() < deadline:
                m = self.mi.get_message()
                if m and m[0]:
                    d = m[0]
                    if (len(d) >= 10 and d[0] == 0xF0 and d[1] == MFR
                            and d[3] == GROUP[0] and d[4] == GROUP[1]
                            and d[5] == MODEL
                            and d[6] == ah and d[7] == am and d[8] == al
                            and d[-1] == 0xF7):
                        return list(d[9:-1])
                else:
                    time.sleep(0.002)
            time.sleep(0.02)
        return None

    def read_int(self, ah: int, am: int, al: int):
        d = self.request(ah, am, al)
        return None if d is None else dec14(d)


# --------------------------------------------------------------------------
# Device operations
# --------------------------------------------------------------------------

def select_project(link: Link, slot: int) -> bool:
    """Switch the machine to project slot 0-7 and confirm with 01 10 15."""
    link.send([0xB0, 0x00, 64])   # Bank Select MSB 64 (project)
    link.send([0xB0, 0x20, 0x00]) # Bank Select LSB 0
    link.send([0xC0, slot & 0x7F])
    time.sleep(0.05)
    for _ in range(20):
        if link.read_int(0x01, 0x10, 0x15) == slot:
            return True
        time.sleep(0.05)
    return False


def read_sound_names(link: Link) -> dict:
    """Current sound name per part (01 1p 35), read-only."""
    names = {}
    for p in range(11):
        d = link.request(0x01, 0x10 | p, 0x35)
        names[p] = unpack7(d) if d else ""
    return names


def read_device_info(link: Link):
    print("SEQTRAK state:")
    print(f"  CurrentProject (01 10 15): {link.read_int(0x01, 0x10, 0x15)}")
    print(f"  SequencerStatus(01 10 20): {link.read_int(0x01, 0x10, 0x20)}")
    print(f"  Sampling       (01 10 22): {link.read_int(0x01, 0x10, 0x22)}")
    print(f"  ContentMode    (01 10 01): {link.read_int(0x01, 0x10, 0x01)}")
    print(f"  Tempo          (30 40 76): {link.read_int(0x30, 0x40, 0x76)}")
    print(f"  PatternSelMode (30 40 79): {link.read_int(0x30, 0x40, 0x79)}")
    print(f"  MasterStep     (30 40 7A): {link.read_int(0x30, 0x40, 0x7A)}")
    for p in range(11):
        atype = link.read_int(0x01, 0x10 | p, 0x3C)
        psel = link.read_int(0x30, 0x50 | p, 0x0F)
        print(f"  part {p:2d} {PART_NAMES[p]:<8} type={atype} selected_pattern={psel}")


def check_preconditions(link: Link, slot: int) -> None:
    cur = link.read_int(0x01, 0x10, 0x15)
    if cur is None:
        raise SystemExit("no reply from SEQTRAK (01 10 15). Check the USB port.")
    if cur != slot:
        print(f"switching project {cur} -> {slot} ...")
        if not select_project(link, slot):
            raise SystemExit(f"could not switch to project slot {slot}")
    seq = link.read_int(0x01, 0x10, 0x20)
    if seq != 0:
        raise SystemExit("the sequencer is running (01 10 20 != 0). Stop it first.")
    if link.read_int(0x01, 0x10, 0x22) != 0:
        raise SystemExit("the machine is sampling (01 10 22 != 0).")
    if link.read_int(0x01, 0x10, 0x01) != 0:
        raise SystemExit("the machine is in content-management mode (01 10 01 != 0).")


def clear_scenes(link: Link) -> int:
    removed = 0
    for scene in range(MAX_SCENES):
        if link.request(0x71, 0x40, scene):   # 33 data bytes = scene exists
            link.write(0x71, 0x20, 0x00, [scene])  # RemoveScene, scene in data
            removed += 1
    return removed


def clear_patterns(link: Link) -> None:
    for part in range(11):
        for slot in range(MAX_PATTERNS):
            link.write(0x01, 0x10 | part, 0x37, [slot])  # DeletePattern, slot in data


def write_pattern_note(link: Link, tr: Track, event, steps: int) -> None:
    part = tr.part
    if tr.kind == "melodic":
        et, pitch, vel, gate = event
        if et > 0x3FFF or gate > 0x3FFF:
            return
        local = SYNTH_LOCAL[part]
        data = enc14(et) + [0x00, pitch, vel, 0x00] + enc14(gate)
        link.write(0x72, local << 4, 0x00, data)
    else:
        step, vel = event
        if step >= steps:
            return
        link.write(0x70, part, 0x00,
                   [step, DRUM_NOTE, vel] + enc14(DRUM_GATE))


def select_pattern(link: Link, part: int, slot: int) -> None:
    for attempt in range(4):
        link.write(0x30, 0x50 | part, 0x0F, [slot])
        time.sleep(0.03)
        got = link.read_int(0x30, 0x50 | part, 0x0F)
        if got == slot:
            return
        time.sleep(0.03)
    raise SystemExit(f"Pattern Select = {slot} did not stick on part {part} "
                     f"(read back {got}); is Pattern Select Mode 1?")


def write_plan(link: Link, plan: SongPlan, project_slot: int,
               verify: bool = True) -> None:
    print(f"writing project slot {project_slot} "
          f"({plan.total_bars} bars, {plan.n_chunks} scene(s)) ...")
    check_preconditions(link, project_slot)

    # Pattern Select Mode = 1 so slots 3-5 are reachable
    link.write(0x30, 0x40, 0x79, [0x01])
    if link.read_int(0x30, 0x40, 0x79) != 1:
        raise SystemExit("could not set Pattern Select Mode (30 40 79) to 1")

    removed = clear_scenes(link)
    print(f"  cleared {removed} existing scene(s)")
    clear_patterns(link)
    print("  cleared all 66 pattern slots")

    # Track settings: audible volume and unmute for the tracks we use
    for tr in plan.tracks:
        link.write(0x30, 0x50 | tr.part, 0x00, [100])  # Volume
        link.write(0x30, 0x50 | tr.part, 0x29, [0])    # Mute = off

    # Project tempo, master step (longest pattern), neutral swing
    tempo = int(round(plan.bpm))
    link.write(0x30, 0x40, 0x76, enc14(max(5, min(tempo, 300))))
    master_steps = max(plan.bars_per_pattern, 1) * 16
    link.write(0x30, 0x40, 0x7A, enc14(master_steps))
    link.write(0x30, 0x40, 0x7C, enc14(128))  # Swing offset neutral (centred on 128)

    total_notes = 0
    for tr in plan.tracks:
        for slot in sorted(tr.patterns):
            events = tr.patterns[slot]
            steps = tr.pattern_steps.get(slot, plan.bars_per_pattern * 16)
            select_pattern(link, tr.part, slot)
            link.write(0x30, 0x50 | tr.part, 0x16 + 2 * slot, enc14(steps))
            for event in events:
                write_pattern_note(link, tr, event, steps)
            total_notes += len(events)
        print(f"  {PART_NAMES[tr.part]:<8} <- {tr.name}: "
              f"{sum(len(e) for e in tr.patterns.values())} event(s) "
              f"in {len(tr.patterns)} pattern(s)")
    print(f"  wrote {total_notes} note events")

    if plan.n_chunks > 1:
        print(f"  writing {plan.n_chunks} scene(s) ...")
        for c in range(plan.n_chunks):
            link.write(0x71, 0x00, 0x00, [c])  # AddScene, scene in data
            for tr in plan.tracks:
                slot = tr.chunk_slot[c]
                link.write(0x71, 0x10 | tr.part, 0x01, [c, slot])  # ChangePattern

    # Save the project (01 32 00 data 01)
    link.write(0x01, 0x32, 0x00, [0x01])
    time.sleep(0.3)
    print("  saved project (01 32 00 01)")

    if verify:
        verify_plan(link, plan)


def request_retry(link: Link, ah: int, am: int, al: int, tries: int = 4):
    """Parameter Request that retries on a missing reply (None), not on []."""
    for _ in range(tries):
        d = link.request(ah, am, al, attempts=2, timeout=0.25)
        if d is not None:
            return d
    return None


def verify_plan(link: Link, plan: SongPlan) -> None:
    print("verifying ...")
    time.sleep(1.0)  # let the machine settle after a long write burst
    checked = 0
    mismatches = []
    for tr in plan.tracks:
        for slot in sorted(tr.patterns):
            events = tr.patterns[slot]
            if not events:
                continue
            select_pattern(link, tr.part, slot)
            if tr.kind == "melodic":
                local = SYNTH_LOCAL[tr.part]
                got = []
                for idx in range(len(events)):
                    d = request_retry(link, 0x75, (local << 4) | (idx >> 7),
                                      idx & 0x7F)
                    if d is None:
                        raise SystemExit(
                            f"no reply reading {tr.name} pattern {slot} idx {idx}")
                    if not d:
                        break
                    got.append((dec14(d[0:2]), d[3], d[4], dec14(d[6:8])))
                got_sig = sorted(got)
                exp_sig = sorted(events)
            else:
                steps = tr.pattern_steps.get(slot, plan.bars_per_pattern * 16)
                got = []
                for s in range(steps):
                    d = request_retry(link, 0x70, 0x40 | tr.part, s)
                    if d is None:
                        raise SystemExit(
                            f"no reply reading {tr.name} pattern {slot} step {s}")
                    if d:
                        got.append((s, d[1]))
                got_sig = sorted(got)
                exp_sig = sorted(events)
            if got_sig != exp_sig:
                mismatches.append((tr.name, slot, len(events), len(got)))
            else:
                checked += len(events)
    if mismatches:
        print("  MISMATCHES:")
        for name, slot, want, got in mismatches:
            print(f"    {name} pattern {slot}: wrote {want}, read {got}")
        raise SystemExit("verification failed")
    print(f"  OK - {checked} note events read back as written")

    if plan.n_chunks > 1:
        for c in range(plan.n_chunks):
            d = request_retry(link, 0x71, 0x40, c)
            if not d:
                raise SystemExit(f"scene {c} is missing after write")
            patterns = list(d[2:13])
            for tr in plan.tracks:
                if patterns[tr.part] != tr.chunk_slot[c]:
                    raise SystemExit(
                        f"scene {c}: pattern for {PART_NAMES[tr.part]} read as "
                        f"{patterns[tr.part]}, wrote {tr.chunk_slot[c]}")
        print(f"  OK - {plan.n_chunks} scenes read back as written")


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="Convert a Standard MIDI File into a Yamaha SEQTRAK "
                    "project over USB MIDI (SysEx).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="The write step is destructive for the chosen project slot.")
    ap.add_argument("midi", nargs="?", help="Standard MIDI File (.mid)")
    ap.add_argument("--project", type=int, metavar="N",
                    help="SEQTRAK project number 1-8 (written to slot N-1)")
    ap.add_argument("--write", action="store_true",
                    help="actually write to the device (default: dry run)")
    ap.add_argument("--bars-per-pattern", type=int, default=8,
                    help="bars per pattern, 1-8 (default 8 = 128 steps)")
    ap.add_argument("--no-dedup", action="store_true",
                    help="do not deduplicate identical chunks")
    ap.add_argument("--min-notes", type=int, default=2, metavar="N",
                    help="drop sources with fewer than N notes (default 2)")
    ap.add_argument("--map", metavar="SPEC",
                    help="explicit track mapping, e.g. "
                         "'synth1=t8+t9,dx=t4+t2,kick=d35+d36' "
                         "(t<N>=MIDI track N, d<P>=drum pitch P)")
    ap.add_argument("--verify", action="store_true", default=True,
                    help="read back and compare after writing (default on)")
    ap.add_argument("--no-verify", dest="verify", action="store_false")
    ap.add_argument("--fit-sounds", action="store_true",
                    help="read the target project's sound names and put each "
                         "melodic source on the part whose sound matches its "
                         "role (bass / pad / melody); also on by default with "
                         "--write when --map is not given")
    ap.add_argument("--port", default=DEFAULT_PORT,
                    help="MIDI port substring (default: SEQTRAK)")
    ap.add_argument("--list", action="store_true", help="list MIDI ports")
    ap.add_argument("--info", action="store_true",
                    help="read the current SEQTRAK state (read-only)")
    args = ap.parse_args(argv)

    if args.list:
        import mido as _m
        print("OUT ports:", _m.get_output_names())
        print("IN  ports:", _m.get_input_names())
        return 0

    if args.info:
        link = Link(args.port)
        try:
            read_device_info(link)
        finally:
            link.close()
        return 0

    if not args.midi:
        ap.error("give a MIDI file (or --info / --list)")
    if args.project is not None and not 1 <= args.project <= 8:
        ap.error("--project must be 1..8")

    if args.write and args.project is None:
        ap.error("--write needs --project N (1-8)")

    md = load_midi(args.midi)
    mapping = parse_mapping(args.map) if args.map else None
    slot = (args.project - 1) if args.project else None

    link = None
    sound_names = None
    want_fit = (not mapping) and (args.fit_sounds or args.write)
    if want_fit:
        if args.project is None:
            ap.error("--fit-sounds needs --project N (1-8)")
        link = Link(args.port)
        if not select_project(link, slot):
            link.close()
            raise SystemExit(f"could not switch to project slot {slot}")
        sound_names = read_sound_names(link)
        print("target project sounds:")
        for p in MELODIC_PARTS:
            print(f"  {PART_NAMES[p]:<8} {sound_names[p] or '(none)'}")

    try:
        plan = plan_song(md, args.bars_per_pattern, dedup=not args.no_dedup,
                         mapping=mapping, min_notes=args.min_notes,
                         sound_names=sound_names)
        print_plan(plan, md, args.project)

        if not args.write:
            print("dry run: nothing sent. Re-run with --write --project N to write.")
            return 0

        if md.tempo_changes > 1:
            print("warning: multiple tempo events; the first one is used.")

        print(f"WARNING: project {args.project} (slot {slot}) will be overwritten.")
        if link is None:
            link = Link(args.port)
        write_plan(link, plan, slot, verify=args.verify)
    finally:
        if link is not None:
            link.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
