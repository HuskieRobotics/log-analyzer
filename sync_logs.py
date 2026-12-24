#! /usr/bin/env python3
r"""Copy new logs (.wpilog and .wpilogxz files) off the robot's SystemCore.

A standalone tool. It shares nothing with analysis.py but the destination folder,
which is deliberate: the two have different failure modes, different lifetimes,
and are joined only by files appearing in a directory.

    ./sync_logs.py ./logs                          # fetch from 10.30.61.2
    ./sync_logs.py ./logs --dry-run                # show what would be fetched
    ./sync_logs.py ./dest --from-local ./fake_bot  # exercise it without a robot

What counts as "new" is derived from the destination folder rather than a state
file: a remote file whose name and size already match a local one is skipped. Log
names are timestamped and unique, so name and size are sufficient, and because
downloads land under a temporary name and are renamed into place only after their
size is verified, a partial transfer never carries the final name and is simply
retried next run. Nothing to corrupt, and a restart mid-event neither redoes the
day nor skips a match.

The robot is usually absent. That is not an error: an unreachable host exits 0 so
a polling loop stays quiet. Once it is reached, everything after is narrated - the
robot being seen, each file as it starts, and its progress while it copies - since
a match log takes long enough to fetch that silence looks like a hang. Detail lines
are indented and the summary is not; pit_monitor relays the indented ones live.

A log that will not copy is not retried forever. A finished log can be damaged
partway - the robot losing power mid-write, or a bad spot on the stick - so that
the robot cannot read its tail, and every attempt then fails at the same place.
Failures are remembered in the destination folder, and after GIVE_UP_AFTER at
the same remote size the readable part is kept as `<name>.truncated.wpilog`
(or `.truncated.wpilogxz`; the reader stops cleanly at a cut-off record, and a
cut-off .wpilogxz decompresses up to where it stops, so it analyses and opens in
AdvantageScope) and the log is skipped from then on. A change in its size, or
--retry-failed, tries it again.

Windows (the pit laptop)
------------------------
Run it as `python sync_logs.py ...`; the shebang and the executable bit do
nothing there. Three differences matter:

  * `ssh` and `scp` come from the OpenSSH Client optional feature. It is present
    by default on current Windows 10/11, but if it is not:
        Settings > System > Optional features > Add > OpenSSH Client
  * `sshpass` has no Windows build, so `--sshpass` is not an option there. Use
    key-based auth instead (below).
  * `UserKnownHostsFile=/dev/null` is a Unix path that Win32-OpenSSH rejects, so
    NULL_DEVICE selects NUL on Windows.

SystemCore's `systemcore` user has the password `systemcore`, and ssh reads a
password from the console rather than stdin, so without sshpass it cannot be
supplied non-interactively on any platform. Install a key once, interactively
(answer the password prompt with `systemcore`):

    ssh-keygen -t ed25519
    # Windows PowerShell - there is no ssh-copy-id:
    type $env:USERPROFILE\.ssh\id_ed25519.pub | ssh systemcore@10.30.61.2 ^
        "mkdir -p ~/.ssh && cat >> ~/.ssh/authorized_keys"
    # macOS / Linux:
    ssh-copy-id systemcore@10.30.61.2

After that every sync is non-interactive on any platform. Reimaging SystemCore
removes the key, so install it again after an update.
"""

import argparse
import json
import os
import tempfile
import re
import shutil
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

DEFAULT_HOST = "10.30.61.2"
DEFAULT_USER = "systemcore"
# SystemCore's, for --sshpass.
DEFAULT_PASSWORD = "systemcore"

# AdvantageKit writes to the USB drive, which SystemCore mounts at /U (it logs to
# /U/logs by default; a second drive mounts at /V). WPILib's DataLogManager writes
# to /home/systemcore/logs without one.
DEFAULT_REMOTE_DIRS = ("/U", "/home/systemcore/logs")

# From 2027, AdvantageKit compresses its logs with XZ (.wpilogxz) by default.
LOG_SUFFIXES = (".wpilog", ".wpilogxz")

# What the robot's `find` matches; the suffixes above then decide, since `find`
# has no portable way to match either of two suffixes without parentheses.
LOG_NAME_PATTERN = "*.wpilog*"

# An unreachable robot is the normal case, not a failure, so sync still exits 0.
# A caller that needs to tell "nothing to do" from "everything copied" matches
# on this rather than on the exit code; it is shared so the two do not drift.
UNREACHABLE_NOTICE = "Robot not reachable; nothing to do."

# Starts the detail line printed once a log is in place under its final name.
# pit_monitor watches for it to analyse a new match while older logs are still
# copying, so it is shared for the same reason.
COPIED_PREFIX = "copied "

