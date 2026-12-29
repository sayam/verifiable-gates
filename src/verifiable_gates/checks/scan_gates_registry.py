"""gate: gates-registry-total — a project's gate index has to match reality, both ways.

Most of the rules in this bundle end the same way: "register it in your project's
gates.yaml". That instruction means nothing unless something holds the register to
reality. This is that something — an index nobody holds to reality is an index
that lies quietly.

Four directions:

- **forward (job)**: every gate points at a job that exists in the workflows
- **forward (step/test)**: `kind: step` names a step that exists; `kind: test`
  names files that exist
- **back (job)**: every job in every workflow has a gate — a new job with none is
  a finding
- **back (tests)**: every test file is claimed by exactly one gate, a partition,
  so anything new and unclaimed has to speak rather than slip past
- **back (scans)**: every scan the doctor runs off `tools/overlay.json` has a row —
  the row `adr-index-complete` taken out of the index left every gate green, because
  the index was held to the jobs and nothing held it to the scans (replayed from the
  0.10.0 bundle, 2026-12-27)

And one effect check: a gate whose job or step cannot turn the build red is a row in
the index and nothing else.

**Not read, by decision (2026-12-27)**: what a `run:` line runs. A job that keeps its
name and runs `echo` where it ran the doctor is caught by nothing here — the index is
about where a gate is held, not about the text of the command, and the command's own
presence is the installed record's to hold (`python3 tools/gates_doctor.py --installed`)
and the log's to show.

**The YAML reader is a deliberately narrow subset**: stdlib only, because this
file is shipped into projects that have installed nothing. Anything outside the
subset makes it **raise**, never skip — a reader more forgiving than the real one
reports green on files it did not understand.

exit 0 = clean or N/A · 1 = findings · 2 = called wrongly

Role: decider — it answers pass or fail with an exit code, and it ships as a
standalone file; its evidence is a planted violation and a clean tree in
`tests/test_checks_behaviour.py`.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import sys
from typing import Any

# Characters a finding line may not carry, and what is printed instead. The C0 controls
# and DEL break the line grammar or the terminal; the C1 range does the same through a
# terminal that reads 8-bit escapes; the bidi and zero-width formats reorder or hide what
# a reader is looking at. Anything else — every language's letters — is left alone.

# What this scanner reads, in one sentence — the catalogue's `reads:` for its rule is
# held equal to this, `--rules` prints it, and every NA below is built from it. A Go
# project read `nothing to check yet` about files it would never have (self-audit
# round 22, 2026-09-04): an NA says what the rule reads, and "yet" is not a word in it.
READS = (
    "the gate index at gates.yaml (scaffold.json gates_path), the jobs of every workflow "
    "under .github/workflows, the scans the doctor runs off tools/overlay.json, and the "
    "test files under tests"
)
_ESCAPED = {
    **{c: f"\\x{c:02x}" for c in (*range(0x20), 0x7F)},
    **{
        c: f"\\u{c:04x}"
        for c in (
            *range(0x80, 0xA0),
            *range(0x200B, 0x2010),
            *range(0x202A, 0x202F),
            *range(0x2066, 0x206A),
            0xFEFF,
        )
    },
}


def _shown(text: str | pathlib.Path) -> str:
    """Text that can always be printed, and is always **one line**.

    Two properties, and the second was learnt after the first. A file name here is bytes,
    not characters: one that is not UTF-8 arrives from the directory listing carrying
    surrogates, and printing it raised `UnicodeEncodeError` — a traceback and exit 1, the
    code that means *findings*, from a scanner that had a verdict to give (self-audit
    round 15, 2026-09-01). That is the `backslashreplace` below.

    The name then stood for "safe to print", which it was not. A file name on Linux may
    carry a newline, and this scanner's caller reads one line as one finding: a file named
    `wipe\ndelete-means-soft-delete: forged\nx.py` turned one finding into two in the
    report, one SARIF result into three, and put a line no scanner wrote into an agent's
    context. An ANSI escape in a name (`\x1b[2K\x1b[A`) erased the finding printed above
    it (self-audit round 21, 2026-09-03). So a control character, a C1 byte, a bidi
    override and a zero-width format are shown escaped as well, and what is printed is one
    line whatever it was made of.

    This function is **copied into all nine scanners and the doctor on purpose** — each is
    shipped alone into a project that has installed nothing — and the copies are held
    byte-identical by `tests/test_checks_are_standalone.py`.
    """
    return os.fsencode(str(text)).decode("utf-8", "backslashreplace").translate(_ESCAPED)


KINDS = {"test", "step", "job"}
GATE_ID = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
# A block scalar opener sits at end of line and only after `: ` or `- `.
# (`title: a|` is not one — a looser pattern swallows the following lines.)
BLOCK_SCALAR = re.compile(r"(?:^|(?<=: )|(?<=- ))[|>][-+]?$")


class SubsetError(Exception):
    """The file uses YAML outside the subset this reader accepts — say so, do not guess."""


class _UnreadableError(Exception):
    """Bytes nobody can decode, or a tree nobody can walk. No verdict — never a clean one."""


def _walk(top: pathlib.Path, *, deep: bool = True) -> list[pathlib.Path]:
    """Every file under `top`, sorted — or `_UnreadableError` naming what stopped the walk.

    `rglob` **throws away the `OSError`s it meets on the way**: a directory this scanner
    may not open, and any path past the system's length limit, are simply absent from the
    result, with nothing raised and nothing printed — and the silence lands on the *pass*
    side. Measured on one tree, changing nothing but a permission bit: readable, the
    scanner printed the violation inside it and exited 1; with `chmod 000` on that one
    directory it printed **nothing** and exited 0. A tree whose only source file sat 5,147
    characters deep answered `NA: nothing to check yet` while `find` saw the file
    (self-audit round 19, 2026-09-02). Both are the sentence the manifest forbids — "A rule
    the tool cannot check must not look like a rule it checked" — so a walk that could not
    see the whole tree has no verdict to give.
    """
    trouble: list[OSError] = []
    found: list[pathlib.Path] = []
    for parent, directories, names in os.walk(top, onerror=trouble.append):
        if not deep:
            directories[:] = []
        found += [pathlib.Path(parent) / name for name in names]
    # A `top` that is not there is nothing to walk, which the caller reports as N/A — the
    # answer it gave before. "Not there" and "there and closed to me" are different things.
    blocked = [problem for problem in trouble if not isinstance(problem, FileNotFoundError)]
    if blocked:
        raise _UnreadableError(
            "; ".join(f"{_shown(bad.filename)}: {bad.strerror}" for bad in blocked)
        )
    return sorted(found)


def _yaml_files(directory: pathlib.Path, *, deep: bool = True) -> list[pathlib.Path]:
    """Every YAML file under `directory`, sorted — the walk above, filtered by suffix."""
    return [path for path in _walk(directory, deep=deep) if path.suffix in {".yml", ".yaml"}]


def _is_file(path: pathlib.Path) -> bool:
    """Whether the file is there — or `_UnreadableError` when nobody can tell.

    `is_file()` answers **False** for a file nobody may stat as readily as for one that is
    not there, and those are different answers: the second is the project's finding, the
    first is this scanner's blind spot. It does not even answer reliably — a file inside a
    directory closed to us raises `PermissionError` out of `os.stat`, which reached this
    scanner as a traceback and exit 1 (self-audit round 19, 2026-09-02). "No such file" is
    a finding against the index, so it may only be said by a reader that could look.
    """
    try:
        return path.is_file()
    except OSError as problem:
        raise _UnreadableError(f"{_shown(path)}: {problem.strerror}") from problem


def _collected(name: str) -> bool:
    """Whether pytest collects this file by default: `test_*.py` or `*_test.py`, in any
    directory. One predicate, read twice — by the partition, and by the forward check on a
    `kind: test` row, which held a row to *a file that exists* and so to any file: a row
    naming `README.md` passed (replayed from the 0.10.0 bundle, 2026-12-27)."""
    base = name.rsplit("/", 1)[-1]
    return base.endswith(".py") and (base.startswith("test_") or base.endswith("_test.py"))


def _uncomment(line: str) -> str:
    """Strip a trailing comment without touching a `#` inside quotes."""
    quote = None
    for index, char in enumerate(line):
        if quote:
            if char == quote:
                quote = None
        elif char in "\"'":
            quote = char
        elif char == "#" and (index == 0 or line[index - 1] in " \t"):
            return line[:index]
    return line


def _without_opening_marker(raw: list[str]) -> list[str]:
    """The lines with the document's own `---` blanked — a bare marker in front of
    the first meaningful line is YAML, and the first line of many real workflows;
    any later marker is another document (self-audit, 2026-08-31: the opener was
    "more than one document", and a project's whole index went red for it)."""
    for index, line in enumerate(raw):
        content = _uncomment(line).strip()
        if content:
            return [*raw[:index], "", *raw[index + 1 :]] if content == "---" else raw
    return raw


def _significant(text: str) -> list[tuple[int, str]]:
    """(column, content) for lines that carry meaning; `- x` becomes two entries.

    The body of a block scalar is discarded — we never use those values — but it
    has to be **skipped correctly**, or the prose inside gets read as structure.
    """
    raw = _without_opening_marker(text.splitlines())
    out: list[tuple[int, str]] = []
    index = 0
    while index < len(raw):
        line = raw[index]
        index += 1
        if "\t" in line:
            message = f"line {index}: contains a tab — YAML indents with spaces only"
            raise SubsetError(message)
        content = _uncomment(line).rstrip()
        if not content.strip():
            continue
        column = len(content) - len(content.lstrip(" "))
        content = content.strip()
        if content.startswith(("---", "...")):
            message = f"line {index}: more than one document in the file — outside the subset"
            raise SubsetError(message)
        if content[0] in "&*!":
            message = f"line {index}: anchor, alias or tag — outside the subset"
            raise SubsetError(message)
        if BLOCK_SCALAR.search(content):
            while index < len(raw) and (
                not raw[index].strip() or len(raw[index]) - len(raw[index].lstrip(" ")) > column
            ):
                index += 1
            content = BLOCK_SCALAR.sub('""', content)
        while content.startswith("- ") or content == "-":
            out.append((column, "-"))
            rest = content[1:].lstrip(" ")
            if not rest:
                break
            column += len(content) - len(rest)
            content = rest
        else:
            out.append((column, content))
    return out


def _flow_value(text: str) -> tuple[object, str]:
    """One value in flow style — returns (value, what is left)."""
    text = text.lstrip()
    if text[:1] in ("[", "{"):
        return _flow(text)
    if text[:1] in ('"', "'"):
        quote = text[0]
        end = text.find(quote, 1)
        if end < 0:
            message = f"unclosed quote: {text!r}"
            raise SubsetError(message)
        return text[1:end], text[end + 1 :]
    end = 0
    while end < len(text):
        char = text[end]
        if char in ",]}" or (char == ":" and text[end + 1 : end + 2] in ("", " ")):
            break
        end += 1
    return text[:end].strip(), text[end:]


def _flow(text: str) -> tuple[object, str]:
    """`[a, b]` or `{k: v}` — the one shorthand the index uses on a single line."""
    closing = "]" if text[0] == "[" else "}"
    rest = text[1:].lstrip()
    items: list[object] = []
    mapping: dict[str, object] = {}
    if rest.startswith(closing):
        return (items if closing == "]" else mapping), rest[1:]
    while True:
        key, rest = _flow_value(rest)
        if closing == "]":
            items.append(key)
        else:
            rest = rest.lstrip()
            if not rest.startswith(":"):
                message = f"flow mapping missing ':' at {rest!r}"
                raise SubsetError(message)
            value, rest = _flow_value(rest[1:])
            mapping[str(key)] = value
        rest = rest.lstrip()
        if rest.startswith(","):
            rest = rest[1:].lstrip()
            continue
        if rest.startswith(closing):
            return (items if closing == "]" else mapping), rest[1:]
        message = f"flow closed wrongly at {rest!r}"
        raise SubsetError(message)


def _scalar(raw: str) -> object:
    raw = raw.strip()
    if raw[:1] in ("[", "{"):
        value, rest = _flow(raw)
        if rest.strip():
            message = f"trailing content after a flow value: {rest!r}"
            raise SubsetError(message)
        return value
    # An anchor, alias or tag in *value* position. The check at the start of the
    # line misses these, and without this they are read as ordinary text: the
    # reader would then be more permissive than YAML, which is the failure this
    # subset exists to avoid.
    if raw[:1] in ("&", "*", "!"):
        message = f"anchor, alias or tag in a value — outside the subset: {raw!r}"
        raise SubsetError(message)
    if raw[:1] in ('"', "'"):
        if len(raw) < 2 or raw[-1] != raw[0]:
            message = f"unclosed quote: {raw!r}"
            raise SubsetError(message)
        return raw[1:-1]
    # An unquoted true/false/null means what YAML says it means. Returning the
    # *string* "false" for `portable: false` would be truthy, so a rule that ever
    # reads a boolean would read it backwards — and read it that way silently.
    # Numbers stay as text on purpose: nothing here compares them numerically,
    # and guessing int from float is a second way to be subtly wrong.
    if raw in ("true", "True"):
        return True
    if raw in ("false", "False"):
        return False
    if raw in ("null", "Null", "~"):
        return None
    return raw


def _split_key(text: str) -> tuple[str, str]:
    quote = None
    depth = 0
    for index, char in enumerate(text):
        if quote:
            if char == quote:
                quote = None
        elif char in "\"'":
            quote = char
        elif char in "[{":
            depth += 1
        elif char in "]}":
            depth -= 1
        elif char == ":" and depth == 0 and text[index + 1 : index + 2] in ("", " "):
            return str(_scalar(text[:index])), text[index + 1 :].strip()
    message = f"not a key/value pair: {text!r}"
    raise SubsetError(message)


def _is_key(text: str) -> bool:
    try:
        _split_key(text)
    except SubsetError:
        return False
    return True


def _parse(lines: list[tuple[int, str]], index: int, column: int) -> tuple[object, int]:
    if lines[index][1] == "-":
        return _parse_sequence(lines, index, column)
    if not _is_key(lines[index][1]):
        # A bare scalar — an item of a list, such as `- tests/test_x.py`
        return _scalar(lines[index][1]), index + 1
    return _parse_mapping(lines, index, column)


def _parse_sequence(
    lines: list[tuple[int, str]], index: int, column: int
) -> tuple[list[object], int]:
    items: list[object] = []
    while index < len(lines) and lines[index][0] == column and lines[index][1] == "-":
        index += 1
        if index < len(lines) and lines[index][0] > column:
            value, index = _parse(lines, index, lines[index][0])
        else:
            value = None
        items.append(value)
    return items, index


def _parse_mapping(
    lines: list[tuple[int, str]], index: int, column: int
) -> tuple[dict[str, object], int]:
    mapping: dict[str, object] = {}
    while index < len(lines) and lines[index][0] == column and lines[index][1] != "-":
        key, raw = _split_key(lines[index][1])
        index += 1
        if raw:
            value: object = _scalar(raw)
        elif index < len(lines) and lines[index][0] > column:
            value, index = _parse(lines, index, lines[index][0])
        elif index < len(lines) and lines[index][0] == column and lines[index][1] == "-":
            value, index = _parse_sequence(lines, index, column)
        else:
            value = None
        mapping[key] = value
    return mapping, index


def load(text: str) -> object:
    """Read the YAML subset the index and the workflows use. Anything else raises."""
    lines = _significant(text)
    if not lines:
        return None
    value, index = _parse(lines, 0, lines[0][0])
    if index != len(lines):
        message = f"stopped early — inconsistent indentation at {lines[index][1]!r}"
        raise SubsetError(message)
    return value


OVERLAY = "tools/overlay.json"


def _overlay_scans(root: pathlib.Path) -> tuple[set[str], str]:
    """The ids of the scans the doctor runs, read off the installed overlay, or the
    sentence saying why the overlay could not be read. No overlay is the quiet half: a
    project without the bundle's `tools/` has no doctor and nothing to hold rows to."""
    path = root / OVERLAY
    if not path.is_file():
        return set(), ""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except OSError as error:
        return set(), f"{OVERLAY}: {error.strerror or error}"
    except ValueError as error:
        return set(), f"{OVERLAY}: not JSON ({error})"
    if not isinstance(raw, dict) or not isinstance(raw.get("gates"), dict):
        return set(), f"{OVERLAY}: no 'gates' object"
    wrong = [gid for gid, entry in raw["gates"].items() if not isinstance(entry, dict)]
    if wrong:
        return set(), f"{OVERLAY}: gate {wrong[0]!r} is not an object"
    return {str(gid) for gid, entry in raw["gates"].items() if entry.get("kind") == "scan"}, ""


def _toothless(workflow: dict[str, Any], job: dict[str, Any]) -> str:
    """Why this job cannot turn the build red — empty while it can.

    A gate names a job so that the job fails when the rule is broken. Three shapes
    take that away without touching the index: a workflow with no trigger never runs
    at all, `if: false` never starts the job, and `continue-on-error: true` lets it
    fail while the run stays green. Adding the third to this repository's own `test`
    job — the job forty-five of its fifty-four gates name — left the whole suite, every
    reader and this scanner green (self-audit round 3, 2026-09-01).

    A `kind: step` gate is judged the same way one level down, under the key
    `job:step`: the step it names carrying `continue-on-error: true` or `if: false`
    takes the teeth from that gate while the job around it keeps its own. And a job
    whose every `run:` step carries one of those two can fail only on the actions
    around what it runs — the starting workflow's one `run:` step, the doctor, under
    `continue-on-error: true` left the job gate green (replayed from the 0.10.0 bundle,
    2026-12-27). `uses:` steps are not judged: an action may be the gate itself.

    Only the unambiguous shapes are judged: a `workflow_dispatch`-only or
    `schedule`-only workflow is a deliberate choice this repository makes itself, for
    `release-sign` and `posture`, and an `if:` holding an expression is not a literal.
    """
    if "on" not in workflow:
        return "the workflow it is in has no trigger, so it never runs"
    if job.get("if") is False:
        return "the job is `if: false`, so it never starts"
    if job.get("continue-on-error") is True:
        return "the job is `continue-on-error: true`, so it cannot fail the run"
    return ""


def _read_workflow(path: pathlib.Path, root: pathlib.Path) -> tuple[dict[str, Any] | None, str]:
    """One workflow, or the sentence saying why it could not be read.

    Three ways of not being readable, and each was a raw traceback once: bytes that are
    not UTF-8 (round 3), a file this scanner may not open (round 5), and a document the
    subset reader refuses. They all take the route this reader already had.
    """
    try:
        workflow = load(path.read_text(encoding="utf-8"))
    except UnicodeDecodeError as error:
        return None, f"{_shown(path.relative_to(root))}: not UTF-8 ({error.reason})"
    except OSError as error:
        return None, f"{_shown(path.relative_to(root))}: {error.strerror or error}"
    except SubsetError as error:
        return None, f"{_shown(path.relative_to(root))}: {error}"
    if not isinstance(workflow, dict):
        return None, f"{_shown(path.relative_to(root))}: not a mapping"
    return workflow, ""


def _step_toothless(step: dict[str, Any]) -> str:
    """Why this step cannot fail the run — empty while it can. The two step-level
    shapes of the job-level pair: `if: false` never starts it, `continue-on-error: true`
    lets it fail while the run stays green."""
    if step.get("if") is False:
        return "is `if: false`, so it never runs"
    if step.get("continue-on-error") is True:
        return "is `continue-on-error: true`, so it cannot fail"
    return ""


def _teeth(workflow: dict[str, Any], name: str, job: object, steps: list[object]) -> dict[str, str]:
    """What cannot fail here: the job itself, and any step a step gate could name."""
    found: dict[str, str] = {}
    why = _toothless(workflow, job) if isinstance(job, dict) else ""
    if why:
        found[name] = why
    runs: list[str] = []
    for step in steps:
        if not isinstance(step, dict):
            continue
        reason = _step_toothless(step)
        if reason:
            found[f"{name}:{step.get('name')}"] = f"the step it names {reason}"
        if "run" in step:
            runs.append(reason)
    if not why and runs and all(runs):
        shapes = " or ".join(sorted({r.split(",")[0].removeprefix("is ") for r in runs}))
        found[name] = (
            f"every `run:` step of the job ({len(runs)}) is {shapes}, so nothing it runs can"
            " fail the run"
        )
    return found


def workflow_jobs(
    root: pathlib.Path,
) -> tuple[dict[str, list[str]], list[str], list[str], dict[str, str]]:
    """job → the names of its named steps, the files that could not be read, the job
    names two workflow files both define — the platform runs both while a dict keyed by
    name kept one, so the second was covered by the first's gate in silence (outside
    audit, 2026-08-31) — and the jobs that cannot fail the build at all."""
    jobs: dict[str, list[str]] = {}
    unreadable: list[str] = []
    homes: dict[str, list[str]] = {}
    toothless: dict[str, str] = {}
    for path in _yaml_files(root / ".github" / "workflows", deep=False):
        workflow, why_not = _read_workflow(path, root)
        if workflow is None:
            unreadable.append(why_not)
            continue
        for name, job in (workflow.get("jobs") or {}).items():
            steps = (job or {}).get("steps") or [] if isinstance(job, dict) else []
            jobs[str(name)] = [
                str(s["name"]) for s in steps if isinstance(s, dict) and s.get("name")
            ]
            homes.setdefault(str(name), []).append(_shown(path.relative_to(root)))
            toothless |= _teeth(workflow, str(name), job, steps)
    clashes = [
        f"job {name} is defined in {' and '.join(files)} — one gate cannot hold two jobs"
        f" of one name; rename one"
        for name, files in sorted(homes.items())
        if len(files) > 1
    ]
    return jobs, unreadable, clashes, toothless


def _gate_findings(gates: list[object]) -> tuple[list[str], list[dict[str, Any]]]:
    """Keep the well-formed gates for the checks below; report the rest as findings."""
    findings: list[str] = []
    usable: list[dict[str, Any]] = []
    seen: set[str] = set()
    for gate in gates:
        if not isinstance(gate, dict):
            findings.append(f"a row in the index is not a mapping: {gate!r}")
            continue
        gid = str(gate.get("id") or "")
        if not GATE_ID.match(gid):
            findings.append(f"id is not kebab-case: {gid!r}")
            continue
        if gid in seen:
            findings.append(f"duplicate id: {gid}")
            continue
        seen.add(gid)
        if not gate.get("title"):
            findings.append(f"{gid}: no title")
        if gate.get("kind") not in KINDS:
            # Said and not walked: the forward pass reads `gate["kind"]`, and a row that
            # reached it without one was a `KeyError` out of a scan that had already
            # reported the row (replayed from the 0.10.0 bundle, 2026-12-27).
            findings.append(f"{gid}: kind {gate.get('kind')!r} is not one of {sorted(KINDS)}")
            continue
        if not isinstance(gate.get("enforced_by"), dict) or not gate["enforced_by"].get("job"):
            findings.append(f"{gid}: enforced_by must name the job that enforces this rule")
            continue
        usable.append(gate)
    return findings, usable


def _forward(
    gates: list[dict[str, Any]], jobs: dict[str, list[str]], root: pathlib.Path, index: str
) -> list[str]:
    """Forward: does each gate point at a job, step, or file that exists? `index` is the
    registry as the project named it, for a finding that says where to go."""
    findings: list[str] = []
    for gate in gates:
        gid, enforced = gate["id"], gate["enforced_by"]
        job = str(enforced["job"])
        if job not in jobs:
            findings.append(
                f"{gid}: points at job {job!r}, which no workflow defines — rename it in"
                f" {index}, or add the job to a workflow under .github/workflows"
            )
        elif gate["kind"] == "step":
            step = enforced.get("step")
            if not step or str(step) not in jobs[job]:
                findings.append(f"{gid}: job {job!r} has no step {step!r}")
        elif gate["kind"] == "test":
            files = enforced.get("tests") or []
            if not isinstance(files, list) or not files:
                findings.append(f"{gid}: kind 'test' must list test files")
            else:
                findings += [
                    f"{gid}: {name} is not a file pytest collects (test_*.py or *_test.py)"
                    " — a kind: test row names what the harness runs"
                    for name in files
                    if not _collected(str(name))
                ]
                findings += [
                    f"{gid}: no such file {name}"
                    for name in files
                    if not _is_file(root / str(name))
                ]
        if enforced.get("tests") and gate["kind"] != "test":
            # `kind` decides who runs the gate: only `test` is run by the harness,
            # and only `test` has its files looked for above. A row listing tests
            # under any other kind is a gate nothing runs, still counted by the
            # index — one word changed took the reference harness from 43 pass to
            # 42 with every reader green (self-audit round 2, 2026-08-31).
            findings.append(
                f"{gid}: kind {gate['kind']!r} lists tests — nothing runs them, "
                "and nothing checks that they are there"
            )
    return findings


def _partition(
    gates: list[dict[str, Any]], root: pathlib.Path, tests_dir: pathlib.Path, index: str
) -> list[str]:
    """Back (tests): every test file is claimed, and claimed by exactly one gate. A
    finding names the row to add or change in `index`, the registry as the project named
    it — a stranger reads the finding before the file (self-audit round 22, F7)."""
    if not tests_dir.is_dir():
        return []
    claims: dict[str, list[str]] = {}
    for gate in gates:
        for name in gate["enforced_by"].get("tests") or []:
            claims.setdefault(str(name), []).append(gate["id"])

    # What pytest collects by default: `test_*.py` and `*_test.py`, in every
    # directory under the tests root — a file in `tests/unit/` ran on every push
    # and was in no gate's partition (self-audit, 2026-08-31).
    on_disk = {
        _shown(path.relative_to(root).as_posix())
        for path in _walk(tests_dir)
        if _collected(path.name)
    }
    findings = [
        f"no gate claims this test file: {name} — add a row to {index} with kind: test and"
        f" enforced_by: {{job: <the job that runs it>, tests: [{name}]}}, or add it to a"
        " row's tests"
        for name in sorted(on_disk - claims.keys())
    ]
    findings += [
        f"the index claims a file that is gone: {name} — take it out of that row's tests in"
        f" {index}, or restore the file"
        for name in sorted(claims.keys() - on_disk)
    ]
    findings += [
        f"the partition is broken — {name} is claimed by {sorted(owners)}"
        for name, owners in sorted(claims.items())
        if len(owners) > 1
    ]
    return findings


def _read_registry(registry: pathlib.Path) -> tuple[list[str], list[object]]:
    """Read the index. Unreadable or malformed is a finding, not an excuse to skip."""
    try:
        document = load(registry.read_text(encoding="utf-8"))
    except UnicodeDecodeError as error:
        return [f"{registry.name} could not be read — not UTF-8 ({error.reason})"], []
    except OSError as error:
        return [f"{registry.name} could not be read — {error.strerror or error}"], []
    except SubsetError as error:
        return [f"{registry.name} could not be read — {error}"], []
    if not isinstance(document, dict) or not isinstance(document.get("gates"), list):
        return [f"{registry.name} must have a 'gates' key holding a list"], []
    return [], document["gates"]


OUTSIDE = (
    "scaffold.json names {key} {path}, which leads outside the project — a checker "
    "pointed out of the tree judges files this project does not own"
)


def _inside(root: pathlib.Path, path: pathlib.Path) -> bool:
    """Is `path` still inside the tree this scanner was pointed at?

    The installer was taught this in an earlier round — fourteen files landed outside the
    destination through a `tools` symlink — and the readers were never asked the same
    question. A `scaffold.json` path starting with `/` or climbing with `..` walked out of
    the project, judged files it does not own, and printed them under a path no reviewer
    can open; an absolute one also made `relative_to` raise, so the misconfiguration
    answered with a traceback (self-audit round 13, 2026-09-01).
    """
    return path.resolve().is_relative_to(root.resolve())


MISCONFIGURED = (
    "scaffold.json names {key} {path}, which is not there — a configured path that "
    "is missing is a broken configuration, not nothing to check"
)


MISSHAPEN = (
    "scaffold.json gives {key} {value}, which is not {want} — a configured value of the "
    "wrong shape is a broken configuration, not a value"
)


def _configured_path(config: dict[str, object], key: str, default: str) -> tuple[str | None, str]:
    """The path configured under `key`, or `None` and the finding saying it is not a path.

    `scaffold.json.default` ships the shape of every key it declares and nothing held a
    project to it. A path written as a list, a number or `null` reached `root / value`
    and left a raw `TypeError` and exit 1 — the code that means *findings* — out of a
    scanner that had judged nothing (self-audit round 17, 2026-09-01).
    """
    value = config.get(key, default)
    if isinstance(value, str):
        return value, ""
    return None, MISSHAPEN.format(key=key, value=json.dumps(value)[:40], want="a string")


def _config_text(path: pathlib.Path) -> str:
    """`scaffold.json`'s text, or the third answer. Every scanner routes the files it
    judges around undecodable bytes; the configuration beside them was still read bare
    and died of a traceback (self-audit round 3, 2026-09-01)."""
    try:
        return path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError) as problem:
        print(f"cannot read the tree: {_shown(path)}: {problem}", file=sys.stderr)
        raise SystemExit(2) from problem


