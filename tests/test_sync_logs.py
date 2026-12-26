#! /usr/bin/env python3
"""Unit tests for the log sync tool.

There is no roboRIO here and there will not be one in CI, so the decision logic
is separated from the transport and tested directly, and the whole flow is
exercised end to end through LocalSource.
"""

import io
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import sync_logs  # noqa: E402
from sync_logs import (  # noqa: E402
    FAILURES_NAME,
    GIVE_UP_AFTER,
    LISTING_SCRIPT,
    LOG_NAME_PATTERN,
    apply_selection,
    recorded_at,
    find_growing_files,
    NULL_DEVICE,
    LocalSource,
    SshSource,
    RemoteFile,
    given_up,
    load_failures,
    local_index,
    parse_listing,
    progress_line,
    record_failure,
    reporting_progress,
    select_new_files,
    sync,
    truncated_name,
)
from datalog import DataLogReader  # noqa: E402


def parse_windows_command_line(command_line):
    """Reference implementation of CommandLineToArgvW's argument rules.

    Used to prove that what subprocess sends on Windows is what ssh.exe parses
    back out, since the real thing cannot be run from here.
    """
    args, current, in_quotes, i = [], [], False, 0
    while i < len(command_line):
        char = command_line[i]
        if char == "\\":
            slashes = 0
            while i < len(command_line) and command_line[i] == "\\":
                slashes += 1
                i += 1
            if i < len(command_line) and command_line[i] == '"':
                current.append("\\" * (slashes // 2))
                if slashes % 2:
                    current.append('"')      # escaped quote
                else:
                    in_quotes = not in_quotes
                i += 1
            else:
                current.append("\\" * slashes)
        elif char == '"':
            in_quotes = not in_quotes
            i += 1
        elif char in " \t" and not in_quotes:
            if current:
                args.append("".join(current))
                current = []
            i += 1
        else:
            current.append(char)
            i += 1
    if current:
        args.append("".join(current))
    return args


class WindowsQuotingTest(unittest.TestCase):
    """The pit laptop is Windows; the remote script must survive its quoting."""

    def test_remote_script_round_trips_through_windows_argv(self):
        script = LISTING_SCRIPT.format(dirs="'/media/sda1' '/U'", pattern=LOG_NAME_PATTERN)
        flattened = subprocess.list2cmdline(["ssh", "admin@10.30.61.2", script])
        self.assertEqual(parse_windows_command_line(flattened)[2], script)

    def test_the_script_is_a_single_line(self):
        # Embedded newlines are a good way to have a remote script arrive mangled.
        self.assertNotIn("\n", LISTING_SCRIPT)

    def test_script_is_valid_posix_shell(self):
        script = LISTING_SCRIPT.format(dirs="'/definitely/not/here'", pattern=LOG_NAME_PATTERN)
        done = subprocess.run(["/bin/sh", "-c", script], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0)
        self.assertEqual(done.stdout, "")

    def test_null_device_matches_the_platform(self):
        # Win32-OpenSSH rejects /dev/null for UserKnownHostsFile.
        self.assertEqual(NULL_DEVICE, "NUL" if os.name == "nt" else "/dev/null")

    def test_remote_paths_use_posix_separators_regardless_of_host_os(self):
        self.assertEqual(RemoteFile("/media/sda1/deep/x.wpilog", 1).name, "x.wpilog")


class MissingToolsTest(unittest.TestCase):

    def test_reports_tools_that_are_absent(self):
        source = SshSource("10.30.61.2", "admin")
        self.assertNotIn("definitely-not-a-tool", source.missing_tools())
        source_with_pass = SshSource("10.30.61.2", "admin", use_sshpass=True)
        # sshpass has no Windows build and is not installed here either; the
        # tool must say so rather than fail obscurely mid-transfer.
        self.assertEqual(shutil.which("sshpass") is None,
                         "sshpass" in source_with_pass.missing_tools())


class SystemCoreDefaultsTest(unittest.TestCase):
    """From 2027 the robot's controller is SystemCore rather than a roboRIO."""

    def test_it_logs_in_as_systemcore(self):
        self.assertEqual(sync_logs.DEFAULT_USER, "systemcore")

    def test_sshpass_answers_with_systemcores_password(self):
        source = SshSource("10.30.61.2", sync_logs.DEFAULT_USER, use_sshpass=True)
        self.assertEqual(source._wrap(["ssh"]), ["sshpass", "-p", "systemcore", "ssh"])

    def test_advantagekits_log_folder_is_searched(self):
        # AdvantageKit logs to /U/logs on SystemCore by default; find searches each
        # folder and everything under it
        self.assertTrue(any(folder == "/U/logs" or "/U/logs".startswith(folder + "/")
                            for folder in sync_logs.DEFAULT_REMOTE_DIRS))


class ParseListingTest(unittest.TestCase):
    """The listing is `find ... -exec ls -l {} +` output."""

    LS = ("-rwxrwxrwx    1 admin    administ  34799616 Apr 26 17:26 "
          "/media/sda1/akit_26-04-26_17-19-51.wpilog")

    def test_parses_size_and_path_from_a_long_listing(self):
        self.assertEqual(parse_listing(self.LS), [RemoteFile(
            "/media/sda1/akit_26-04-26_17-19-51.wpilog", 34799616)])

    def test_a_year_instead_of_a_time_still_parses(self):
        line = ("-rwxrwxrwx    1 admin    administ 145162240 Dec 18  2024 "
                "/media/sda1/akit_0c48d8882029df67.wpilog")
        self.assertEqual(parse_listing(line)[0].size, 145162240)

    def test_paths_with_spaces_survive(self):
        line = ("-rw-r--r--  1 geoff  wheel  99 Sep  8 12:06 "
                "/U/my log file.wpilog")
        self.assertEqual(parse_listing(line)[0].path, "/U/my log file.wpilog")

    def test_non_log_files_are_ignored(self):
        line = ("-rw-r--r--  1 admin admin 10 Sep  8 12:06 /U/notes.txt")
        self.assertEqual(parse_listing(line), [])

    def test_compressed_logs_parse(self):
        line = ("-rw-r--r-- 1 systemcore systemcore 8123456 Dec 24 12:06 "
                "/U/logs/akit_26-12-24_12-00-00.wpilogxz")
        self.assertEqual(parse_listing(line), [RemoteFile(
            "/U/logs/akit_26-12-24_12-00-00.wpilogxz", 8123456)])

    def test_names_that_only_contain_a_log_suffix_are_ignored(self):
        # the robot's find matches *.wpilog*, so the suffix decides
        text = ("-rw-r--r-- 1 a b 10 Sep  8 12:06 /U/x.wpilog.bak\n"
                "-rw-r--r-- 1 a b 10 Sep  8 12:06 /U/x.wpilogxz.part\n")
        self.assertEqual(parse_listing(text), [])

    def test_short_and_malformed_lines_are_ignored(self):
        text = ("total 12\n"
                "-rw-r--r-- 1 a b notanumber Sep 8 12:06 /U/x.wpilog\n"
                + self.LS + "\n")
        self.assertEqual(len(parse_listing(text)), 1)

    def test_zero_byte_logs_parse(self):
        line = ("-rwxrwxrwx 1 admin administ 0 Dec 18  2024 "
                "/media/sda1/akit_4341fa6dabfd3395.wpilog")
        self.assertEqual(parse_listing(line)[0].size, 0)

    def test_name_is_the_basename(self):
        self.assertEqual(RemoteFile("/media/sda1/x/y.wpilog", 1).name, "y.wpilog")


class RecordedAtTest(unittest.TestCase):

    def test_advantagekit_name(self):
        self.assertEqual(recorded_at("akit_26-04-26_17-19-51.wpilog"),
                         datetime(2026, 4, 26, 17, 19, 51))

    def test_name_with_event_and_match(self):
        self.assertEqual(recorded_at("akit_26-06-13_14-08-53_ilnap_q2.wpilog"),
                         datetime(2026, 6, 13, 14, 8, 53))

    def test_datalogmanager_name(self):
        self.assertEqual(recorded_at("FRC_20260501_133809.wpilog"),
                         datetime(2026, 5, 1, 13, 38, 9))

    def test_a_hex_fallback_name_has_no_date(self):
        """AdvantageKit uses a hex id when it has no clock at boot."""
        self.assertIsNone(recorded_at("akit_62982be0c260ac03.wpilog"))

    def test_digits_that_are_not_a_date_have_no_date(self):
        self.assertIsNone(recorded_at("akit_99-99-99_99-99-99.wpilog"))


class ApplySelectionTest(unittest.TestCase):
    """A season accumulates on the USB stick - 198 files and 6.5 GB when this
    was first run against a real robot - so a listing has to be narrowed before
    anything is fetched."""

    def files(self):
        return [
            RemoteFile("/U/akit_26-04-26_17-19-51.wpilog", 30_000_000),
            RemoteFile("/U/akit_26-06-13_14-08-53_ilnap_q2.wpilog", 38_000_000),
            RemoteFile("/U/akit_26-09-10_01-24-33.wpilog", 118_000_000),
            RemoteFile("/U/akit_62982be0c260ac03.wpilog", 229_376),
            RemoteFile("/U/akit_4341fa6dabfd3395.wpilog", 0),
        ]

    def names(self, **kwargs):
        kept, _ = apply_selection(self.files(), **kwargs)
        return [f.name for f in kept]

    def test_no_options_keeps_everything(self):
        self.assertEqual(len(self.names()), 5)

    def test_min_size_drops_empty_logs(self):
        self.assertNotIn("akit_4341fa6dabfd3395.wpilog", self.names(min_size=1))

    def test_newest_keeps_the_most_recent(self):
        self.assertEqual(self.names(newest=1), ["akit_26-09-10_01-24-33.wpilog"])

    def test_undated_logs_sort_oldest_under_newest(self):
        kept = self.names(newest=3)
        self.assertNotIn("akit_62982be0c260ac03.wpilog", kept)

    def test_since_drops_older_and_undated(self):
        kept = self.names(since=datetime(2026, 9, 1))
        self.assertEqual(kept, ["akit_26-09-10_01-24-33.wpilog"])

    def test_reasons_explain_what_was_dropped(self):
        _, why = apply_selection(self.files(), since=datetime(2026, 9, 1))
        joined = " ".join(why)
        self.assertIn("no date in the name", joined)
        self.assertIn("before 2026-09-01", joined)

    def test_the_result_is_ordered_by_name(self):
        kept = self.names(min_size=1)
        self.assertEqual(kept, sorted(kept))

    def test_until_bounds_the_other_end(self):
        kept = self.names(until=datetime(2026, 4, 26))
        self.assertEqual(kept, ["akit_26-04-26_17-19-51.wpilog"])

    def test_a_single_day_is_since_equals_until(self):
        """--until is inclusive of the named day, so X..X selects that day."""
        self.assertEqual(
            self.names(since=datetime(2026, 6, 13), until=datetime(2026, 6, 13)),
            ["akit_26-06-13_14-08-53_ilnap_q2.wpilog"])

    def test_newest_applies_after_the_date_filters(self):
        """The interaction that misleads: --since with --newest yields the newest
        overall, not the newest of the older era, so an already-copied recent log
        can crowd out everything the window was meant to reach. Bounding both
        ends is what selects a past event."""
        one_sided = self.names(since=datetime(2026, 4, 1), newest=1)
        self.assertEqual(one_sided, ["akit_26-09-10_01-24-33.wpilog"])
        bounded = self.names(since=datetime(2026, 4, 1),
                             until=datetime(2026, 6, 30), newest=1)
        self.assertEqual(bounded, ["akit_26-06-13_14-08-53_ilnap_q2.wpilog"])

    def test_until_also_drops_undated_logs(self):
        self.assertNotIn("akit_62982be0c260ac03.wpilog",
                         self.names(until=datetime(2026, 12, 31)))

    def test_options_compose(self):
        kept = self.names(min_size=1, since=datetime(2026, 1, 1), newest=2)
        self.assertEqual(len(kept), 2)
        self.assertNotIn("akit_4341fa6dabfd3395.wpilog", kept)


class SelectNewFilesTest(unittest.TestCase):

    def test_absent_locally_is_new(self):
        remote = [RemoteFile("/U/a.wpilog", 10)]
        self.assertEqual(select_new_files(remote, {}), remote)

    def test_same_name_and_size_is_skipped(self):
        remote = [RemoteFile("/U/a.wpilog", 10)]
        self.assertEqual(select_new_files(remote, {"a.wpilog": 10}), [])

    def test_same_name_different_size_is_retried(self):
        """A transfer interrupted before verification must not be left truncated."""
        remote = [RemoteFile("/U/a.wpilog", 10)]
        self.assertEqual(select_new_files(remote, {"a.wpilog": 4}), remote)

    def test_duplicates_across_directories_resolve_to_the_largest(self):
        remote = [RemoteFile("/media/sda1/a.wpilog", 4),
                  RemoteFile("/U/a.wpilog", 10)]
        self.assertEqual(select_new_files(remote, {}), [RemoteFile("/U/a.wpilog", 10)])

    def test_result_is_ordered_by_name(self):
        remote = [RemoteFile("/U/c.wpilog", 1), RemoteFile("/U/a.wpilog", 1),
                  RemoteFile("/U/b.wpilog", 1)]
        self.assertEqual([f.name for f in select_new_files(remote, {})],
                         ["a.wpilog", "b.wpilog", "c.wpilog"])


class LocalIndexTest(unittest.TestCase):

    def test_indexes_only_wpilog_files(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "a.wpilog").write_bytes(b"12345")
            (root / "b.wpilogxz").write_bytes(b"123")
            (root / "b.wpilogxz.part").write_bytes(b"1")
            (root / "notes.txt").write_text("ignore me")
            (root / "sub").mkdir()
            self.assertEqual(local_index(root), {"a.wpilog": 5, "b.wpilogxz": 3})

    def test_missing_folder_is_empty(self):
        self.assertEqual(local_index(Path("/no/such/folder")), {})


class GrowingFileTest(unittest.TestCase):
    """The robot logs continuously while powered, so the log it currently has
    open is growing and must not be downloaded."""

    def test_a_changed_size_marks_a_file_as_growing(self):
        first = [RemoteFile("/U/a.wpilog", 100), RemoteFile("/U/b.wpilog", 50)]
        second = [RemoteFile("/U/a.wpilog", 100), RemoteFile("/U/b.wpilog", 90)]
        self.assertEqual(find_growing_files(first, second), {"/U/b.wpilog"})

    def test_a_file_that_appeared_between_listings_counts_as_growing(self):
        first = [RemoteFile("/U/a.wpilog", 100)]
        second = [RemoteFile("/U/a.wpilog", 100), RemoteFile("/U/new.wpilog", 8)]
        self.assertEqual(find_growing_files(first, second), {"/U/new.wpilog"})

    def test_nothing_growing_when_sizes_hold(self):
        listing = [RemoteFile("/U/a.wpilog", 100)]
        self.assertEqual(find_growing_files(listing, listing), set())


class ActiveLogIsNotDownloadedTest(unittest.TestCase):
    """End to end, with a source that appends to one log between listings."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.robot = root / "robot"
        self.dest = root / "dest"
        self.robot.mkdir()
        # The finished match from the field, and the log opened back in the pit.
        (self.robot / "akit_26-05-01_10-00-00_e_q1.wpilog").write_bytes(b"a" * 100)
        (self.robot / "akit_26-05-01_10-30-00_e_q2.wpilog").write_bytes(b"b" * 40)
        self.live = self.robot / "akit_26-05-01_10-30-00_e_q2.wpilog"

        class LoggingRobot(LocalSource):
            """Appends to the open log every time it is listed."""
            def __init__(inner, root, live):
                super().__init__(root)
                inner.live = live

            def list_logs(inner, remote_dirs):
                listing = super().list_logs(remote_dirs)
                with open(inner.live, "ab") as handle:
                    handle.write(b"b" * 10)
                return listing

        self.source = LoggingRobot(self.robot, self.live)

    def tearDown(self):
        self._tmp.cleanup()

    def run_sync(self, **kwargs):
        with redirect_stdout(io.StringIO()):
            return sync(self.source, self.dest, [], **kwargs)

    def test_the_open_log_is_reported_as_active_and_not_copied(self):
        result = self.run_sync(settle_seconds=0.05)
        self.assertEqual([Path(p).name for p in result.active], [self.live.name])
        self.assertEqual([f.name for f in result.downloaded],
                         ["akit_26-05-01_10-00-00_e_q1.wpilog"])
        self.assertFalse((self.dest / self.live.name).exists())

    def test_the_finished_match_is_still_copied(self):
        self.run_sync(settle_seconds=0.05)
        finished = self.dest / "akit_26-05-01_10-00-00_e_q1.wpilog"
        self.assertEqual(finished.read_bytes(), b"a" * 100)

    def test_size_verification_is_a_second_line_of_defence(self):
        """With the settle check off, a log that grows during the copy fails
        verification and never lands - so nothing truncated reaches the folder.

        The settle check is still needed: verification only catches growth
        between the listing and the copy. A log appended to just before the
        listing, and not during the copy window, would match on size and land
        truncated.
        """
        result = self.run_sync(settle_seconds=0)
        self.assertEqual(result.active, [])
        self.assertNotIn(self.live.name, [f.name for f in result.downloaded])
        self.assertTrue(any("size mismatch" in f for f in result.failed))
        self.assertFalse((self.dest / self.live.name).exists())

    def test_it_is_copied_once_the_robot_stops_logging(self):
        self.run_sync(settle_seconds=0.05)
        self.source.list_logs = lambda dirs: LocalSource.list_logs(self.source, dirs)
        result = self.run_sync(settle_seconds=0.05)
        self.assertEqual(result.active, [])
        self.assertIn(self.live.name, [f.name for f in result.downloaded])


class RobotReturnsStillPoweredTest(unittest.TestCase):
    """After a failure the robot is sometimes brought back from the field without
    a power cycle, to avoid losing state. Its match log is therefore still open.

    The match must not be downloaded half-written, and must be picked up on its
    own once the robot is eventually power-cycled in the pit - no manual step.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.robot = root / "robot"
        self.dest = root / "dest"
        self.robot.mkdir()
        self.previous = self.robot / "akit_26-05-01_20-28-19_e_q105.wpilog"
        self.match = self.robot / "akit_26-05-01_22-45-20_e_q121.wpilog"
        self.previous.write_bytes(b"p" * 500)
        self.match.write_bytes(b"m" * 300)
        self.growing = {self.match}

        outer = self

        class PoweredRobot(LocalSource):
            def list_logs(inner, remote_dirs):
                listing = super().list_logs(remote_dirs)
                for path in outer.growing:
                    with open(path, "ab") as handle:
                        handle.write(b"m" * 25)
                return listing

        self.source = PoweredRobot(self.robot)

    def tearDown(self):
        self._tmp.cleanup()

    def run_sync(self):
        with redirect_stdout(io.StringIO()):
            return sync(self.source, self.dest, [], settle_seconds=0.05)

    def power_cycle(self):
        """The match log closes; a fresh pit log opens and starts growing."""
        self.growing.clear()
        pit_log = self.robot / "akit_26-05-01_23-10-00_e_pit.wpilog"
        pit_log.write_bytes(b"x" * 20)
        self.growing.add(pit_log)
        return pit_log

    def test_the_open_match_log_is_held_back(self):
        result = self.run_sync()
        self.assertEqual([Path(p).name for p in result.active], [self.match.name])
        self.assertFalse((self.dest / self.match.name).exists())

    def test_earlier_finished_matches_still_arrive(self):
        self.run_sync()
        self.assertEqual((self.dest / self.previous.name).read_bytes(), b"p" * 500)

    def test_the_match_arrives_after_the_power_cycle(self):
        self.run_sync()
        pit_log = self.power_cycle()
        result = self.run_sync()
        self.assertIn(self.match.name, [f.name for f in result.downloaded])
        self.assertEqual([Path(p).name for p in result.active], [pit_log.name])

    def test_it_arrives_complete(self):
        self.run_sync()
        self.power_cycle()
        self.run_sync()
        copied = self.dest / self.match.name
        self.assertEqual(copied.stat().st_size, self.match.stat().st_size)

    def test_no_manual_step_and_nothing_downloaded_twice(self):
        self.run_sync()
        self.power_cycle()
        self.run_sync()
        again = self.run_sync()
        self.assertEqual(again.downloaded, [])


class EndToEndTest(unittest.TestCase):
    """The whole flow, through a local directory standing in for the robot."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.robot = root / "robot"
        self.dest = root / "dest"
        self.robot.mkdir()
        (self.robot / "match1.wpilog").write_bytes(b"a" * 100)
        (self.robot / "match2.wpilog").write_bytes(b"b" * 200)

    def tearDown(self):
        self._tmp.cleanup()

    def run_sync(self, **kwargs):
        with redirect_stdout(io.StringIO()):
            return sync(LocalSource(self.robot), self.dest, [], **kwargs)

    def test_first_run_copies_everything(self):
        result = self.run_sync()
        self.assertEqual(sorted(f.name for f in result.downloaded),
                         ["match1.wpilog", "match2.wpilog"])
        self.assertEqual((self.dest / "match1.wpilog").read_bytes(), b"a" * 100)
        self.assertEqual(result.failed, [])

    def test_second_run_copies_nothing(self):
        self.run_sync()
        result = self.run_sync()
        self.assertEqual(result.downloaded, [])
        self.assertEqual(len(result.skipped), 2)

    def test_only_the_new_match_is_copied(self):
        self.run_sync()
        (self.robot / "match3.wpilog").write_bytes(b"c" * 300)
        result = self.run_sync()
        self.assertEqual([f.name for f in result.downloaded], ["match3.wpilog"])

    def test_compressed_logs_are_copied_and_then_skipped(self):
        (self.robot / "match3.wpilogxz").write_bytes(b"c" * 30)
        (self.robot / "rio.hoot").write_bytes(b"h" * 30)
        result = self.run_sync()
        self.assertIn("match3.wpilogxz", [f.name for f in result.downloaded])
        self.assertEqual((self.dest / "match3.wpilogxz").read_bytes(), b"c" * 30)
        self.assertFalse((self.dest / "rio.hoot").exists())
        self.assertEqual(self.run_sync().downloaded, [])

    def test_a_truncated_local_copy_is_refetched(self):
        self.run_sync()
        (self.dest / "match1.wpilog").write_bytes(b"a" * 10)  # simulate a partial
        result = self.run_sync()
        self.assertEqual([f.name for f in result.downloaded], ["match1.wpilog"])
        self.assertEqual((self.dest / "match1.wpilog").read_bytes(), b"a" * 100)

    def test_dry_run_writes_nothing(self):
        result = self.run_sync(dry_run=True)
        self.assertEqual(len(result.downloaded), 2)
        self.assertFalse(self.dest.exists())

    def test_no_partial_files_are_left_behind(self):
        self.run_sync()
        self.assertEqual([p.name for p in self.dest.iterdir() if ".part" in p.name], [])

    def test_a_failed_fetch_leaves_no_final_file(self):
        class BrokenSource(LocalSource):
            def fetch(self, remote, target):
                target.write_bytes(b"short")  # wrong size, verification fails
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            result = sync(BrokenSource(self.robot), self.dest, [])
        self.assertEqual(result.downloaded, [])
        self.assertEqual(len(result.failed), 2)
        self.assertFalse((self.dest / "match1.wpilog").exists())
        self.assertEqual(list(self.dest.glob("*.part")), [])

    def test_unreachable_source_is_not_an_error(self):
        result = sync(LocalSource(Path("/no/such/robot")), self.dest, [])
        self.assertFalse(result.reachable)
        self.assertEqual(result.downloaded, [])
        self.assertEqual(result.failed, [])


class DownloadOrderTest(unittest.TestCase):
    """When time is tight the match that just ended must arrive first."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.robot = root / "robot"
        self.dest = root / "dest"
        self.robot.mkdir()
        for name in ("akit_26-05-01_09-00-00_e_q1.wpilog",
                     "akit_26-05-01_11-00-00_e_q3.wpilog",
                     "akit_26-05-01_10-00-00_e_q2.wpilog",
                     "akit_0a1b2c3d.wpilog"):
            (self.robot / name).write_bytes(b"x" * 10)

    def tearDown(self):
        self._tmp.cleanup()

    def fetched_order(self, source_class=LocalSource):
        order = []

        class Recording(source_class):
            def fetch(inner, remote, target):
                order.append(remote.name)
                super().fetch(remote, target)

        with redirect_stdout(io.StringIO()):
            sync(Recording(self.robot), self.dest, [], settle_seconds=0)
        return order

    def test_the_newest_log_is_fetched_first(self):
        self.assertEqual(self.fetched_order(), [
            "akit_26-05-01_11-00-00_e_q3.wpilog",
            "akit_26-05-01_10-00-00_e_q2.wpilog",
            "akit_26-05-01_09-00-00_e_q1.wpilog",
            "akit_0a1b2c3d.wpilog",  # undated, so it cannot be placed: last
        ])

    def test_only_unsynced_logs_are_ordered(self):
        self.fetched_order()
        (self.robot / "akit_26-05-01_12-00-00_e_q4.wpilog").write_bytes(b"y" * 10)
        self.assertEqual(self.fetched_order(),
                         ["akit_26-05-01_12-00-00_e_q4.wpilog"])


class ProgressTest(unittest.TestCase):
    """A match log takes long enough to fetch that silence looks like a hang."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.robot = root / "robot"
        self.dest = root / "dest"
        self.robot.mkdir()
        (self.robot / "match1.wpilog").write_bytes(b"a" * 100)
        (self.robot / "match2.wpilog").write_bytes(b"b" * 200)

    def tearDown(self):
        self._tmp.cleanup()

    def test_progress_line_gives_amount_share_and_rate(self):
        line = progress_line("m.wpilog", 12_000_000, 48_000_000, 4.0)
        self.assertIn("m.wpilog: 12.0 of 48.0 MB (25%, 3.0 MB/s)", line)

    def test_progress_line_survives_an_empty_file_and_no_elapsed_time(self):
        self.assertIn("(100%)", progress_line("m.wpilog", 0, 0, 0))

    def test_reaching_the_robot_and_each_fetch_are_announced(self):
        out = io.StringIO()
        with redirect_stdout(out):
            sync(LocalSource(self.robot), self.dest, [], settle_seconds=0)
        lines = out.getvalue().splitlines()
        self.assertIn("reached", lines[0])
        self.assertIn("2 log(s) found", lines[0])
        self.assertIn("2 new log(s)", lines[1])
        self.assertTrue(any("fetching 1/2: match2.wpilog" in l for l in lines))
        self.assertTrue(any("fetching 2/2: match1.wpilog" in l for l in lines))

    def test_every_detail_line_is_indented(self):
        """pit_monitor relays indented lines live and treats the rest as summary."""
        out = io.StringIO()
        with redirect_stdout(out):
            sync(LocalSource(self.robot), self.dest, [], settle_seconds=0)
        for line in out.getvalue().splitlines():
            self.assertTrue(line.startswith("  "), line)

    def test_nothing_is_announced_when_the_robot_is_absent(self):
        out = io.StringIO()
        with redirect_stdout(out):
            sync(LocalSource(Path("/no/such/robot")), self.dest, [])
        self.assertEqual(out.getvalue(), "")

    def test_a_slow_transfer_reports_its_progress(self):
        partial = self.dest / "slow.wpilog.part"
        self.dest.mkdir()
        out = io.StringIO()
        with unittest.mock.patch.object(sync_logs, "PROGRESS_REFRESH_PIPE", 0.05), \
                redirect_stdout(out):
            with reporting_progress(partial, 300, "slow.wpilog"):
                partial.write_bytes(b"x" * 100)
                time.sleep(0.2)
                partial.write_bytes(b"x" * 200)
                time.sleep(0.2)
        lines = out.getvalue().splitlines()
        self.assertTrue(any("(33%" in l for l in lines), lines)
        self.assertTrue(any("(67%" in l for l in lines), lines)
        self.assertEqual(len(lines), len(set(lines)), "an unchanged size repeats")

    def test_a_quick_transfer_reports_nothing(self):
        partial = self.dest / "quick.wpilog.part"
        self.dest.mkdir()
        out = io.StringIO()
        with redirect_stdout(out):
            with reporting_progress(partial, 10, "quick.wpilog"):
                partial.write_bytes(b"x" * 10)
        self.assertEqual(out.getvalue(), "")


class FailureRecordTest(unittest.TestCase):

    def test_failures_at_one_size_accumulate(self):
        failures = {}
        log = RemoteFile("/u/a.wpilog", 100)
        self.assertEqual([record_failure(failures, log, "x") for _ in range(3)],
                         [1, 2, 3])
        self.assertTrue(given_up(failures, log))

    def test_a_new_size_starts_the_count_again(self):
        failures = {}
        for _ in range(GIVE_UP_AFTER):
            record_failure(failures, RemoteFile("/u/a.wpilog", 100), "x")
        grown = RemoteFile("/u/a.wpilog", 200)
        self.assertFalse(given_up(failures, grown))
        self.assertEqual(record_failure(failures, grown, "x"), 1)

    def test_it_takes_three(self):
        failures = {}
        log = RemoteFile("/u/a.wpilog", 100)
        for _ in range(GIVE_UP_AFTER - 1):
            record_failure(failures, log, "x")
        self.assertFalse(given_up(failures, log))
        self.assertEqual(GIVE_UP_AFTER, 3)

    def test_unreadable_state_means_no_failures(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / FAILURES_NAME).write_text("{not json")
            self.assertEqual(load_failures(Path(folder)), {})
            (Path(folder) / FAILURES_NAME).write_text('{"a.wpilog": {"size": "x"}}')
            self.assertEqual(load_failures(Path(folder)), {})

    def test_the_truncated_copy_is_still_a_log_with_its_date(self):
        name = truncated_name("akit_26-10-20_00-57-11_wimil.wpilog")
        self.assertEqual(name, "akit_26-10-20_00-57-11_wimil.truncated.wpilog")
        self.assertIsNotNone(recorded_at(name))

    def test_a_truncated_compressed_copy_stays_compressed(self):
        name = truncated_name("akit_26-12-24_12-00-00_wimil.wpilogxz")
        self.assertEqual(name, "akit_26-12-24_12-00-00_wimil.truncated.wpilogxz")
        self.assertIsNotNone(recorded_at(name))


class GiveUpOnUnreadableLogTest(unittest.TestCase):
    """A finished log whose tail the robot cannot read failed every cycle,
    re-downloading 77 MB each time to throw it away."""

    BAD = "akit_26-10-20_00-57-11_wimil.wpilog"
    GOOD = "akit_26-10-20_09-00-00_wimil_q1.wpilog"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.robot = root / "robot"
        self.dest = root / "dest"
        self.robot.mkdir()
        (self.robot / self.BAD).write_bytes(bytes(range(256)) * 40)
        (self.robot / self.GOOD).write_bytes(b"g" * 500)
        self.attempts = []
        self.readable = 4000  # the robot fails past this many bytes
        test = self

        class DamagedStick(LocalSource):
            def fetch(inner, remote, target):
                test.attempts.append(remote.name)
                if remote.name != test.BAD or test.readable is None:
                    return super().fetch(remote, target)
                # What scp leaves: the contiguous part it did read.
                target.write_bytes(Path(remote.path).read_bytes()[:test.readable])
                raise RuntimeError("read error on the robot")

        self.source = DamagedStick(self.robot)

    def tearDown(self):
        self._tmp.cleanup()

    def run_sync(self, **kwargs):
        self.attempts.clear()
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            result = sync(self.source, self.dest, [], settle_seconds=0, **kwargs)
        self.output = out.getvalue()
        return result

    def kept(self):
        return self.dest / truncated_name(self.BAD)

    def test_the_first_failures_are_retried_and_leave_nothing(self):
        for attempt in range(1, GIVE_UP_AFTER):
            result = self.run_sync()
            self.assertIn(self.BAD, self.attempts)
            self.assertEqual(len(result.failed), 1)
            self.assertIn(f"attempt {attempt} of {GIVE_UP_AFTER}", self.output)
            self.assertFalse(self.kept().exists())
        self.assertEqual(list(self.dest.glob("*.part")), [])

    def test_the_third_failure_keeps_the_readable_part(self):
        for _ in range(GIVE_UP_AFTER):
            result = self.run_sync()
        self.assertEqual(len(result.failed), 1, "that run still failed")
        self.assertEqual(self.kept().read_bytes(),
                         (self.robot / self.BAD).read_bytes()[:4000])
        self.assertFalse((self.dest / self.BAD).exists())
        self.assertIn("giving up", self.output)
        self.assertEqual(list(self.dest.glob("*.part")), [])

    def test_after_giving_up_it_is_not_attempted_or_a_failure(self):
        for _ in range(GIVE_UP_AFTER):
            self.run_sync()
        result = self.run_sync()
        self.assertNotIn(self.BAD, self.attempts)
        self.assertEqual(result.failed, [])
        self.assertEqual(result.abandoned, [self.BAD])
        self.assertIn("--retry-failed", self.output)
        self.assertIn(self.kept().name, self.output)

    def test_other_logs_still_arrive(self):
        result = self.run_sync()
        self.assertEqual([f.name for f in result.downloaded], [self.GOOD])

    def test_a_change_in_size_tries_again(self):
        for _ in range(GIVE_UP_AFTER):
            self.run_sync()
        with open(self.robot / self.BAD, "ab") as handle:
            handle.write(b"more")
        self.run_sync()
        self.assertIn(self.BAD, self.attempts)

    def test_retry_failed_tries_again_and_success_clears_up(self):
        for _ in range(GIVE_UP_AFTER):
            self.run_sync()
        self.readable = None  # the stick has been repaired
        result = self.run_sync(retry_failed=True)
        self.assertIn(self.BAD, [f.name for f in result.downloaded])
        self.assertFalse(self.kept().exists())
        self.assertFalse((self.dest / FAILURES_NAME).exists())

    def test_a_transient_failure_is_forgotten_once_it_copies(self):
        self.run_sync()
        self.readable = None
        self.run_sync()
        self.assertTrue((self.dest / self.BAD).exists())
        self.assertEqual(load_failures(self.dest), {})

    def test_a_log_gone_from_the_robot_is_forgotten(self):
        self.run_sync()
        (self.robot / self.BAD).unlink()
        self.run_sync()
        self.assertEqual(load_failures(self.dest), {})

    def test_dry_run_records_nothing(self):
        for _ in range(GIVE_UP_AFTER):
            self.run_sync()
        before = (self.dest / FAILURES_NAME).read_text()
        result = self.run_sync(dry_run=True)
        self.assertNotIn(self.BAD, [f.name for f in result.downloaded])
        self.assertEqual((self.dest / FAILURES_NAME).read_text(), before)


class TruncatedCopyIsReadableTest(unittest.TestCase):
    """The point of keeping it: a wpilog cut off mid-record still reads."""

    LOG = (Path(__file__).resolve().parent / "fixtures" / "2026" / "logs"
           / "akit_26-04-29_19-26-56.wpilog")

    @unittest.skipUnless(LOG.exists(), "2026 logs not present")
    def test_a_log_cut_mid_record_reads_up_to_the_cut(self):
        with open(self.LOG, "rb") as handle:
            head = handle.read(3_000_001)  # an arbitrary, unaligned cut
        reader = iter(DataLogReader(head))
        records = list(reader)
        self.assertGreater(len(records), 1000)
        # It stopped at the cut-off record, not somewhere earlier.
        self.assertLess(len(head) - reader.pos, 64 * 1024)


class ReadErrorMessageTest(unittest.TestCase):

    def test_scps_end_of_file_is_reported_as_a_read_error(self):
        failed = subprocess.CompletedProcess(
            [], 1, "", 'scp: read remote "/media/sda1/x.wpilog" : End of file\n')
        source = SshSource("h", "admin")
        with unittest.mock.patch.object(subprocess, "run", return_value=failed):
            with self.assertRaises(RuntimeError) as raised:
                source.fetch(RemoteFile("/media/sda1/x.wpilog", 10), Path("x.part"))
        self.assertIn("read error on the robot", str(raised.exception))
        self.assertIn("End of file", str(raised.exception))


if __name__ == "__main__":
    unittest.main(verbosity=2)
