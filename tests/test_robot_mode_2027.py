#! /usr/bin/env python3
"""Unit tests for the robot's mode in 2027 logs.

From 2027, AdvantageKit logs the robot's mode as /DriverStation/RobotMode, a
string (UNKNOWN, AUTONOMOUS, TELEOPERATED or UTILITY), instead of the
/DriverStation/Autonomous boolean. Getting it wrong is silent: every auto would
count as teleop, in analyses filtered by mode, in the index's statistics per mode,
and in season questions asked "--while auto".

Utility mode, which replaced test mode, is a mode of its own: it runs tuning
routines and tries out autos, so it is neither teleop nor an auto in a match.
"""

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from analysis import process_log_file  # noqa: E402
from capture import MANDATORY_ENTRIES, mode_of_autonomous, mode_of_robot_mode  # noqa: E402
from Log import Log  # noqa: E402
from log_index import LogIndex, _decode_state, _encode_state  # noqa: E402
from season import Timeline  # noqa: E402
from wpilog_writer import WpilogWriter  # noqa: E402

SECOND = 1_000_000  # log timestamps are microseconds


def match_2027(folder: Path, name: str = "akit_27-03-14_18-00-00.wpilog") -> Path:
    """A 2027-style match log, as 3061-lib logs one.

    Timeline (seconds): the robot sits disabled in AUTONOMOUS, as before a match,
    from 0; it is enabled at 10, in auto until 12; disabled at 12 and switched to
    TELEOPERATED; enabled in teleop at 13 until 17; then in UTILITY, enabled, at
    18 until 19; and the log ends at 30. A roller's current is logged each second.
    """
    w = WpilogWriter()
    enabled = w.start("/DriverStation/Enabled", "boolean")
    mode = w.start("/DriverStation/RobotMode", "string")
    fms = w.start("/DriverStation/FMSAttached", "boolean")
    current = w.start("/Intake/RollerCurrent", "double")
    clock = w.start("/Clock", "int64")
    w.boolean(enabled, 0, False)
    w.string(mode, 0, "AUTONOMOUS")
    w.boolean(fms, 0, True)
    for second in range(30):
        ts = second * SECOND
        if second == 10:
            w.boolean(enabled, ts, True)
        if second == 12:
            w.boolean(enabled, ts, False)
            w.string(mode, ts, "TELEOPERATED")
        if second == 13:
            w.boolean(enabled, ts, True)
        if second == 17:
            w.boolean(enabled, ts, False)
        if second == 18:
            w.string(mode, ts, "UTILITY")
            w.boolean(enabled, ts, True)
        if second == 19:
            w.boolean(enabled, ts, False)
        w.double(current, ts, float(second))
    w.int64(clock, 30 * SECOND, 30)  # the log ends here
    return w.save(folder / name)


class RobotModeValueTest(unittest.TestCase):

    def test_robot_modes(self):
        self.assertEqual([mode_of_robot_mode(value) for value in
                          ("AUTONOMOUS", "TELEOPERATED", "UTILITY", "UNKNOWN", "")],
                         ["auto", "teleop", "utility", None, None])

    def test_the_autonomous_boolean_before_2027(self):
        self.assertEqual([mode_of_autonomous(True), mode_of_autonomous(False)],
                         ["auto", "teleop"])

    def test_the_index_encodes_every_state(self):
        for enabled in (0, 1, 2):
            for mode in (0, 1, 2, 3):
                for fms in (0, 1, 2):
                    with self.subTest(enabled=enabled, mode=mode, fms=fms):
                        self.assertEqual(
                            _decode_state(_encode_state([enabled, mode, fms])),
                            ({0: None, 1: False, 2: True}[enabled],
                             {0: None, 1: "teleop", 2: "auto", 3: "utility"}[mode],
                             {0: None, 1: False, 2: True}[fms]))

    def test_the_mode_is_always_captured(self):
        self.assertIn("/DriverStation/RobotMode", MANDATORY_ENTRIES)


class AnalysisFilterTest(unittest.TestCase):
    """analysis.py keeps a target's records only in the mode a config asks for."""

    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.folder)
        self.path = str(match_2027(self.folder))

    def seconds_captured(self, robot_mode):
        log = process_log_file(self.path, set(MANDATORY_ENTRIES), {"/Intake/RollerCurrent"},
                               True, False, robot_mode)
        return [int(value) for value in log.get_field("/Intake/RollerCurrent").data.values]

    def test_auto(self):
        self.assertEqual(self.seconds_captured("auto"), [10, 11])

    def test_teleop_leaves_out_utility_mode(self):
        self.assertEqual(self.seconds_captured("teleop"), [13, 14, 15, 16])

    def test_utility(self):
        self.assertEqual(self.seconds_captured("utility"), [18])

    def test_both_does_not_filter_by_mode(self):
        self.assertEqual(self.seconds_captured("both"), [10, 11, 13, 14, 15, 16, 18])


class IndexModeTest(unittest.TestCase):
    """The index splits time and statistics by mode, as for a 2026 log."""

    def setUp(self):
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder)
        path = match_2027(folder)
        self.index = LogIndex.open_for_build(str(folder / "index.sqlite"))[0]
        self.addCleanup(self.index.close)
        self.index.add(str(path))

    def test_time_in_each_mode(self):
        # auto 10-12, teleop 13-17, utility 18-19, disabled the other 23 s; enabled is
        # auto and teleop
        self.assertEqual(self.index.conn.execute(
            "SELECT auto_seconds, teleop_seconds, utility_seconds, disabled_seconds, "
            "enabled_seconds FROM files").fetchone(), (2.0, 4.0, 1.0, 23.0, 6.0))

    def test_statistics_per_mode(self):
        samples = dict(self.index.conn.execute(
            "SELECT s.mode, s.samples FROM entry_stats s JOIN entries e ON e.id = s.entry_id "
            "WHERE e.name = '/Intake/RollerCurrent'"))
        self.assertEqual((samples["auto"], samples["teleop"], samples["utility"]), (2, 4, 1))


class TimelineTest(unittest.TestCase):
    """season.py's questions asked "--while auto" use the same modes."""

    def test_modes_from_robot_mode(self):
        log = Log()
        for t, value in ((0, False), (10, True), (12, False), (13, True), (17, False)):
            log.put_boolean("/DriverStation/Enabled", t, value)
        log.put_boolean("/DriverStation/Enabled", 18, True)
        log.put_boolean("/DriverStation/Enabled", 19, False)
        log.put_string("/DriverStation/RobotMode", 0, "AUTONOMOUS")
        log.put_string("/DriverStation/RobotMode", 12, "TELEOPERATED")
        log.put_string("/DriverStation/RobotMode", 18, "UTILITY")
        timeline = Timeline(log, 30)
        self.assertEqual([timeline.mode_at(t) for t in (5, 11, 12.5, 15, 18.5, 20)],
                         ["disabled", "auto", "disabled", "teleop", "utility", "disabled"])

    def test_modes_from_the_autonomous_boolean_before_2027(self):
        log = Log()
        log.put_boolean("/DriverStation/Enabled", 0, False)
        log.put_boolean("/DriverStation/Autonomous", 0, False)
        log.put_boolean("/DriverStation/Enabled", 10, True)
        log.put_boolean("/DriverStation/Autonomous", 10, True)
        log.put_boolean("/DriverStation/Autonomous", 12, False)
        timeline = Timeline(log, 30)
        self.assertEqual([timeline.mode_at(t) for t in (5, 11, 15)],
                         ["disabled", "auto", "teleop"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