def _config(path: pathlib.Path) -> dict[str, object]:
    """The project's `scaffold.json`, or the third answer saying why it is not one.

    Round 3 wrapped the *read* of this file and stopped one line short of the parse, so a
    configuration that is malformed, empty, or saved with a byte-order mark — and one that
    parses to a list, a string or `null` rather than an object — was still a raw traceback
    and exit 1, the code that means *findings*, out of a scanner that had judged nothing
    (self-audit round 17, 2026-09-01). A file nobody can read as a configuration is the
    same answer as one nobody can decode: no verdict, said plainly.
    """
    if not path.is_file():
        return {}
    try:
        config = json.loads(_config_text(path))
    except json.JSONDecodeError as problem:
        print(
            f"cannot read the tree: {_shown(path)}: not JSON — "
            f"{problem.msg}, line {problem.lineno}",
            file=sys.stderr,
        )
        raise SystemExit(2) from problem
    if not isinstance(config, dict):
        print(
            f"cannot read the tree: {_shown(path)}: not an object — a configuration "
            f"names keys, and this one holds {json.dumps(config)[:40]}",
            file=sys.stderr,
        )
        raise SystemExit(2)
    return config


def _index(root: pathlib.Path) -> tuple[tuple[pathlib.Path, dict[str, object]] | None, int]:
    """The index to read and the configuration beside it, or why there is nothing to read."""
    config_path = root / "scaffold.json"
    config = _config(config_path)
    declared, wrong = _configured_path(config, "gates_path", "gates.yaml")
    if declared is None:
        print(f"gates-registry-total: {wrong}")
        return None, 1
    registry = root / declared
    if not _inside(root, registry):
        print("gates-registry-total: " + OUTSIDE.format(key="gates_path", path=declared))
        return None, 1
    if registry.is_file():
        return (registry, config), 0
    # An index the project named and does not have is a broken configuration,
    # not "no index yet" — the same two answers every scaffold path gives.
    if "gates_path" in config:
        print("gates-registry-total: " + MISCONFIGURED.format(key="gates_path", path=declared))
        return None, 1
    print(f"NA: no {declared} — this rule reads {READS}")
    return None, 0


