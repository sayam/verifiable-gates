"""gate: csp-no-inline — templates carry no inline handler, style, or script.

Under a `'self'`-only Content Security Policy the browser blocks these **silently**;
there is no server-side error to notice. So the check has to read the files rather
than wait for a symptom — the way a browser reads them: attributes in any case,
at a line's start as after a space, a tag read to its `>` on whatever line that
is, and comments blanked first, because a comment explains rather than runs.

exit 0 = clean or N/A · 1 = findings · 2 = called wrongly

Role: decider — it answers pass or fail with an exit code, and it ships as a
standalone file; its evidence is a planted violation and a clean tree in
`tests/test_checks_behaviour.py`.
"""

from __future__ import annotations

import html
import json
import os
import pathlib
import re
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
    ".html, .htm, .jinja, .jinja2 and .j2 templates under app/templates (scaffold.json "
    "templates_path)"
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


# HTML is case-insensitive and the browser blocks `ONCLICK=` exactly as it blocks
# `onclick=` — two of these four read lowercase only until an outside audit on
# 2026-08-30 planted uppercase attributes and a `<STYLE>` element and got exit 0.
# An attribute can open a line — `<button` then `onclick=` on the next, at
# column 0 — or follow a `/`; a pattern that wanted whitespace before it read
# neither (outside audit, 2026-08-31). Text merely *mentioning* the words stays
# a finding on purpose: without parsing, reading it as safe is the wrong guess.
# The browser also lets the `=` sit on the line after the attribute's name
# (`onclick` ⏎ `="go()"`), reads `&#106;avascript:` in an `href` as `javascript:`
# (entities are decoded inside an attribute value — and only there: `&lt;script&gt;`
# in text is text), and treats a `<!--` that never closes as a comment to the end
# of the file. Each was misread by a per-line pattern on the raw text (self-audit,
# 2026-08-31). An attribute is read inside a tag and nowhere else: `<p>Set style=compact
# in preferences.</p>` was *inline style=*, prose read as markup (replayed from the
# 0.10.0 bundle, 2026-12-27). A finding's line is the line its attribute name starts on.
ATTRIBUTE_PATTERNS = (
    (
        re.compile(r"(?:^|[\s\"'/])(?P<at>on\w+)\s*=", re.IGNORECASE | re.MULTILINE),
        "inline handler (on*=)",
    ),
    (re.compile(r"(?:^|[\s\"'/])(?P<at>style)\s*=", re.IGNORECASE | re.MULTILINE), "inline style="),
    (re.compile(r"(?P<at>javascript:)", re.IGNORECASE), "javascript: URI"),
)
STYLE_OPEN = re.compile(r"(?P<at><style\b)", re.IGNORECASE)
# A tag, from `<name` to its `>`, with a `>` inside a quoted value not ending it, and an
# unclosed tag running to the end of the file — the browser's read, and the one place an
# attribute can be.
TAG = re.compile(r"""<[A-Za-z](?:[^>"']|"[^"]*"|'[^']*')*(?:>|\Z)""")
# A `<script` tag can close on a later line — `<script` then `type="module">` —
# and a per-line pattern that wanted the `>` on the same line read past it
# (outside audit, 2026-08-31). The tag is read to its `>` wherever that is.
SCRIPT_OPEN = re.compile(r"<script\b", re.IGNORECASE)
# `\b` holds between `-` and `s`, so `data-src=` read as `src=` and a `<script>` with code
# in it passed (replayed from the 0.10.0 bundle, 2026-12-27): an attribute name is not the
# tail of another.
SRC_IN_TAG = re.compile(r"(?<![\w-])src\s*=", re.IGNORECASE)
ENTITY = re.compile(r"&(?:#[0-9]+|#[xX][0-9a-fA-F]+|[A-Za-z][A-Za-z0-9]*);?")
COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)
ATTRIBUTE_VALUE = re.compile(r"""=\s*(?:"[^"]*"|'[^']*')""")
# What a browser serves as a template: the suffixes Jinja and Flask projects use.
TEMPLATE_SUFFIXES = frozenset({".html", ".htm", ".jinja", ".jinja2", ".j2"})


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
    """
    trouble: list[OSError] = []
    found: list[pathlib.Path] = []
    for parent, _directories, names in os.walk(top, onerror=trouble.append):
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


def _without_comments(text: str) -> str:
    """Comments blanked, newlines kept — `<!-- onclick= -->` explains, it does not run."""
    return COMMENT.sub(lambda match: re.sub(r"[^\n]", " ", match.group()), text)


def _values_decoded(text: str) -> str:
    """Every quoted attribute value with its entities decoded, the way the browser reads
    it before it looks for a scheme — a control character an *entity* produced is dropped,
    so `java&#10;script:` reads as the browser reads it and a `&#10;` cannot move a line;
    the file's own newlines stay. Dropping every control character in the value took the
    literal newline of `title="first\\nsecond"` with it, and the `style=` on the next line
    was reported one line early (replayed from the 0.10.0 bundle, 2026-12-27). The text
    outside the quotes is untouched."""

    def entity(match: re.Match[str]) -> str:
        return re.sub(r"[\x00-\x1f]", "", html.unescape(match.group()))

    return ATTRIBUTE_VALUE.sub(lambda value: ENTITY.sub(entity, value.group()), text)


def _line(text: str, position: int) -> int:
    return text.count("\n", 0, position) + 1


def _attribute_hits(text: str) -> set[tuple[int, str]]:
    """Every attribute-level finding, read inside the tags of the comment-blanked text.

    Each tag is decoded on its own, so a `&quot;` inside a value cannot reshape the tag
    before it is found; decoding only ever drops characters an entity produced, so the
    newlines before a match are the file's own and the line is counted from them.
    """
    hits: set[tuple[int, str]] = set()
    for tag in TAG.finditer(text):
        decoded = _values_decoded(tag.group())
        before = _line(text, tag.start())
        for pattern, label in ATTRIBUTE_PATTERNS:
            hits |= {
                (before + decoded.count("\n", 0, match.start("at")), label)
                for match in pattern.finditer(decoded)
            }
    return hits


def _script_lines(text: str) -> list[int]:
    """The line of every `<script` whose tag, read to its `>`, names no `src=`."""
    found: list[int] = []
    for match in SCRIPT_OPEN.finditer(text):
        close = text.find(">", match.end())
        tag = text[match.end() : close] if close != -1 else text[match.end() :]
        if not SRC_IN_TAG.search(tag):
            found.append(text.count("\n", 0, match.start()) + 1)
    return found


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


def _templates_dir(root: pathlib.Path) -> tuple[pathlib.Path | None, int]:
    """Where to look, or why there is nothing to look at — with the exit code for that."""
    config_path = root / "scaffold.json"
    # A project that has not configured the bundle is not a misuse — the paths
    # below fall back to their defaults, and a default that is not there reports
    # NA. A path the project *named* and does not have is the opposite case: a
    # broken configuration, reported as a finding — an outside audit on
    # 2026-08-29 planted a `scaffold.json` pointing at a Dockerfile that did not
    # exist beside a dirty one that did, and the answer was "nothing to check".
    config = _config(config_path)
    named, wrong = _configured_path(config, "templates_path", "app/templates")
    if named is None:
        print(f"csp-no-inline: {wrong}")
        return None, 1
    templates = root / named
    if not _inside(root, templates):
        print("csp-no-inline: " + OUTSIDE.format(key="templates_path", path=named))
        return None, 1
    if templates.is_dir():
        return templates, 0
    if "templates_path" in config:
        print(
            "csp-no-inline: "
            + MISCONFIGURED.format(key="templates_path", path=templates.relative_to(root))
        )
        return None, 1
    print(f"NA: no {templates.relative_to(root)} — this rule reads {READS}")
    return None, 0


def _judge(root: pathlib.Path) -> int:
    if not root.is_dir():
        # NA means "this project has nothing of that kind"; a root that is not
        # there has no project to say it about, and answering the second with
        # the first is a green over nothing (self-audit round 2, 2026-08-31).
        print(f"cannot read the tree: {_shown(root)} is not a directory", file=sys.stderr)
        return 2
    templates, code = _templates_dir(root)
    if templates is None:
        return code

    paths = [path for path in _walk(templates) if path.suffix in TEMPLATE_SUFFIXES]
    # A directory that is there and holds nothing this scanner reads is not a
    # clean project — it is a project this scanner cannot see, which the manifest's
    # own words forbid reporting as checked: "A rule the tool cannot check must not
    # look like a rule it checked." A Go project's `app/` came back `[ pass]`
    # (self-audit round 8, 2026-09-01).
    if not paths:
        print(f"NA: no template under {templates.relative_to(root)} — this rule reads {READS}")
        return 0

    findings: list[str] = []
    for path in paths:
        text = _without_comments(_text(path))
        hits = _attribute_hits(text)
        hits |= {
            (_line(text, match.start("at")), "inline <style>")
            for match in STYLE_OPEN.finditer(text)
        }
        hits |= {(lineno, "inline <script>") for lineno in _script_lines(text)}
        findings += [
            f"{_shown(path.relative_to(root))}:{lineno} {label}" for lineno, label in sorted(hits)
        ]

    for finding in findings:
        print(f"csp-no-inline: {_shown(finding)}")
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
        print("usage: scan_templates_inline.py <root> | --root DIR", file=sys.stderr)
        sys.exit(2)
    sys.exit(main(_root))
