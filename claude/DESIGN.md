# log-analyzer — Design Notes

A working understanding of the repository, first written against commit `230d144`
before exploring new features. Describes what the code *does*, not what it should
do. Defects listed in §8 are marked as they are fixed. For where the tool goes
next, see [ROADMAP.md](ROADMAP.md).

## 1. Purpose

A batch offline analyzer for WPILib **DataLog** (`.wpilog`) files produced by FRC
robots (the sample config targets AdvantageKit-style `/RealOutputs/...` keys). It
answers two questions across a folder of match logs:

- **Time analysis** — how long does it take to get from event A to event B? (cycle times)
- **Value analysis** — what was the value of field X at the moment condition Y became true?

Results are printed per-file and then aggregated across all files. Everything is
driven by a JSON config; there is no CLI beyond `analysis.py <log_folder> <config_json_file>`.

## 2. Module Map

| File | Role | Provenance |
|---|---|---|
| [datalog.py](../datalog.py) | Byte-level `.wpilog` record reader | Vendored from WPILib (`allwpilib`), BSD |
| [log_files.py](../log_files.py) | Which files are logs (`.wpilog`, or XZ-compressed `.wpilogxz` from 2027), and their bytes for the reader: a `.wpilog` memory-mapped, a `.wpilogxz` decompressed, a cut-off one as far as it goes | — |
| [StructDecoder.py](../StructDecoder.py) | WPILib struct schema parser + decoder | Port of AdvantageScope's `StructDecoder.ts`, Littleton Robotics BSD |
| [Log.py](../Log.py) | In-memory field store (timestamps → values) | Simplified port of AdvantageScope's `shared/log` |
| [analysis.py](../analysis.py) | Entry point: config, filtering, analysis, reporting | Original to this repo |
| [capture.py](../capture.py) | Capture rules: which records of which entries a config keeps, and the type dispatch into `Log` | — |
| [log_index.py](../log_index.py) | SQLite index: extract each log once, replay the records a config needs | — |
| [season.py](../season.py) | Questions over the index: find events, measure per match | — |
| [config_lint.py](../config_lint.py) | Checks a config against the index's manifest before a run | — |
| [questions.py](../questions.py), [questions2026.json](../questions2026.json), [questions2027.json](../questions2027.json) | The team's questions, each a `season.py` command; checks recent logs can answer them | — |
| [config2025.json](../config2025.json), [config2026.json](../config2026.json) | Per-season example/default analysis configs | — |
| [entry_patterns.py](../entry_patterns.py) | Segment-scoped glob matching for entry names | — |
| [report_output.py](../report_output.py) | JSON and self-contained HTML renderings of a run | — |
| [sync_logs.py](../sync_logs.py) | Standalone log fetcher for the robot's SystemCore (a roboRIO until 2026); shares only the destination folder | — |
| [pit_monitor.py](../pit_monitor.py) | Hands-off loop: sync, decide, re-analyse, rewrite the page | — |
| [tests/](../tests/) | Season-parameterized golden-output suite (stdlib `unittest`) | — |
| `test/<season>/` | `.wpilog` fixtures per season; gitignored (~108 MB for 2025, ~433 MB for 2026) | — |
| [test.log](../test.log) | Stray plain-text sample; **not** a `.wpilog` and unused by any code | — |

The dependency direction is strictly `analysis.py → Log.py → StructDecoder.py`
and `analysis.py → datalog.py`. There are no cycles and no package structure —
flat top-level modules imported by name.

Only external dependency: `msgpack`. Everything else is stdlib. The checked-in
`.venv/` is Python 3.9, but `datalog.py` uses `tuple[str, int]` in an annotation
(PEP 585), which needs 3.9+ at runtime only because it is inside a function
signature evaluated at def-time — it works on 3.9, but the README's claim of
"Python 3.6+" is wrong.

## 3. Layered Architecture

