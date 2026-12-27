# log-analyzer

A Python tool for analyzing WPILib DataLog (`.wpilog`) files from an FRC robot.

From 2027, AdvantageKit compresses its logs with XZ by default (`.wpilogxz`). Every
tool here reads both kinds, and a log cut off mid-write - copied while the robot was
still writing it, or left unfinished when the robot lost power - is read as far as
it goes. A compressed log is decompressed into memory, which makes reading it about
30% slower than reading a plain one; a 2025 match log is about 55 MB decompressed.

It is used two ways:

- **After a practice session**, pointed at a folder of logs, to compute statistics
  across every file at once — cycle times, extremes, outliers. This is the
  original purpose and the reason the folder-wide aggregate exists.
- **In the pit between matches**, to fetch the newest log off the robot, run a
  set of automated checks over it, and rewrite an HTML page on a second screen —
  with nothing typed between matches.

## The tools

| Tool | What it does |
|------|--------------|
| `analysis.py` | Reads logs and produces analyses, checks and reports. Everything else composes this. |
| `log_index.py` | Extracts each log once into a SQLite index, so analyses across a season stop re-reading every file. |
| `season.py` | Asks the index questions: finds when something happened, and measures things per match across a season. |
| `config_lint.py` | Checks a config against the logs it will run on, before a run that would otherwise silently match nothing. |
| `questions.py` | Keeps the team's questions with the `season.py` command for each, checks early in a season that the logs can answer them, and answers them all. |
| `sync_logs.py` | Copies new logs off the robot's SystemCore over SSH. Standalone; needs no config. |
| `pit_monitor.py` | Loops: sync, pick the newest finished match, re-run the analysis, rewrite the report. |

## Quick start

```bash
pip install msgpack

# Practice review: every log in a folder
python analysis.py ./tests/fixtures/2025/logs config2025.json

# A season library: the first run stores what it reads, later runs take seconds
python analysis.py ./logs checks2026.json --index

# Questions about the season, per match
python season.py ./logs measure increase '/RealOutputs/Vision/BR/UpdatePoseCount'
python season.py ./logs find '/RealOutputs/Alerts/errors' --contains canivore

# Check a config before running it
python config_lint.py config2026.json ./logs

# Pit checks on the newest match, as an HTML page
python analysis.py ./logs checks2027.json --matches-only --latest --html report.html

# Hands off: fetch from the robot and keep the page current
python pit_monitor.py ./logs checks2027.json --html report.html --sync-from 10.30.61.2
```

## analysis.py

```bash
python analysis.py <log_folder> <config_json_file> [options]
```

| Option | Description |
|--------|-------------|
| `--html PATH` | Also write a self-contained HTML report |
| `--json PATH` | Also write the whole run as JSON |
| `--refresh SECONDS` | HTML auto-refresh interval; `0` disables (default 30) |
| `--matches-only` | Skip logs recorded outside a match (pit sessions), which otherwise dilute every per-file average |
| `--latest` | Analyze only the most recent finished log, so a page left open always shows the newest match |
| `--settle-seconds SECONDS` | With `--latest`, the gap over which the chosen log must not grow; `0` skips the check (default 1) |
| `--index [PATH]` | Read each log from the index where it holds everything the config needs; otherwise read the `.wpilog` and add what was missing, so the next run is served. Output is identical (default index: `.log-index.sqlite` in the log folder, created if absent). See [The log index](#the-log-index) |
| `--index-read-only` | With `--index`, never add to the index |
| `--verbose` | Include captured values and a record summary |

### Choosing which logs to analyze

A powered robot logs continuously, so a synced folder holds pit sessions
alongside matches, and the newest file is usually still being written.

- **`--matches-only`** keeps only logs in which the robot was ever FMS-attached.
  Nothing in the file name reliably says which is which — the event name and
  match number can be missing — and neither does whether the robot was enabled or
  for how long, since a pit session can be enabled longer than a match.
  `/DriverStation/FMSAttached` is the dependable signal.

  Classifying a *match* stops at the first attached record and is nearly free.
  Proving a log is *not* a match requires a full read, so the verdict is cached in
  a `.match-cache.json` sidecar in the log folder, keyed by name and size, and
  shared with `pit_monitor.py`. Delete the file to force reclassification.

- **`--latest`** narrows to the most recent *finished* log, ordered by the
  timestamp in the file name rather than its mtime, which `scp` resets to copy
  time. A log still growing is skipped and named in the report, so you can see
  whether the robot is logging a match or just sitting in the pit.

## Configuration

One JSON file holds filtering, analyses and checks. Every section is optional.

```json
{
    "enabled": true,
    "fmsAttached": true,
    "robotMode": "teleop",
    "timeAnalysis": [...],
    "valueAnalysis": [...],
    "checks": [...]
}
```

The repository ships four examples: `config2025.json` and `config2026.json`
(analyses, for practice review), and `checks2026.json` and `checks2027.json`
(checks, for the pit). `checks2027.json` has the checks for what 3061-lib logs on
every robot: alerts, cameras, disconnected devices, CANivores, each Phoenix
device's report of its own CAN communication, drive and steer motor temperatures,
vision and the pose. The 2027 robot's mechanisms get their checks once they are
built.

### Checking a config

A config that names an entry wrongly does not fail. The run completes, matches
nothing and reports nothing. `config_lint.py` checks a config against the logs it
will run on, from the index's list of entries, in a few seconds:

```bash
python config_lint.py config2026.json ./logs
```

It reports:

- **errors**, which guarantee that an analysis or check silently does nothing:
  - an entry or pattern that matches no entry in any log, with the nearest real
    names;
  - a value that can never equal the entry's value, such as `"12"` against a
    double;
  - a threshold, sibling comparison or calculation pointed at text;
  - an entry recorded only in robot modes the config's filters drop, such as an
    auto-only entry under `"robotMode": "teleop"`.
- **warnings**, for settings the tool doesn't read (usually a typo, such as
  `startValeu`) and for unknown calculations, gates, statistics or severities.