# Win32-OpenSSH does not understand /dev/null as a path; it wants NUL. The robot
# is a link-local device that is reimaged regularly, so its host key changes and
# is not worth recording either way.
NULL_DEVICE = "NUL" if os.name == "nt" else "/dev/null"
PARTIAL_SUFFIX = ".part"

# Failed fetches, by log name, kept beside the logs like analysis.py's
# .match-cache.json. Hidden, and not a .wpilog, so nothing mistakes it for a log.
FAILURES_NAME = ".sync-failures.json"

# Attempts at one remote size before giving up. More than one, because a single
# failure is often transient - the robot unplugged mid-copy - and giving up on
# that would lose a match log; a log that is merely still growing never reaches
# it, since its size differs on every attempt.
GIVE_UP_AFTER = 3
# Inserted before the suffix of a log that is kept truncated.
TRUNCATED_INFIX = ".truncated"

# How often a transfer reports its progress. On a terminal the line is rewritten
# in place, so it can be frequent; anywhere else - pit_monitor's pipe, a log file
# - each report is a new line, so it is sparser.
PROGRESS_REFRESH_TTY = 0.5
PROGRESS_REFRESH_PIPE = 5.0

# One `find` over several starting points, formatted by `ls -l`. Deliberately
# free of pipes, `while read` loops and command substitution: a version using all
# three hung on the 2026 robot's roboRIO, while `ssh <host> true` returned in under
# a second, so the fault was the script rather than the connection. `find` and `ls` exist
# on any image; GNU-only `find -printf` and `stat -c` are still avoided.
#
# Single line, because Windows flattens the argument list into one command string
# before CreateProcess sees it and embedded newlines arrive mangled.
LISTING_SCRIPT = (
    "find {dirs} -type f -name '{pattern}' -exec ls -l {{}} + 2>/dev/null || true"
)

# Increasingly demanding remote commands for --probe; the first that fails or
# hangs says what the robot's shell will not do.
PROBE_STEPS = (
    ("connect and run a command", "true"),
    ("echo", "echo probe-ok"),
    ("list root", "ls /"),
    ("see the candidate log directories", "ls -d {dirs} 2>/dev/null || true"),
    ("find log files",
     "find {dirs} -type f -name '{pattern}' 2>/dev/null || true"),
    ("find with ls -l (the listing actually used)",
     "find {dirs} -type f -name '{pattern}' -exec ls -l {{}} + 2>/dev/null || true"),
)


@dataclass(frozen=True)
class RemoteFile:
    """One log file on the far side, with the size used to decide freshness."""
    path: str
    size: int

    @property
    def name(self) -> str:
        return self.path.rsplit("/", 1)[-1]


@dataclass
class SyncResult:
    downloaded: List[RemoteFile] = field(default_factory=list)
    skipped: List[RemoteFile] = field(default_factory=list)
    active: List[str] = field(default_factory=list)
    failed: List[str] = field(default_factory=list)
    # Logs that failed GIVE_UP_AFTER times at their current size and were not
    # attempted; a failure that reaches the limit is in `failed` for that run.
    abandoned: List[str] = field(default_factory=list)
    reachable: bool = True


# === Decision logic (pure; this is the part that is unit tested) ==============

def parse_listing(text: str) -> List[RemoteFile]:
    """Parse `ls -l` output into RemoteFiles, ignoring anything unparseable.

    A long listing is `perms links owner group size date time name`, so the size
    is the fifth field and the name is everything from the eighth onward - names
    containing spaces therefore survive. Totals lines and short lines are skipped.
    """
    files = []
    for line in text.splitlines():
        fields = line.split(None, 8)
        if len(fields) < 9 or not fields[4].isdigit():
            continue
        path = fields[8].strip()
        if path.endswith(LOG_SUFFIXES):
            files.append(RemoteFile(path=path, size=int(fields[4])))
    return files


# Log names normally carry their start time. Parsed from the name only - this
# tool never has the remote mtime, and stays independent of analysis.py.
NAME_TIMESTAMPS = (
    re.compile(r"(?P<year>\d{2})-(?P<month>\d{2})-(?P<day>\d{2})_"
               r"(?P<hour>\d{2})-(?P<minute>\d{2})-(?P<second>\d{2})"),
    re.compile(r"(?P<year>\d{4})(?P<month>\d{2})(?P<day>\d{2})_"
               r"(?P<hour>\d{2})(?P<minute>\d{2})(?P<second>\d{2})"),
)