def _back(
    gates: list[dict[str, Any]], root: pathlib.Path, config: dict[str, object], index: str
) -> list[str]:
    """The tests half, or the sentence saying why `tests_path` could not be read."""
    named, wrong = _configured_path(config, "tests_path", "tests")
    if named is None:
        return [wrong]
    tests_dir = root / named
    if not _inside(root, tests_dir):
        return [OUTSIDE.format(key="tests_path", path=named)]
    if "tests_path" in config and not tests_dir.is_dir():
        # The same rule `gates_path` is held to, and the one place it was not: on a
        # brownfield the test-file half of this gate is the whole first-day wall
        # (627 of django's 772 findings), and a `tests_path` pointing at nothing
        # made all of it vanish with no sentence — the cheapest move, and a silent
        # one (self-audit round 26, 2026-09-05).
        return [MISCONFIGURED.format(key="tests_path", path=named)]
    return _partition(gates, root, tests_dir, index)


def _judge(root: pathlib.Path) -> int:
    if not root.is_dir():
        # NA means "this project has nothing of that kind"; a root that is not
        # there has no project to say it about, and answering the second with
        # the first is a green over nothing (self-audit round 2, 2026-08-31).
        print(f"cannot read the tree: {_shown(root)} is not a directory", file=sys.stderr)
        return 2
    found, code = _index(root)
    if found is None:
        return code
    registry, config = found
    # The registry as the project named it, for every finding that says where to go.
    index = _shown(registry.relative_to(root).as_posix())

    findings, rows = _read_registry(registry)
    if not findings:
        shape, gates = _gate_findings(rows)
        findings += shape
        if not gates and not shape:
            findings.append(f"{registry.name} lists no gates — an empty index enforces nothing")

        jobs, unreadable, clashes, toothless = workflow_jobs(root)
        findings += [f"a workflow could not be read — {problem}" for problem in unreadable]
        findings += clashes
        findings += _forward(gates, jobs, root, index)
        findings += [
            f"{gate['id']}: {toothless[str(gate['enforced_by']['job'])]} — a gate whose job "
            "cannot turn the build red is a row in the index and nothing else"
            for gate in gates
            if str(gate["enforced_by"]["job"]) in toothless
        ]
        findings += [
            f"{gate['id']}: {toothless[key]} — a gate whose step cannot turn the build "
            "red is a row in the index and nothing else"
            for gate in gates
            if gate["kind"] == "step"
            and (key := f"{gate['enforced_by']['job']}:{gate['enforced_by'].get('step')}")
            in toothless
        ]

        covered = {str(gate["enforced_by"]["job"]) for gate in gates}
        # The first finding a stranger sees from a fresh install is this one, and it said
        # `give it one` without saying where or what shape (self-audit round 22, F7).
        findings += [
            f"job with no gate in the index: {job} — add a row to {index}: id, title,"
            f" kind: job, severity, enforced_by: {{job: {job}}}"
            for job in sorted(set(jobs) - covered)
        ]
        scans, why_not = _overlay_scans(root)
        if why_not:
            findings.append(f"the overlay could not be read — {why_not}")
        carried = {str(gate["id"]) for gate in gates}
        findings += [
            f"scan {gid} in {OVERLAY} has no row in {index} — the doctor runs it on every"
            f" push and the index does not carry it; add a row: id: {gid}, title, kind: job,"
            " severity, enforced_by: {job: <the job that runs the doctor>}"
            for gid in sorted(scans - carried)
        ]
        findings += _back(gates, root, config, index)

    for finding in findings:
        print(f"gates-registry-total: {_shown(finding)}")
    return 1 if findings else 0


