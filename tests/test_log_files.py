#! /usr/bin/env python3
"""Unit tests for finding and opening logs, plain (.wpilog) or compressed (.wpilogxz).

From 2027, AdvantageKit compresses its logs with XZ by default, so a log the tools
don't recognise, or can't open, is a match that silently isn't analysed.
"""

import lzma
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from datalog import DataLogReader  # noqa: E402
from log_files import (decompress_log, is_log_name, is_replay_name,  # noqa: E402
                       log_stem, log_suffix, open_log)
from log_index import find_logs, parse_log_name  # noqa: E402
from pit_monitor import list_logs  # noqa: E402
from wpilog_writer import WpilogWriter  # noqa: E402


def records(buffer):
    """(entry, timestamp, payload) of every record a reader finds in a buffer."""
    return [(record.entry, record.timestamp, bytes(record.data))
            for record in DataLogReader(buffer)]


def sample_log(samples: int = 20_000) -> bytes:
    """A log with an entry and enough samples to span many XZ chunks."""
    writer = WpilogWriter()
    entry = writer.start("/RealOutputs/Drivetrain/Speed", "double")
    for index in range(samples):
        # varying values, so that the log doesn't compress to almost nothing
        writer.double(entry, 20_000 * index, (index * 7919 % 1000) / 7.0)
    return writer.to_bytes()


class LogNameTest(unittest.TestCase):

    def test_both_suffixes_are_logs(self):
        self.assertTrue(is_log_name("akit_26-12-24_12-00-00.wpilog"))
        self.assertTrue(is_log_name("akit_26-12-24_12-00-00.wpilogxz"))

    def test_other_names_are_not_logs(self):
        for name in ("rio.hoot", "x.wpilog.part", "x.wpilogxz.part", "notes.txt",
                     ".sync-failures.json"):
            with self.subTest(name=name):
                self.assertFalse(is_log_name(name))

    def test_stem_and_suffix(self):
        self.assertEqual(log_stem("a_q12.wpilogxz"), "a_q12")
        self.assertEqual(log_suffix("a_q12.wpilogxz"), ".wpilogxz")
        self.assertEqual(log_stem("a_q12.wpilog"), "a_q12")
        self.assertEqual(log_suffix("a_q12.wpilog"), ".wpilog")
        self.assertEqual(log_stem("notes.txt"), "notes.txt")
        self.assertEqual(log_suffix("notes.txt"), "")

    def test_replays_are_recognised_by_name(self):
        self.assertTrue(is_replay_name("akit_26-12-24_12-00-00_sim.wpilog"))
        self.assertTrue(is_replay_name("akit_26-12-24_12-00-00_sim.wpilogxz"))
        self.assertFalse(is_replay_name("akit_26-12-24_12-00-00.wpilogxz"))
        self.assertFalse(is_replay_name("sim.wpilog"))
        self.assertFalse(is_replay_name("akit_sim.txt"))

    def test_a_compressed_logs_name_gives_its_event_and_match(self):
        self.assertEqual(parse_log_name("akit_26-12-24_12-00-00_wimil_q12.wpilogxz"),
                         ("wimil", "q12"))


class OpenLogTest(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self._tmp.name)
        self.log = sample_log()
        self.plain = self.folder / "a.wpilog"
        self.plain.write_bytes(self.log)
        self.compressed = self.folder / "a.wpilogxz"
        # AdvantageKit uses XZ's fastest preset
        self.compressed.write_bytes(lzma.compress(self.log, format=lzma.FORMAT_XZ, preset=0))

    def tearDown(self):
        self._tmp.cleanup()

    def test_a_plain_log_is_mapped_and_closed_after(self):
        with open_log(str(self.plain)) as buffer:
            self.assertEqual(buffer[:], self.log)
        self.assertTrue(buffer.closed)

    def test_a_compressed_log_reads_as_the_plain_log_does(self):
        with open_log(str(self.compressed)) as buffer:
            self.assertEqual(records(buffer), records(self.log))

    def test_a_cut_off_compressed_log_reads_up_to_the_cut(self):
        """A log copied while the robot was still writing it, or left unfinished
        when the robot lost power, lacks the end of its XZ stream."""
        full = records(self.log)
        data = self.compressed.read_bytes()
        for share in (0.25, 0.5, 0.9):
            with self.subTest(share=share):
                cut = self.folder / "cut.wpilogxz"
                cut.write_bytes(data[:int(len(data) * share)])
                read = records(decompress_log(str(cut)))
                self.assertGreater(len(read), 0)
                self.assertEqual(read, full[:len(read)])
                # decompression stops near the cut, not somewhere well before it
                # (the start of a log compresses less well than the rest)
                self.assertGreater(len(read), len(full) * share * 0.7)

    def test_a_compressed_log_with_a_damaged_end_reads_up_to_the_damage(self):
        data = bytearray(self.compressed.read_bytes())
        data[-40:] = bytes(40)  # the end of the stream, and its check
        damaged = self.folder / "damaged.wpilogxz"
        damaged.write_bytes(data)
        read = records(decompress_log(str(damaged)))
        full = records(self.log)
        self.assertGreater(len(read), len(full) // 2)
        self.assertEqual(read, full[:len(read)])

    def test_a_log_just_started_has_no_records_yet(self):
        for data in (b"", lzma.compress(self.log, format=lzma.FORMAT_XZ)[:12]):
            with self.subTest(size=len(data)):
                empty = self.folder / "empty.wpilogxz"
                empty.write_bytes(data)
                self.assertFalse(DataLogReader(decompress_log(str(empty))))

    def test_a_plain_log_named_as_compressed_is_rejected(self):
        wrong = self.folder / "wrong.wpilogxz"
        wrong.write_bytes(self.log)
        with self.assertRaises(ValueError):
            decompress_log(str(wrong))

    def test_an_empty_plain_log_is_rejected_as_before(self):
        empty = self.folder / "empty.wpilog"
        empty.write_bytes(b"")
        with self.assertRaises(ValueError):
            with open_log(str(empty)):
                pass


class FindLogsTest(unittest.TestCase):
    """The places that list a folder's logs find compressed ones too."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self._tmp.name)
        for name in ("akit_26-12-24_12-00-00_q1.wpilog", "akit_26-12-24_13-00-00_q2.wpilogxz",
                     "akit_26-12-24_13-00-00_q2.wpilogxz.part", "rio.hoot"):
            (self.folder / name).write_bytes(b"x")

    def tearDown(self):
        self._tmp.cleanup()

    def test_the_index_finds_both(self):
        self.assertEqual([Path(path).name for path in find_logs([str(self.folder)])],
                         ["akit_26-12-24_12-00-00_q1.wpilog",
                          "akit_26-12-24_13-00-00_q2.wpilogxz"])

    def test_the_pit_monitor_finds_both_newest_first(self):
        self.assertEqual([Path(path).name for path in list_logs(self.folder)],
                         ["akit_26-12-24_13-00-00_q2.wpilogxz",
                          "akit_26-12-24_12-00-00_q1.wpilog"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