```
.wpilog bytes
    │
    │  mmap (read-only, whole file)
    ▼
DataLogReader ──► DataLogIterator ──► DataLogRecord      [datalog.py]
    │                                   (entry id, timestamp µs, payload)
    │
    │  process_log_file(): control-record bookkeeping       [analysis.py]
    │  RecordCapture: DriverStation state tracking,         [capture.py]
    │  filtering, type dispatch
    │
    │  ...or LogIndex.load_log(): the same records,         [log_index.py]
    │  replayed from SQLite through the same RecordCapture
    ▼
Log ──► LogField ──► LogValueSet(timestamps[], values[])  [Log.py]
    │       └─ struct/JSON/msgpack payloads are *flattened* into
    │          synthetic child fields ("parent/child/leaf")
    ▼
analyze_file_records() / analyze_value_records()          [analysis.py]
    │  produce {analysis_idx: (file_name, data[], timestamps[])}
    ▼
print_results_and_calculations()  ── stdout report
```

### 3.1 Record layer (`datalog.py`)

Unmodified upstream WPILib reader. Records are either **control records**
(`entry == 0`: start / finish / setMetadata) or **data records**. Start records
carry the `(entry id, name, type string, metadata)` binding; data records carry
only the entry id, so the reader must maintain the id→name map itself.

`DataLogRecord` exposes typed accessors (`getBoolean`, `getDouble`,
`getStringArray`, `getMsgPack`, …) that validate payload length and raise
`TypeError` on mismatch. `getBytes()` was added locally (commit `fdbdd8d`) to
support struct schema extraction.

The iterator does variable-width header decoding and stops silently on a
truncated tail — a partially-written log degrades to "fewer records", never an
error.

### 3.2 Field store (`Log.py`)

`Log` is a `Dict[str, LogField]`. A `LogField` has one `LoggableType`
(RAW / BOOLEAN / NUMBER / STRING / *_ARRAY / EMPTY) fixed at creation. Writing a
mismatched type does **not** raise — it sets `type_warning = True` and drops the
value. Nothing in `analysis.py` ever reads `type_warning`, so type conflicts are
silently lossy.

Key design property: **structured payloads are flattened, not nested.** When
`put_struct` / `put_json` / `put_msgpack` decodes a payload, `_put_unknown_struct`
recursively writes each leaf to its own field keyed by path
(`/RealOutputs/DriveToReef/difference (reef frame)/translation/y`). The parent key
is registered in `generated_parents`, and `is_generated()` marks descendants so
they can be excluded from field counts. This is what lets a config address a
sub-field of a struct by a slash path as if it were a top-level entry.

`Log` owns the single `StructDecoder` instance, so schemas learned from the log
are available to every subsequent struct record in that same file. Decoders are
per-`Log`, i.e. **per file** — schemas do not carry across files.

### 3.3 Struct decoding (`StructDecoder.py`)

Two-phase: `add_schema(name, bytes)` stores the schema text, then repeatedly
attempts to compile every uncompiled schema until a full pass compiles nothing
new. This resolves inter-schema dependencies in any arrival order (a struct
referencing another struct fails to compile until its dependency lands).

`_compile_schema` parses the WPILib struct IDL — declarations separated by `;`,
each `[enum {A=0,B=1}] type name[:bits | [len]]` — and assigns each field a
`bit_range`, handling bitfield packing rules (bools pack at 1 bit; same-type
integers share a bitfield word; a type change or overflow starts a new word).
Decoding slices bits, pads to the type width, and unpacks little-endian.

`decode()` returns `{"data": ..., "schema_types": {...}}` — the second map lets
`Log.put_struct` pre-create empty child fields for nested struct types even when
they carry no scalar data.

### 3.4 Ingest and filtering (`analysis.py: process_log_file`, `capture.py`)

`process_log_file` walks the file and keeps the control-record bookkeeping;
everything per data record is `capture.RecordCapture.add`, which the index's
replay (§3.7) calls too. The single pass over records does five things in order:

1. **Control records** maintain the `entries` id→`StartRecordData` map.
2. **DriverStation tracking** — `/DriverStation/Enabled`, `/Autonomous`,
   `/FMSAttached` update three "most recent value" variables. These are *always*
   updated, even for filtered-out records. From 2027, AdvantageKit logs the
   robot's mode as the `/DriverStation/RobotMode` string instead of the
   `/Autonomous` boolean, so the mode variable is auto, teleop or utility; utility
   mode (tuning, and trying out autos) is a mode of its own.
3. **Schema capture** — an entry named `/.schema/struct:<Type>` is fed to the
   struct decoder as `<Type>`. Other schemas under `/.schema/` (protobuf's
   `/.schema/proto:<Type>`) are not; their data entries are kept as raw.