def main(root: pathlib.Path) -> int:
    """The verdict, or the third answer when the tree cannot be read."""
    try:
        return _judge(root)
    except _UnreadableError as problem:
        print(f"cannot read the tree: {problem}", file=sys.stderr)
        return 2


def _named_root(args: list[str]) -> str | None:
    """`DIR` out of `DIR`, `--root DIR` or `--root=DIR`; None for anything else.

    Anything else is nothing, an option, `--root` with nothing after it, or a root named
    twice: two roots that differ would leave the report silently about one of them.
    """
    if args[:1] == ["--root"]:
        args = args[1:]
    elif len(args) == 1 and args[0].startswith("--root="):
        args = [args[0][len("--root=") :]]
    if len(args) != 1 or args[0][:1] in {"", "-"}:
        return None
    return args[0]


def _root_from_argv(argv: list[str]) -> pathlib.Path | None:
    """The project named once on the command line, resolved; None is a misuse (exit 2).

    `--root` is the spelling the doctor and `preflight.py` take, and the doctor's own
    docstring promised it of every tool here while every scanner answered it with a usage
    line (F-0025, 2026-12-29).
    """
    named = _named_root(argv[1:])
    return pathlib.Path(named).resolve() if named else None


if __name__ == "__main__":
    _root = _root_from_argv(sys.argv)
    if _root is None:
        print("usage: scan_gates_registry.py <root> | --root DIR", file=sys.stderr)
        sys.exit(2)
    sys.exit(main(_root))
