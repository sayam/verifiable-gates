"""gate: image-digest-pinned — a base image is pinned by digest, not only by tag.

A tag can be re-pointed, and then the image that passed the tests is not the image
that was deployed. Pinning also needs someone moving the pins — the title says
"and Dependabot moves it", so a judged Dockerfile with no `docker` ecosystem in
`.github/dependabot.yml` is a finding: a digest nobody moves is a vulnerability
kept on ice. That half was delegated to another gate and checked nowhere, and
`FROM scratch` — the empty image, which has no digest to pin — was a finding
(self-audit, 2026-08-31).

Dockerfile instructions are case-insensitive, and an image can enter a build
through `COPY --from=<image>` as well as `FROM` — an outside audit on 2026-08-29
found a lowercase `from` and an unpinned `COPY --from=` both passing a scanner
that read only uppercase `FROM` lines. So the instruction is matched in any case,
flags such as `--platform=` are stepped over so the token judged is the image, and
`COPY --from=` is judged by the same rule.

A project that has not named its Dockerfiles gets the default, `Dockerfile` at
the root — and any other `Dockerfile*` in the tree is reported rather than passed
over, whether or not the default is there: an outside audit on 2026-08-30 planted an
unpinned `Dockerfile.prod` and an unpinned `docker/Dockerfile`, each alone, and
both answered "no Dockerfile" — NA means nothing to check, not nothing looked at.
The sweep then ran only when the default was absent, so a pinned root `Dockerfile`
beside an unpinned `Dockerfile.test` was a pass over a file never read, while the
`reads:` sentence below said every unnamed one is swept (2026-12-27). It is now.
A project that *has* named its Dockerfiles has decided; other files are its own.
So is a file the project's own git ignores: the sweep asks `git check-ignore` and
skips what comes back, because telling a project to name `node_modules/pkg/Dockerfile`
under `dockerfiles` is advice it cannot act on (2026-09-06).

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
import shutil
import subprocess
import sys

# Characters a finding line may not carry, and what is printed instead. The C0 controls
# and DEL break the line grammar or the terminal; the C1 range does the same through a
# terminal that reads 8-bit escapes; the bidi and zero-width formats reorder or hide what
# a reader is looking at. Anything else — every language's letters — is left alone.

# What this scanner reads, in one sentence — the catalogue's `reads:` for its rule is
# held equal to this, `--rules` prints it, and every NA below is built from it. A Go
# project read `nothing to check yet` about files it would never have (self-audit
# round 22, 2026-09-04): an NA says what the rule reads, and "yet" is not a word in it.
READS = (
    "the FROM lines of the root Dockerfile (scaffold.json dockerfiles), .github/dependabot.yml "
    "for a docker ecosystem, and — when the project named no Dockerfile — every Dockerfile* in "
    "the tree that git does not ignore"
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


# `FROM [--flag=value ...] <image> [AS <stage>]` — flags are skipped, not judged.
FROM_LINE = re.compile(r"^[ \t]*FROM[ \t]+(?:--\S+[ \t]+)*(\S+)", re.MULTILINE | re.IGNORECASE)
STAGE = re.compile(r"^[ \t]*FROM[ \t]+.*?[ \t]+AS[ \t]+(\S+)", re.MULTILINE | re.IGNORECASE)
# `COPY --from=<image-or-stage>` pulls an image into the build exactly as FROM does.
COPY_FROM = re.compile(
    r"^[ \t]*COPY[ \t]+(?:--\S+[ \t]+)*?--from=(\S+)", re.MULTILINE | re.IGNORECASE
)
DIGEST = re.compile(r"@sha256:[0-9a-f]{64}$")
# `scratch` is the empty starting image — nothing is pulled, so there is nothing to pin.
SCRATCH = "scratch"
DOCKER_ECOSYSTEM = re.compile(r"""package-ecosystem\s*:\s*["']?docker["']?\s*$""", re.MULTILINE)
# A YAML comment runs from a `#` at the start of a line, or after whitespace, to the end of
# the line — and Dependabot reads none of it. Searched over the raw text, the pattern above
# counted `# package-ecosystem: docker` as a mover and refused `package-ecosystem: docker
# # moves the base image`, a real entry with a note behind it (2026-12-27). Comments are
# blanked before the search, so what is judged is what Dependabot would read.
YAML_COMMENT = re.compile(r"(?:^|(?<=\s))#[^\n]*", re.MULTILINE)
NO_MOVER = (
    "no `package-ecosystem: docker` in .github/dependabot.yml — a digest nobody moves is a "
    "vulnerability kept on ice"
)


class _UnreadableError(Exception):
    """Bytes nobody can decode, or a tree nobody can walk. No verdict — never a clean one."""


# **A ceiling on what one file may be.** Nothing here declared one, and the memory a
# scanner uses is a multiple of the largest file it is handed: measured on one 16 MB Python
# file, `list(tokenize.generate_tokens(...))` took 8.7s and **1,010 MB** (2.7 million
# tokens) and `ast.parse` of the same file **1,457 MB** — ×64 and ×90 (self-audit round 19,
# 2026-09-02). A standard runner has 7 GB, so one generated file of about 100 MB ends the
# job by being killed, which CI reports as *the gate failed* — blaming the project for a
# file the tool could not hold. A file above the ceiling is named and gets no verdict, the
# same answer as one nobody can decode; it is read up to the ceiling and no further, so the
# refusal costs the ceiling and never the file.
MAX_FILE_CHARS = 8 * 1024 * 1024


def _text(path: pathlib.Path) -> str:
    """The file's text, or `_UnreadableError` naming it.

    A file that is not UTF-8 made every scanner but the two AST readers die of a raw
    `UnicodeDecodeError` and exit 1 — the code that means findings (self-audit round 3,
    2026-09-01). A byte sequence nobody can decode is the third answer, not a verdict.

    A file **larger than the ceiling** is the same answer for the same reason: it is read up
    to `MAX_FILE_CHARS` and no further, so the refusal costs the ceiling and never the file.
    """
    try:
        with path.open(encoding="utf-8") as handle:
            text = handle.read(MAX_FILE_CHARS + 1)
    except (UnicodeDecodeError, OSError) as problem:
        # `OSError` too: a file the scanner is not allowed to read, or that turned into
        # a directory between the glob and the read, was still a raw traceback after the
        # decode guard landed — the guard was written for the exception in hand rather
        # than for the question (self-audit round 5, 2026-09-01).
        message = f"{_shown(path)}: {problem}"
        raise _UnreadableError(message) from problem
    if len(text) > MAX_FILE_CHARS:
        message = (
            f"{_shown(path)}: larger than the {MAX_FILE_CHARS // 1024 // 1024} MiB this"
            " scanner reads whole"
        )
        raise _UnreadableError(message)
    return text


def _walk(top: pathlib.Path) -> list[pathlib.Path]:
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

    This scanner is the one that walks a whole project, so it **prunes** dotted directories
    instead of filtering them out afterwards. `.git` and `.venv` hold copies of other
    people's Dockerfiles, and a directory nobody judges must not be able to refuse the
    verdict. The filter this replaces read the **absolute** path, so a project checked out
    under any dotted directory — `~/.local/src/app`, and every runner whose workspace has
    one — had every unnamed Dockerfile filtered away and was told `NA: no Dockerfile`
    (self-audit round 19, 2026-09-02).
    """
    trouble: list[OSError] = []
    found: list[pathlib.Path] = []
    for parent, directories, names in os.walk(top, onerror=trouble.append):
        directories[:] = [name for name in directories if not name.startswith(".")]
        found += [pathlib.Path(parent) / name for name in names]
    # A `top` that is not there is nothing to walk, which the caller reports as N/A — the
    # answer it gave before. "Not there" and "there and closed to me" are different things.
    blocked = [problem for problem in trouble if not isinstance(problem, FileNotFoundError)]
    if blocked:
        raise _UnreadableError(
            "; ".join(f"{_shown(bad.filename)}: {bad.strerror}" for bad in blocked)
        )
    return sorted(found)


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
        config = json.loads(_text(path))
    except json.JSONDecodeError as problem:
        raise _UnreadableError(
            f"{_shown(path)}: not JSON — {problem.msg}, line {problem.lineno}"
        ) from problem
    if not isinstance(config, dict):
        raise _UnreadableError(
            f"{_shown(path)}: not an object — a configuration names keys, "
            f"and this one holds {json.dumps(config)[:40]}"
        )
    return config


def _nothing_moves_the_pins(root: pathlib.Path) -> bool:
    config = root / ".github" / "dependabot.yml"
    return not (config.is_file() and DOCKER_ECOSYSTEM.search(YAML_COMMENT.sub("", _text(config))))


UNNAMED = (
    "{path} is a Dockerfile scaffold.json does not name — name it under `dockerfiles`, "
    "or it is never judged"
)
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


def _configured_list(
    config: dict[str, object], key: str, default: list[str]
) -> tuple[list[str] | None, str]:
    """The names configured under `key`, or `None` and the finding saying they are not names.

    A list written as a single string was iterated **one character at a time**, so the
    project's configuration was read as a set of one-letter names: nonsense findings at
    best, and where the list is a set of exemptions, the `*` among those letters matched
    every path there is and the gate answered `pass` over a tree with a real violation in
    it (self-audit round 17, 2026-09-01).
    """
    value = config.get(key, default)
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return value, ""
    return None, MISSHAPEN.format(key=key, value=json.dumps(value)[:40], want="a list of strings")


# The one question this scanner asks of another program, and how long it may take to
# answer. A scanner that hangs is a runner nobody gets back, and this answer only ever
# shortens a list of findings — it never decides a file the project named.
GIT_TIMEOUT = 10


def _ignored(root: pathlib.Path, paths: list[pathlib.Path]) -> set[str]:
    """Of `paths`, the ones this project's own git ignores, as paths relative to `root`.

    The sweep below reports every `Dockerfile*` in a tree that named none, and it pruned
    dotted directories only. Measured on a scratch project (2026-09-06): a `.gitignore`
    holding `node_modules/` and `vendor/` stopped neither, so two vendored Dockerfiles were
    reported with the advice *name it under `dockerfiles`* — advice that, if taken, puts
    somebody else's file under a rule this project cannot fix.

    git is **asked** rather than `.gitignore` read, because that file is not the rule: the
    patterns come from every directory in the path, from `.git/info/exclude` and from the
    user's global file, and reading one of them would be a second, quieter answer beside
    the one the project already trusts. `check-ignore` consults the index too, so a file
    the project **tracks** is not ignored however the patterns read — which is exactly the
    sentence this scanner wants to say.

    When git cannot answer — not installed, not a repository (exit 128), or too slow —
    every candidate is reported, which is what this scanner did before. The safe side of
    this question is the noisy one: the sweep exists so that a Dockerfile nobody named
    cannot pass unseen, and a missing git must not turn that into silence.

    The conversation is in **bytes**, not text: a file name this machine cannot decode
    arrives as a surrogate, and handing that to a text-mode pipe raises
    `UnicodeEncodeError` out of `subprocess` itself — which is neither `OSError` nor a
    `SubprocessError`, so it would have escaped the guard below and taken the whole scan
    down. `tests/test_checks_behaviour.py` plants exactly such a name and was red on the
    first draft of this function (2026-09-06). `-z` makes git print the names unquoted,
    so what comes back is the same bytes that went in.
    """
    git = shutil.which("git")
    if not paths or git is None:
        return set()
    asked = [path.relative_to(root).as_posix() for path in paths]
    try:
        answer = subprocess.run(  # noqa: S603 — argv is built here, from constants and a path
            [git, "-C", str(root), "check-ignore", "--stdin", "-z"],
            input=b"\0".join(os.fsencode(name) for name in asked) + b"\0",
            capture_output=True,
            check=False,
            timeout=GIT_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    # 0 = some of them are ignored, 1 = none are. Anything else is git declining to
    # answer the question, not an answer of "nothing is ignored".
    if answer.returncode not in {0, 1}:
        return set()
    return {os.fsdecode(raw) for raw in answer.stdout.split(b"\0") if raw}


def _unnamed(root: pathlib.Path, judged: list[pathlib.Path]) -> list[str]:
    """Every `Dockerfile*` in the tree but the ones being judged, when the project named none.

    Hidden directories (`.git`, `.venv`) hold copies of other things, and so do the
    vendored ones a project's own git ignores (`node_modules/`, `vendor/`). The default
    `Dockerfile` at the root, when it is there, is judged by its lines and is not unnamed.
    """
    found = [
        path
        for path in _walk(root)
        if path.is_file() and path.name.startswith("Dockerfile") and path not in judged
    ]
    ignored = _ignored(root, found)
    return [
        UNNAMED.format(path=_shown(path.relative_to(root)))
        for path in found
        if path.relative_to(root).as_posix() not in ignored
    ]


def _unpinned(root: pathlib.Path, path: pathlib.Path) -> list[str]:
    """Every image one Dockerfile pulls in without a digest."""
    text = _text(path)
    # A stage name is an alias for the *subsequent* lines, the reference's word: declared
    # below the line that uses it, the token is an image. `FROM example AS one` over
    # `FROM scratch AS example` was excused by a name collected from the whole file
    # (2026-12-27). Both patterns anchor at the line start, so a FROM is never below its
    # own `AS`, and `FROM one AS one` is judged as the image it pulls.
    declared = [(stage.start(), stage.group(1).lower()) for stage in STAGE.finditer(text)]
    refs = [("FROM", hit.start(), hit.group(1)) for hit in FROM_LINE.finditer(text)]
    refs += [("COPY --from", hit.start(), hit.group(1)) for hit in COPY_FROM.finditer(text)]
    return [
        f"{_shown(path.relative_to(root))}: {how} {ref}"
        for how, at, ref in refs
        # A stage name is a local alias, not an image — and names are also
        # case-insensitive. A bare stage *index* (`--from=0`) is one too.
        if ref.lower() not in {*(name for where, name in declared if where < at), SCRATCH}
        and not ref.isdigit()
        and not DIGEST.search(ref)
    ]


def _declared(root: pathlib.Path) -> tuple[list[str] | None, bool, int]:
    """The names to judge, whether the project chose them, and the code when there are none.

    A project that has not configured the bundle is not a misuse — the names below fall
    back to their default, and a default that is not there reports NA. A name the project
    *wrote* and does not have is the opposite case: a broken configuration, reported as a
    finding — an outside audit on 2026-08-29 planted a `scaffold.json` pointing at a
    Dockerfile that did not exist beside a dirty one that did, and the answer was
    "nothing to check".
    """
    config_path = root / "scaffold.json"
    config = _config(config_path)
    names, wrong = _configured_list(config, "dockerfiles", ["Dockerfile"])
    if names is None:
        print(f"image-digest-pinned: {wrong}")
        return None, False, 1
    outside = [n for n in names if not _inside(root, root / n)]
    if outside:
        print("image-digest-pinned: " + OUTSIDE.format(key="dockerfiles", path=outside))
        return None, False, 1
    return names, "dockerfiles" in config, 0


def _judge(root: pathlib.Path) -> int:
    if not root.is_dir():
        # NA means "this project has nothing of that kind"; a root that is not
        # there has no project to say it about, and answering the second with
        # the first is a green over nothing (self-audit round 2, 2026-08-31).
        print(f"cannot read the tree: {_shown(root)} is not a directory", file=sys.stderr)
        return 2
    names, chosen, code = _declared(root)
    if names is None:
        return code
    dockerfiles = [root / n for n in names if (root / n).is_file()]
    # A name the project wrote down and does not have is judged, not skipped.
    findings: list[str] = [
        MISCONFIGURED.format(key="dockerfiles", path=n)
        for n in names
        if chosen and not (root / n).is_file()
    ]
    if not chosen:
        findings += _unnamed(root, dockerfiles)
    if not dockerfiles and not findings:
        print(f"NA: no Dockerfile — this rule reads {READS}")
        return 0

    for path in dockerfiles:
        findings += _unpinned(root, path)
    if dockerfiles and _nothing_moves_the_pins(root):
        findings.append(NO_MOVER)

    for finding in findings:
        print(f"image-digest-pinned: {_shown(finding)}")
    return 1 if findings else 0


def main(root: pathlib.Path) -> int:
    """The verdict, or the third answer when a file cannot be decoded."""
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
        print("usage: scan_dockerfile_digest.py <root> | --root DIR", file=sys.stderr)
        sys.exit(2)
    sys.exit(main(_root))