- **notes**, for an entry present in only some logs, which is often a rename
  partway through a season, and for one that never changed.

It exits with status 1 if there are errors. Logs not yet in the index are indexed
first, once. `analysis.py --index` runs the same check before each run once
every log is indexed, and prints any errors and warnings on stderr.

### Filtering options

These apply to `timeAnalysis` and `valueAnalysis`. Checks do their own gating with
`while` — see below.

| Property | Type | Values | Description |
|----------|------|--------|-------------|
| `enabled` | boolean | `true`/`false` | Only capture records when the robot is enabled |
| `fmsAttached` | boolean | `true`/`false` | Only capture records when FMS is attached |
| `robotMode` | string | `"auto"`, `"teleop"`, `"utility"`, `"both"` | Filter by robot mode; `"both"` doesn't filter |

The robot's mode comes from `/DriverStation/Autonomous` in logs before 2027, and from
AdvantageKit's `/DriverStation/RobotMode` from 2027. Utility mode, which replaced
test mode in 2027, is a mode of its own: it runs tuning routines and tries out
autos, so it is neither teleop nor auto. (Before 2027, a log can't tell test mode
from teleop.)

### Entry names and wildcards

Any configured entry name may be a pattern. Entry names are `/`-delimited paths
and `/` is a hard boundary:

| Pattern | Matches |
|---------|---------|
| `*` | within a single segment |
| `**` | zero or more whole segments |
| `?` | one character within a segment |
| `[abc]` | a character class within a segment |

So `/RealOutputs/Vision/*/sending frames` means "each camera" rather than
"anything below Vision". A name containing none of `* ? [` is a literal.

One rule fans out to every matching entry, each producing its own finding. Structs
are flattened into child entries, so a `Pose2d` logged at
`/RealOutputs/Drivetrain/Pose` is also addressable as
`/RealOutputs/Drivetrain/Pose/translation/x`. Array entries gain a synthetic
`/length` child.

### Time analysis

Calculates the duration between a start event and an end event, once per cycle.

```json
"timeAnalysis": [{
    "startEntry": "/RealOutputs/Manipulator/State",
    "startValue": "WAITING_FOR_CORAL",
    "endEntry": "/RealOutputs/LEDS/state",
    "endValue": "SCORING",
    "calculations": [
        {"type": "average", "name": "Average Cycle Time"},
        {"type": "max", "name": "Max Cycle Time"},
        {"type": "min", "name": "Min Cycle Time"},
        {"type": "count", "name": "Cycle Count"},
        {"type": "outlier_2std", "name": "Outliers (2 std dev)"}
    ]
}]
```

| Property | Type | Description |
|----------|------|-------------|
| `startEntry` | string | Entry that marks the start of a cycle |
| `startValue` | any | Value that triggers the start timestamp |
| `endEntry` | string | Entry that marks the end of a cycle |
| `endValue` | any | Value that triggers the end timestamp |
| `calculations` | array | Calculations to perform on the time differences |

### Value analysis

Captures values from one entry when a trigger condition is met on another.

```json
"valueAnalysis": [{
    "entry": "/RealOutputs/DriveToReef/difference (reef frame)/translation/y",
    "entryUnit": "m",
    "triggerEntry": "/Manipulator/IsIndexerIRBlocked",
    "triggerValue": false,
    "calculations": [
        {"type": "average", "name": "Average Y Diff at Reef"},
        {"type": "abs_max", "name": "Max Y Diff at Reef (abs)"},
        {"type": "abs_outlier_2std", "name": "Outliers (2 std dev; abs)"}
    ]
}]
```

| Property | Type | Description |
|----------|------|-------------|
| `entry` | string | Entry to capture values from |
| `entryUnit` | string | Unit to display for values (optional) |
| `triggerEntry` | string | Entry to monitor for the trigger condition |
| `triggerValue` | any | Value that triggers capture |
| `calculations` | array | Calculations to perform on the captured values |

### Calculation types

| Type | Description | Applies to |
|------|-------------|------------|
| `average` | Arithmetic mean | Time differences, numeric values |
| `min` | Minimum | Time differences, numeric values |
| `max` | Maximum | Time differences, numeric values |
| `count` | Count of items | Time differences, numeric values |
| `abs_average` | Mean of absolute values | Numeric values |
| `abs_min` | Minimum of absolute values | Numeric values |
| `abs_max` | Maximum of absolute values | Numeric values |
| `outlier_2std` | Values more than 2 standard deviations from the mean | Time differences, numeric values |
| `abs_outlier_2std` | As above, on absolute values | Numeric values |

## Checks

A check states what the log should show and reports where it did not. This is the
section that automates the post-match inspection that used to be done by hand in
AdvantageScope.

