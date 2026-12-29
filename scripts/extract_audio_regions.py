#!/usr/bin/env python3
"""
List every audio region of a Logic Pro project with its position on the timeline.

A region is stored in two places in `ProjectData`:

- an AudioRegion chunk (`gRuA`) says which part of which audio file it plays;
- a placement event in an EventSequence chunk (`qSvE`) says where on the
  timeline, and on which track, that region sits.

Reading the `gRuA` chunk alone therefore cannot give a position. This script
starts at the main track list, follows each placement to its region and audio
file, and converts musical time to seconds with the project's tempo map.

The layout was worked out by others; see "Audio region placements" in
docs/BINARY_FORMAT_FINDINGS.md for the sources and the byte offsets.
"""

import argparse
import csv
import json
import re
import struct
import sys
from fractions import Fraction
from pathlib import Path
from typing import Dict, Iterator, List, NamedTuple, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
from logic_project_common import extract_metadata_plist  # noqa: E402

FILE_HEADER = 24
CHUNK_HEADER = 36
MAGIC = b"\x23\x47\xc0\xab"

PPQ = 960                # ticks per quarter note
REGION_ORIGIN = 34560    # tick value of bar 1 in placement events
TEMPO_ORIGIN = 38400     # tick value of bar 1 in tempo events

MAIN_SEQUENCE = 1        # the project's main track list
SEQUENCE_CLASS = 0x17    # chunk class of track lists, folders and MIDI regions
TEMPO_CLASS = 0x03
AUDIO_PLACEMENT = 0x24
SEQUENCE_PLACEMENT = 0x20
TEMPO_EVENT = 0x60

FLAG_MUTED = 0x01
FLAG_INACTIVE_LANE = 0x10
FLAG_LOOPED = 0x200
COMP_LANE = 6            # track-row type of a comp inside a take folder

# Name -> (real frames per second, frames counted per timecode second, drop-frame)
FRAME_RATES = {
    "23.976": (Fraction(24000, 1001), 24, False),
    "24": (Fraction(24), 24, False),
    "25": (Fraction(25), 25, False),
    "29.97": (Fraction(30000, 1001), 30, False),
    "29.97df": (Fraction(30000, 1001), 30, True),
    "30": (Fraction(30), 30, False),
}
SUBFRAMES = 80
CSV_FIELDS = [
    "track", "region", "file", "smpte_start", "smpte_end", "start_seconds",
    "length_seconds", "start_quarter_notes", "source_start_samples",
    "length_samples", "muted", "looped",
]


class Chunk(NamedTuple):
    tag: str
    header: bytes
    data: bytes

    @property
    def class_id(self) -> int:
        return struct.unpack_from("<H", self.header, 6)[0]

    @property
    def group(self) -> int:
        """Sequence number, or audio file number for `gRuA` and `lFuA`."""
        return struct.unpack_from("<I", self.header, 8)[0] >> 18

    @property
    def index(self) -> int:
        """Region number within its audio file (`gRuA` only)."""
        return struct.unpack_from("<I", self.header, 14)[0]


def iter_chunks(data: bytes) -> Iterator[Chunk]:
    """Walk the flat chunk list. Raises ValueError if it does not add up."""
    if data[:4] != MAGIC:
        raise ValueError("not a Logic Pro ProjectData file")
    pos = FILE_HEADER
    while pos < len(data):
        if pos + CHUNK_HEADER > len(data):
            raise ValueError(f"truncated chunk header at byte {pos}")
        header = data[pos:pos + CHUNK_HEADER]
        size = struct.unpack_from("<Q", header, 28)[0]
        end = pos + CHUNK_HEADER + size
        if end > len(data):
            raise ValueError(f"chunk at byte {pos} runs past the end of the file")
        yield Chunk(header[:4].decode("latin-1"), header, data[pos + CHUNK_HEADER:end])
        pos = end


def iter_events(data: bytes) -> Iterator[bytes]:
    """
    Split a `qSvE` payload into events: runs of 16-byte words in which every
    word after the first has the top bit of its byte 7 set.
    """
    pos = 0
    while pos + 16 <= len(data):
        if struct.unpack_from("<I", data, pos + 4)[0] == 0x3FFFFFFF:
            return
        end = pos + 16
        while end + 16 <= len(data) and data[end + 7] & 0x80:
            end += 16
        yield data[pos:end]
        pos = end


