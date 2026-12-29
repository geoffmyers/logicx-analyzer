"""Tests for scripts/extract_audio_regions.py, on ProjectData built here byte by byte."""

import csv
import io
import json
import struct

import pytest
from conftest import write_logicx_bundle

import extract_audio_regions as regions

END = b"\xf1\0\0\0\xff\xff\xff\x3f" + bytes(8)
BAR = 4 * regions.PPQ


def chunk(tag, data, class_id=0, group=0, index=0):
    header = bytearray(36)
    header[:4] = tag
    struct.pack_into("<HI", header, 6, class_id, group << 18)
    struct.pack_into("<I", header, 14, index)
    struct.pack_into("<Q", header, 28, len(data))
    return bytes(header) + data


def audio_file(number, name, sample_rate=48000):
    encoded = name.encode("utf-16-le")
    wave = b"EVAW" + bytes(16) + struct.pack("<I", sample_rate)
    data = bytes(8) + struct.pack("<H", len(name)) + encoded + bytes(20) + wave
    return chunk(b"lFuA", data, group=number)


def region(file_number, index, name, start=0, length=48000):
    data = bytearray(76)
    struct.pack_into("<Q", data, 6, start)
    struct.pack_into("<Q", data, 22, length)
    struct.pack_into("<H", data, 74, len(name))
    return chunk(b"gRuA", bytes(data) + name.encode(), 0x0B, file_number, index)