```json
"checks": [
    {
        "name": "Alert reported as error",
        "entry": "/RealOutputs/Alerts/errors",
        "expect": "empty",
        "severity": "error"
    },
    {
        "name": "Drive motor over temperature",
        "entry": "/Drivetrain/*/DriveTemp",
        "expect": {"above": 70},
        "clearBelow": 65,
        "minDuration": 5.0,
        "unit": "C",
        "while": "afterFirstEnable",
        "severity": "warning"
    }
]
```

### Rule properties

| Property | Description |
|----------|-------------|
| `name` | Rule name, as it appears in findings |
| `entry` | Entry name or pattern to check |
| `excludeEntry` | Pattern, or list of patterns, whose matches are removed from `entry`'s matches |
| `excludeMessage` | Message pattern, or list, dropped before reporting. For `expect: "empty"` streams such as `Alerts`, to suppress messages a more precise rule already covers |
| `expect` | What the entry should show — see below |
| `expectEntries` | Names that `entry`'s wildcard **must** expand to; a missing one is a finding of its own |
| `while` | Gate: `enabled`, `disabled`, `afterFirstEnable`; omit for the whole log |
| `severity` | `error`, `warning` or `info` |
| `unit` | Unit to display in findings |
| `clearBelow` / `clearAbove` | Hysteresis: the value an excursion must return past to end |
| `minDuration` | Seconds an excursion must last before it is reported |
| `compare` | `siblings` — compare matched entries against each other |
| `statistic` | For `compare`: `peak`, `rise`, `mean` or `min` |
| `deviation` | For `compare`: `{"aboveSiblingsBy": n}` or `{"belowSiblingsBy": n}` |
| `minimumSiblings` | For `compare`: fewest matches needed before comparing (default 3) |

### `expect` forms

| Form | Meaning |
|------|---------|
| `"empty"` | The entry must be empty. For an array, **each element becomes its own finding** — this is how AdvantageKit's `Alerts` streams are read. Pair with `excludeMessage` to drop messages another rule measures better. |
| `"present"` | The entry must merely exist in the log |
| `{"always": v}` | Every sample must equal `v` |
| `{"never": v}` | No sample may equal `v` |
| `{"alwaysOneOf": [...]}` | Every sample must be one of these. Use when a status string has a legitimate "not yet reported" state as well as a good one. |
| `{"alwaysStartsWith": "s"}` | Every sample must be a string starting with `s`. Use for a name that follows a convention, such as an `event-` Git branch. |
| `{"atLeastOnce": v}` | At least one sample must equal `v`; otherwise one finding |
| `{"above": n}` | Report excursions above `n`, with `clearBelow` and `minDuration` |
| `{"below": n}` | Report excursions below `n`, with `clearAbove` and `minDuration` |
| `{"minIncrease": n}` | A monotonic counter must advance by at least `n` across the gate window |

### Suppressing duplicate alerts

The `Alerts` stream is a catch-all, so every precise rule added for something it
also mentions reports one fact twice. `excludeMessage` drops the generic copy:

```json
{
    "name": "Alert reported as error",
    "entry": "/RealOutputs/Alerts/errors",
    "expect": "empty",
    "excludeMessage": [
        "camera * connected to NT but not publishing frames",
        "camera * disconnected from NT"
    ],
    "while": "afterFirstEnable",
    "severity": "error"
}
```

Patterns are matched with plain `fnmatch`, case-sensitively — an alert is free
text rather than a `/`-delimited path, so `*` crosses anything, unlike the
segment-scoped matching used for entry names.

This only affects the report. The robot still raises the alert, so the drive
team still sees it live during the match.

The cameras are the clearest case for it. `/RealOutputs/Vision/*/sending frames`
reports one BCL outage as a single 178.68 s spell; the alerts split the same
outage into 34, because the camera flaps between connected-but-silent and
disconnected and the two messages hand off to each other. Across the ten 2026
logs, 650 samples carried a camera alert and not one of them had `sending frames`
still true — so the boolean loses nothing and measures it properly, and it also
supports `expectEntries`, which catches a camera missing from the log entirely.

### Gates

`afterFirstEnable` is usually what a post-match report wants rather than
`enabled`. Sticky faults are published after the fact, so a fault caused during
the match is often logged once the robot is disabled and never again — gating
strictly on `enabled` discards them.

### Comparing siblings

Instead of an absolute threshold, compare entries that should behave alike: the
four drive motors, the four steer motors, a lead and its follower.

```json
{
    "name": "Drive motor hotter than its peers",
    "entry": "/Drivetrain/*/DriveTemp",
    "compare": "siblings",
    "statistic": "peak",
    "deviation": {"aboveSiblingsBy": 5},
    "unit": "C",
    "while": "afterFirstEnable",
    "severity": "warning"
}
```

Each matched entry is compared against the median of the others, so one bad
member cannot drag the baseline toward itself. This catches a motor that is
failing relative to its peers well before any fixed limit would.

For a motor with no sibling — a spindexer, a kicker — use absolute
`{"above": n}` pairs instead, one `warning` and one `error`.

### A convention: season constants

`checks2026.json` carries a `field` block recording the field dimensions and the
margin its pose-bounds thresholds derive from:

```json
"field": {
    "length": 16.54,
    "width": 8.07,
    "margin": 1.0,
    "season": 2026,
    "source": "REBUILT game manual: ... 317.7in (~8.07m) by 651.2in (~16.54m) ..."
}
```