4. **Selection** — a record is kept if its name matches a *mandatory* entry, or
   matches a *target* entry **and** `should_capture_record()` passes.
5. **Type dispatch** — the entry's type string routes to the matching `Log.put_*`.

**Filtering is a capture-time gate, not a post-hoc query.** Records outside the
requested robot state never enter the `Log` at all, so downstream analysis sees a
log with holes in it rather than a filtered view. The filters are also
*permissive on unknown state*: each check is `if filter_on and state is not None
and state_is_wrong: reject`. Before the first DriverStation record appears, the
state is `None` and everything is captured.

`mandatory_entries` (the three DriverStation keys) is a subset of
`target_entry_names`, and is checked first — so DS state is captured unfiltered
while everything else is gated.

**Entry-name matching is substring, and reversed from the obvious direction:**
`any(entry.name in name for name in target_entry_names)`. The *logged* name must
be a substring of a *configured* name. This is deliberate: the config names a
struct leaf like `.../translation/y`, but the record actually present in the log
is the parent struct `.../difference (reef frame)`. The substring test captures
the parent so struct flattening can synthesize the requested leaf. The cost is
that any logged entry whose name happens to be a prefix/substring of a configured
name is also captured.

Target entries are derived automatically from the analysis configs (commit
`66db43b` removed an explicit `entryNames` key), so the config never has to list
what to capture.

**Entry names are matched as segment-scoped glob patterns**
([entry_patterns.py](../entry_patterns.py)): `*` matches within one `/`-delimited
segment, `**` spans segments, and a name with no wildcard is a literal matching
only itself. Capture uses `EntryPattern.could_contain()`, which is true for a full
match *or any ancestor of one* — that is what keeps a struct parent captured for a
leaf pattern, now as an explicit rule rather than a side effect of substring
matching. Analyses resolve their patterns against real field names after
flattening, fanning out into one analysis per matched entry, paired across roles
by what the wildcards matched.

### 3.5 Analysis semantics

**Time analysis** (`analyze_file_records`) — for each occurrence of `startValue`
on `startEntry`, find the window extending to the *next* occurrence of
`startValue`, then take the **first** `endValue` on `endEntry` inside that window.
The difference is one cycle. A start with no matching end inside its window
contributes nothing. Reported timestamps are **start** timestamps.

**Value analysis** (`analyze_value_records`) — walk `triggerEntry`; each time it
equals `triggerValue`, take the **last** value of `entry` in the window since the
previous trigger. This is "the value as of the trigger", accounting for the two
fields being logged at different rates. Reported timestamps are **trigger**
timestamps.

Both dispatch on `LoggableType` and support only STRING / BOOLEAN / NUMBER; array
and raw fields are skipped with a message. Comparison against the config's value
is plain Python `==`, so JSON `false` matches a logged boolean and JSON strings
match logged enum names directly.

`get_range(start, end)` is half-open at the low end: `start < ts <= end`.

### 3.5b Checks

A third analysis kind, configured under `"checks"`. Where the time and value
analyses report what happened, a check states what *normal* looks like and
reports the deviation — including what did not happen at all (an entry that never
appeared, a signal that never reached a state). `compute_checks()` returns a
`CheckReport` of `CheckFinding`s; `merge_check_findings()` combines them across
files; `format_check_findings()` renders them. Same compute/format split as §3.6.

Findings collapse on `(rule, entry, detail)` with a count and first timestamp, so
a recurring alert is one line rather than hundreds. `EnabledGate` answers whether
the robot was enabled at a timestamp, backing the `"while": "enabled"` gate.

`expectEntries` declares the set a wildcard rule expects, so an entry that never
appeared is still reported — a pattern alone can only expand over entries that
exist. `EntryPattern.substitute()` rebuilds the concrete name for one that is
missing, which is why the finding can name `/RealOutputs/Vision/BCL/sending frames`
rather than the pattern. `excludeEntry` trims a broad pattern away from subtrees
whose paths are ephemeral.

### 3.6 Reporting

Computation and rendering are separate layers:

```
compute_analysis(results, calculations, unit)  -> AnalysisResult
compute_per_file_counts(results, calculations) -> PerFileCounts
        │  dataclasses: every figure plus the (file, timestamp) locations it
        │  came from; no formatting decisions, no output
        ▼
format_analysis(...) / format_per_file_counts(...) -> List[str]
        ▼
print_results_and_calculations(...) / print_per_file_counts(...)
```