def recorded_at(name: str) -> Optional[datetime]:
    """When a log was recorded, from its name, or None if the name has no date.

    AdvantageKit falls back to a hex id when it has no clock at boot, so a name
    without a timestamp is normal and means "unknown", not "invalid".
    """
    for pattern in NAME_TIMESTAMPS:
        found = pattern.search(name)
        if not found:
            continue
        parts = {k: int(v) for k, v in found.groupdict().items()}
        if parts["year"] < 100:
            parts["year"] += 2000
        try:
            return datetime(parts["year"], parts["month"], parts["day"],
                            parts["hour"], parts["minute"], parts["second"])
        except ValueError:
            continue
    return None


def newest_first(files: Sequence[RemoteFile]) -> List[RemoteFile]:
    """Order by recording time, most recent first; undated logs sort oldest."""
    return sorted(files, key=lambda f: (recorded_at(f.name) or datetime.min, f.name),
                  reverse=True)


def apply_selection(files: List[RemoteFile], since: Optional[datetime] = None,
                    newest: Optional[int] = None, min_size: int = 0,
                    until: Optional[datetime] = None
                    ) -> Tuple[List[RemoteFile], List[str]]:
    """Narrow a listing before anything is fetched.

    The date filters run first and `newest` applies to what survives, so
    `--since` alone with `--newest` yields the newest overall, not the newest of
    an older era. Bounding both ends is what selects a particular event.

    Args:
        files: Candidate remote files
        since: Keep only logs recorded at or after this; a log whose name
            carries no date is dropped, because it cannot be placed
        until: Keep only logs recorded before the end of this day, so
            since == until selects a single day
        newest: Keep only the N most recently recorded of whatever remains;
            undated logs sort oldest
        min_size: Drop anything smaller, which clears out empty logs

    Returns:
        (kept, reasons) where reasons describes what was excluded and why
    """
    reasons = []
    kept = list(files)

    if min_size > 0:
        small = [f for f in kept if f.size < min_size]
        if small:
            reasons.append(f"{len(small)} smaller than {min_size} bytes")
        kept = [f for f in kept if f.size >= min_size]

    if since is not None:
        undated = [f for f in kept if recorded_at(f.name) is None]
        older = [f for f in kept
                 if recorded_at(f.name) is not None and recorded_at(f.name) < since]
        if undated:
            reasons.append(f"{len(undated)} with no date in the name")
        if older:
            reasons.append(f"{len(older)} recorded before {since:%Y-%m-%d}")
        kept = [f for f in kept
                if recorded_at(f.name) is not None and recorded_at(f.name) >= since]

    if until is not None:
        # Inclusive of the named day, which is how a reader expects a date range
        # to behave: --since X --until X is "that day".
        end = until.replace(hour=23, minute=59, second=59)
        undated = [f for f in kept if recorded_at(f.name) is None]
        newer = [f for f in kept
                 if recorded_at(f.name) is not None and recorded_at(f.name) > end]
        if undated:
            reasons.append(f"{len(undated)} with no date in the name")
        if newer:
            reasons.append(f"{len(newer)} recorded after {until:%Y-%m-%d}")
        kept = [f for f in kept
                if recorded_at(f.name) is not None and recorded_at(f.name) <= end]

    if newest is not None and newest > 0 and len(kept) > newest:
        kept = newest_first(kept)
        reasons.append(f"{len(kept) - newest} beyond the newest {newest}")
        kept = kept[:newest]

    kept.sort(key=lambda f: f.name)
    return kept, reasons


def find_growing_files(first: Sequence[RemoteFile],
                       second: Sequence[RemoteFile]) -> set:
    """Paths whose size changed between two listings, i.e. still being written.

    A powered robot logs continuously, so the log it currently has open grows
    between any two listings. That file must not be downloaded: a snapshot of it
    is truncated, and worse, it would then match on size and look complete.

    A path present only in the second listing counts as growing too - a log that
    appeared in the last couple of seconds is the one being written.
    """
    sizes = {entry.path: entry.size for entry in first}
    return {entry.path for entry in second if sizes.get(entry.path) != entry.size}


def local_index(destination: Path) -> Dict[str, int]:
    """Map each already-downloaded log's name to its size on disk."""
    if not destination.is_dir():
        return {}
    return {entry.name: entry.stat().st_size
            for entry in destination.iterdir()
            if entry.is_file() and entry.name.endswith(LOG_SUFFIXES)}


def select_new_files(remote_files: Sequence[RemoteFile],
                     local: Dict[str, int]) -> List[RemoteFile]:
    """Return the remote files not already present locally at the same size.

    A name present locally at a different size is treated as new, so a transfer
    interrupted before the size check is retried rather than left truncated.
    Duplicate names across remote directories resolve to the largest, which is
    the most complete copy.
    """
    best: Dict[str, RemoteFile] = {}
    for candidate in remote_files:
        existing = best.get(candidate.name)
        if existing is None or candidate.size > existing.size:
            best[candidate.name] = candidate

    return [candidate for _, candidate in sorted(best.items())
            if local.get(candidate.name) != candidate.size]


