"""Finding and opening robot logs, plain (.wpilog) or XZ-compressed (.wpilogxz).

From 2027, AdvantageKit compresses its logs with XZ by default: a .wpilogxz is a
.wpilog, the WPILib DataLog format, compressed as one XZ stream. A replay of a
log is written as a plain .wpilog. WPILib's DataLogManager still writes .wpilog.

A .wpilog is memory-mapped, so reading part of one costs only that part. A
.wpilogxz has to be decompressed from the start, so it is decompressed into
memory whole; a match log is a few tens of MB decompressed.

A log that was cut off - copied while the robot was still writing it, or left
unfinished when the robot lost power - is read as far as it goes, as a cut-off
.wpilog is: the XZ stream lacks its end, and its last record may be incomplete,
which the reader skips.
"""

import mmap
from contextlib import contextmanager
from typing import Iterator, Union

PLAIN_SUFFIX = ".wpilog"
COMPRESSED_SUFFIX = ".wpilogxz"
LOG_SUFFIXES = (PLAIN_SUFFIX, COMPRESSED_SUFFIX)

# AdvantageKit names a replay of a log after it, plus this, before the suffix.
REPLAY_STEM_SUFFIX = "_sim"

# How much of a compressed file is read at a time.
_READ_SIZE = 1 << 20
# The most that is decompressed at a time. Damage to a log discards what its last
# step decompressed, so a smaller step keeps more of a damaged log.
_DECOMPRESS_SIZE = 64 * 1024


def is_log_name(name: str) -> bool:
    """Whether a file name is a log's, plain or compressed."""
    return name.endswith(LOG_SUFFIXES)


def log_stem(name: str) -> str:
    """A log's file name without its suffix; other names are returned whole."""
    for suffix in LOG_SUFFIXES:
        if name.endswith(suffix):
            return name[:-len(suffix)]
    return name


def log_suffix(name: str) -> str:
    """A log's suffix (".wpilog" or ".wpilogxz"), or "" for another name."""
    return name[len(log_stem(name)):]


def is_replay_name(name: str) -> bool:
    """Whether a log's file name is an AdvantageKit replay's (`<log>_sim.wpilog`)."""
    return is_log_name(name) and log_stem(name).endswith(REPLAY_STEM_SUFFIX)


@contextmanager
def open_log(path: str) -> Iterator[Union[mmap.mmap, bytes]]:
    """The bytes of a log, for datalog.DataLogReader.

    A .wpilog is memory-mapped, and the map is closed on leaving the block. A
    .wpilogxz is decompressed into memory.

    Raises:
        OSError: the file can't be read.
        ValueError: a .wpilog is empty (mmap can't map an empty file), or a
            .wpilogxz isn't XZ-compressed.
    """
    if path.endswith(COMPRESSED_SUFFIX):
        yield decompress_log(path)
        return
    with open(path, "rb") as handle:
        buffer = mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ)
    try:
        yield buffer
    finally:
        buffer.close()


def decompress_log(path: str) -> bytes:
    """A .wpilogxz's contents, as far as they can be decompressed.

    A log that AdvantageKit has only just started has nothing to decompress yet,
    and gives no bytes, which the reader rejects as it rejects any invalid log.

    Raises:
        OSError: the file can't be read.
        ValueError: the file isn't XZ-compressed.
    """
    try:
        import lzma
    except ImportError as error:  # a Python built without liblzma, e.g. by pyenv
        raise OSError("this Python can't read .wpilogxz logs: it was built "
                      "without the lzma module") from error

    decompressor = lzma.LZMADecompressor(format=lzma.FORMAT_XZ)
    parts = []
    decompressed = 0
    with open(path, "rb") as handle:
        while not decompressor.eof:
            if decompressor.needs_input:
                block = handle.read(_READ_SIZE)
                if not block:
                    break  # cut off: keep what has been decompressed
            else:
                block = b""  # more output is waiting for the input already given
            try:
                part = decompressor.decompress(block, max_length=_DECOMPRESS_SIZE)
            except lzma.LZMAError as error:
                if decompressed == 0:
                    raise ValueError(f"not an XZ-compressed log: {error}") from error
                break  # damaged from here on: keep what came before
            parts.append(part)
            decompressed += len(part)
    return b"".join(parts)