**The tool ignores this block.** The thresholds in the rules are literal values;
`field` exists so the numbers behind them are stated once and cited, and a test in
`tests/test_checks.py` asserts the four rules stay derived from it. The field
changes between seasons by more than the margin allows, and getting it wrong does
not just loosen a bound — it rescales the healthy baseline every other threshold
was chosen against. Re-measure it each season rather than copying it forward.

From 2027, 3061-lib puts the field's origin at its center, so half the field has
negative x and y. `checks2027.json`'s `field` block says so with
`"origin": "center"`, and its pose bounds are half the length and width plus the
margin (±9.27 m and ±5.035 m), where `checks2026.json`'s run from −1 m to the
length and width plus 1 m. The test reads `origin` to derive the bounds either
way. Until the 2027 game manual is released at kickoff, the block holds the 2026
field, marked provisional in its `source`.

## Reports

`--html` writes one self-contained page: all data inlined, nothing loaded
externally, so it works on a pit laptop with no internet. It carries a
`<meta http-equiv="refresh">`, so a browser left open on it tracks the newest
match without being touched.

The page leads with an **error band** above everything else, naming every
`error`-severity finding. Findings are grouped by rule, because they are not
evenly distributed — a folder-wide run over nine match logs raises 65 errors, 41
of them from one rule. Grouped, that is nine lines. Warnings are deliberately
excluded: a band that holds everything ranks nothing.

Below the band come notices for logs still being written or skipped as non-matches,
then the findings across all files, the aggregated analyses, and a collapsible
section per log file.

`--json` writes the same run as JSON for anything downstream.

## The log index

Every analysis reads every record of every log, so a question across a season of
logs costs minutes. `log_index.py` extracts each log once into a SQLite file. After
that, `analysis.py --index` answers from it in seconds, with output identical to
reading the logs. The index is meant to hold a whole season — home practice and
matches alike — so that trends over time can be asked of it.

```bash
# Same command and same output as without --index. The first run reads the
# logs and stores what it needed; every later run is served from the index.
python analysis.py ./logs checks2026.json --index

# A season library: one index fed from many folders, subfolders included
python log_index.py build ~/practice ~/events --index ~/season2026.sqlite
python analysis.py ~/events/wimil checks2026.json --index ~/season2026.sqlite

# What the index holds
python log_index.py list ./logs
```

Measured on the 2026 set (10 logs):

| Config | From the logs | From the index |
|---|---:|---:|
| `config2026.json` | 40 s | 0.7 s |
| `checks2026.json` | 227 s | 16.5 s |

**What is stored.**
- **Every log:** when it was recorded, event and match (from the name, when
  present), whether it was a match (FMS attached), and seconds disabled, in auto, in
  teleop and in utility mode. AdvantageKit replays (`..._sim.wpilog`, or `.wpilogxz`)
  are not indexed: they repeat a match the robot already logged.
- **Every entry:** its type, record count and time range.
- **Every numeric value, per robot mode** (disabled, auto, teleop, utility): seconds held,
  min, max, and time-weighted mean and RMS. These exist for every double, stored
  or not, and are what season trends compare — peak or RMS current per match,
  for instance.
- **Booleans, integers, strings and arrays:** every sample. These are the state
  changes, counters and fault text that checks, cycle times, error counts and
  vision dropouts come from.
- **Doubles and structs:** most of a log, so their samples are stored only for
  the ones a config actually reads. `analysis.py --index` adds them the first
  time a config needs them; `log_index.py build --config` adds them ahead of time.

The statistics are weighted by time because AdvantageKit writes a value only when
it changes: a current sitting at 0 A for three minutes while disabled is one
sample, and a plain average would count it once.

Expect about 5 MB per log, and 5–10 s per log to extract.

**When the index cannot answer**, `analysis.py` reads that log's `.wpilog`
instead, and says why on stderr:
- the log is not indexed yet;
- the config reads an entry that was not stored.

It then stores what was missing (**auto-extend**), so that run takes longer by
the extraction time and the next is served. The report on stdout is the same
either way. With `--index-read-only` nothing is added; the message names the
`log_index.py build ... --config` command that would cover it instead. An index
that cannot be written (a read-only file, a shared drive) still serves what it
holds.

**Identity is content, not name.** A renamed or re-copied log is recognised, and
rebuilding is idempotent. A log still being written is skipped. The index lives
beside the logs as `.log-index.sqlite` (or `--index PATH`). An index written by an
older version is rebuilt from the logs, never migrated.