def megabytes(size: int) -> str:
    return f"{size / 1e6:.1f} MB"


def progress_line(name: str, done: int, total: int, elapsed: float) -> str:
    """One progress report for a transfer, e.g. `x.wpilog 12.0 of 45.0 MB (27%)`."""
    percent = 100 * done / total if total > 0 else 100
    rate = f", {done / elapsed / 1e6:.1f} MB/s" if elapsed > 0 else ""
    return (f"    {name}: {done / 1e6:.1f} of {megabytes(total)} "
            f"({percent:.0f}%{rate})")


@contextmanager
def reporting_progress(partial: Path, total: int, name: str):
    """Report a download's growth while the body of the `with` fetches it.

    The size is read off the partial file rather than from the transport, so it
    works the same for scp (whose own meter is suppressed without a tty) and for
    a local copy, on any platform. A transfer quicker than one refresh reports
    nothing, which keeps small files and the tests quiet.
    """
    out = sys.stdout
    live = out.isatty()
    interval = PROGRESS_REFRESH_TTY if live else PROGRESS_REFRESH_PIPE
    stop = threading.Event()
    start = time.monotonic()
    width = 0

    def report() -> None:
        nonlocal width
        last = -1
        while not stop.wait(interval):
            try:
                done = partial.stat().st_size
            except OSError:
                continue  # not created yet
            if done == last:
                continue
            last = done
            line = progress_line(name, done, total, time.monotonic() - start)
            if live:
                # Padding rather than an ANSI erase, which legacy Windows
                # consoles print literally.
                out.write("\r" + line.ljust(width))
                width = max(width, len(line))
            else:
                out.write(line + "\n")
            out.flush()

    watcher = threading.Thread(target=report, daemon=True)
    watcher.start()
    try:
        yield
    finally:
        stop.set()
        watcher.join()
        if live and width:
            out.write("\r" + " " * width + "\r")
            out.flush()


def truncated_name(name: str) -> str:
    """Where the readable part of a log that could not be copied is kept.

    `x.wpilog` is kept as `x.truncated.wpilog`, and `x.wpilogxz` as
    `x.truncated.wpilogxz`, so it is still read as the kind of log it is.
    """
    for suffix in LOG_SUFFIXES:
        if name.endswith(suffix):
            return name[:-len(suffix)] + TRUNCATED_INFIX + suffix
    return name + TRUNCATED_INFIX