`AnalysisResult` and `PerFileCounts` are plain dataclasses, so
`dataclasses.asdict()` serializes them directly — that is the attachment point for
the HTML and JSON emitters in [ROADMAP.md §8](ROADMAP.md#8-sequence).

One computation serves both the per-file case (a one-element `results` list) and
the aggregate case (one element per file); `is_aggregate` drives the wording and
whether `in <file>` is appended to locations. Calculations are a flat if/elif
chain over `calc_type` in `compute_calculation`: `average`, `min`, `max`, `count`,
`abs_average`, `abs_min`, `abs_max`, `outlier_2std`, `abs_outlier_2std`.

Locating *where* an extreme value occurred is done by **value equality search** —
`if result in file_data: idx = file_data.index(result)`. It reports the first
positional match, so duplicate values are attributed to the earliest occurrence,
and the loop does not break, so a value present in several files prints several
locations.

Non-numeric captured values are silently dropped from `numeric_values` before
calculations, which means string-valued analyses print "No numeric values found".

**The HTML report leads with an error band.** Below the verdict tiles and above
the informational notices, `_alert_html` restates every `error`-severity
aggregate finding. The per-check list is ordered by severity but flat, so on a
season's config a pose estimator that teleported off the field reads the same as
a motor two degrees over its warning threshold, eighteen rows down.

Findings are grouped by rule because they are not evenly distributed: a
folder-wide run over the nine 2026 match logs raises 65 errors, 41 of them from
`Alert reported as error` and 14 from `Device disconnected while enabled`.
Listed flat that is the same page again without the timestamps; grouped it is
nine lines. A rule that fired once shows its detail, one that fired repeatedly
shows only how often, since the details differ and no single one represents the
group. Entries and timestamps stay in the section below. Warnings are
deliberately excluded — a band that holds everything ranks nothing.

**Season-specific constants belong in the config as data.** `checks2026.json`
carries a `field` block (`length`, `width`, `margin`, `season`, `source`) and
the four pose-bounds thresholds are derived from it rather than written out
four times. The field changes between seasons by more than the margin allows,
and getting it wrong does not just loosen a bound — it silently rescales the
healthy baseline every other threshold is chosen against. The number is stated
once, cited to the game manual, and a test pins the derivation. See [ROADMAP.md §13b](ROADMAP.md#13b-pose-estimator-divergence-shipped).

### 3.7 The index (`log_index.py`)

`log_index.py build` extracts each log once into SQLite. `analysis.py --index`
then rebuilds each `Log` from it instead of reading the `.wpilog`, when it can do
so exactly. The output is identical, and the goldens are run through the index
to prove it.

**What a file contributes.** One pass (`_scan`) records:
- the *state tier* in full (`boolean`, `int`, `int64`, `string`, their arrays,
  `json`, `msgpack`, schemas);
- a manifest row for every entry, stored or not:
  - count and time range;
  - `fields`: the names the entry produces once decoded. A struct's leaves come
    from decoding one sample of each record length.
  - `spans`: for each DriverStation state the entry was seen in, its last
    timestamp.
- for every numeric scalar, an `entry_stats` row per robot mode (disabled,
  auto, teleop): seconds held, min, max, time-weighted mean and RMS. AdvantageKit
  writes a value only when it changes, so each value is credited for as long as
  it held: until the entry's next sample, a mode change, or the end of the log.
  A mode change credits every held value to the old mode before switching;
  there are a handful per log, so that loop over held values is cheap.
- per file, seconds in each mode.

The statistics run on a clock that a single record can move forward by at most
60 s (`MAX_CLOCK_STEP_US`). Three of the 278 logs in the 2026 season carry one
record stamped far ahead; the worst, 179,995,251 s in a 423 s log. At face value that
ends the log there and credits every held value with the time. Legitimate gaps
between records reach about 23 s, at boot. The number of records held back is
`files.timestamp_faults`. Raw timestamps stay in `entries`, `spans` and `samples`,
because a full read of the `.wpilog` does see the wild timestamp, and a replay
has to match it.

`--config` adds a second pass (`_extend`) that stores the numeric-tier entries a
config reads. Samples keep their position in the file (`seq`). Their raw bytes are
dropped where the decoded value rebuilds them exactly (booleans, integers,
strings).

**Replay.** `load_log` computes the entries whose `fields` the config's patterns
match, plus the DriverStation and schema entries. It feeds their samples, in `seq`
order, through the same `RecordCapture` that reads a file. Two things a full read
gets for free have to be supplied:

- **Where the read ends.** `Log.get_last_timestamp()` is the latest timestamp of
  any captured field. Checks end their windows there and measure an open spell to
  it. A broad pattern such as `/**/*Connected*` captures every entry in a full
  read (`could_contain` is true of any ancestor), but the replay loads only those
  that produce a matching field. So `load_log` sets `Log.captured_until` from the
  `spans`. For each captured entry it takes the last timestamp over the
  DriverStation states the config's filters admit. That is exact for any filter
  combination without storing a single extra sample.
- **What a read prints.** Ingest anomalies (duplicate entry ids, invalid control
  records) are printed by `process_log_file`. Extraction records them as `notes`
  and the replay prints them.

**Auto-extend.** `analysis.py --index` goes through `IndexedRun`. After a log is
read from its file, it calls `LogIndex.add` with the config's entry names, which
indexes a new log or stores the entries that were missing. The index therefore
grows from the questions actually asked, and `build --config` is only a way to
pay that cost ahead of time. The write happens after the analysis has its `Log`,
as a separate pass. Building the index rows during the same read would save that
pass, but it would merge the capture path with extraction, which this design
keeps apart so that a replay can be checked against a read. `--index-read-only`
turns it off. A write error stops the extending but not the serving.

**When it declines.** In each case `analysis.py` reads the `.wpilog` and says why
on stderr:
- the file is not indexed;
- an entry the config reads was not stored;
- the file declares one name with two types. A full read keeps whichever type
  arrives first and drops the rest, which a partial replay cannot reproduce.

Identity is the file's sha256, so a renamed or re-copied log is recognised. A
`paths` table keyed by path, size and mtime avoids re-hashing on every lookup.

### 3.8 Questions over the index (`season.py`, `config_lint.py`)

Both read the index and never a `.wpilog` directly.

**`config_lint.py`** reads only the manifest (`log_index.Manifest`): every field
each log produces, with its entry's type, record count and the DriverStation
states its entry was recorded in (the `spans` keys). That is enough to find the
three silent failures of ROADMAP §12.1 without loading a sample:
- a pattern that matches no field;
- a value whose type can never equal the entry's;
- an entry whose recorded states all fail the config's filters, judged with the
  same `passes_filter` the capture uses.

The last needs care with AdvantageKit's write-on-change. An entry written once
per log, while disabled, held its boot value all match; that is a note, not an
error. Struct leaves have no type in the manifest, so type checks skip them.
`analysis.py --index` runs the same lint before a run, but only when every log
is indexed: judged against some of them, an entry that exists only in the others
would look missing.

**`season.py`** answers through `LogIndex.load_log`, with a config that names one
entry pattern and no filters. So a question gets struct decoding, the entry
patterns and auto-extend from the same code the analyzer uses. The mode timeline
comes from the replayed DriverStation entries. Two paths:
- **Statistics.** `mean`, `rms`, `max`, `min` and `integral` of a pattern that
  matches only numeric scalar entries come from `entry_stats`, combining the
  modes the gate admits. No samples are read or stored. The choice is made once
  per question, not per log, so one answer never mixes the two paths.
- **Samples.** Everything else replays the field's samples. Weighted measures
  hold each value until the next record, clipped to the gate's windows, the same
  convention the statistics use. Tests check that the two paths agree.

**`questions.py`** parses each question's `ask` with `season.build_parser`, so
a question is exactly a command someone has run, and answers through
`season.run`. Its `check` judges recent logs with the manifest first (does an
entry match; did a numeric one ever change), then answers the question over
those logs to see whether it gives a value. "Never changed" is judged only for
numbers and struct fields: AdvantageKit's write-on-change makes one record per
log normal for a boolean that never fired, but for a number it usually means
nothing sets it, which is how the 2026 power distribution totals and drivetrain
speed failed.

**Per match.** A match is the pair (event, match code), so a robot restart's two
logs combine into one match: additive measures add, `max`/`min` take the
extreme, and `mean`/`rms` combine by the seconds behind them. A log without an
event code takes the most common code in its folder, the only place an event
name survives for those logs. The end of a log is held back to the statistics
clock's end (`files.last_us`), so a corrupt far-future timestamp cannot stretch
the last window.

## 4. Config Model

```
{
  "enabled": bool,            # gate on DriverStation enabled
  "fmsAttached": bool,        # gate on FMS attached
  "robotMode": "auto"|"teleop"|"both",
  "timeAnalysis":  [ {startEntry, startValue, endEntry, endValue, calculations[]} ],
  "valueAnalysis": [ {entry, entryUnit, triggerEntry, triggerValue, calculations[]} ]
}
```

Each `calculations` entry is `{"type": <calc>, "name": <display label>}`. Analyses
are identified positionally by list index (`analysis_idx`) throughout the pipeline
— the index is the join key between per-file results and the aggregate maps.

Validation is by truthiness: `if not all([entry, trigger_entry, calculations])`.
Consequence — a legitimate `startValue` of `0`, `false`, or `""` is fine (it isn't
checked), but `valueAnalysis` additionally requires `trigger_value is not None`,
and a `triggerValue` of `false` passes while `null` would skip the analysis.

## 5. Control Flow of `main()`

```
parse argv → load config → derive target_entry_names from analyses
  → list *.wpilog in folder (non-recursive), sorted
  → for each file:
        process_log_file()             # ingest + filter → Log
        analyze_file_records()         # → aggregated_time_analysis_results[idx]
        analyze_value_records()        # → aggregated_value_analysis_results[idx]
        print per-file time section
        print per-file value section
  → print aggregated time section
  → print aggregated value section
  → VERBOSE: captured-records summary
```

Every `Log` is retained in `all_logs` for the whole run — memory is O(all files),
not O(one file), though only the VERBOSE summary uses the retained list.

## 6. Cross-Cutting Characteristics

- **A log file is not a match.** Its name may omit the event or match number, one
  match can span two logs after a robot reboot, and a non-match log is
  timestamp-only. `(event, match)` is therefore not an identity; only the
  timestamp prefix is dependable, which is what ordering uses. See
  [ROADMAP.md §5](ROADMAP.md#5-deployment-local-only).
- **`--matches-only`** drops logs the robot recorded outside a match, detected by
  `/DriverStation/FMSAttached` rather than by name or by how long it was enabled
  (a pit session can be enabled longer than a match). Reading stops at the first
  attached record, so a match costs almost nothing; the *negative* costs a full
  read, which is why the verdict is cached — see §7.
- **`--latest`** narrows the folder to the most recent **finished** match, ordered
  by the timestamp in the log's name rather than its mtime (which `scp` resets to
  copy time). A powered robot is always logging, so the newest file may still be
  growing; `--settle-seconds` watches for that and falls back to the next-newest,
  naming the skipped log rather than guessing whether it is a match.
  Paired with the HTML meta refresh, a page left open tracks the newest completed
  match on its own.
- **Three output formats from one computation.** Terminal text by default;
  `--html` writes a self-contained page for the pit screen and `--json` the whole
  run for scripting and archiving ([report_output.py](../report_output.py)).
  There is still no exit code signalling analysis outcomes, and no plotting.
- **Config-driven, not scriptable.** All extension happens through JSON; there is
  no plugin point for a new calculation short of adding a branch to the if/elif
  chain in `print_results_and_calculations`.
- **`--verbose`** replaced the old module-level `VERBOSE` constant when
  `analysis.py` moved to argparse.
- **Golden-output integration tests, no CI, no packaging.** [tests/](../tests/)
  runs `analysis.py` end-to-end over real logs and diffs full stdout against
  recorded expectations; see [tests/README.md](../tests/README.md). There are no
  unit tests, no `requirements.txt`, `pyproject.toml`, or `.github/`, and
  `msgpack` must still be installed manually.
- **Error handling is print-and-continue.** Invalid log files, missing fields, and
  unsupported types produce a message and skip; only bad argv and an unreadable
  config exit non-zero.
- **Naming is inconsistent** across the boundary between vendored and original
  code: `datalog.py`/`StructDecoder` use `camelCase`/`PascalCase` (upstream
  convention), `Log.py` and `analysis.py` use `snake_case`. Module filenames are
  likewise mixed (`Log.py`, `StructDecoder.py` vs `analysis.py`, `datalog.py`).

## 7. Performance Profile

**Run time is dominated by the ingest scan, not by the analysis.** Both sample
logs together hold ~4.36M records, of which the shipped config captures ~15K
values. Everything downstream of capture is therefore negligible; cost is
proportional to *records read*, not records kept.

Measured on the two 2025 sample logs with `config2025.json` (`cProfile`, same machine):

| | before | after |
|---|---|---|
| Wall clock | 21.2 s | **7.0 s** |
| Function calls | 118.3 M | **26.7 M** |
| Test suite | 84.2 s | **28.5 s** |

Four fixes, all verified output-identical by [tests/](../tests/):

1. **Per-record entry selection was re-derived 4.36M times.** The capture test
   `any(entry.name in name for name in target_entry_names)` ran for every data
   record — 52.3M generator steps, ~6.9 s. It depends only on `entry.name`, which
   is fixed when the entry is declared, so it is now computed once per entry at
   its start record and looked up from `entry_flags`. The `.schema` substring test
   moved with it.
2. **Four control-record predicates per data record.** `isStart` / `isFinish` /
   `isSetMetadata` / `isControl` each re-tested `entry == 0`. The loop now
   branches once on `record.entry == 0`, so the overwhelmingly common data path
   costs one comparison.
3. **`DataLogIterator.__next__` decoded headers a byte at a time.** `_readVarInt`
   was a Python shift-and-or loop called 13.1M times; header fields are now read
   with `int.from_bytes`, and the buffer length is cached instead of re-measured
   three times per record. This is a local deviation from the upstream WPILib
   example, noted in that file's header.
4. **The timestamp division ran for every record**, though only captured records
   use it; it moved inside the capture branch.

`LogField._insert_value` and `get_range` were also genuinely quadratic —
`_insert_value` scanned the timestamp list from the front, which for in-order
records runs its full length every time. Both now use `bisect` (with an append
fast path for the in-order case). This is a **latent** fix, not a current one:
profiling showed `_insert_value` at 0.197 s and `get_range` at 0.002 s, because
filtering keeps per-field lists small. It matters as soon as a config captures
broadly — measured in isolation, in-order ingest of 32K records into one field
went from 14.9 s to 0.016 s. `Log.get_last_timestamp` likewise no longer merges
and sorts every timestamp in the log on each call.

What remains is close to the floor for pure Python: ~5.0 s in `__next__` and
~2.3 s in the `process_log_file` body, both simply the cost of walking 4.36M
records. Further gains would need to avoid decoding records that cannot match —
the entry id is known before the payload is touched — or move the scan out of
Python.

Records are mmapped whole-file, and every captured value is retained in Python
lists, so peak memory scales with total captured records across all files.

### 7.1 Match classification, and why it is cached

`--matches-only` and the pit monitor both have to answer "is this log a match?".
The answer is asymmetric, measured on the ten 2026 fixtures:

| | files | verdict | time |
|---|---|---|---|
| Match logs | 9 | `True` | 0.00–0.11 s |
| Pit session, 56 MB | 1 | `False` | 3.47 s |

A match is cheap because the scan stops at the first FMS-attached record. Proving
the negative has no early exit — it is a full pass at ~16 MB/s.

This surfaced as the pit monitor printing nothing for minutes on the driver
station laptop. `--sync-newest 10` had fetched the ten newest logs, which during
a week of practice were all pit sessions totalling ~1.1 GB, so target selection
read every one of them before reaching a match: ~70 s on a development machine
and several minutes on the laptop. Two things made it worse than slow:

- the cache was an in-memory dict, so **every process start paid it again** — and
  the monitor spawns `analysis.py`, which paid it a second time in the same cycle;
- `Monitor.cycle()` collected its messages and `main()` printed them only after
  the cycle returned, so sync's "no new files" appeared *after* the scan it
  preceded. The terminal looked hung.

The fix is `load_match_cache` / `save_match_cache`: a `.match-cache.json` sidecar
in the log folder mapping name → `(size, verdict)`, shared by both tools and
written atomically. The size is what makes a remembered verdict safe — it is the
only way a name can come to mean a different file. Classification then costs
4.01 s cold and under a millisecond warm on the 2026 fixtures, and warm is every
run after the first, including after a restart between matches.

The cold pass is still paid once, so it is now narrated: each full read announces
itself before it starts, and `Monitor` reports messages as they happen rather
than at the end of the cycle.

## 8. Known Defects Found During Review

These are live bugs in the current code, listed because they shape what any new
feature will run into.

1. ~~**`Log.put_boolean_array` / `put_number_array` / `put_string_array` do not
   exist.**~~ **Fixed.** `LogField` defined them; `Log` did not, so every
   `boolean[]` / `int64[]` / `float[]` / `double[]` / `string[]` entry raised
   `AttributeError` on capture, as did `_put_unknown_struct` on homogeneous
   JSON/msgpack arrays. All three now exist on `Log`; `put_number_array` coerces
   `array.array` to a plain list so values compare equal to a JSON list in a config.
2. ~~**`LogField.get_boolean_array` / `get_number_array` / `get_string_array` do
   not exist either.**~~ **Fixed.** All three now mirror the scalar getters, so
   `Log.get_*_array` works. Both analyzers route type dispatch through one
   `get_field_values()` helper ([analysis.py:144](../analysis.py#L144)) that covers
   the three scalar and three array types; adding a type is a one-line change in
   one place rather than four if/elif chains.
3. ~~**Copy-paste leak in the aggregated value analysis.**~~ **Fixed.** The
   aggregated value block used `all_results_by_file`, `cycle_counts`,
   `min_cycles_per_file` and `max_cycles_per_file` — variables belonging to the
   *time* analysis loop — reporting the wrong filenames, and raising
   `UnboundLocalError` when a `count` calculation was requested on a value
   analysis with no prior time analysis. Both aggregate blocks now delegate to `print_per_file_counts()`
   ([analysis.py:144](../analysis.py#L144)), which derives counts and filenames
   from the results list it is handed.
4. ~~**`.schema` handling assumes `struct:`.**~~ **Fixed.** Any entry whose name
   contained `.schema` was handed to the struct decoder as
   `entry.name.split("struct:")[1]`, which raised `IndexError` on a protobuf
   descriptor under `/.schema/` and failed the whole log. Only
   `/.schema/struct:` entries are decoded now ([capture.py](../capture.py)).
5. **`LogField.clear_before_time` references `self.striping_reference`**, which is
   never initialized — `AttributeError` if called. Unused today.
6. **The `continue` inside the type dispatch of `analyze_file_records` /
   `analyze_value_records`** (unsupported end/value field type) continues the
   *inner* per-timestamp loop, not the analysis loop, after already overwriting the
   result slot with an empty tuple — so it re-prints the skip message once per
   matching start event.
7. ~~**Blank file name when an analysis was skipped.**~~ **Fixed.** A skipped
   analysis (missing fields, unsupported type) stored `("", [], [])`, so
   `print_per_file_counts` reported `Minimum matched values in any file: 0 in `
   with an empty name. All ten placeholders now carry the real log file name,
   which is known at every one of those points.
8. ~~`README.md` documents "Python 3.6+" and lists `datetime` among used
   modules.~~ **Fixed** — README now requires Python 3.9+, and the example output
   in it was realigned with what the code actually prints.

## 9. Extension Points

Where new features naturally attach:

| Want to add | Touch |
|---|---|
| A new calculation type | if/elif chain in `compute_calculation`, a branch in `format_calculation`, plus README table |
| A new analysis kind | new `analyze_*_records()` + config key + per-file and aggregate print blocks in `main()` |
| A new check expectation | `check_sample_findings()` in [analysis.py](../analysis.py), plus the table in [ROADMAP.md §8](ROADMAP.md#8-sequence) |
| Wildcards in entry names | Selection test in `process_log_file` and entry lookup in both analyzers; see [ROADMAP.md §6](ROADMAP.md#6-entry-patterns-wildcards). Keep the per-entry `entry_flags` memoization or §7's gains are lost |
| Machine-readable output | Consume `AnalysisResult` / `PerFileCounts` from `compute_*`; `asdict()` gives JSON directly |
| Anything that changes printed output | Re-record goldens with `UPDATE_GOLDEN=1` and review `git diff tests/golden/` — that diff is the review artifact |
| Support for array/raw fields | fix defects 1–2 first, then extend the `LoggableType` dispatch in both analyzers |
| Faster ingest on large logs | Already optimized; see §7. The remaining cost is `DataLogIterator.__next__` walking every record |
| CLI flags (verbose, output format) | replace `VERBOSE` constant and manual `sys.argv` handling with `argparse` |