**Asking it questions.** [`season.py`](#asking-the-season-questions) is the
front end. The tables are plain SQLite too: stored samples carry a decoded
`value` column, and statistics are in `entry_stats`. Teleop RMS current per log,
oldest first:

```sql
SELECT f.recorded_at, f.name, s.rms, s.max
FROM entry_stats s JOIN entries e ON e.id = s.entry_id JOIN files f ON f.id = e.file_id
WHERE e.name = '/Drivetrain/BL/DriveSupplyCurrent' AND s.mode = 'teleop'
ORDER BY f.recorded_at;
```

Every CANivore error in the alert stream:

```sql
SELECT f.name, s.ts_us / 1e6 AS seconds, s.value
FROM samples s JOIN entries e ON e.id = s.entry_id JOIN files f ON f.id = e.file_id
WHERE e.name = '/RealOutputs/Alerts/errors' AND s.value LIKE '%CANivore%';
```

## Asking the season questions

`season.py` answers questions from the index in seconds. It has three commands:
`measure` totals or summarises an entry per match, `find` lists when something
happened, and `entries` shows what can be asked about.

```bash
# BR camera: pose updates accepted per match, by event
python season.py ./logs measure increase '/RealOutputs/Vision/BR/UpdatePoseCount'

# Every camera: seconds not sending frames while enabled, per match
python season.py ./logs measure time '/RealOutputs/Vision/*/sending frames' --equals false

# Brownouts per match
python season.py ./logs measure rises /SystemStats/BrownedOut

# Charge drawn by every motor together (A x s; divide by 3600 for Ah)
python season.py ./logs measure integral '/**/*SupplyCurrent*' --combine

# When each CANivore error happened: event, match, time, mode, how long
python season.py ./logs find '/RealOutputs/Alerts/errors' --contains canivore

# What there is to ask about
python season.py ./logs entries '/RealOutputs/Vision/**'
```

Output from the first one, on the 2026 season:

```
increase of /RealOutputs/Vision/BR/UpdatePoseCount while enabled, per match
64 official match logs (63 matches, 6 events); from samples

/RealOutputs/Vision/BR/UpdatePoseCount
         matches    total  per match  lowest  highest
-------  -------  -------  ---------  ------  -------
mnwi          13   75,440      5,803     641   10,239
ilch          11   22,499      2,045     204    4,353
johnson       10   16,439      1,644      22    3,435
ilnap          9   13,546      1,505       1    3,051
wimil          7   20,844      2,978       3    4,479
iltrr          9   17,834      1,982     775    3,647
season        59  166,602      2,824       1   10,239

4 of 63 matches had no value for it.
```

**Measures.**

| Measure | What it gives | Adds up? |
|---|---|---|
| `count` | Records written; each one is a change of value | yes |
| `rises` | Times the value became true, or met the condition | yes |
| `time` | Seconds the value was true, or met the condition | yes |
| `sum` | Sum of the values written; an array counts its elements | yes |
| `increase` | How much a counter went up; a reset is not a decrease | yes |
| `integral` | Value × seconds held: amps give A·s, m/s gives meters | yes |
| `mean`, `rms` | Time-weighted mean, root mean square | no |
| `max`, `min` | Highest, lowest value held | no |
| `p95`, `p99` | The value it was at or below 95% or 99% of the time; for loop times, where `max` is one spike | no |

Each event's row gives its matches, the total where adding up makes sense (the
time-weighted overall value otherwise), the average per match, and the lowest
and highest match. `--by match` lists every match; `--by season` gives one row.
`--json` prints the rows for a script or a spreadsheet.

**Conditions.** `--equals VALUE` (`true`, `12`, `OK`), `--contains TEXT`
(ignoring case; for an array, any element), and `--above N` / `--below N` choose
what `rises`, `time` and `find` look for. Without one, they look for a true or
non-empty value.

**Which logs and when.**
- `measure` defaults to **official matches**: qualification and elimination logs
  recorded with the field attached. `find` and `entries` default to every log.
  `--logs matches` adds practice matches, `--logs all` every log, and `--event
  CODE` narrows to an event.
- A match whose robot restarted has two logs; they count as one match.
- A log whose name carries no event code takes the code of the other logs in
  its folder.
- `measure` counts `--while enabled` (auto and teleop, not utility mode) by
  default; `find` searches `--while always`. Either takes `auto`, `teleop`,
  `utility`, `disabled` or `always`.

**Where the answers come from.**
- `mean`, `rms`, `max`, `min` and `integral` of a plain numeric entry come
  straight from the per-mode statistics, and need no samples.
- Everything else reads samples. Booleans, integers, strings and arrays are
  always stored. Doubles and struct fields (such as `.../RobotPosesAccepted/length`
  or `.../MeasuredChassisSpeeds/vx`) are stored the first time a question needs
  them, from each log's file: 3 to 9 minutes for the 64 matches of 2026, once.
  `--read-only` skips logs that lack them instead.

Struct fields are decoded sample by sample, so a question over a pose array
takes about a minute for a season.

## Keeping the team's questions

Questions asked at the end of a season can only be answered if the robot logged
the right things all season. In 2026, two questions could not be answered from
the logs:
- energy, because the power distribution panel's readings were never logged;
- distance, because the drivetrain's speed entry was 0 all season.

`questions.py` keeps the questions in a file, and checks them early, against the
first practice logs, while the logging can still change.

```bash
# Which questions can the newest logs answer?
python questions.py check questions2027.json ./logs
python questions.py check questions2027.json ./logs --since 2027-01-10

# Answer every question over the season, for a summary
python questions.py answer questions2026.json ./logs
```

Each question is the question in words, who asked it, and the `season.py`
command that answers it: what follows the log folder.

```json
{
    "season": 2027,
    "questions": [
        {
            "question": "How much energy does each subsystem use per match (J)?",
            "askedBy": "Geoff",
            "ask": "measure increase '/RealOutputs/Energy/*/Joules'"
        }
    ]
}
```

`check` runs every question against the 10 newest logs (`--latest N`, or
`--since DATE`) and gives each one a status:

| Status | Meaning |
|---|---|
| `ready` | The entry is logged, changes, and gives an answer |
| `check` | It is logged, but a number never changed (one value per log: often something nothing sets), it was 0 in every log, or it held no value while the question counts (was the robot enabled?) |
| `missing` | No entry matches: the robot code doesn't log it yet, or under another name. The nearest names are suggested |
| `invalid` | The `ask` is not a `season.py` command |

It exits with status 1 when a question is `missing` or `invalid`. A boolean that
held one value all match is not flagged: no brownout is good news.

Two files ship:
- `questions2026.json` holds the 2026 season summary's questions. `check`
  flags the two the 2026 logging could not answer.
- `questions2027.json` is a start for 2027. Its new questions use entry names
  proposed for the robot code, such as `/Drivetrain/DistanceMeters`,
  `/RealOutputs/Energy/<Subsystem>/Joules` and the Battery Fuel Gauge's
  `/BFG/DodWh`, so they show as `missing` until the robot code logs them.

**Logging so a question is one command.**
- **Anything to be added up** (distance, energy, game pieces) is easiest as a
  running total, answered by `measure increase`. A restart mid-match is not
  counted as a decrease. Integers are always stored in the index; doubles are
  stored the first time a question needs them.
- **A plain number** (speed in m/s, power in W), not only a struct field, gets
  per-mode statistics at indexing, so `measure integral`, `mean`, `max` and
  `rms` answer without reading any samples.
- **Name entries so one segment varies** (`/RealOutputs/Energy/<Subsystem>/Joules`),
  so one pattern reaches every subsystem and `--combine` gives the total.
- **Mind where AdvantageKit puts an entry.** Patterns match whole paths. A value
  the robot code records with `Logger.recordOutput` is under `/RealOutputs/`; an
  input passed to `Logger.processInputs` is at the root, like `/BFG/DodWh`.
- **Keep a name out of other patterns.** `'/**/*SupplyCurrent*' --combine` adds
  up every entry whose name contains `SupplyCurrent`, so a current limit named
  `DriveSupplyCurrentLimit` would be added in as amps.
- **Put the unit in the name, and keep names and units fixed all season.** In
  2026, temperatures changed from kelvin to °C in March, which splits a trend.

## Pit workflow

### sync_logs.py

Copies new logs (`.wpilog` and `.wpilogxz` files) off the robot's SystemCore over SSH. It needs no config file.

```bash
python sync_logs.py ./logs --host 10.30.61.2 --newest 5
```