def placement(kind, tick, track, flags=0, channel=0x58, child=0xFFFFFFFF, index=0,
              file_number=0):
    event = bytearray(80)
    whole = int(tick // 1)
    struct.pack_into("<BxHI", event, 0, kind, round((tick - whole) * 65536),
                     regions.REGION_ORIGIN + whole)
    struct.pack_into("<IIH", event, 12, flags, channel, track)
    struct.pack_into("<I", event, 32, child if child == 0xFFFFFFFF else child * 4)
    struct.pack_into("<II", event, 40, index, file_number * 4)
    for word in range(1, 5):
        event[16 * word + 7] = 0x89
    return bytes(event)


def audio(tick, track=1, **fields):
    return placement(regions.AUDIO_PLACEMENT, tick, track, **fields)


def folder(tick, track, child, **fields):
    return placement(regions.SEQUENCE_PLACEMENT, tick, track, child=child, **fields)


def sequence(number, *events):
    return chunk(b"qSvE", b"".join(events) + END, regions.SEQUENCE_CLASS, number)


def tempo(*points):
    data = b""
    for tick, bpm in points:
        event = bytearray(32)
        struct.pack_into("<I", event, 0, regions.TEMPO_EVENT)
        struct.pack_into("<I", event, 4, regions.TEMPO_ORIGIN + tick)
        struct.pack_into("<I", event, 16, round(bpm * 10000))
        event[23] = 0x88
        data += bytes(event)
    return chunk(b"qSvE", data + END, regions.TEMPO_CLASS)


def project(*chunks, tempo_map=((0, 120),)):
    body = tempo(*tempo_map) + b"".join(chunks)
    header = regions.MAGIC + bytes(12) + struct.pack("<I", len(body)) + bytes(4)
    return header + body


FILES = [audio_file(0, "kick.wav"), region(0, 0, "kick"), region(0, 1, "kick.1", 100, 24000),
         audio_file(1, "vox é.wav"), region(1, 0, "vox")]


class TestPositions:
    def test_position_comes_from_the_placement_not_the_region(self):
        rows = regions.extract_regions(project(
            *FILES, sequence(1, audio(4 * BAR, index=1), audio(0, track=2, file_number=1))))

        assert [(r["track"], r["region"], r["file"], r["smpte_start"]) for r in rows] == [
            (1, "kick.1", "kick.wav", "01:00:08:00.00"),
            (2, "vox", "vox é.wav", "01:00:00:00.00"),
        ]
        assert rows[0]["source_start_samples"] == 100
        assert rows[0]["smpte_end"] == "01:00:08:12.40"

    def test_audio_is_found_after_midi_regions(self):
        midi_region = sequence(9, b"\x90" + bytes(15))
        rows = regions.extract_regions(project(
            *FILES, midi_region, sequence(1, folder(0, 1, 9), audio(BAR, track=300))))
        assert [(r["track"], r["start_seconds"]) for r in rows] == [(300, 2.0)]

    def test_fraction_of_a_tick_and_position_before_bar_1(self):
        rows = regions.extract_regions(project(*FILES, sequence(1, audio(-960), audio(0.5))))
        assert rows[0]["smpte_start"] == "00:59:59:12.40"
        assert rows[1]["start_seconds"] == pytest.approx(0.5 / 1920, abs=1e-6)

    def test_tempo_changes(self):
        rows = regions.extract_regions(project(
            *FILES, sequence(1, audio(3 * BAR)), tempo_map=((0, 120), (BAR, 60), (2 * BAR, 240))))
        assert rows[0]["start_seconds"] == 2 + 4 + 1

    def test_unplaced_regions_and_other_sequences_are_ignored(self):
        assert regions.extract_regions(
            project(*FILES, sequence(1), sequence(7, audio(0)))) == []

    def test_muted_and_looped(self):
        row, = regions.extract_regions(project(*FILES, sequence(1, audio(0, flags=0x201))))
        assert row["muted"] and row["looped"]


class TestFolders:
    def test_take_folder_returns_only_the_active_lane(self):
        rows = regions.extract_regions(project(
            *FILES,
            sequence(1, folder(BAR, 3, 5)),
            sequence(5, audio(0, 1, flags=0x10), audio(BAR, 2, file_number=1))))
        assert [(r["track"], r["region"], r["start_seconds"]) for r in rows] == [(3, "vox", 4.0)]

    def test_plain_folder_keeps_every_track(self):
        rows = regions.extract_regions(project(
            *FILES,
            sequence(1, folder(BAR, 3, 5, channel=0x10, flags=0x01)),
            sequence(5, audio(0, 1, channel=0x58, flags=0x10),
                     audio(0, 2, channel=0x5C, file_number=1))))
        assert [r["region"] for r in rows] == ["kick", "vox"]
        assert all(r["muted"] and r["start_seconds"] == 2 for r in rows)

    def test_folder_loop_ends(self):
        assert regions.extract_regions(project(
            *FILES, sequence(1, folder(0, 1, 5)), sequence(5, folder(0, 1, 1)))) == []


class TestTimecode:
    @pytest.mark.parametrize("seconds, rate, start, expected", [
        (1.5, "25", "01:00:00:00", "01:00:01:12.40"),
        (3600, "29.97", "00:00:00:00", "00:59:56:12.09"),
        (3600, "29.97df", "00:00:00:00", "01:00:00;00.09"),
        (60, "29.97df", "00:00:00;00", "00:00:59;28.16"),
        (60.1, "29.97df", "00:00:00;00", "00:01:00;03.16"),
        (1, "24", "23:59:59:12", "00:00:00:12.00"),
    ])
    def test_format(self, seconds, rate, start, expected):
        assert regions.format_timecode(
            seconds, rate, regions.parse_timecode(start, rate)) == expected

    @pytest.mark.parametrize("text", [
        "1:00:00:00", "00:61:00:00", "00:00:00:30", "00:01:00;00"])
    def test_rejects_impossible_timecode(self, text):
        with pytest.raises(ValueError):
            regions.parse_timecode(text, "29.97df")

    @pytest.mark.parametrize("frame", [0, 1799, 1800, 17981, 17982, 107892, 2589407])
    def test_drop_frame_round_trip(self, frame):
        text = regions.format_timecode(0, "29.97df", frame)
        assert regions.parse_timecode(text.split(".")[0], "29.97df") == frame


class TestErrors:
    def test_not_project_data(self):
        with pytest.raises(ValueError, match="not a Logic Pro"):
            regions.extract_regions(b"hello")

    def test_truncated_file(self):
        with pytest.raises(ValueError):
            regions.extract_regions(project(*FILES, sequence(1))[:-5])

    def test_missing_region(self):
        with pytest.raises(ValueError, match="missing region"):
            regions.extract_regions(project(*FILES, sequence(1, audio(0, index=9))))


class TestCommandLine:
    @pytest.fixture
    def bundle(self, tmp_path):
        return write_logicx_bundle(tmp_path, metadata={"SampleRate": 96000},
                                   project_data=project(*FILES, sequence(1, audio(BAR))))

    def test_csv_uses_the_project_sample_rate(self, bundle, capsys):
        assert regions.main([str(bundle)]) == 0
        row, = csv.DictReader(io.StringIO(capsys.readouterr().out))
        assert (row["smpte_start"], row["length_seconds"]) == ("01:00:02:00.00", "0.5")

    def test_json_file(self, bundle, tmp_path):
        out = tmp_path / "regions.json"
        assert regions.main([str(bundle), "--format", "json", "-o", str(out)]) == 0
        assert json.loads(out.read_text(encoding="utf-8"))[0]["region"] == "kick"

    def test_error_exit(self, tmp_path, capsys):
        assert regions.main([str(tmp_path / "none.logicx")]) == 1
        assert "Error" in capsys.readouterr().err