class Project:
    """The parts of a ProjectData file that audio region positions depend on."""

    def __init__(self, data: bytes):
        self.regions: Dict[Tuple[int, int], Dict] = {}
        self.files: Dict[int, Dict] = {}
        self.sequences: Dict[int, List[bytes]] = {}
        self.comp_folders = set()
        self.tempo_map: List[Tuple[int, float]] = []
        for chunk in iter_chunks(data):
            if chunk.tag == "gRuA":
                self.regions[chunk.group, chunk.index] = self._read_region(chunk.data)
            elif chunk.tag == "lFuA":
                self.files[chunk.group] = self._read_file(chunk.data)
            elif chunk.tag == "qSvE" and chunk.class_id == SEQUENCE_CLASS:
                self.sequences[chunk.group] = list(iter_events(chunk.data))
            elif chunk.tag == "qSvE" and chunk.class_id == TEMPO_CLASS:
                self._read_tempo(chunk.data)
            elif (chunk.tag == "karT" and chunk.class_id == SEQUENCE_CLASS
                    and chunk.data[:1] == bytes([COMP_LANE])):
                self.comp_folders.add(chunk.group)
        self.tempo_map.sort()

    @staticmethod
    def _read_region(data: bytes) -> Dict:
        length = struct.unpack_from("<H", data, 74)[0]
        return {
            "name": data[76:76 + length].decode("utf-8", "replace"),
            "source_start": struct.unpack_from("<Q", data, 6)[0],
            "length": struct.unpack_from("<Q", data, 22)[0],
        }

    @staticmethod
    def _read_file(data: bytes) -> Dict:
        length = struct.unpack_from("<H", data, 8)[0]
        info = {"name": data[10:10 + 2 * length].decode("utf-16-le", "replace"),
                "sample_rate": 0}
        wave = data.find(b"EVAW")
        if wave >= 0 and wave + 0x18 <= len(data):
            info["sample_rate"] = struct.unpack_from("<I", data, wave + 0x14)[0]
        return info

    def _read_tempo(self, data: bytes) -> None:
        for event in iter_events(data):
            if event[0] == TEMPO_EVENT and len(event) >= 32:
                tick = struct.unpack_from("<I", event, 4)[0] - TEMPO_ORIGIN
                bpm = struct.unpack_from("<I", event, 16)[0] / 10000
                if bpm > 0:
                    self.tempo_map.append((tick, bpm))

    def seconds(self, tick: float) -> float:
        """Seconds from bar 1 to `tick`, following the tempo map."""
        if not self.tempo_map:
            raise ValueError("no tempo map found")
        bpm = self.tempo_map[0][1]
        total, last = 0.0, 0.0
        for at, new_bpm in self.tempo_map:
            if at > 0:
                if at >= tick:
                    break
                total += (at - last) * 60 / (PPQ * bpm)
                last = at
            bpm = new_bpm
        return total + (tick - last) * 60 / (PPQ * bpm)

    def _is_take_folder(self, child: int, channel: int) -> bool:
        """Take-folder lanes share the folder's channel; plain folders' tracks don't."""
        channels = {struct.unpack_from("<I", event, 16)[0]
                    for event in self.sequences[child] if is_audio(event)}
        return child in self.comp_folders or channels == {channel}

    def placements(self) -> List[Dict]:
        """
        Every audio region on the main track list, folders included. Inside a
        take folder only the active take or comp is returned, as Logic plays it.
        """
        if MAIN_SEQUENCE not in self.sequences:
            raise ValueError("main track list not found")
        found: List[Dict] = []
        self._collect(MAIN_SEQUENCE, 0, None, False, False, (), found)
        return sorted(found, key=lambda item: (item["track"], item["tick"]))

    def _collect(self, sequence, base, track, muted, lanes, parents, found) -> None:
        for event in self.sequences.get(sequence, []):
            if event[0] not in (AUDIO_PLACEMENT, SEQUENCE_PLACEMENT) or len(event) < 80:
                continue
            tick = base + (struct.unpack_from("<I", event, 4)[0] - REGION_ORIGIN
                           + struct.unpack_from("<H", event, 2)[0] / 65536)
            flags = struct.unpack_from("<I", event, 12)[0]
            if lanes and flags & FLAG_INACTIVE_LANE:
                continue
            row = track if track is not None else struct.unpack_from("<H", event, 20)[0]
            silent = muted or bool(flags & FLAG_MUTED)
            if is_audio(event):
                found.append({
                    "track": row, "tick": tick, "muted": silent,
                    "looped": bool(flags & FLAG_LOOPED),
                    "file": struct.unpack_from("<I", event, 44)[0] // 4,
                    "region": struct.unpack_from("<I", event, 40)[0],
                })
                continue
            link = struct.unpack_from("<I", event, 32)[0]
            child = link // 4
            if link == 0xFFFFFFFF or child in parents or child not in self.sequences:
                continue
            channel = struct.unpack_from("<I", event, 16)[0]
            self._collect(child, tick, row, silent, self._is_take_folder(child, channel),
                          parents + (sequence,), found)


def is_audio(event: bytes) -> bool:
    return event[0] == AUDIO_PLACEMENT and len(event) >= 80