| Option | Description |
|--------|-------------|
| `--host HOST` | SystemCore's address (default `10.30.61.2`) |
| `--user USER` | SSH user (default `systemcore`) |
| `--identity PATH` | SSH private key to use |
| `--sshpass` | Authenticate via `sshpass`, which supplies the password that `ssh` cannot supply on its own without a key. Not available on Windows — use a key. |
| `--password PASSWORD` | Password for `--sshpass` (default `systemcore`, SystemCore's) |
| `--remote-dir DIR` | Directory to search on the robot, and everything under it; repeatable (default `/U /home/systemcore/logs`: AdvantageKit logs to `/U/logs`, on the USB drive) |
| `--from-local DIR` | Read from a local directory instead of a robot |
| `--allow-prompt` | Drop `BatchMode` so `ssh` may ask for a password. For first-time setup, not for an unattended loop. |
| `--since YYYY-MM-DD` | Only logs recorded on or after this date; a log whose name carries no date is skipped |
| `--until YYYY-MM-DD` | Only logs recorded on or before this date |
| `--newest N` | Only the N most recently recorded logs |
| `--min-size BYTES` | Skip logs smaller than this (`0` disables) |
| `--settle-seconds SECONDS` | Gap between two listings, used to detect the log the robot still has open; `0` disables (default 2) |
| `--probe` | Run increasingly demanding remote commands and report the first that fails; changes nothing |
| `--debug` | Print the exact `ssh`/`scp` commands being run |
| `--retry-failed` | Attempt logs that have failed three times at their current size, which are otherwise skipped |
| `--dry-run` | List what would be copied, copy nothing |

Date filters are applied **before** `--newest`, so `--since` with `--newest` can
select nothing. Use `--since` with `--until` to pick one event.

Transfers are atomic — copied to a temporary name and renamed — so a partial file
is never left where the analyzer would read it. The robot's open log is detected by
comparing two listings and left alone. An unreachable robot is reported and exits
cleanly, which is what lets the monitor loop survive a dropped network.

A log that will not copy is not retried forever. A finished log can be damaged
so the robot cannot read its tail (power lost mid-write, or a bad spot on the
stick), and then every attempt fails at the same place. Failures are recorded in
`.sync-failures.json` in the destination folder. After three at the same remote
size, the part that did copy is kept as `<name>.truncated.wpilog` (or
`.truncated.wpilogxz`) and the log is
skipped from then on, with a line saying so. A truncated log still opens in
AdvantageScope and analyzes up to where it stops. If the log's size changes it is
tried again; `--retry-failed` forces a retry. scp reports a read error on the
robot as "End of file"; the sync says what it actually is.

New logs are fetched newest first, so the match that just ended lands before
anything older; a log whose name carries no date cannot be placed and comes
last. Once the robot is reached the sync narrates: a `reached ...: N log(s) found` line
confirms it has been seen, then each file is announced as it starts
(`fetching 2/3: ...`) with its progress every few seconds while it copies. On a
terminal the progress line updates in place. `pit_monitor.py` relays these lines
as they happen, prefixed `sync:`, and leaves out any that only repeat the
previous cycle.

SystemCore asks for a password (`systemcore`), which the sync can't answer
unattended: it runs `ssh` with `BatchMode`, so that an absent robot fails fast
rather than waiting at a prompt. First-time setup therefore installs a key, which
also accepts the host key:

```bash
ssh-keygen -t ed25519               # only if this laptop has no key yet
ssh-copy-id systemcore@10.30.61.2   # confirm the fingerprint; the password is systemcore
python sync_logs.py ./logs --probe
```

Reimaging SystemCore removes the key, so install it again after an update. On
Windows, which has no `ssh-copy-id`, `sync_logs.py`'s docstring has the command.

### pit_monitor.py

Composes the other two rather than absorbing them, and loops.

```bash
python pit_monitor.py ./logs checks2026.json --html report.html \
    --sync-from 10.30.61.2
```

| Option | Description |
|--------|-------------|
| `--html PATH` | Report to rewrite in place (default `report.html`) |
| `--sync-from HOST` | Also fetch new logs from the robot's SystemCore each cycle |
| `--sync-newest N` | Fetch only the N most recent logs (default 10); `0` fetches everything the robot has, which is rarely wanted |
| `--sync-arg ARG` | Extra argument passed through to `sync_logs.py`. Repeatable, and needs the `=` form so argparse does not read the value as an option of its own: `--sync-arg=--min-size --sync-arg=1000000` |
| `--interval SECONDS` | Seconds between cycles (default 20) |
| `--settle-seconds SECONDS` | Window a log must hold its size for (default 1) |
| `--once` | Run a single cycle and exit |

Each cycle syncs, works out which log *would* be analyzed, and re-runs the
analyzer only if that has changed. That check also runs each time the sync lands
a log, and logs are fetched newest first, so the match that just ended is
analyzed while older logs are still copying. Nothing in a cycle is allowed to kill the loop:
an absent robot, an unreachable host, a bad config or a failed analysis are all
reported and the loop continues, because a pit display that dies at the wrong
moment is worse than a stale one.

Open `report.html` in a browser on the second screen and leave it. The meta
refresh does the rest.

The first run against a folder of unclassified pit sessions can take a minute or
more, because proving a log is not a match requires reading all of it. That pass
announces itself per file and is cached, so every later run is immediate.

## Data types supported

- `boolean` / `boolean[]`
- `int64` / `int64[]`
- `double` / `double[]`
- `float` / `float[]`
- `string` / `string[]`
- `json`
- `msgpack`
- structs whose schema is encoded in the log file, flattened into child entries
- protobuf-encoded entries are kept as raw bytes; their schemas are not decoded

## Requirements

- Python 3.9+
- Standard library only, apart from one dependency
- `msgpack`

```bash
pip install msgpack
```

`sync_logs.py` additionally needs `ssh` and `scp` on the PATH. Windows 10 and 11
ship these as OpenSSH; `sshpass` is not available there, so use `--identity`.

## Tests

```bash
python3 -m unittest discover -s tests
```

The suite is a characterization suite: it pins current behavior, including the
example output below, so that any change to printed output shows up as a reviewed
diff rather than a surprise. It needs the `.wpilog` fixtures, which are too large
to commit — see [tests/README.md](tests/README.md) for how to supply them and how
to re-record goldens.

## Design notes

[claude/DESIGN.md](claude/DESIGN.md) describes the architecture, the layering and
the measured performance profile. [claude/ROADMAP.md](claude/ROADMAP.md) records
what is planned and, more usefully, the measurements behind each decision — why
`afterFirstEnable` rather than `enabled`, why `peak` rather than `rise` for
siblings, and how the pose-bounds thresholds were chosen.

## Error handling

The tool handles invalid or missing log files, malformed configuration, missing or
invalid data entries, and type conversion errors. Warnings and errors are reported
to help diagnose issues.

One gap worth knowing: **there is no config validation.** A rule naming an entry
that does not exist, or comparing against a value of the wrong type, produces a
clean run with empty results rather than an error. If a check is suspiciously
quiet, verify the entry name against the log.

## Example output

`python analysis.py ./tests/fixtures/2025/logs config2025.json`, which is what
`tests/fixtures/2025/golden/shipped_config.txt` pins verbatim:

```
=== FILTERING CRITERIA ===
Filter for enabled: True
Filter for FMS attached: True
Filter for robot mode: teleop

=== ANALYSIS ===
Found 2 log files to process:
  akit_25-04-17_14-51-30_curie_q40.wpilog
  akit_25-04-19_09-36-19_curie_e6.wpilog

Processing: akit_25-04-17_14-51-30_curie_q40.wpilog

=== TIME ANALYSIS RESULTS FOR akit_25-04-17_14-51-30_curie_q40.wpilog ===

Analyzing: /RealOutputs/Manipulator/State (SHOOT_CORAL) -> /Manipulator/IsIndexerIRBlocked (False)
  Total values captured in this file: 13
  Average Shooting Time: 0.120009 s
  Max Shooting Time: 0.140015 s
    @ 293.243832 s 
  Min Shooting Time: 0.100003 s
    @ 337.654072 s 

Analyzing: /RealOutputs/Manipulator/State (WAITING_FOR_CORAL) -> /RealOutputs/LEDS/state (SCORING)
  Total values captured in this file: 16
  Average Cycle Time: 6.804564 s
  Max Cycle Time: 9.882420 s
    @ 337.774090 s 
  Min Cycle Time: 3.967845 s
    @ 289.296021 s 
  Cycle Count: 16

=== VALUE ANALYSIS RESULTS FOR akit_25-04-17_14-51-30_curie_q40.wpilog ===

Analyzing: /RealOutputs/DriveToReef/difference (reef frame)/translation/y when /Manipulator/IsIndexerIRBlocked = False
  Total values captured in this file: 13
  Average Y Diff at Reef: -0.003209 m
  Max Y Diff at Reef: 0.012699 m
    @ 289.276043 s 
  Min Y Diff at Reef: -0.012387 m
    @ 293.383847 s 
  Average Y Diff at Reef (abs): 0.008027 m
  Max Y Diff at Reef (abs): 0.012699 m
    @ 289.276043 s 
  Min Y Diff at Reef (abs): 0.000263 m
    @ 337.754075 s 

Processing: akit_25-04-19_09-36-19_curie_e6.wpilog

=== TIME ANALYSIS RESULTS FOR akit_25-04-19_09-36-19_curie_e6.wpilog ===

Analyzing: /RealOutputs/Manipulator/State (SHOOT_CORAL) -> /Manipulator/IsIndexerIRBlocked (False)
  Total values captured in this file: 14
  Average Shooting Time: 0.112864 s
  Max Shooting Time: 0.120074 s
    @ 193.556561 s 
  Min Shooting Time: 0.099947 s
    @ 152.181621 s 

Analyzing: /RealOutputs/Manipulator/State (WAITING_FOR_CORAL) -> /RealOutputs/LEDS/state (SCORING)
  Total values captured in this file: 15
  Average Cycle Time: 7.291700 s
  Max Cycle Time: 16.860040 s
    @ 158.646889 s 
  Min Cycle Time: 4.157296 s
    @ 137.682737 s 
  Cycle Count: 15
  Outliers (2 std dev): 16.860040 s
    @ 158.646889 s 

=== VALUE ANALYSIS RESULTS FOR akit_25-04-19_09-36-19_curie_e6.wpilog ===

Analyzing: /RealOutputs/DriveToReef/difference (reef frame)/translation/y when /Manipulator/IsIndexerIRBlocked = False
  Total values captured in this file: 14
  Average Y Diff at Reef: -0.000523 m
  Max Y Diff at Reef: 0.012569 m
    @ 210.868924 s 
  Min Y Diff at Reef: -0.012030 m
    @ 175.586898 s 
  Average Y Diff at Reef (abs): 0.007575 m
  Max Y Diff at Reef (abs): 0.012569 m
    @ 210.868924 s 
  Min Y Diff at Reef (abs): 0.000153 m
    @ 187.954405 s 

=== AGGREGATED TIME ANALYSIS RESULTS ACROSS ALL FILES ===

Aggregated Analysis: /RealOutputs/Manipulator/State (SHOOT_CORAL) -> /Manipulator/IsIndexerIRBlocked (False)
  Files processed: 2
  Total values captured across all files: 27
  Average Shooting Time: 0.116304 s
  Max Shooting Time: 0.140015 s
    @ 293.243832 s in akit_25-04-17_14-51-30_curie_q40.wpilog
  Min Shooting Time: 0.099947 s
    @ 152.181621 s in akit_25-04-19_09-36-19_curie_e6.wpilog

Aggregated Analysis: /RealOutputs/Manipulator/State (WAITING_FOR_CORAL) -> /RealOutputs/LEDS/state (SCORING)
  Files processed: 2
  Average matched values per file: 15.50
  Minimum matched values in any file: 15 in akit_25-04-19_09-36-19_curie_e6.wpilog
  Maximum matched values in any file: 16 in akit_25-04-17_14-51-30_curie_q40.wpilog
  Total values captured across all files: 31
  Average Cycle Time: 7.040275 s
  Max Cycle Time: 16.860040 s
    @ 158.646889 s in akit_25-04-19_09-36-19_curie_e6.wpilog
  Min Cycle Time: 3.967845 s
    @ 289.296021 s in akit_25-04-17_14-51-30_curie_q40.wpilog
  Cycle Count: 31
  Outliers (2 std dev): 16.860040 s
    @ 158.646889 s in akit_25-04-19_09-36-19_curie_e6.wpilog

=== AGGREGATED VALUE ANALYSIS RESULTS ACROSS ALL FILES ===

Aggregated Value Analysis: /RealOutputs/DriveToReef/difference (reef frame)/translation/y when /Manipulator/IsIndexerIRBlocked = False
  Files processed: 2
  Total values captured across all files: 27
  Average Y Diff at Reef: -0.001816 m
  Max Y Diff at Reef: 0.012699 m
    @ 289.276043 s in akit_25-04-17_14-51-30_curie_q40.wpilog
  Min Y Diff at Reef: -0.012387 m
    @ 293.383847 s in akit_25-04-17_14-51-30_curie_q40.wpilog
  Average Y Diff at Reef (abs): 0.007793 m
  Max Y Diff at Reef (abs): 0.012699 m
    @ 289.276043 s in akit_25-04-17_14-51-30_curie_q40.wpilog
  Min Y Diff at Reef (abs): 0.000153 m
    @ 187.954405 s in akit_25-04-19_09-36-19_curie_e6.wpilog
```