def load_failures(destination: Path) -> Dict[str, dict]:
    """Name -> {"size", "count", "error"} for logs whose fetch has failed.

    Unreadable or malformed state is treated as empty: the worst outcome is a
    few more attempts, never a skipped log.
    """
    try:
        with open(destination / FAILURES_NAME, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {name: record for name, record in data.items()
            if isinstance(record, dict) and isinstance(record.get("size"), int)
            and isinstance(record.get("count"), int)}


def save_failures(destination: Path, failures: Dict[str, dict]) -> None:
    """Write the failure record atomically, or remove it once it is empty."""
    path = destination / FAILURES_NAME
    if not failures:
        path.unlink(missing_ok=True)
        return
    descriptor, temporary = tempfile.mkstemp(dir=destination,
                                             prefix=".sync-failures-")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(failures, handle, indent=1, sort_keys=True)
        os.replace(temporary, path)
    except OSError:
        Path(temporary).unlink(missing_ok=True)


def record_failure(failures: Dict[str, dict], remote: RemoteFile,
                   error: str) -> int:
    """Count a failed fetch and return how many in a row at this size.

    A different size starts the count again: the log has changed, so earlier
    failures say nothing about it.
    """
    previous = failures.get(remote.name)
    count = previous["count"] + 1 if previous and previous["size"] == remote.size else 1
    failures[remote.name] = {"size": remote.size, "count": count, "error": error}
    return count


def given_up(failures: Dict[str, dict], remote: RemoteFile) -> bool:
    """Whether this log has already failed too often at its current size."""
    record = failures.get(remote.name)
    return (record is not None and record["size"] == remote.size
            and record["count"] >= GIVE_UP_AFTER)


# === Transports ==============================================================

class LocalSource:
    """Reads from a directory instead of a robot, so the flow is testable."""

    def __init__(self, root: Path):
        self.root = Path(root)

    def describe(self) -> str:
        return f"local directory {self.root}"

    def list_logs(self, remote_dirs: Sequence[str]) -> Optional[List[RemoteFile]]:
        if not self.root.is_dir():
            return None
        return [RemoteFile(path=str(p), size=p.stat().st_size)
                for p in sorted(self.root.rglob(LOG_NAME_PATTERN))
                if p.is_file() and p.name.endswith(LOG_SUFFIXES)]

    def fetch(self, remote: RemoteFile, target: Path) -> None:
        shutil.copyfile(remote.path, target)


class SshSource:
    """Reads from the robot over ssh/scp."""

    def __init__(self, host: str, user: str, identity: Optional[str] = None,
                 timeout: int = 8, use_sshpass: bool = False,
                 password: str = DEFAULT_PASSWORD, allow_prompt: bool = False,
                 debug: bool = False):
        self.host = host
        self.user = user
        self.identity = identity
        self.timeout = timeout
        self.use_sshpass = use_sshpass
        self.password = password
        # BatchMode makes ssh fail fast instead of blocking on a tty prompt, but
        # it also disables password authentication, which SystemCore requires
        # unless a key is installed. Set allow_prompt to let an interactive
        # password through.
        self.allow_prompt = allow_prompt
        self.debug = debug

    def describe(self) -> str:
        return f"{self.user}@{self.host}"

    def missing_tools(self) -> List[str]:
        """Which required command-line tools are not on PATH."""
        needed = ["ssh", "scp"] + (["sshpass"] if self.use_sshpass else [])
        return [tool for tool in needed if shutil.which(tool) is None]

    def _options(self) -> List[str]:
        options = [
            "-o", f"ConnectTimeout={self.timeout}",
            # ConnectTimeout only bounds the TCP connect. A session that stalls
            # after connecting - a host that accepts TCP but does not finish the
            # SSH exchange, or a dropped link - would otherwise hang until the
            # subprocess timeout. These abort it after about 10 s.
            "-o", "ServerAliveInterval=5",
            "-o", "ServerAliveCountMax=2",
            # The robot's key changes with every reimage and it is a link-local
            # device on a closed network; prompting about it would hang a
            # non-interactive sync.
            "-o", "StrictHostKeyChecking=no",
            "-o", f"UserKnownHostsFile={NULL_DEVICE}",
            "-o", "LogLevel=ERROR",
        ]
        if self.identity:
            options += ["-i", self.identity, "-o", "IdentitiesOnly=yes"]
        if not self.use_sshpass and not self.allow_prompt:
            # Without sshpass there is no way to answer a prompt, so fail fast
            # rather than block forever waiting on a tty.
            options += ["-o", "BatchMode=yes"]
        return options

    def _announce(self, command: List[str]) -> None:
        if self.debug:
            print("  $ " + " ".join(command), file=sys.stderr)

    def _wrap(self, command: List[str]) -> List[str]:
        if self.use_sshpass:
            return ["sshpass", "-p", self.password] + command
        return command

    def run_remote(self, command: str, timeout: int) -> Tuple[bool, str]:
        """Run one remote command. Returns (ok, combined output)."""
        argv = self._wrap(
            ["ssh"] + self._options() + [f"{self.user}@{self.host}", command])
        self._announce(argv)
        try:
            done = subprocess.run(argv, capture_output=True, text=True,
                                  stdin=subprocess.DEVNULL, timeout=timeout)
        except subprocess.TimeoutExpired:
            return False, f"timed out after {timeout}s"
        except OSError as error:
            return False, str(error)
        return done.returncode == 0, done.stdout + done.stderr

    def list_logs(self, remote_dirs: Sequence[str]) -> Optional[List[RemoteFile]]:
        script = LISTING_SCRIPT.format(
            dirs=" ".join(f"'{d}'" for d in remote_dirs), pattern=LOG_NAME_PATTERN)
        command = self._wrap(
            ["ssh"] + self._options() + [f"{self.user}@{self.host}", script])
        self._announce(command)
        try:
            done = subprocess.run(command, capture_output=True, text=True,
                                  stdin=subprocess.DEVNULL,
                                  timeout=self.timeout + 22)
        except subprocess.TimeoutExpired:
            print(f"  {self.describe()}: ssh connected but did not finish within "
                  f"{self.timeout + 22}s.", file=sys.stderr)
            print(f"    That is a stalled session, not a refused one. Check the "
                  f"robot is powered and\n"
                  f"    on this subnet, then try:  ssh -v {self.user}@{self.host} "
                  f"true", file=sys.stderr)
            return None
        except FileNotFoundError as error:
            print(f"  cannot run ssh: {error}", file=sys.stderr)
            return None
        if done.returncode != 0:
            detail = done.stderr.strip().splitlines()
            message = detail[-1] if detail else f"ssh exited {done.returncode}"
            print(f"  cannot reach {self.describe()}: {message}", file=sys.stderr)
            for line in detail[:-1]:
                print(f"    ssh: {line}", file=sys.stderr)
            combined = done.stderr.lower()
            if ("denied" in combined or "publickey" in combined
                    or "authentication" in combined):
                # ssh reads a password from the tty, not stdin, so the password
                # cannot be supplied non-interactively. Either give the robot a
                # key once, or let sshpass answer for us.
                print(f"  authentication failed. SystemCore asks for a password"
                      f" ({DEFAULT_PASSWORD}), which\n"
                      f"  this tool can't answer: it passes BatchMode=yes, which"
                      f" blocks password\n"
                      f"  authentication, so a plain `ssh {self.user}@{self.host}`"
                      f" can succeed where this\n"
                      f"  fails. Options:\n"
                      f"    install a key    the hands-off fix:"
                      f" `ssh-copy-id {self.user}@{self.host}`; see this\n"
                      f"                     file's docstring (reimaging"
                      f" SystemCore removes the key)\n"
                      f"    --sshpass        if the sshpass tool is available"
                      f" (not on Windows)\n"
                      f"    --allow-prompt   drop BatchMode and answer the"
                      f" prompt interactively",
                      file=sys.stderr)
            return None
        return parse_listing(done.stdout)

    def fetch(self, remote: RemoteFile, target: Path) -> None:
        # -p preserves the modification time. Without it every copied file gets
        # "now", and a log whose name carries no timestamp (AdvantageKit falls
        # back to a hex id when it has no date at boot) would then sort as the
        # newest and be picked by --latest over a genuine recent match.
        command = self._wrap(
            ["scp", "-p"] + self._options()
            + [f"{self.user}@{self.host}:{remote.path}", str(target)])
        self._announce(command)
        done = subprocess.run(command, capture_output=True, text=True,
                               stdin=subprocess.DEVNULL)
        if done.returncode != 0:
            message = done.stderr.strip() or f"scp exited {done.returncode}"
            if "read remote" in message:
                # OpenSSH reports the last status it received rather than the
                # one that failed the read, so a read error on the robot reads
                # as "End of file". Say what it is.
                message = "read error on the robot (scp reports it as 'End of file')"
            raise RuntimeError(message)


# === Orchestration ===========================================================

def probe(source, remote_dirs: Sequence[str], timeout: int = 12) -> bool:
    """Run increasingly demanding remote commands, reporting the first failure.

    Diagnostic only: it writes nothing and fetches nothing.
    """
    if not hasattr(source, "run_remote"):
        print("  --probe needs an ssh source", file=sys.stderr)
        return False
    dirs = " ".join(f"'{d}'" for d in remote_dirs)
    for label, template in PROBE_STEPS:
        command = template.format(dirs=dirs, pattern=LOG_NAME_PATTERN)
        ok, detail = source.run_remote(command, timeout)
        print(f"  [{'ok' if ok else 'FAILED':>6}] {label}")
        for line in (detail or "").strip().splitlines()[:6]:
            print(f"           {line}")
        if not ok:
            print(f"\n  It stops at the step above. Command sent:\n    {command}",
                  file=sys.stderr)
            return False
    return True


def sync(source, destination: Path, remote_dirs: Sequence[str],
         dry_run: bool = False, settle_seconds: float = 2.0,
         since: Optional[datetime] = None, newest: Optional[int] = None,
         min_size: int = 0, until: Optional[datetime] = None,
         retry_failed: bool = False) -> SyncResult:
    """Copy every finished log not already present in the destination folder.

    Args:
        source: A LocalSource or SshSource
        destination: Folder that receives the logs, and that defines what is new
        remote_dirs: Directories to search on the far side
        dry_run: List what would be copied without copying it
        settle_seconds: Gap between two listings used to spot a log that is still
            being written; 0 disables the check
        retry_failed: Attempt logs that have already failed GIVE_UP_AFTER
            times at their current size

    Returns:
        A SyncResult naming what was downloaded, skipped, still active and failed
    """
    result = SyncResult()

    listing = source.list_logs(remote_dirs)
    if listing is None:
        result.reachable = False
        return result
    # The first sign the robot has been seen; everything before this is silent
    # because an absent robot is the normal case.
    print(f"  reached {source.describe()}: {len(listing)} log(s) found",
          flush=True)
    on_robot = {entry.name for entry in listing}

    if settle_seconds > 0 and listing:
        # The robot is logging the whole time it is powered, including in the
        # pit, so the newest log is normally open and growing. Comparing two
        # listings identifies it without assuming which one it is.
        time.sleep(settle_seconds)
        second = source.list_logs(remote_dirs)
        if second is None:
            result.reachable = False
            return result
        growing = find_growing_files(listing, second)
        result.active = sorted(growing)
        listing = [entry for entry in second if entry.path not in growing]
        for path in result.active:
            print(f"  still being written, skipping: {os.path.basename(path)}")

    listing, excluded = apply_selection(listing, since, newest, min_size, until)
    for reason in excluded:
        print(f"  skipping {reason}")

    local = local_index(destination)
    # Newest first: in the pit that is the match that just ended, so it is the
    # one wanted soonest, and anything older can follow - or wait for the next
    # sync if the robot is pulled away mid-transfer.
    wanted = newest_first(select_new_files(listing, local))
    result.skipped = [f for f in listing if f not in wanted and f.name in local]

    recorded = load_failures(destination)
    # A record outlives its log only until the robot no longer has it.
    failures = {name: record for name, record in recorded.items()
                if name in on_robot}
    if not retry_failed:
        for remote in [f for f in wanted if given_up(failures, f)]:
            wanted.remove(remote)
            result.abandoned.append(remote.name)
            kept = destination / truncated_name(remote.name)
            print(f"  skipping {remote.name}: failed {GIVE_UP_AFTER} times at "
                  f"this size ({failures[remote.name].get('error', 'unknown')})"
                  + (f"; readable part kept as {kept.name}" if kept.exists() else "")
                  + "; --retry-failed to try again")

    if wanted:
        print(f"  {len(wanted)} new log(s), "
              f"{megabytes(sum(f.size for f in wanted))} in all", flush=True)

    if dry_run:
        result.downloaded = wanted
        return result

    destination.mkdir(parents=True, exist_ok=True)
    for number, remote in enumerate(wanted, 1):
        target = destination / remote.name
        partial = destination / (remote.name + PARTIAL_SUFFIX)
        print(f"  fetching {number}/{len(wanted)}: {remote.name} "
              f"({megabytes(remote.size)})", flush=True)
        started = time.monotonic()
        try:
            with reporting_progress(partial, remote.size, remote.name):
                source.fetch(remote, partial)
            actual = partial.stat().st_size
            if actual != remote.size:
                raise RuntimeError(
                    f"size mismatch: expected {remote.size}, got {actual}")
            # Atomic: the final name never exists until the copy is verified, so
            # a watcher never sees a half-written log.
            os.replace(partial, target)
            result.downloaded.append(remote)
            print(f"  {COPIED_PREFIX}{remote.name} ({remote.size:,} bytes) in "
                  f"{time.monotonic() - started:.1f}s", flush=True)
            if failures.pop(remote.name, None) is not None:
                # The whole log is here now, so a partial copy is only clutter.
                (destination / truncated_name(remote.name)).unlink(missing_ok=True)
        except Exception as error:  # noqa: BLE001 - reported, never fatal
            attempt = record_failure(failures, remote, str(error))
            result.failed.append(f"{remote.name}: {error}")
            print(f"  FAILED {remote.name} (attempt {attempt} of "
                  f"{GIVE_UP_AFTER}): {error}", file=sys.stderr)
            if attempt >= GIVE_UP_AFTER:
                give_up(partial, destination, remote)
            else:
                partial.unlink(missing_ok=True)

    if failures != recorded:
        save_failures(destination, failures)
    return result


def give_up(partial: Path, destination: Path, remote: RemoteFile) -> None:
    """Keep what did copy of a log that keeps failing, and say so.

    Whatever arrived before the failure is a contiguous prefix - scp truncates a
    failed download at its last contiguous byte - and a wpilog cut off anywhere
    still reads up to its last whole record (a .wpilogxz, up to where its
    decompression stops).
    """
    kept = destination / truncated_name(remote.name)
    try:
        size = partial.stat().st_size
    except OSError:
        size = 0
    if size > 0:
        os.replace(partial, kept)
        print(f"  giving up on {remote.name} after {GIVE_UP_AFTER} failed "
              f"attempts; kept the readable {megabytes(size)} of "
              f"{megabytes(remote.size)} as {kept.name}", flush=True)
    else:
        partial.unlink(missing_ok=True)
        print(f"  giving up on {remote.name} after {GIVE_UP_AFTER} failed "
              f"attempts; nothing was readable", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Copy new logs (.wpilog and .wpilogxz files) off the "
                    "robot's SystemCore.")
    parser.add_argument("destination", help="folder to copy logs into")
    parser.add_argument("--host", default=DEFAULT_HOST,
                        help=f"SystemCore's address (default {DEFAULT_HOST})")
    parser.add_argument("--user", default=DEFAULT_USER,
                        help=f"ssh user (default {DEFAULT_USER})")
    parser.add_argument("--identity", help="ssh private key to use")
    parser.add_argument("--sshpass", action="store_true",
                        help="authenticate via sshpass, which supplies the "
                             "password that ssh cannot supply on its own without "
                             "a key; not available on Windows - use a key instead")
    parser.add_argument("--password", default=DEFAULT_PASSWORD,
                        help=f"password for --sshpass (default: {DEFAULT_PASSWORD}, "
                             f"SystemCore's)")
    parser.add_argument("--remote-dir", action="append", dest="remote_dirs",
                        help="directory to search on the robot (repeatable; "
                             f"default {' '.join(DEFAULT_REMOTE_DIRS)})")
    parser.add_argument("--from-local", metavar="DIR",
                        help="read from a local directory instead of a robot")
    parser.add_argument("--allow-prompt", action="store_true",
                        help="drop BatchMode so ssh may ask for a password "
                             "interactively; use for first-time setup, not for "
                             "an unattended loop")
    parser.add_argument("--since", metavar="YYYY-MM-DD",
                        help="only logs recorded on or after this date; a log "
                             "whose name carries no date is skipped")
    parser.add_argument("--until", metavar="YYYY-MM-DD",
                        help="only logs recorded on or before this date; use "
                             "with --since to select one event, since --newest "
                             "otherwise picks the newest overall")
    parser.add_argument("--newest", type=int, metavar="N",
                        help="only the N most recently recorded logs")
    parser.add_argument("--min-size", type=int, default=0, metavar="BYTES",
                        help="skip logs smaller than this (0 disables)")
    parser.add_argument("--probe", action="store_true",
                        help="run increasingly demanding remote commands and "
                             "report the first that fails; changes nothing")
    parser.add_argument("--debug", action="store_true",
                        help="print the exact ssh/scp commands being run")
    parser.add_argument("--settle-seconds", type=float, default=2.0,
                        metavar="SECONDS",
                        help="gap between two listings used to detect the log "
                             "the robot still has open; 0 disables (default 2)")
    parser.add_argument("--retry-failed", action="store_true",
                        help=f"attempt logs that have failed {GIVE_UP_AFTER} "
                             f"times at their current size, which are otherwise "
                             f"skipped")
    parser.add_argument("--dry-run", action="store_true",
                        help="list what would be copied, copy nothing")
    args = parser.parse_args()

    destination = Path(args.destination)
    remote_dirs = args.remote_dirs or list(DEFAULT_REMOTE_DIRS)

    if args.from_local:
        source = LocalSource(Path(args.from_local))
    else:
        source = SshSource(args.host, args.user, args.identity,
                           use_sshpass=args.sshpass, password=args.password,
                           allow_prompt=args.allow_prompt, debug=args.debug)

    missing = getattr(source, "missing_tools", lambda: [])()
    if missing:
        print(f"Required tool(s) not found on PATH: {', '.join(missing)}",
              file=sys.stderr)
        if os.name == "nt":
            print("  On Windows, ssh and scp come from the OpenSSH Client "
                  "optional feature:\n"
                  "      Settings > System > Optional features > Add > OpenSSH Client\n"
                  "  sshpass has no Windows build; use key-based auth instead "
                  "(see --help).", file=sys.stderr)
        sys.exit(2)

    if args.probe:
        print(f"Probing {source.describe()}", flush=True)
        sys.exit(0 if probe(source, remote_dirs) else 1)

    print(f"Syncing from {source.describe()} into {destination}", flush=True)
    def parse_date(text: str, flag: str) -> Optional[datetime]:
        if not text:
            return None
        try:
            return datetime.strptime(text, "%Y-%m-%d")
        except ValueError:
            print(f"{flag} expects YYYY-MM-DD, got {text!r}", file=sys.stderr)
            sys.exit(2)

    since = parse_date(args.since, "--since")
    until = parse_date(args.until, "--until")

    result = sync(source, destination, remote_dirs, args.dry_run,
                  settle_seconds=args.settle_seconds, since=since,
                  newest=args.newest, min_size=args.min_size, until=until,
                  retry_failed=args.retry_failed)

    if not result.reachable:
        # The robot is absent most of the time; that is the normal case, so a
        # polling loop should not treat it as a failure.
        print(UNREACHABLE_NOTICE)
        sys.exit(0)

    if args.dry_run:
        for remote in result.downloaded:
            print(f"  would copy {remote.name} ({remote.size:,} bytes)")

    verb = "would copy" if args.dry_run else "copied"
    print(f"{verb} {len(result.downloaded)}, "
          f"already present {len(result.skipped)}, "
          f"still being written {len(result.active)}, "
          f"failed {len(result.failed)}"
          + (f", given up on {len(result.abandoned)}" if result.abandoned else ""))
    sys.exit(1 if result.failed else 0)


if __name__ == "__main__":
    main()