def parse_timecode(text: str, rate: str) -> int:
    """`HH:MM:SS:FF` (or `;FF`) as a frame count at the given frame rate."""
    match = re.fullmatch(r"(\d\d):(\d\d):(\d\d)[:;](\d\d)", text)
    _, base, drop = FRAME_RATES[rate]
    if not match:
        raise ValueError(f"timecode must look like 01:00:00:00, not {text!r}")
    hours, minutes, secs, frames = map(int, match.groups())
    if minutes > 59 or secs > 59 or frames >= base:
        raise ValueError(f"{text} is not a valid timecode at {rate} fps")
    if drop and frames < 2 and secs == 0 and minutes % 10:
        raise ValueError(f"{text} does not exist in drop-frame timecode")
    total_minutes = 60 * hours + minutes
    count = (total_minutes * 60 + secs) * base + frames
    if drop:
        count -= 2 * (total_minutes - total_minutes // 10)
    return count


def format_timecode(seconds: float, rate: str, start_frames: int) -> str:
    """Seconds from bar 1 as `HH:MM:SS:FF.SS` (80 subframes per frame)."""
    real, base, drop = FRAME_RATES[rate]
    subframes = round(seconds * float(real) * SUBFRAMES) + start_frames * SUBFRAMES
    frames, sub = divmod(subframes, SUBFRAMES)
    day = 24 * 3600 * base - (2 * (1440 - 144) if drop else 0)
    frames %= day
    if drop:
        tens, rest = divmod(frames, 17982)
        frames += 18 * tens + (2 * ((rest - 2) // 1798) if rest >= 2 else 0)
    secs, frame = divmod(frames, base)
    return (f"{secs // 3600:02d}:{secs // 60 % 60:02d}:{secs % 60:02d}"
            f"{';' if drop else ':'}{frame:02d}.{sub:02d}")


def extract_regions(data: bytes, sample_rate: Optional[int] = None,
                    rate: str = "25", smpte_start: str = "01:00:00:00") -> List[Dict]:
    """
    All audio regions of a ProjectData file, one dict per placement.

    `sample_rate` is the project's rate; without it each file's own is used.
    """
    project = Project(data)
    start_frames = parse_timecode(smpte_start, rate)
    rows = []
    for item in project.placements():
        region = project.regions.get((item["file"], item["region"]))
        if region is None:
            raise ValueError(f"track {item['track']}: placement refers to a missing region")
        audio = project.files.get(item["file"], {"name": "", "sample_rate": 0})
        hertz = sample_rate or audio["sample_rate"]
        if not hertz:
            raise ValueError(f"sample rate unknown for {region['name']!r}; use --sample-rate")
        start = project.seconds(item["tick"])
        length = region["length"] / hertz
        rows.append({
            "track": item["track"],
            "region": region["name"],
            "file": audio["name"],
            "smpte_start": format_timecode(start, rate, start_frames),
            "smpte_end": format_timecode(start + length, rate, start_frames),
            "start_seconds": round(start, 6),
            "length_seconds": round(length, 6),
            "start_quarter_notes": round(item["tick"] / PPQ, 6),
            "source_start_samples": region["source_start"],
            "length_samples": region["length"],
            "muted": item["muted"],
            "looped": item["looped"],
        })
    return rows


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="List a Logic Pro project's audio regions with their SMPTE positions.")
    parser.add_argument("project", type=Path, help="a .logicx bundle or a ProjectData file")
    parser.add_argument("--alternative", default="000", metavar="NNN",
                        help="project alternative to read (default: 000)")
    parser.add_argument("--fps", choices=list(FRAME_RATES), default="25",
                        help="the project's SMPTE frame rate (default: 25)")
    parser.add_argument("--smpte-start", default="01:00:00:00", metavar="HH:MM:SS:FF",
                        help="SMPTE position of bar 1 (default: 01:00:00:00)")
    parser.add_argument("--sample-rate", type=int, help="the project's sample rate "
                        "(default: read from the bundle, else from each audio file)")
    parser.add_argument("--format", choices=["csv", "json"], default="csv")
    parser.add_argument("-o", "--output", type=Path, help="write here instead of the screen")
    args = parser.parse_args(argv)

    path, sample_rate = args.project, args.sample_rate
    if path.is_dir():
        if not sample_rate and args.alternative == "000":
            sample_rate = (extract_metadata_plist(path) or {}).get("SampleRate")
        path = path / "Alternatives" / args.alternative / "ProjectData"
    try:
        rows = extract_regions(path.read_bytes(), sample_rate, args.fps, args.smpte_start)
    except (OSError, ValueError, struct.error) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1

    out = open(args.output, "w", newline="", encoding="utf-8") if args.output else sys.stdout
    try:
        if args.format == "json":
            json.dump(rows, out, indent=2, ensure_ascii=False)
            out.write("\n")
        else:
            writer = csv.DictWriter(out, CSV_FIELDS)
            writer.writeheader()
            writer.writerows(rows)
    finally:
        if args.output:
            out.close()
    print(f"{len(rows)} audio region(s); bar 1 = {args.smpte_start} at {args.fps} fps",
          file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
