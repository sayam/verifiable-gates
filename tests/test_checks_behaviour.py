"""Each scanner is shown a project that violates it and one that does not.

A scanner that returns 0 for everything is indistinguishable from a clean
project, and that is the failure mode nobody notices: CI stays green and the
report says there is nothing to report. So every scanner gets a **pair** — one
tree that breaks its rule, one that keeps it, differing in exactly the thing the
scanner is about.

The third case matters as much as the first two: **not-applicable must not read
as clean**. Pointed at a project with no Dockerfile, a scanner prints `NA:` and
exits 0, and that has to be visible in the output. Otherwise a whole class of
"we never looked" gets filed under "we looked and it was fine".
"""

from __future__ import annotations

import ast
import importlib
import json
import re
import shutil
import subprocess
import sys
import time
from typing import TYPE_CHECKING, Any, NamedTuple, cast

import bundle
import pytest

from verifiable_gates.checks import (
    scan_adr_index,
    scan_dockerfile_digest,
    scan_entrypoint_debug,
    scan_gates_registry,
    scan_install_pinning,
    scan_service_layer,
    scan_templates_inline,
    scan_workflow_pinning,
    scan_write_discipline,
)

if TYPE_CHECKING:
    import pathlib
    from types import ModuleType


class Case(NamedTuple):
    """A scanner plus the smallest pair of trees that tells its two answers apart."""

    module: Any
    dirty: dict[str, str]
    clean: dict[str, str]
    config: dict[str, Any] | None
    gate: str


def build(
    root: pathlib.Path, files: dict[str, str], config: dict[str, Any] | None = None
) -> pathlib.Path:
    """Write a tiny project tree. `config` becomes scaffold.json when given."""
    if config is not None:
        (root / "scaffold.json").write_text(json.dumps(config), encoding="utf-8")
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


MOVER = {
    ".github/dependabot.yml": (
        "version: 2\nupdates:\n  - package-ecosystem: docker\n    directory: /\n"
        "    schedule: {interval: weekly}\n"
    )
}
PINNED_ACTION = "jobs:\n  a:\n    steps:\n      - uses: actions/checkout@" + "a" * 40 + " # v4\n"
FLOATING_ACTION = "jobs:\n  a:\n    steps:\n      - uses: actions/checkout@v4\n"
CLEAN_ENTRYPOINT = (
    '"""No debug=True here — the words in this string must not trip it."""\n'
    "app = object()\napp.run()\n"
)
FLOATING_INSTALL = "jobs:\n  a:\n    steps:\n      - run: pip install ruff\n"
PINNED_INSTALL = (
    "jobs:\n  a:\n    steps:\n"
    "      # pip install ruff <- a comment must not count\n"
    "      - run: pip install --require-hashes -r pins/dev/requirements.txt\n"
)

CASES = [
    pytest.param(
        Case(
            scan_workflow_pinning,
            {".github/workflows/ci.yml": FLOATING_ACTION},
            {".github/workflows/ci.yml": PINNED_ACTION},
            None,
            "actions-sha-pinned",
        ),
        id="workflow-pinning",
    ),
    pytest.param(
        Case(
            scan_dockerfile_digest,
            {"Dockerfile": "FROM python:3.13-slim\n", **MOVER},
            {"Dockerfile": "FROM python@sha256:" + "b" * 64 + "\n", **MOVER},
            {"dockerfiles": ["Dockerfile"]},
            "image-digest-pinned",
        ),
        id="dockerfile-digest",
    ),
    pytest.param(
        Case(
            scan_entrypoint_debug,
            {"run.py": "app = object()\napp.run(debug=True)\n"},
            {"run.py": CLEAN_ENTRYPOINT},
            {"entrypoints": ["run.py"]},
            "no-debug-entrypoint",
        ),
        id="entrypoint-debug",
    ),
    pytest.param(
        Case(
            scan_install_pinning,
            {".github/workflows/ci.yml": FLOATING_INSTALL},
            {".github/workflows/ci.yml": PINNED_INSTALL},
            None,
            "ci-tools-hash-pinned",
        ),
        id="install-pinning",
    ),
    pytest.param(
        Case(
            scan_service_layer,
            {"app/services/todos.py": "from flask import request\n"},
            {"app/services/todos.py": "from flask import current_app\n"},
            {"services_path": "app/services"},
            "logic-knows-no-http",
        ),
        id="service-layer",
    ),
    pytest.param(
        Case(
            scan_templates_inline,
            {"app/templates/x.html": '<button onclick="go()">go</button>\n'},
            {"app/templates/x.html": '<button data-go="1">go</button>\n'},
            {"templates_path": "app/templates"},
            "csp-no-inline",
        ),
        id="templates-inline",
    ),
    pytest.param(
        Case(
            scan_write_discipline,
            {"app/routes.py": "db.session.delete(row)\n"},
            {"app/routes.py": "cache.delete(key)\nrow.deleted_at = now()\n"},
            {"src_path": "app", "purge_paths": ["app/purge.py"]},
            "delete-means-soft-delete",
        ),
        id="write-discipline",
    ),
]


@pytest.mark.parametrize("case", CASES)
def test_a_scanner_finds_the_violation(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], case: Case
) -> None:
    root = build(tmp_path, case.dirty, case.config)
    assert case.module.main(root) == 1, "the violating tree was reported as clean"
    assert case.gate in capsys.readouterr().out, "the finding does not name its gate"


@pytest.mark.parametrize("case", CASES)
def test_a_scanner_stays_quiet_on_a_clean_tree(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], case: Case
) -> None:
    """The other direction — a rule that fires on everything is not a rule."""
    root = build(tmp_path, case.clean, case.config)
    assert case.module.main(root) == 0, "a clean tree was reported as a violation"
    assert case.gate not in capsys.readouterr().out


# Nothing configured, nothing at the default path: N/A. A key the project wrote
# itself is a different case, judged below.
NOT_APPLICABLE = [
    pytest.param(scan_workflow_pinning, id="no-workflows"),
    pytest.param(scan_dockerfile_digest, id="no-dockerfile"),
    pytest.param(scan_entrypoint_debug, id="no-entrypoint"),
    pytest.param(scan_install_pinning, id="nothing-that-installs"),
    pytest.param(scan_service_layer, id="no-service-layer"),
    pytest.param(scan_templates_inline, id="no-templates"),
    pytest.param(scan_write_discipline, id="no-source"),
    pytest.param(scan_adr_index, id="no-adrs"),
]


@pytest.mark.parametrize("module", NOT_APPLICABLE)
def test_nothing_to_check_says_so_out_loud(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    module: Any,  # noqa: ANN401 — the parameter is a module object
) -> None:
    """Silence would file "we never looked" under "we looked and it was fine"."""
    root = build(tmp_path, {}, {"_comment": "nothing named"})
    assert module.main(root) == 0
    assert capsys.readouterr().out.startswith("NA:"), "a not-applicable run must announce itself"


# A path the project named in scaffold.json and does not have. An outside audit
# on 2026-08-29 planted `"dockerfiles": ["docker/Dockerfile"]` beside a dirty
# `Dockerfile` at the root and got `NA: no Dockerfile`, exit 0 — one wrong line
# of configuration had turned "checked and clean" into "nothing to check" with
# the same exit code. A configured path that is missing is a broken
# configuration, and a broken configuration is a finding.
class Misconfigured(NamedTuple):
    """A scanner, a path the project named and does not have, and the tree beside it."""

    module: Any
    config: dict[str, Any]
    files: dict[str, str]
    gate: str


MISCONFIGURED = [
    pytest.param(
        Misconfigured(
            scan_dockerfile_digest,
            {"dockerfiles": ["docker/Dockerfile"]},
            {"Dockerfile": "FROM python:3.13-slim\n"},
            "image-digest-pinned",
        ),
        id="dockerfile-named-elsewhere",
    ),
    pytest.param(
        Misconfigured(
            scan_entrypoint_debug,
            {"entrypoints": ["serve.py"]},
            {"run.py": "app = object()\napp.run(debug=True)\n"},
            "no-debug-entrypoint",
        ),
        id="entrypoint-named-elsewhere",
    ),
    pytest.param(
        Misconfigured(
            scan_service_layer,
            {"services_path": "src/services"},
            {"app/services/todos.py": "from flask import request\n"},
            "logic-knows-no-http",
        ),
        id="services-named-elsewhere",
    ),
    pytest.param(
        Misconfigured(
            scan_templates_inline,
            {"templates_path": "src/templates"},
            {"app/templates/x.html": '<button onclick="go()">go</button>\n'},
            "csp-no-inline",
        ),
        id="templates-named-elsewhere",
    ),
    pytest.param(
        Misconfigured(
            scan_write_discipline,
            {"src_path": "src"},
            {"app/routes.py": "db.session.delete(row)\n"},
            "delete-means-soft-delete",
        ),
        id="source-named-elsewhere",
    ),
    pytest.param(
        Misconfigured(
            scan_adr_index,
            {"adr_path": "docs/decisions"},
            {"docs/adr/0002-b.md": "# 0002\n"},
            "adr-index-complete",
        ),
        id="adrs-named-elsewhere",
    ),
]


@pytest.mark.parametrize("case", MISCONFIGURED)
def test_a_configured_path_that_is_missing_is_a_finding_not_na(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], case: Misconfigured
) -> None:
    """The dirty tree at the default path is beside the point: the config is wrong."""
    root = build(tmp_path, case.files, case.config)
    (key, named), *_ = case.config.items()
    named = named[0] if isinstance(named, list) else named
    assert case.module.main(root) == 1, "a path the project named and does not have was excused"
    out = capsys.readouterr().out
    assert not out.startswith("NA:"), "a broken configuration was reported as nothing to check"
    assert out.startswith(f"{case.gate}: "), "the finding does not name its gate"
    assert key in out, "the finding does not name the configuration key"
    assert named in out, "the finding does not say which path is missing"


@pytest.mark.parametrize("where", ["Dockerfile.prod", "docker/Dockerfile", "deploy/Dockerfile.web"])
def test_an_unnamed_dockerfile_away_from_the_root_is_not_nothing(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], where: str
) -> None:
    """No scaffold.json, no root Dockerfile, one somewhere else: that is a finding, not NA."""
    root = build(tmp_path, {where: "FROM python:3.13-slim\n"})
    assert scan_dockerfile_digest.main(root) == 1
    out = capsys.readouterr().out
    assert where in out
    assert "name it under `dockerfiles`" in out


def test_a_dockerfile_under_a_hidden_directory_is_somebody_elses(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`.venv/…/Dockerfile` is a copy of something else — still NA."""
    root = build(tmp_path, {".venv/lib/x/Dockerfile": "FROM python:3.13-slim\n"})
    assert scan_dockerfile_digest.main(root) == 0
    assert capsys.readouterr().out.startswith("NA:")


# -------------------------------- the sweep asks git which files are this project's
#
# The sweep above reports every `Dockerfile*` in a tree that named none, and it pruned
# dotted directories only. Measured on a scratch project (2026-09-06): a `.gitignore`
# holding `node_modules/` and `vendor/` stopped neither, and both vendored copies came
# back with *name it under `dockerfiles`* — advice that, taken, puts somebody else's
# file under a rule the project cannot fix. git is asked because the patterns live in
# more places than one file, and because its answer already knows that a tracked file
# is the project's whatever the patterns say.


def _git(root: pathlib.Path, *args: str) -> None:
    """git in `root` — the tests below need a repository that has an opinion."""
    binary = shutil.which("git")
    assert binary, "these tests ask git what this project ignores"
    subprocess.run(  # noqa: S603 — git from shutil.which, args are test literals
        [binary, *args], cwd=root, check=True, capture_output=True, timeout=60
    )


def _repository(root: pathlib.Path, ignore: str) -> pathlib.Path:
    """`root`, made a repository that ignores `ignore`."""
    (root / ".gitignore").write_text(ignore, encoding="utf-8")
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "nobody@example.invalid")
    _git(root, "config", "user.name", "Nobody")
    return root


def test_a_dockerfile_this_project_ignores_is_not_its_own(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A vendored copy under an ignored directory is nothing to check, not a finding."""
    root = _repository(
        build(tmp_path, {"node_modules/pkg/Dockerfile": "FROM node:20\n"}), "node_modules/\n"
    )
    assert scan_dockerfile_digest.main(root) == 0
    assert capsys.readouterr().out.startswith("NA:")


def test_an_ignored_dockerfile_does_not_hide_the_one_beside_it(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Dropping the vendored copy must not drop the project's own unnamed Dockerfile."""
    files = {
        "node_modules/pkg/Dockerfile": "FROM node:20\n",
        "docker/Dockerfile": "FROM python:3.13-slim\n",
    }
    root = _repository(build(tmp_path, files), "node_modules/\n")
    assert scan_dockerfile_digest.main(root) == 1
    out = capsys.readouterr().out
    assert "docker/Dockerfile" in out
    assert "node_modules" not in out, "a file the project ignores is not its own to name"


def test_a_dockerfile_the_project_tracks_is_its_own_whatever_the_patterns_say(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`git add -f` says this one is ours; the ignore line is about the rest of the directory."""
    root = _repository(
        build(tmp_path, {"vendor/kept/Dockerfile": "FROM python:3.13-slim\n"}), "vendor/\n"
    )
    _git(root, "add", "-f", "vendor/kept/Dockerfile")
    assert scan_dockerfile_digest.main(root) == 1
    assert "vendor/kept/Dockerfile" in capsys.readouterr().out


def test_a_tree_that_is_no_repository_is_swept_the_way_it_always_was(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """git answers 128 here. The sweep exists to prevent silence, so it stays noisy."""
    root = build(tmp_path, {"node_modules/pkg/Dockerfile": "FROM node:20\n"})
    assert scan_dockerfile_digest.main(root) == 1
    assert "node_modules/pkg/Dockerfile" in capsys.readouterr().out


def test_with_no_git_to_ask_every_dockerfile_is_reported(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A machine with no git is the same case as a tree with no repository."""
    root = _repository(
        build(tmp_path, {"node_modules/pkg/Dockerfile": "FROM node:20\n"}), "node_modules/\n"
    )
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    assert scan_dockerfile_digest.main(root) == 1
    assert "node_modules/pkg/Dockerfile" in capsys.readouterr().out


def test_a_git_that_does_not_answer_in_time_leaves_the_sweep_as_it_was(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The question is an optimisation of a finding list; it may not become a verdict."""
    root = _repository(
        build(tmp_path, {"node_modules/pkg/Dockerfile": "FROM node:20\n"}), "node_modules/\n"
    )

    def _slow(*_args: object, **_kwargs: object) -> None:
        raise subprocess.TimeoutExpired(cmd="git", timeout=1)

    monkeypatch.setattr(subprocess, "run", _slow)
    assert scan_dockerfile_digest.main(root) == 1
    assert "node_modules/pkg/Dockerfile" in capsys.readouterr().out


def test_a_project_that_named_its_dockerfiles_has_decided(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """With `dockerfiles` written down, a `Dockerfile.prod` beside it is the project's own."""
    files = {
        "Dockerfile": "FROM python@sha256:" + "b" * 64 + "\n",
        "Dockerfile.prod": "FROM python:3.13-slim\n",
        **MOVER,
    }
    root = build(tmp_path, files, {"dockerfiles": ["Dockerfile"]})
    assert scan_dockerfile_digest.main(root) == 0
    assert "Dockerfile.prod" not in capsys.readouterr().out


def test_a_dockerfile_named_and_present_beside_one_named_and_missing_judges_both(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """One missing name is a finding on its own; it does not hide the file that is there."""
    pinned = "FROM python@sha256:" + "b" * 64 + "\n"
    config = {"dockerfiles": ["Dockerfile", "docker/Dockerfile"]}
    root = build(tmp_path, {"Dockerfile": pinned, **MOVER}, config)
    assert scan_dockerfile_digest.main(root) == 1
    out = capsys.readouterr().out
    assert "docker/Dockerfile" in out
    assert out.count("image-digest-pinned:") == 1, "the pinned file that exists is clean"


# ------------------------------------- three reads of image-digest-pinned (F-0038)
#
# Replayed from the 0.10.0 bundle on a synthetic tree (2026-12-27): a `dependabot.yml`
# that was one comment counted as a mover; a stage declared *below* a FROM excused it;
# and the sweep for an unnamed `Dockerfile*` did not run when the root one was there,
# while the `reads:` sentence the bundle prints says it does.


@pytest.mark.parametrize(
    ("dependabot", "code"),
    [
        pytest.param("# package-ecosystem: docker\n", 1, id="a-file-that-is-one-comment"),
        pytest.param(
            "version: 2\nupdates:\n  # - package-ecosystem: docker\n"
            "  - package-ecosystem: pip\n    directory: /\n",
            1,
            id="a-commented-out-entry-beside-a-real-one",
        ),
        pytest.param(
            "version: 2\nupdates:\n  - package-ecosystem: docker  # moves the base image\n"
            "    directory: /\n",
            0,
            id="a-real-entry-with-a-trailing-comment",
        ),
    ],
)
def test_a_comment_in_dependabot_yml_is_not_a_mover_and_does_not_hide_one(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], dependabot: str, code: int
) -> None:
    """A `#` line is what Dependabot does not read; a trailing `#` is what it does read past."""
    files = {"Dockerfile": PINNED_IMAGE, ".github/dependabot.yml": dependabot}
    root = build(tmp_path, files, {"dockerfiles": ["Dockerfile"]})
    assert scan_dockerfile_digest.main(root) == code
    out = capsys.readouterr().out
    assert ("package-ecosystem: docker" in out) == (code == 1), out


@pytest.mark.parametrize(
    ("dockerfile", "named"),
    [
        pytest.param(
            "FROM example AS one\nFROM scratch AS example\n",
            "FROM example",
            id="a-stage-declared-below-the-from-that-uses-it",
        ),
        pytest.param(
            "FROM scratch AS a\nCOPY --from=later /x /y\nFROM scratch AS later\n",
            "COPY --from later",
            id="a-stage-declared-below-the-copy-that-uses-it",
        ),
        pytest.param("FROM one AS one\n", "FROM one", id="a-stage-named-after-its-own-image"),
    ],
)
def test_a_stage_name_excuses_only_the_lines_below_its_declaration(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], dockerfile: str, named: str
) -> None:
    """The reference gives a stage name to *subsequent* FROM and COPY --from lines — above
    the declaration the token is an image, and an image is judged."""
    root = build(tmp_path, {"Dockerfile": dockerfile, **MOVER}, {"dockerfiles": ["Dockerfile"]})
    assert scan_dockerfile_digest.main(root) == 1
    assert named in capsys.readouterr().out


def test_a_stage_declared_above_still_excuses_the_lines_below_it(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The control: the same two lines the other way round are what a stage name is for."""
    dockerfile = "FROM scratch AS example\nFROM example AS one\nCOPY --from=example /x /y\n"
    root = build(tmp_path, {"Dockerfile": dockerfile, **MOVER}, {"dockerfiles": ["Dockerfile"]})
    assert scan_dockerfile_digest.main(root) == 0
    assert capsys.readouterr().out == ""


def test_an_unnamed_dockerfile_beside_the_root_one_is_still_reported(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`reads:` says *when the project named no Dockerfile — every Dockerfile\\* in the tree*;
    the code swept only when the root one was absent too, so `Dockerfile.test` passed under a
    green root Dockerfile. The root one is judged, not reported as unnamed."""
    files = {"Dockerfile": PINNED_IMAGE, "Dockerfile.test": "FROM other:latest\n", **MOVER}
    root = build(tmp_path, files)
    assert scan_dockerfile_digest.main(root) == 1
    out = capsys.readouterr().out
    assert "Dockerfile.test" in out
    assert "name it under `dockerfiles`" in out
    assert out.count("image-digest-pinned:") == 1, "the judged root Dockerfile is not unnamed"


def test_the_root_dockerfile_alone_and_unnamed_is_clean_when_pinned(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The control: the default alone, with its mover, is a pass and not its own finding."""
    root = build(tmp_path, {"Dockerfile": PINNED_IMAGE, **MOVER})
    assert scan_dockerfile_digest.main(root) == 0
    assert capsys.readouterr().out == ""


def test_a_candidate_list_with_some_entrypoints_present_is_not_misconfigured(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`entrypoints` lists candidates, so one absent name is fine while another exists."""
    config = {"entrypoints": ["run.py", "wsgi.py"]}
    root = build(tmp_path, {"run.py": CLEAN_ENTRYPOINT}, config)
    assert scan_entrypoint_debug.main(root) == 0
    assert capsys.readouterr().out == ""


# --------------------------------------------- an exemption covers only its case
#
# Two exemptions read wider than the case they were written for — an outside
# audit on 2026-08-29 planted a line inside each and got a clean exit.


@pytest.mark.parametrize(
    ("command", "exit_code"),
    [
        ("pip install --no-deps --no-build-isolation -e .", 0),
        ("pip install --no-deps --no-build-isolation ./tools", 0),
        ("pip install --no-deps --no-build-isolation -e .[dev]", 0),
        ("pip install --no-deps --no-build-isolation --index-url https://mirror.example -e .", 0),
        ("pip install --no-deps --no-build-isolation -e . && pytest -q", 0),
        # Without `--no-build-isolation` pip fetches the build backend from the
        # index, unhashed — the same fetch `python -m build` makes (2026-08-30).
        ("pip install --no-deps -e .", 1),
        # The audit's line: both halves present, and a package fetched anyway.
        ("pip install --no-deps --no-build-isolation requests .", 1),
        ("pip install --no-deps --no-build-isolation . requests", 1),
        ("pip install --no-deps --no-build-isolation -r requirements.txt .", 1),
        ("pip install --no-deps --no-build-isolation -e . ; pip install requests", 1),
        ("pip install --no-deps", 1),
    ],
    ids=lambda value: value if isinstance(value, str) else str(value),
)
def test_the_local_install_exemption_needs_every_target_to_be_local(
    tmp_path: pathlib.Path, command: str, exit_code: int
) -> None:
    """`--no-deps` plus a local target excuses a line only when nothing else is on it."""
    root = build(
        tmp_path, {".github/workflows/ci.yml": f"jobs:\n  a:\n    steps:\n      - run: {command}\n"}
    )
    assert scan_install_pinning.main(root) == exit_code, command


@pytest.mark.parametrize(
    ("command", "exit_code"),
    [
        # pip's global options sit before the subcommand; the release job's own
        # line was the first of these and passed for five releases (2026-08-30).
        ("pip --python sbom-env/bin/python install dist/*.whl", 1),
        ("pip --python sbom-env/bin/python install --require-hashes -r pins/x.txt", 0),
        ("pip --python sbom-env/bin/python install --no-deps --no-build-isolation ./dist/*.whl", 0),
        ("pip -q --no-cache-dir install ruff", 1),
        ("pip --python=.venv/bin/python install ruff", 1),
        ("python -m pip install ruff", 1),
        # A build backend is a tool CI installs for itself — with no `pip` on the line.
        ("python -m build tagged --outdir dist", 1),
        ("python3 -m build .", 1),
        ("pyproject-build .", 1),
        ("python -m build --no-isolation tagged --outdir dist", 0),
        # pipx resolves from the index like pip does.
        ("pipx install ruff", 1),
        ("pipx run ruff check .", 1),
        # Not an install at all.
        ("python -m build_docs", 0),
        ("echo pip-audit install", 0),
        ("cp installer/pip install.log", 0),
        # Review of 2026-08-30: interpreter spellings with a minor version, the
        # subcommand found after an option value that contains `install`, and
        # build's documented short flag.
        ("pip3.13 install ruff", 1),
        ("python3.13 -m build .", 1),
        ("pip --python /opt/installer/bin/python install --no-deps --no-build-isolation .", 0),
        ("python -m build -n tagged --outdir dist", 0),
        ("pip " + "--x=y " * 40 + "download ruff", 0),
        # Outside replay of 0.10.0 (2026-12-27, F-0032): a wheel by URL is fetched, not
        # copied — only a path is local (VG-35); a requirements file glued to its flag
        # is still a requirements file, and names packages (VG-36).
        ("pip install --no-deps https://example.invalid/test.whl", 1),
        ("pip install --no-deps --no-build-isolation https://example.invalid/test.whl", 1),
        ("pip install --no-deps dist/test.whl", 0),
        ("pip install --no-deps --no-build-isolation -rrequirements.txt .", 1),
        ("pip install --no-deps --no-build-isolation --requirement=requirements.txt .", 1),
        ("pip install --no-deps --no-build-isolation -r requirements.txt .", 1),
        ("pip install --no-deps --no-build-isolation -crequirements.txt .", 1),
    ],
    ids=lambda value: value if isinstance(value, str) else str(value),
)
def test_every_shape_that_reaches_an_index_is_seen(
    tmp_path: pathlib.Path, command: str, exit_code: int
) -> None:
    """A scanner that reads one spelling of `pip install` excuses every other."""
    root = build(
        tmp_path, {".github/workflows/ci.yml": f"jobs:\n  a:\n    steps:\n      - run: {command}\n"}
    )
    assert scan_install_pinning.main(root) == exit_code, command


@pytest.mark.parametrize(
    ("ref", "exit_code"),
    [
        ("docker://alpine@sha256:" + "c" * 64, 0),
        ("./.github/actions/setup", 0),
        # The audit's line: a floating image tag behind a prefix that was exempt whole.
        ("docker://alpine:latest", 1),
        ("docker://ghcr.io/org/tool:1.2", 1),
        ("docker://alpine@sha256:" + "c" * 63, 1),
    ],
    ids=lambda value: value if isinstance(value, str) else str(value),
)
def test_a_docker_step_is_held_to_a_digest_not_excused(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], ref: str, exit_code: int
) -> None:
    """`docker://` runs an image with the job's permissions; a tag on it can move."""
    root = build(
        tmp_path, {".github/workflows/ci.yml": f"jobs:\n  a:\n    steps:\n      - uses: {ref}\n"}
    )
    assert scan_workflow_pinning.main(root) == exit_code, ref
    assert (ref in capsys.readouterr().out) is bool(exit_code)


@pytest.mark.parametrize(
    "line",
    [
        "      - uses: actions/checkout@" + "a" * 40 + "\n",
        "      - uses: actions/checkout@" + "a" * 40 + "  # pinned\n",
        "      - uses: >\n          actions/checkout@" + "a" * 40 + "\n",
    ],
)
def test_a_sha_with_no_version_comment_is_a_pin_nobody_can_read(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], line: str
) -> None:
    """The rule is a SHA *with the version in a comment*; a bare SHA is half of it."""
    body = "jobs:\n  a:\n    steps:\n" + line
    assert scan_workflow_pinning.main(build(tmp_path, {".github/workflows/ci.yml": body})) == 1
    assert "pinned with no version comment" in capsys.readouterr().out


@pytest.mark.parametrize("comment", ["# v4", "# v7.0.1", "#v4", "# 4.2.0 — checkout"])
def test_a_sha_with_its_version_in_a_comment_is_the_whole_rule(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], comment: str
) -> None:
    body = "jobs:\n  a:\n    steps:\n      - uses: actions/checkout@" + "a" * 40 + f" {comment}\n"
    assert scan_workflow_pinning.main(build(tmp_path, {".github/workflows/ci.yml": body})) == 0
    assert capsys.readouterr().out == ""


def test_a_folded_uses_comment_may_sit_beside_the_marker(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`uses: > # v4` then the SHA on the next line — one step to the platform,
    wherever the fold put the comment."""
    body = "jobs:\n  a:\n    steps:\n      - uses: > # v4\n          actions/checkout@"
    body += "a" * 40 + "\n"
    assert scan_workflow_pinning.main(build(tmp_path, {".github/workflows/ci.yml": body})) == 0
    assert capsys.readouterr().out == ""


def test_a_docker_digest_needs_no_version_comment(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A digest names the image itself; the version-comment half is the action rule's."""
    body = "jobs:\n  a:\n    steps:\n      - uses: docker://alpine@sha256:" + "0" * 64 + "\n"
    assert scan_workflow_pinning.main(build(tmp_path, {".github/workflows/ci.yml": body})) == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("quote", ['"', "'"])
def test_a_quoted_uses_value_is_judged_without_its_quotes(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], quote: str
) -> None:
    """`uses: "actions/checkout@<sha>"` is pinned; the closing quote is not part of the ref."""
    sha = "a" * 40
    pinned = f"jobs:\n  a:\n    steps:\n      - uses: {quote}actions/checkout@{sha}{quote} # v4\n"
    floating = f"jobs:\n  a:\n    steps:\n      - uses: {quote}actions/checkout@v4{quote}\n"
    good = build(tmp_path / "p", {".github/workflows/ci.yml": pinned})
    assert scan_workflow_pinning.main(good) == 0
    assert capsys.readouterr().out == ""
    bad = build(tmp_path / "f", {".github/workflows/ci.yml": floating})
    assert scan_workflow_pinning.main(bad) == 1
    assert "actions/checkout@v4" in capsys.readouterr().out


@pytest.mark.parametrize("marker", [">", "|", ">-", "|-"])
def test_a_folded_uses_names_its_action_not_the_fold_marker(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], marker: str
) -> None:
    """`uses: >` then the action on the next line — the finding has to name the action."""
    body = f"jobs:\n  a:\n    steps:\n      - uses: {marker}\n          actions/checkout@v4\n"
    assert scan_workflow_pinning.main(build(tmp_path, {".github/workflows/ci.yml": body})) == 1
    out = capsys.readouterr().out
    assert "actions/checkout@v4" in out
    assert ": >" not in out
    assert ": |" not in out


def test_a_folded_uses_that_is_pinned_is_clean(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    body = "jobs:\n  a:\n    steps:\n      - uses: >\n          actions/checkout@" + "a" * 40
    body += " # v4\n"
    assert scan_workflow_pinning.main(build(tmp_path, {".github/workflows/ci.yml": body})) == 0
    assert "actions-sha-pinned" not in capsys.readouterr().out


def test_a_fold_marker_with_nothing_after_it_is_reported_as_itself(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A dangling `uses: >` at end of file: not a traceback, and still not pinned."""
    body = "jobs:\n  a:\n    steps:\n      - uses: >\n"
    assert scan_workflow_pinning.main(build(tmp_path, {".github/workflows/ci.yml": body})) == 1
    assert ": >" in capsys.readouterr().out


# ------------------------------------------------------------ composite actions
#
# A step moved into `.github/actions/<name>/action.yml` runs with the calling
# workflow's permissions and used to be out of both pinning scanners' sight: an
# outside audit on 2026-08-29 planted a floating `uses:` and an unpinned
# `pip install` there and got exit 0 from each. The workflow that calls the
# action is clean on its own, so a scanner that read only `workflows/` had
# nothing to report.

ACTION = ".github/actions/setup/action.yml"
CALLER = {
    ".github/workflows/ci.yml": "jobs:\n  a:\n    steps:\n      - uses: ./.github/actions/setup\n"
}
COMPOSITE_HEAD = "name: setup\nruns:\n  using: composite\n  steps:\n"


class Composite(NamedTuple):
    """A pinning scanner and the composite-action step that breaks or keeps its rule."""

    module: Any
    dirty: str
    clean: str
    gate: str


COMPOSITE = [
    pytest.param(
        Composite(
            scan_workflow_pinning,
            "    - uses: actions/checkout@v4\n",
            "    - uses: actions/checkout@" + "a" * 40 + " # v4\n",
            "actions-sha-pinned",
        ),
        id="workflow-pinning",
    ),
    pytest.param(
        Composite(
            scan_install_pinning,
            "    - run: pip install ruff\n      shell: bash\n",
            "    - run: pip install --require-hashes -r pins/requirements.txt\n      shell: bash\n",
            "ci-tools-hash-pinned",
        ),
        id="install-pinning",
    ),
]


@pytest.mark.parametrize("case", COMPOSITE)
def test_a_composite_action_is_judged_like_the_workflow_that_calls_it(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], case: Composite
) -> None:
    root = build(tmp_path, {**CALLER, ACTION: COMPOSITE_HEAD + case.dirty})
    assert case.module.main(root) == 1, "a step hidden in a composite action was not judged"
    out = capsys.readouterr().out
    assert out.startswith(f"{case.gate}: "), "the finding does not name its gate"
    assert ACTION in out, "the finding does not say which action file it is in"


@pytest.mark.parametrize("case", COMPOSITE)
def test_a_clean_composite_action_is_left_alone(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], case: Composite
) -> None:
    root = build(tmp_path, {**CALLER, ACTION: COMPOSITE_HEAD + case.clean})
    assert case.module.main(root) == 0, "a pinned composite action was reported"
    assert case.gate not in capsys.readouterr().out


@pytest.mark.parametrize("case", COMPOSITE)
def test_a_composite_action_alone_is_something_to_check(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], case: Composite
) -> None:
    """No `workflows/` directory at all, but an action file: that is not N/A."""
    root = build(tmp_path, {ACTION: COMPOSITE_HEAD + case.dirty})
    assert case.module.main(root) == 1
    assert not capsys.readouterr().out.startswith("NA:")


OUTSIDE_ACTION = "ci/actions/setup/action.yml"
OUTSIDE_CALLER = {
    ".github/workflows/ci.yml": "jobs:\n  a:\n    steps:\n      - uses: ./ci/actions/setup\n"
}


@pytest.mark.parametrize("case", COMPOSITE)
def test_a_local_action_outside_dot_github_is_read_too(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], case: Composite
) -> None:
    """GitHub runs `uses: ./ci/actions/setup` like any other — so it is read like any other."""
    root = build(tmp_path, {**OUTSIDE_CALLER, OUTSIDE_ACTION: COMPOSITE_HEAD + case.dirty})
    assert case.module.main(root) == 1, "a local action outside .github/ was not judged"
    assert OUTSIDE_ACTION in capsys.readouterr().out


@pytest.mark.parametrize("case", COMPOSITE)
def test_an_action_calling_an_action_is_followed(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], case: Composite
) -> None:
    """A clean action that calls a dirty one, one level down and spelled `action.yaml`."""
    files = {
        **OUTSIDE_CALLER,
        OUTSIDE_ACTION: COMPOSITE_HEAD + "    - uses: ./ci/actions/inner\n",
        "ci/actions/inner/action.yaml": COMPOSITE_HEAD + case.dirty,
    }
    assert case.module.main(build(tmp_path, files)) == 1
    assert "ci/actions/inner/action.yaml" in capsys.readouterr().out


@pytest.mark.parametrize("marker", [">", "|", ">-"])
@pytest.mark.parametrize("case", COMPOSITE)
def test_a_folded_local_uses_is_followed_like_a_plain_one(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], case: Composite, marker: str
) -> None:
    """`uses: >` then `./ci/actions/setup` on the next line names the same action GitHub runs."""
    caller = f"jobs:\n  a:\n    steps:\n      - uses: {marker}\n          ./ci/actions/setup\n"
    files = {".github/workflows/ci.yml": caller, OUTSIDE_ACTION: COMPOSITE_HEAD + case.dirty}
    assert case.module.main(build(tmp_path, files)) == 1, "a folded local action was not followed"
    assert OUTSIDE_ACTION in capsys.readouterr().out


@pytest.mark.parametrize("case", COMPOSITE)
def test_a_local_uses_after_another_key_of_its_flow_mapping_is_followed(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], case: Composite
) -> None:
    """`- {name: setup, uses: ./ci/actions/setup}` names the same action as `- uses: ./…`;
    the `uses` reader of both scanners wanted the key first (2026-12-27, VG-17's shape)."""
    caller = "jobs:\n  a:\n    steps:\n      - {name: setup, uses: ./ci/actions/setup}\n"
    files = {".github/workflows/ci.yml": caller, OUTSIDE_ACTION: COMPOSITE_HEAD + case.dirty}
    assert case.module.main(build(tmp_path, files)) == 1, "a flow-mapping local action unread"
    assert OUTSIDE_ACTION in capsys.readouterr().out


@pytest.mark.parametrize("case", COMPOSITE)
def test_a_local_action_that_does_not_exist_is_nothing_to_read(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], case: Composite
) -> None:
    """`uses: ./nowhere` with no file behind it: GitHub's problem, not a traceback here."""
    caller = {".github/workflows/ci.yml": "jobs:\n  a:\n    steps:\n      - uses: ./nowhere\n"}
    assert case.module.main(build(tmp_path, caller)) == 0
    assert case.gate not in capsys.readouterr().out


# ------------------------------------------- the bundle's own starting workflow
#
# Installed into an empty directory, the bundle writes `.github/workflows/gates.yml`
# and `gates.yaml`; the two pinning scans then said `pass` on the workflow it had
# just written — nothing of the project's measured (outside audit, 2026-08-30).
# The registry scan is different on purpose: the shipped index is real content
# that has to be true about itself, and `tests/test_box_opens_true.py` holds it
# to *pass*, never NA, so an absent index cannot look like a satisfied one.

TEMPLATE = (bundle.BUNDLE / "ci-template.yml").read_text(encoding="utf-8")
DEFAULT_REGISTRY = (bundle.BUNDLE / "gates.yaml.default").read_text(encoding="utf-8")
STARTING = {".github/workflows/gates.yml": TEMPLATE, "gates.yaml": DEFAULT_REGISTRY}
OWN_SCANNERS = [
    pytest.param(scan_workflow_pinning, id="workflow-pinning"),
    pytest.param(scan_install_pinning, id="install-pinning"),
]


@pytest.mark.parametrize("scanner", OWN_SCANNERS)
def test_the_untouched_starting_workflow_is_nothing_of_yours(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], scanner: ModuleType
) -> None:
    assert scanner.main(build(tmp_path, STARTING)) == 0
    out = capsys.readouterr().out
    assert out.startswith("NA:"), out
    assert "bundle's own" in out


@pytest.mark.parametrize("scanner", OWN_SCANNERS)
def test_a_starting_workflow_with_a_line_added_is_the_projects_and_is_judged(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], scanner: ModuleType
) -> None:
    """One floating action appended: no longer the bundle's, and red for it or not NA."""
    edited = TEMPLATE + "      - uses: evil/act@v1\n      - run: pip install ruff\n"
    files = {**STARTING, ".github/workflows/gates.yml": edited}
    assert scanner.main(build(tmp_path, files)) == 1
    assert not capsys.readouterr().out.startswith("NA:")


@pytest.mark.parametrize("scanner", OWN_SCANNERS)
def test_a_starting_workflow_with_a_flow_mapping_step_added_is_the_projects(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], scanner: ModuleType
) -> None:
    """The same two steps written as flow mappings — `- {uses: …}`, `- {run: …}` — are steps
    the platform runs, and the workflow is the project's. An outside replay of 0.10.0 found
    both gates answering `NA … the bundle's own starting workflow, untouched` over them
    (2026-12-27, F-0032 / VG-16): the step counter read `- key:` lines only."""
    edited = TEMPLATE + "      - {uses: evil/act@v1}\n      - {run: pip install ruff}\n"
    files = {**STARTING, ".github/workflows/gates.yml": edited}
    assert scanner.main(build(tmp_path, files)) == 1
    out = capsys.readouterr().out
    assert "nothing of yours" not in out, "a flow-mapping step added is still an edit"


@pytest.mark.parametrize("scanner", OWN_SCANNERS)
def test_a_starting_workflow_whose_pin_was_loosened_is_judged(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], scanner: ModuleType
) -> None:
    """The one edit that matters most is not the bundle's any more — and is not NA."""
    loosened = re.sub(r"actions/checkout@[0-9a-f]{40}", "actions/checkout@v7", TEMPLATE)
    files = {**STARTING, ".github/workflows/gates.yml": loosened}
    code = scanner.main(build(tmp_path, files))
    out = capsys.readouterr().out
    assert "nothing of yours" not in out, "an edited starting workflow is the project's"
    if scanner is scan_workflow_pinning:
        assert code == 1
        assert "actions/checkout@v7" in out
    else:
        # The loosened pin is a `uses:`, not an install line: this scanner read the
        # project's workflow and judged nothing in it, and says that — a different
        # NA from "the bundle's own, untouched".
        assert code == 0
        assert out.startswith("NA: read"), out


# ---------------------------------------------------------------- the ADR index
#
# Four findings from one scanner, so each gets its own case rather than sharing
# the pair above: a shared case would prove one of them and imply the rest.

ADR_BODY = "# 0001 — a decision\n"
ADR_CONFIG = {"adr_path": "docs/adr"}


def test_adr_index_reports_a_record_missing_from_the_index(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    files = {"docs/adr/0001-a.md": ADR_BODY, "docs/adr/README.md": "| index |\n"}
    assert scan_adr_index.main(build(tmp_path, files, ADR_CONFIG)) == 1
    assert "missing from the index" in capsys.readouterr().out


def test_adr_index_reports_an_index_entry_whose_file_is_gone(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    files = {
        "docs/adr/0001-a.md": ADR_BODY,
        "docs/adr/README.md": "[0001](0001-a.md) [0002](0002-gone.md)\n",
    }
    assert scan_adr_index.main(build(tmp_path, files, ADR_CONFIG)) == 1
    assert "file that is gone" in capsys.readouterr().out


def test_adr_index_reports_two_records_with_one_number(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`0001-a.md` and `0001-b.md`: a dict keyed by number kept one and lost the other silently."""
    files = {
        "docs/adr/0001-a.md": "# a\n",
        "docs/adr/0001-b.md": "# b\n",
        "docs/adr/README.md": "- [0001](0001-a.md)\n- [0001](0001-b.md)\n",
    }
    assert scan_adr_index.main(build(tmp_path, files)) == 1
    out = capsys.readouterr().out
    assert "number used twice: 0001-a.md, 0001-b.md" in out
    # Two records of one number, both listed, is the index being honest about the disk —
    # not a row listed twice (the control for the twice read, written first, 2026-12-27).
    assert "the index lists" not in out, out


def test_adr_index_reports_a_gap_in_the_numbering(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    files = {
        "docs/adr/0001-a.md": ADR_BODY,
        "docs/adr/0003-c.md": ADR_BODY,
        "docs/adr/README.md": "[0001](0001-a.md) [0003](0003-c.md)\n",
    }
    assert scan_adr_index.main(build(tmp_path, files, ADR_CONFIG)) == 1
    assert "gap in the numbering" in capsys.readouterr().out


def test_adr_index_reports_records_with_no_index_at_all(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    files = {"docs/adr/0001-a.md": ADR_BODY}
    assert scan_adr_index.main(build(tmp_path, files, ADR_CONFIG)) == 1
    assert "no README.md index" in capsys.readouterr().out


def test_a_complete_adr_index_is_quiet(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    files = {
        "docs/adr/0001-a.md": ADR_BODY,
        "docs/adr/0002-b.md": ADR_BODY,
        "docs/adr/README.md": "[0001](0001-a.md) [0002](0002-b.md)\n",
    }
    assert scan_adr_index.main(build(tmp_path, files, ADR_CONFIG)) == 0
    assert "adr-index-complete" not in capsys.readouterr().out


def test_adr_index_reports_a_link_whose_target_is_gone_though_its_number_is_there(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Replayed 2026-12-27 from the 0.10.0 bundle (the set's VG-01): a row whose link
    pointed at `missing-0002-…` passed, because the index was read as a set of numbers and
    the link target was never compared to a file. The sentence for a gone file existed and
    fired on a number only; it now fires on the target the reader would click."""
    files = {
        "docs/adr/0001-a.md": ADR_BODY,
        "docs/adr/0002-b.md": ADR_BODY,
        "docs/adr/README.md": "[0001](0001-a.md) [0002](missing-0002-b.md)\n",
    }
    assert scan_adr_index.main(build(tmp_path, files, ADR_CONFIG)) == 1
    out = capsys.readouterr().out
    assert "index points at a file that is gone: missing-0002-b.md" in out, out


def test_adr_index_reports_a_row_that_links_to_another_record(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The other way a number and a link disagree: the file is there, and it is somebody
    else's record."""
    files = {
        "docs/adr/0001-a.md": ADR_BODY,
        "docs/adr/0002-b.md": ADR_BODY,
        "docs/adr/README.md": "[0001](0001-a.md) [0002](0001-a.md)\n",
    }
    assert scan_adr_index.main(build(tmp_path, files, ADR_CONFIG)) == 1
    out = capsys.readouterr().out
    assert "index row 0002 links to 0001-a.md, which is not record 0002" in out, out


def test_adr_index_reports_a_row_listed_twice(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Replayed 2026-12-27 (the set's VG-01, second half): the last table row written twice
    passed, because a dict keyed by number kept one copy. The rule says without repeats;
    the count is by target, so two records that share a number and are both listed stay
    what they were (the test above this section)."""
    row = "| 0002 | [A synthetic record](0002-b.md) | Accepted |\n"
    files = {
        "docs/adr/0001-a.md": ADR_BODY,
        "docs/adr/0002-b.md": ADR_BODY,
        "docs/adr/README.md": (
            "| No. | Decision | Status |\n|---|---|---|\n"
            "| 0001 | [A synthetic record](0001-a.md) | Accepted |\n" + row + row
        ),
    }
    assert scan_adr_index.main(build(tmp_path, files, ADR_CONFIG)) == 1
    out = capsys.readouterr().out
    assert "the index lists 0002-b.md twice" in out, out


@pytest.mark.parametrize(
    "target",
    ["https://example.invalid/records/0002", "0002-b.md#decision", "0002-b.md?v=1"],
    ids=["a-scheme", "a-fragment", "a-query"],
)
def test_adr_index_leaves_a_target_it_cannot_judge_or_can_resolve_alone(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], target: str
) -> None:
    """The boundaries of the target read, written first: a target with a scheme is not a
    file this scanner can look for, and a fragment or a query on a file that is there
    still reaches it."""
    files = {
        "docs/adr/0001-a.md": ADR_BODY,
        "docs/adr/0002-b.md": ADR_BODY,
        "docs/adr/README.md": f"[0001](0001-a.md) [0002]({target})\n",
    }
    assert scan_adr_index.main(build(tmp_path, files, ADR_CONFIG)) == 0
    assert capsys.readouterr().out == ""


def test_a_record_whose_suffix_is_in_capitals_is_a_record(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Replayed 2026-12-27 from the 0.10.0 bundle (the set's VG-11): `0006-upper.MD` was
    a record to `FILENAME` (IGNORECASE) and not to the directory read (`suffix == ".md"`),
    so a record the index did not list passed. One notion of a record, in both places."""
    files = {
        "docs/adr/0001-a.md": ADR_BODY,
        "docs/adr/0002-UPPER.MD": ADR_BODY,
        "docs/adr/README.md": "[0001](0001-a.md)\n",
    }
    assert scan_adr_index.main(build(tmp_path, files, ADR_CONFIG)) == 1
    out = capsys.readouterr().out
    assert "missing from the index: 0002-UPPER.MD" in out, out


# ---------------------------------------------------------------- the branches the pairs miss
#
# Coverage found these: each is a decision the scanner makes that the pair above
# never exercises, and every one of them is the part a reader would assume works.


def test_a_declared_purge_module_is_allowed_to_delete_for_real(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The exemption is the whole point — without it the rule would ban deleting at all."""
    files = {"app/purge.py": "db.session.delete(row)\n"}
    config = {"src_path": "app", "purge_paths": ["app/purge.py"]}
    assert scan_write_discipline.main(build(tmp_path, files, config)) == 0
    assert "delete-means-soft-delete" not in capsys.readouterr().out


@pytest.mark.parametrize(
    ("markup", "label"),
    [
        ('<DIV ONCLICK="go()">go</DIV>\n', "inline handler"),
        ('<P STYLE="color:red">x</P>\n', "inline style="),
        ("<STYLE>a {}</STYLE>\n", "inline <style>"),
        ("<style>\na {}\n</style>\n", "inline <style>"),
    ],
)
def test_inline_markup_is_a_finding_in_any_case(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], markup: str, label: str
) -> None:
    """HTML is case-insensitive and the browser blocks `ONCLICK=` exactly as `onclick=`."""
    assert scan_templates_inline.main(build(tmp_path, {"app/templates/x.html": markup})) == 1
    assert label in capsys.readouterr().out


@pytest.mark.parametrize(
    ("markup", "label"),
    [
        ('<button\nonclick="go()">x</button>\n', "inline handler"),
        ('<button\nstyle="color:red">x</button>\n', "inline style="),
        ('<a href="x"/onclick="go()">x</a>\n', "inline handler"),
        ('<script\n  type="module">\nalert(1)\n</script>\n', "inline <script>"),
        ("<div><style\n>a {}</style></div>\n", "inline <style>"),
    ],
)
def test_markup_split_over_lines_is_read_the_way_a_browser_reads_it(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], markup: str, label: str
) -> None:
    """An attribute at column 0 after a wrap, after a `/`, or a tag closing on a later line."""
    assert scan_templates_inline.main(build(tmp_path, {"app/templates/x.html": markup})) == 1
    assert label in capsys.readouterr().out


@pytest.mark.parametrize(
    "markup",
    [
        "<!-- never write onclick= or style= here -->\n<p>x</p>\n",
        "<!-- <script>alert(1)</script> -->\n<p>x</p>\n",
        '<script\n  src="app.js"></script>\n',
        '<script src="app.js"></script>\n',
    ],
)
def test_a_comment_explains_and_a_sourced_script_loads(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], markup: str
) -> None:
    """`<!-- onclick= -->` runs nothing, and `src=` is the allowed shape on any line."""
    assert scan_templates_inline.main(build(tmp_path, {"app/templates/x.html": markup})) == 0
    assert "csp-no-inline" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "markup",
    [
        "<p>Set style=compact in preferences.</p>\n",
        "<p>Never write onclick= by hand; use a listener.</p>\n",
        "<pre>a href=javascript:void(0) is the old idiom</pre>\n",
    ],
    ids=["style-in-prose", "handler-in-prose", "uri-in-prose"],
)
def test_an_attribute_name_in_prose_is_not_an_attribute(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], markup: str
) -> None:
    """Replayed 2026-12-27 from the 0.10.0 bundle (the set's VG-19): `<p>Set style=compact
    in preferences.</p>` was *inline style=*, because the pattern was anchored on
    whitespace and not on being inside a tag. Text is not markup; the control-stays-green
    side, written first (Q3, L-0283)."""
    assert scan_templates_inline.main(build(tmp_path, {"app/templates/x.html": markup})) == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    ("markup", "label"),
    [
        ("<p style=compact>x</p>\n", "inline style="),
        ('<a title="a > b" onclick="go()">x</a>\n', "inline handler"),
        ('<a href="java&#10;script:alert(1)">x</a>\n', "javascript: URI"),
    ],
    ids=["unquoted-in-tag", "gt-inside-a-value", "entity-split-uri"],
)
def test_an_attribute_inside_a_tag_is_still_read(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], markup: str, label: str
) -> None:
    """The other side of the prose read: an unquoted attribute in a tag, a tag whose value
    holds a `>`, and a `javascript:` URI split by an entity the browser drops — each is
    inside a tag and each is found."""
    assert scan_templates_inline.main(build(tmp_path, {"app/templates/x.html": markup})) == 1
    out = capsys.readouterr().out
    assert label in out, out


def test_a_script_whose_only_src_is_data_src_is_inline(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Replayed 2026-12-27 from the 0.10.0 bundle (the set's VG-18): `<script
    data-src="metadata">let n = 1;</script>` passed, because `\\bsrc\\s*=` holds a word
    boundary between `-` and `s`. `data-src` is not `src`; the browser runs the body."""
    markup = '<script data-src="metadata">let n = 1;</script>\n'
    assert scan_templates_inline.main(build(tmp_path, {"app/templates/x.html": markup})) == 1
    out = capsys.readouterr().out
    assert "x.html:1 inline <script>" in out, out


@pytest.mark.parametrize(
    ("markup", "line"),
    [
        ('<a title="first\nsecond">x</a>\n<p style="color:red">Red</p>\n', 3),
        ('<a title="first\nsecond" style="color:red">x</a>\n', 2),
    ],
    ids=["in-the-next-tag", "in-the-same-tag"],
)
def test_a_finding_after_a_folded_attribute_value_names_its_own_line(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], markup: str, line: int
) -> None:
    """Replayed 2026-12-27 from the 0.10.0 bundle (the set's VG-20): `title="first\\nsecond"`
    on lines 1–2 and `style=` on line 3 were reported at line 2, because the decoder dropped
    every control character in a value — the literal newline with the decoded ones — before
    the lines were counted. Two guards hold it now, one per case: a tag's line is counted on
    the file's own text (the next-tag case), and only what an entity produced is dropped,
    so a newline folded inside the same tag still counts (the same-tag case)."""
    assert scan_templates_inline.main(build(tmp_path, {"app/templates/x.html": markup})) == 1
    out = capsys.readouterr().out
    assert f"x.html:{line} inline style=" in out, out


def test_a_commented_out_delete_is_not_a_finding(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    files = {"app/routes.py": "# db.session.delete(row) — explaining why we do not\n"}
    config = {"src_path": "app", "purge_paths": ["app/purge.py"]}
    assert scan_write_discipline.main(build(tmp_path, files, config)) == 0
    assert "delete-means-soft-delete" not in capsys.readouterr().out


def test_npm_install_is_reported_and_names_the_alternative(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`npm install pkg@x` pins that one package and leaves the tree floating."""
    files = {
        ".github/workflows/ci.yml": "jobs:\n  a:\n    steps:\n      - run: npm install pa11y\n"
    }
    assert scan_install_pinning.main(build(tmp_path, files)) == 1
    assert "use npm ci" in capsys.readouterr().out, "the finding has to say what to do"


# ------------------------------------ the advice is built from the line, not the family
# Self-audit round 22 (2026-09-04): on a Node project the finding on `npx eslint .` said
# *use npm ci instead* — the sentence every `NPM_INSTALL` match got — and `npm ci` is not a
# replacement for `npx`; the tree had no `package-lock.json` either, where `npm ci` exits
# 1 before it installs anything (measured, npm 11.14.1). What replaces `npx <tool>` is the
# tool as a devDependency the lock installs, run as `npx --no <tool>`, which refuses to
# fetch — so that shape is read as clean, or the advice never turns the gate green.


@pytest.mark.parametrize(
    ("line", "said"),
    [
        ("npx eslint .", "npx fetches eslint to run it"),
        ("npx eslint .", "then npx --no eslint runs that copy"),
        ("npm exec -- prettier --check .", "npm exec fetches prettier to run it"),
        ("npm exec -- prettier --check .", "then npx --no prettier runs that copy"),
        ("npx eslint@9.9.0 .", "npx --no eslint runs"),
        ("npx --yes @org/cli@1 build", "npx --no @org/cli runs"),
        ("npx", "npx --no <tool> runs"),
        ("pnpm dlx prettier --check .", "pnpm dlx fetches prettier to run it"),
        ("pnpm dlx prettier --check .", "then pnpm exec prettier runs that copy"),
        ("yarn add prettier", "use yarn install --immutable"),
        ("pnpm add prettier", "use pnpm install --frozen-lockfile"),
    ],
)
def test_a_node_finding_says_what_replaces_that_line(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], line: str, said: str
) -> None:
    """`npm ci` replaces `npm install`; it does not replace `npx <tool>`, whose replacement
    names the tool — without its `@version`, and skipping `--yes` and the `--` separator."""
    files = {".github/workflows/ci.yml": STEP.format(line=line)}
    assert scan_install_pinning.main(build(tmp_path, files)) == 1
    out = capsys.readouterr().out
    assert said in out, out
    assert "npm ci instead" not in out, out


@pytest.mark.parametrize(
    ("line", "lock"),
    [
        ("npm install pa11y", "package-lock.json"),
        ("npm i", "package-lock.json"),
        ("npx eslint .", "package-lock.json"),
        ("yarn add pa11y", "yarn.lock"),
        ("pnpm add pa11y", "pnpm-lock.yaml"),
        ("pnpm dlx pa11y", "pnpm-lock.yaml"),
    ],
)
def test_the_advice_says_when_the_lock_it_needs_is_not_there(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], line: str, lock: str
) -> None:
    """Without the lock the advice is *commit a <lock>*; with it, the lock is named as the
    thing the install reads — because `npm ci` with no lock is a command that fails."""
    files = {".github/workflows/ci.yml": STEP.format(line=line)}
    root = build(tmp_path, files)
    assert scan_install_pinning.main(root) == 1
    out = capsys.readouterr().out
    assert f"commit a {lock}" in out, out
    assert "as committed" in out or "with it as a devDependency" in out, out
    (root / lock).write_text("{}\n", encoding="utf-8")
    assert scan_install_pinning.main(root) == 1
    out = capsys.readouterr().out
    assert "commit a" not in out, out
    assert f"installs {lock} as committed" in out or "make it a devDependency" in out, out


def test_a_shrinkwrap_is_a_lock_npm_ci_installs_from(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`npm ci` reads `npm-shrinkwrap.json` too, and the advice names the one that is there."""
    files = {
        ".github/workflows/ci.yml": STEP.format(line="npm install"),
        "npm-shrinkwrap.json": "{}\n",
    }
    assert scan_install_pinning.main(build(tmp_path, files)) == 1
    out = capsys.readouterr().out
    assert "installs npm-shrinkwrap.json as committed" in out, out


def test_the_lock_is_looked_for_where_the_command_runs(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`cd web && npm install` needs `web/package-lock.json`; one at the root does not count,
    and one under `web/` does — the same directory the `-r` lookup of pip follows."""
    files = {
        ".github/workflows/ci.yml": STEP.format(line="cd web && npm install"),
        "package-lock.json": "{}\n",
    }
    root = build(tmp_path, files)
    assert scan_install_pinning.main(root) == 1
    assert "commit a package-lock.json" in capsys.readouterr().out
    (root / "web").mkdir()
    (root / "web" / "package-lock.json").write_text("{}\n", encoding="utf-8")
    assert scan_install_pinning.main(root) == 1
    assert "installs package-lock.json as committed" in capsys.readouterr().out


def test_no_progress_is_not_the_no_that_refuses_to_fetch(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`npx --no-progress eslint` still fetches; only `--no` and `--no-install` refuse to."""
    files = {".github/workflows/ci.yml": STEP.format(line="npx --no-progress eslint .")}
    assert scan_install_pinning.main(build(tmp_path, files)) == 1
    assert "npx fetches eslint" in capsys.readouterr().out


@pytest.mark.parametrize(
    "line",
    [
        "uv tool install ruff",
        "uv add ruff",
        "uvx ruff check .",
        "poetry add ruff",
        "pdm add ruff",
        "pipenv install ruff",
    ],
)
def test_an_installer_with_no_pip_in_the_line_still_resolves_from_the_index(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], line: str
) -> None:
    """The scanner keyed on the word `pip`; these fetch from the index with nothing to hold them."""
    files = {".github/workflows/ci.yml": f"jobs:\n  a:\n    steps:\n      - run: {line}\n"}
    assert scan_install_pinning.main(build(tmp_path, files)) == 1
    assert "resolves from the index with no lock" in capsys.readouterr().out


@pytest.mark.parametrize(
    "line",
    ["uv run --locked pytest", "uv sync --locked", "uv build", "poetry install --sync"],
)
def test_an_install_from_a_lockfile_is_left_alone(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], line: str
) -> None:
    """`uv.lock` and `poetry.lock` carry hashes — the other direction, so the regex is not `uv`."""
    files = {".github/workflows/ci.yml": f"jobs:\n  a:\n    steps:\n      - run: {line}\n"}
    assert scan_install_pinning.main(build(tmp_path, files)) == 0
    assert "ci-tools-hash-pinned" not in capsys.readouterr().out


# ------------------------------------ a scan that read files and judged nothing says so
# Self-audit round 22 (2026-09-04): a Go project installed the bundle and
# `ci-tools-hash-pinned` answered `pass` on a workflow carrying
# `go install golang.org/x/tools/cmd/goimports@latest` — the scanner reads pip and npm
# families, had read the file, and judged no line in it. `pass` reads as "CI tools are
# hash-pinned". The same hole sat in `actions-sha-pinned` on a workflow of `run:` steps.

GO_WORKFLOW = (
    "jobs:\n  a:\n    steps:\n"
    "      - run: go install golang.org/x/tools/cmd/goimports@latest\n"
    "      - run: go test ./...\n"
)


def test_a_workflow_with_no_install_line_this_rule_reads_is_na_not_a_pass(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The NA names what was read and what the rule reads, so a Go developer learns
    in one line that `go install` is outside it — rather than that it is pinned."""
    files = {".github/workflows/ci.yml": GO_WORKFLOW, "Dockerfile": "FROM golang:1.22\n"}
    assert scan_install_pinning.main(build(tmp_path, files)) == 0
    said = capsys.readouterr().out
    assert said.startswith("NA:"), said
    assert "1 workflow and 1 Dockerfile" in said, said
    for family in ("pip", "npm", "uv", "python -m build"):
        assert family in said, f"an NA names what it reads: {family}"
    assert "not read here" in said, "the limit is said, not implied"


@pytest.mark.parametrize(
    "line",
    [
        "npm ci",
        "npx --no eslint .",
        "pnpm exec eslint .",
        "yarn install --frozen-lockfile",
        "pnpm install --frozen-lockfile",
        "uv sync --locked",
        "uv run --locked pytest",
        "uv build",
        "poetry install --sync",
        "pdm sync",
        "pipenv sync",
        "pip install --require-hashes -r requirements.txt",
        "python -m build --no-isolation",
    ],
)
def test_a_line_read_and_found_clean_is_a_pass_not_na(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], line: str
) -> None:
    """A lock-based install is read as clean, not passed over: `npm ci` alone must be a
    pass, or a Node project that did the right thing everywhere would read as unscanned.
    The Go line beside it is not read and does not change the answer."""
    go_steps = GO_WORKFLOW.split("steps:\n", 1)[1]
    files = {
        ".github/workflows/ci.yml": f"jobs:\n  a:\n    steps:\n      - run: {line}\n{go_steps}"
    }
    (tmp_path / "requirements.txt").write_text("ruff==0.1 --hash=sha256:aa\n", encoding="utf-8")
    assert scan_install_pinning.main(build(tmp_path, files)) == 0
    said = capsys.readouterr().out
    assert not said.startswith("NA:"), said
    assert "ci-tools-hash-pinned" not in said, said


def test_a_line_that_only_says_the_words_is_not_judged(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`echo "pip install"` installs nothing and is not a judged line either: a workflow
    of echoes is NA, not a pass on the strength of a word in a string."""
    files = {
        ".github/workflows/ci.yml": "jobs:\n  a:\n    steps:\n      - run: echo pip install x\n"
    }
    assert scan_install_pinning.main(build(tmp_path, files)) == 0
    assert capsys.readouterr().out.startswith("NA:")


@pytest.mark.parametrize(
    ("workflow", "why"),
    [
        ("jobs:\n  a:\n    steps:\n      - run: echo hi\n", "run steps only"),
        ("jobs:\n  a:\n    steps:\n      - uses: ./.github/actions/local\n", "a local path"),
    ],
)
def test_a_workflow_with_no_action_reference_is_na_for_sha_pinning(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], workflow: str, why: str
) -> None:
    """Nothing to pin is said as NA naming `uses:`; before, both cases were a silent pass."""
    files = {".github/workflows/ci.yml": workflow}
    assert scan_workflow_pinning.main(build(tmp_path, files)) == 0, why
    said = capsys.readouterr().out
    assert said.startswith("NA:"), (why, said)
    assert "`uses:`" in said, said
    assert "1 workflow" in said, said


def test_one_pinned_action_reference_is_a_pass_not_na(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """One reference read and found pinned is a verdict; NA there would hide it."""
    sha = "3d3c42e5aac5ba805825da76410c181273ba90b1"
    step = f"      - uses: actions/checkout@{sha} # v7\n"
    files = {".github/workflows/ci.yml": f"jobs:\n  a:\n    steps:\n{step}"}
    assert scan_workflow_pinning.main(build(tmp_path, files)) == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    "scanner",
    [
        scan_adr_index,
        scan_dockerfile_digest,
        scan_entrypoint_debug,
        scan_install_pinning,
        scan_service_layer,
        scan_templates_inline,
        scan_workflow_pinning,
        scan_write_discipline,
    ],
    ids=lambda module: module.__name__.rsplit(".", 1)[-1],
)
def test_an_na_says_what_the_rule_reads_and_never_yet(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], scanner: ModuleType
) -> None:
    """Round 22, F3: on a Go project every NA said *nothing to check yet* about Python it
    would never have, and one said *declared entrypoints* about defaults the project never
    declared. An NA is built from the scanner's own `READS`; "yet" and "declared" are not in it."""
    assert scanner.main(build(tmp_path, {})) == 0
    said = capsys.readouterr().out
    assert said.startswith("NA:"), said
    assert f"this rule reads {scanner.READS}" in said, said
    assert " yet" not in said, said
    assert "declared" not in said, said


SCRIPT_CALLERS = [
    "./scripts/setup.sh",
    "bash scripts/setup.sh",
    "sh ./scripts/setup.sh",
    "source scripts/setup.sh",
    ". scripts/setup.sh",
    "make lint && ./scripts/setup.sh --fast",
]


@pytest.mark.parametrize("call", SCRIPT_CALLERS)
def test_an_install_hidden_in_a_shell_script_ci_runs_is_read(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], call: str
) -> None:
    """The workflow shows `./scripts/setup.sh`; the `pip install` is in the script."""
    files = {
        ".github/workflows/ci.yml": f"jobs:\n  a:\n    steps:\n      - run: {call}\n",
        "scripts/setup.sh": "#!/bin/sh\n# pip install ruff <- a comment\npip install ruff\n",
    }
    assert scan_install_pinning.main(build(tmp_path, files)) == 1
    out = capsys.readouterr().out
    assert "scripts/setup.sh: pip install ruff" in out


@pytest.mark.parametrize("call", ["./scripts/setup", "bash scripts/setup", ". scripts/setup"])
def test_a_script_with_no_extension_is_known_by_its_shebang(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], call: str
) -> None:
    """`./scripts/setup` under `#!/usr/bin/env bash` is a shell script by all but its name."""
    files = {
        ".github/workflows/ci.yml": f"jobs:\n  a:\n    steps:\n      - run: {call}\n",
        "scripts/setup": "#!/usr/bin/env bash\npip install ruff\n",
    }
    assert scan_install_pinning.main(build(tmp_path, files)) == 1
    assert "scripts/setup: pip install ruff" in capsys.readouterr().out


def test_a_file_with_no_extension_and_no_shell_shebang_is_not_a_script(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The other direction: a Python tool that only *prints* the words is not read as shell."""
    files = {
        ".github/workflows/ci.yml": "jobs:\n  a:\n    steps:\n      - run: ./tools/report\n",
        "tools/report": "#!/usr/bin/env python3\nprint('pip install ruff')\n",
    }
    assert scan_install_pinning.main(build(tmp_path, files)) == 0
    assert "ci-tools-hash-pinned" not in capsys.readouterr().out


def test_a_script_calling_a_script_is_followed(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    files = {
        ".github/workflows/ci.yml": "jobs:\n  a:\n    steps:\n      - run: ./scripts/setup.sh\n",
        "scripts/setup.sh": "#!/bin/sh\n./scripts/inner.sh\n",
        "scripts/inner.sh": "pip install ruff\n",
    }
    assert scan_install_pinning.main(build(tmp_path, files)) == 1
    assert "scripts/inner.sh: pip install ruff" in capsys.readouterr().out


def test_a_clean_shell_script_is_left_alone(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The other direction: a script that pins is not reported for being a script."""
    files = {
        ".github/workflows/ci.yml": "jobs:\n  a:\n    steps:\n      - run: ./scripts/setup.sh\n",
        "scripts/setup.sh": "pip install --require-hashes -r pins/dev/requirements.txt\n",
    }
    assert scan_install_pinning.main(build(tmp_path, files)) == 0
    assert "ci-tools-hash-pinned" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "call", ["./scripts/gone.sh", "bash /usr/local/bin/setup.sh", "sh ../elsewhere/setup.sh"]
)
def test_a_script_that_is_not_ours_to_read_is_nothing(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], call: str
) -> None:
    """Missing, absolute, or climbing out of the checkout: not read, not a traceback."""
    files = {".github/workflows/ci.yml": f"jobs:\n  a:\n    steps:\n      - run: {call}\n"}
    root = build(tmp_path / "project", files)
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "setup.sh").write_text("pip install ruff\n", encoding="utf-8")
    assert scan_install_pinning.main(root) == 0
    assert "ci-tools-hash-pinned" not in capsys.readouterr().out


def test_a_script_named_twice_and_calling_itself_is_read_once(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Two steps call it and it calls itself: one reading, one finding, no loop."""
    files = {
        ".github/workflows/ci.yml": (
            "jobs:\n  a:\n    steps:\n"
            "      - run: ./scripts/setup.sh\n      - run: ./scripts/setup.sh\n"
        ),
        "scripts/setup.sh": "./scripts/setup.sh\npip install ruff\n",
    }
    assert scan_install_pinning.main(build(tmp_path, files)) == 1
    assert capsys.readouterr().out.count("scripts/setup.sh: pip install ruff") == 1


def test_a_command_split_over_lines_is_judged_whole(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--require-hashes` on the continuation line still counts — otherwise the fix looks broken."""
    files = {
        ".github/workflows/ci.yml": (
            "jobs:\n  a:\n    steps:\n"
            "      - run: pip install \\\n"
            "          --require-hashes -r pins/dev/requirements.txt"
        )
    }
    assert scan_install_pinning.main(build(tmp_path, files)) == 0
    assert "ci-tools-hash-pinned" not in capsys.readouterr().out


def test_a_trailing_comment_naming_the_flag_does_not_pin(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`pip install ruff  # TODO --require-hashes` is unpinned — the flag is in the comment."""
    files = {
        ".github/workflows/ci.yml": (
            "jobs:\n  a:\n    steps:\n"
            "      - run: pip install ruff  # TODO: use --require-hashes one day\n"
        )
    }
    assert scan_install_pinning.main(build(tmp_path, files)) == 1
    assert "ci-tools-hash-pinned" in capsys.readouterr().out


@pytest.mark.parametrize(
    "line",
    [
        "echo $(pip install ruff)",
        "echo `pip install ruff`",
        "(pip install ruff)",
        'sh -c "pip install ruff"',
        "bash -c 'pip install ruff'",
    ],
)
def test_an_install_behind_a_command_boundary_is_still_an_install(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], line: str
) -> None:
    """`$( )`, backticks, a subshell and `sh -c` all execute what they carry."""
    files = {".github/workflows/ci.yml": f"jobs:\n  a:\n    steps:\n      - run: {line}\n"}
    assert scan_install_pinning.main(build(tmp_path, files)) == 1
    assert "ci-tools-hash-pinned" in capsys.readouterr().out


@pytest.mark.parametrize("line", ["echo pip install ruff", "printf 'pip install ruff'"])
def test_a_command_that_only_says_the_words_installs_nothing(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], line: str
) -> None:
    """The shell runs `echo`; the words are prose (a chained real install is its own command)."""
    files = {".github/workflows/ci.yml": f"jobs:\n  a:\n    steps:\n      - run: {line}\n"}
    assert scan_install_pinning.main(build(tmp_path, files)) == 0
    assert "ci-tools-hash-pinned" not in capsys.readouterr().out


def test_an_echo_chained_to_a_real_install_still_reports_the_install(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    body = "jobs:\n  a:\n    steps:\n      - run: echo installing && pip install ruff\n"
    assert scan_install_pinning.main(build(tmp_path, {".github/workflows/ci.yml": body})) == 1
    assert "pip install ruff" in capsys.readouterr().out


@pytest.mark.parametrize(
    "step",
    ["      - run : pip install ruff\n", "      - {run: pip install ruff}\n"],
)
def test_a_yaml_shape_the_platform_reads_is_read_here_too(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], step: str
) -> None:
    """A space before the colon and a flow-style step are both valid YAML."""
    files = {".github/workflows/ci.yml": f"jobs:\n  a:\n    steps:\n{step}"}
    assert scan_install_pinning.main(build(tmp_path, files)) == 1
    assert "pip install ruff" in capsys.readouterr().out


@pytest.mark.parametrize(
    "step",
    [
        "      - uses : actions/checkout@v4\n",
        "      - {uses: actions/checkout@v4}\n",
        # `uses` after another key of the same mapping — the platform reads the mapping,
        # the regex read its first key (outside replay of 0.10.0, 2026-12-27, VG-17).
        "      - {name: Extra, uses: actions/checkout@v4}\n",
        "      - {name: Extra, uses: actions/checkout@v4, with: {fetch-depth: 0}}\n",
    ],
    ids=["space-before-colon", "flow-mapping", "uses-after-name", "uses-after-name-before-with"],
)
def test_a_yaml_shaped_uses_is_judged_too(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], step: str
) -> None:
    files = {".github/workflows/ci.yml": f"jobs:\n  a:\n    steps:\n{step}"}
    assert scan_workflow_pinning.main(build(tmp_path, files)) == 1
    assert "actions/checkout@v4" in capsys.readouterr().out


@pytest.mark.parametrize(
    "step",
    [
        "      - {uses: actions/checkout@" + "a" * 40 + "} # v4\n",
        "      - {name: Extra, uses: actions/checkout@" + "a" * 40 + "} # v4\n",
    ],
    ids=["uses-first", "uses-after-name"],
)
def test_a_flow_style_pinned_uses_with_its_comment_is_clean(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], step: str
) -> None:
    body = f"jobs:\n  a:\n    steps:\n{step}"
    assert scan_workflow_pinning.main(build(tmp_path, {".github/workflows/ci.yml": body})) == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    "line",
    [
        "MARKER=--require-hashes pip install ruff",
        'pip install ruff "# --require-hashes"',
        "echo --require-hashes && pip install ruff",
    ],
)
def test_require_hashes_counts_only_as_an_argument_of_the_install(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], line: str
) -> None:
    """The flag in an environment value, a quoted argument or another command pins nothing."""
    files = {".github/workflows/ci.yml": f"jobs:\n  a:\n    steps:\n      - run: {line}\n"}
    assert scan_install_pinning.main(build(tmp_path, files)) == 1
    assert "ci-tools-hash-pinned" in capsys.readouterr().out


@pytest.mark.parametrize(
    "step",
    [
        "      - name: explain why pip install ruff is forbidden\n        run: echo ok\n",
        "      - run: echo ok\n        env:\n          NOTE: pip install ruff is banned here\n",
        "      - uses: ./ci/setup\n        with:\n          hint: pip install ruff\n",
    ],
)
def test_only_what_run_executes_is_judged_in_a_workflow(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], step: str
) -> None:
    """A `name:`, an `env:` value or a `with:` input that quotes the command runs nothing."""
    files = {".github/workflows/ci.yml": f"jobs:\n  a:\n    steps:\n{step}"}
    assert scan_install_pinning.main(build(tmp_path, files)) == 0
    assert "ci-tools-hash-pinned" not in capsys.readouterr().out


@pytest.mark.parametrize("marker", ["|", ">", "|-"])
def test_a_run_block_is_read_to_its_end_and_no_further(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], marker: str
) -> None:
    """`run: |` then the lines beneath it are the shell's; the next step's `name:` is not."""
    body = (
        "jobs:\n  a:\n    steps:\n"
        f"      - run: {marker}\n          echo one\n\n          pip install ruff\n"
        "      - name: pip install black is fine to mention\n        run: echo two\n"
    )
    assert scan_install_pinning.main(build(tmp_path, {".github/workflows/ci.yml": body})) == 1
    out = capsys.readouterr().out
    assert "pip install ruff" in out
    assert "black" not in out


def test_a_quoted_run_value_is_the_command_inside_the_quotes(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    body = 'jobs:\n  a:\n    steps:\n      - run: "pip install ruff"\n'
    assert scan_install_pinning.main(build(tmp_path, {".github/workflows/ci.yml": body})) == 1
    assert "pip install ruff" in capsys.readouterr().out


def test_a_hash_inside_quotes_is_not_a_comment(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The install chained after a quoted `#` is still read — the quote is text, not a comment."""
    files = {
        ".github/workflows/ci.yml": (
            'jobs:\n  a:\n    steps:\n      - run: echo "step #1" && pip install ruff\n'
        )
    }
    assert scan_install_pinning.main(build(tmp_path, files)) == 1
    assert "ci-tools-hash-pinned" in capsys.readouterr().out


def test_a_split_command_that_is_still_unpinned_is_reported(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The other direction, so the joining is not just swallowing everything."""
    files = {
        ".github/workflows/ci.yml": (
            "jobs:\n  a:\n    steps:\n      - run: pip install \\\n          ruff mypy"
        )
    }
    assert scan_install_pinning.main(build(tmp_path, files)) == 1
    assert "ci-tools-hash-pinned" in capsys.readouterr().out


def test_importing_the_session_module_is_a_finding(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`import flask_login` reaches the request side without naming a forbidden symbol."""
    files = {"app/services/todos.py": "import flask_login\n"}
    config = {"services_path": "app/services"}
    assert scan_service_layer.main(build(tmp_path, files, config)) == 1
    assert "flask_login" in capsys.readouterr().out


def test_importing_the_session_module_by_from_is_also_a_finding(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    files = {"app/services/todos.py": "from flask_login import current_user\n"}
    config = {"services_path": "app/services"}
    assert scan_service_layer.main(build(tmp_path, files, config)) == 1
    assert "flask_login" in capsys.readouterr().out


def test_a_command_left_dangling_at_the_end_of_a_file_is_still_judged(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A file ending on a continuation would otherwise drop its last command unseen."""
    files = {
        ".github/workflows/ci.yml": "jobs:\n  a:\n    steps:\n      - run: pip install ruff \\"
    }
    assert scan_install_pinning.main(build(tmp_path, files)) == 1
    assert "ci-tools-hash-pinned" in capsys.readouterr().out


def test_an_ordinary_import_in_the_service_layer_is_left_alone(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The rule is about the request side, not about importing."""
    files = {"app/services/todos.py": "import datetime\nfrom collections import Counter\n"}
    config = {"services_path": "app/services"}
    assert scan_service_layer.main(build(tmp_path, files, config)) == 0
    assert "logic-knows-no-http" not in capsys.readouterr().out


def test_installing_the_checkout_itself_is_not_an_index_install(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Found by pointing this scanner at its own repository — see tests/test_dogfood.py."""
    files = {
        ".github/workflows/ci.yml": (
            "jobs:\n  a:\n    steps:\n"
            "      - run: pip install --no-deps --no-build-isolation -e .\n"
        )
    }
    assert scan_install_pinning.main(build(tmp_path, files)) == 0
    assert "ci-tools-hash-pinned" not in capsys.readouterr().out


def test_no_deps_alone_does_not_excuse_reaching_the_index(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Half the exemption is not the exemption — this still fetches from PyPI."""
    files = {
        ".github/workflows/ci.yml": (
            "jobs:\n  a:\n    steps:\n      - run: pip install --no-deps requests\n"
        )
    }
    assert scan_install_pinning.main(build(tmp_path, files)) == 1
    assert "ci-tools-hash-pinned" in capsys.readouterr().out


def test_a_local_install_that_still_resolves_dependencies_is_reported(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The other half — `-e .` without `--no-deps` pulls the whole tree in unpinned."""
    files = {".github/workflows/ci.yml": "jobs:\n  a:\n    steps:\n      - run: pip install -e .\n"}
    assert scan_install_pinning.main(build(tmp_path, files)) == 1
    assert "ci-tools-hash-pinned" in capsys.readouterr().out


# ------------------------------------------------- a project that configured nothing


@pytest.mark.parametrize("name", bundle.scanner_ids(), ids=lambda n: n)
def test_a_scanner_survives_a_project_with_no_scaffold_file(
    name: str, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """No `scaffold.json` means "nothing configured", never a traceback.

    Six of the seven scanners that read the file read it unguarded, so pointing
    one at a project that had not configured the bundle raised FileNotFoundError
    out of `main()`. The dogfood check found it by running them here, where there
    is no scaffold file — and a traceback is the worst of the three answers,
    because it is neither a finding, nor N/A, nor a pass, and the exit code that
    reaches a caller is whatever the shell made of the crash.
    """
    module = importlib.import_module(f"verifiable_gates.checks.{name.removesuffix('.py')}")
    assert not (tmp_path / "scaffold.json").exists()

    result = module.main(tmp_path)
    output = capsys.readouterr().out

    assert result == 0, f"an unconfigured project is not a finding:\n{output}"
    assert output.startswith("NA:"), (
        f"with nothing configured there is nothing to check, so the answer is N/A: {output!r}"
    )


# ---------------------------------------------------------------- Dockerfile spellings

DIGEST = "@sha256:" + "0" * 64


@pytest.mark.parametrize(
    ("dockerfile", "named"),
    [
        pytest.param("from ubuntu:22.04\n", "FROM ubuntu:22.04", id="lowercase-from"),
        pytest.param(
            f"FROM ubuntu{DIGEST}\nCOPY --from=ghcr.io/x/y:latest /a /b\n",
            "COPY --from ghcr.io/x/y:latest",
            id="copy-from-an-unpinned-image",
        ),
        pytest.param(
            f"FROM ubuntu{DIGEST}\ncopy --chown=1 --from=ghcr.io/x/y:latest /a /b\n",
            "COPY --from ghcr.io/x/y:latest",
            id="copy-from-behind-another-flag",
        ),
        pytest.param(
            "FROM --platform=linux/amd64 ubuntu:22.04\n",
            "FROM ubuntu:22.04",
            id="platform-flag-is-not-the-image",
        ),
    ],
)
def test_the_dockerfile_scanner_judges_the_image_however_it_is_written(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], dockerfile: str, named: str
) -> None:
    """Dockerfile instructions are case-insensitive and images also arrive via COPY.

    An outside audit on 2026-08-29 planted each of these and watched the scanner
    stay green: a rule that reads only uppercase `FROM` decides the spelling,
    not the image. The finding must also name the image, not a flag in front of it.
    """
    root = build(tmp_path, {"Dockerfile": dockerfile}, {"dockerfiles": ["Dockerfile"]})

    assert scan_dockerfile_digest.main(root) == 1
    assert named in capsys.readouterr().out


@pytest.mark.parametrize(
    "dockerfile",
    [
        pytest.param(
            f"FROM python{DIGEST} AS build\nFROM python{DIGEST}\nCOPY --from=BUILD /a /b\n",
            id="stage-alias-any-case",
        ),
        pytest.param(
            f"FROM python{DIGEST} AS build\nFROM python{DIGEST}\nCOPY --from=0 /a /b\n",
            id="stage-index",
        ),
        pytest.param(
            f"from python{DIGEST}\ncopy --from=ghcr.io/x/z{DIGEST} /a /b\n",
            id="all-pinned-lowercase",
        ),
    ],
)
def test_the_dockerfile_scanner_stays_quiet_when_every_image_is_pinned(
    tmp_path: pathlib.Path, dockerfile: str
) -> None:
    """A stage alias or index is a local name, not an image — refusing it is a false red."""
    root = build(tmp_path, {"Dockerfile": dockerfile, **MOVER}, {"dockerfiles": ["Dockerfile"]})

    assert scan_dockerfile_digest.main(root) == 0


@pytest.mark.parametrize(
    ("source", "shape"),
    [
        ("app.run(debug=1)\n", ".run(debug=1)"),
        ("app.debug = True\napp.run()\n", ".debug = True"),
        ("app.run(use_debugger=True)\n", ".run(use_debugger=True)"),
        ("app.run(**{'debug': True})\n", ".run(**{'debug': True})"),
        ("app.run(**{'port': 5000, 'debug': True})\n", ".run(**{'debug': True})"),
        ('app.config["DEBUG"] = True\napp.run()\n', '.config["DEBUG"] = True'),
        # A truthy literal sitting in a **default** is the same console on any machine
        # where the variable is unset — and the scanner read only the literal, so all of
        # these answered `pass` (round 28, F2: bandit misses them too).
        (
            'app.run(debug=os.environ.get("DEBUG", True))\n',
            ".run(debug=os.environ.get('DEBUG', True))",
        ),
        ('app.run(debug=os.getenv("DEBUG", 1))\n', ".run(debug=os.getenv('DEBUG', 1))"),
        (
            'app.run(debug=os.environ.get("DEBUG") or True)\n',
            ".run(debug=os.environ.get('DEBUG') or True)",
        ),
        (
            'app.config["DEBUG"] = os.getenv("D", "yes")\napp.run()\n',
            ".config[\"DEBUG\"] = os.getenv('D', 'yes')",
        ),
        # `from os import getenv` — the same fallback with no module in front of it.
        ('app.run(debug=getenv("DEBUG", True))\n', ".run(debug=getenv('DEBUG', True))"),
        (
            'app.debug = os.environ.get("D", 1)\napp.run()\n',
            ".debug = os.environ.get('D', 1)",
        ),
    ],
)
def test_every_spelling_that_opens_the_debugger_is_a_finding(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], source: str, shape: str
) -> None:
    """Flask does `self.debug = bool(debug)` and hands werkzeug `use_debugger=self.debug` —
    five spellings, one console (self-audit, 2026-08-31, each proved live on Flask 3.1.3)."""
    files = {"run.py": "import os\napp = object()\n" + source}
    assert scan_entrypoint_debug.main(build(tmp_path, files)) == 1
    assert f"run.py:3 {shape}" in capsys.readouterr().out


@pytest.mark.parametrize(
    "source",
    [
        "app.run(debug=False)\n",
        "app.run(debug=0)\n",
        "app.debug = False\napp.run()\n",
        'app.config["DEBUG"] = os.environ.get("DEBUG")\napp.run()\n',
        "app.run(debug=DEBUG)\n",
        "app.run(**{'port': 5000})\n",
        'app.config["TESTING"] = True\napp.run()\n',
        # The other side of round 28's F2: a default that is **not** truthy is off, and a
        # value with no literal anywhere in it is still unknown. Widening the read to any
        # computed expression would make `debug=settings.DEBUG` a finding, which it is not.
        'app.run(debug=os.environ.get("DEBUG", False))\n',
        'app.run(debug=os.environ.get("DEBUG", ""))\n',
        'app.run(debug=os.environ.get("DEBUG") or DEBUG)\n',
        "app.run(debug=settings.DEBUG)\n",
        'app.run(debug=os.environ.get("DEBUG", "0") == "1")\n',
    ],
)
def test_a_switch_left_off_or_computed_at_runtime_is_not_judged(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], source: str
) -> None:
    """A false constant is off; a value read at runtime is unknown, and unknown is not a finding."""
    files = {
        "run.py": "import os\napp = object()\ncache = object()\nsettings = object()\n" + source
    }
    assert scan_entrypoint_debug.main(build(tmp_path, files)) == 0
    assert capsys.readouterr().out == ""


ANCHORED_INSTALL = "x-cmd: &cmd pip install ruff\njobs:\n  a:\n    steps:\n      - run: *cmd\n"
LISTED_INSTALL = "anchors:\n  - &cmd pip install ruff\njobs:\n  a:\n    steps:\n      - run: *cmd\n"
FOLDED_SPLIT = "jobs:\n  a:\n    steps:\n      - run: >\n          pip\n          install ruff\n"
FOLDED_STRIP_SPLIT = (
    "jobs:\n  a:\n    steps:\n      - run: >-\n          pip\n          install ruff\n"
)
PLAIN_SPLIT = "jobs:\n  a:\n    steps:\n      - run: pip\n          install ruff\n"
QUOTED_SPLIT = 'jobs:\n  a:\n    steps:\n      - run: "pip\n          install ruff"\n'
TAGGED_INSTALL = "jobs:\n  a:\n    steps:\n      - run: !!str pip install ruff\n"
PADDED_SPLIT = (
    "jobs:\n  a:\n    steps:\n      - run: >\n\n          pip\n          install ruff\n\n"
)


@pytest.mark.parametrize(
    "body",
    [
        ANCHORED_INSTALL,
        LISTED_INSTALL,
        FOLDED_SPLIT,
        FOLDED_STRIP_SPLIT,
        PLAIN_SPLIT,
        QUOTED_SPLIT,
        TAGGED_INSTALL,
        PADDED_SPLIT,
        'jobs:\n  a:\n    steps:\n      - "run": pip install ruff\n',
        "jobs:\n  a:\n    steps:\n      - 'run': pip install ruff\n",
    ],
    ids=[
        "alias-of-a-scalar-anchor",
        "alias-of-a-listed-anchor",
        "folded-split-over-lines",
        "folded-strip-split-over-lines",
        "plain-scalar-continued",
        "double-quoted-continued",
        "tagged-scalar",
        "folded-with-blank-lines-around",
        "double-quoted-key",
        "single-quoted-key",
    ],
)
def test_a_run_the_platform_reads_as_one_install_is_read_as_one_here(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], body: str
) -> None:
    """An alias is its anchor's value, a quoted key is the key, a tag is dropped, and a
    plain, quoted or folded scalar that continues onto the next line is joined with a
    space before the shell sees it — so `pip` ⏎ `install ruff` is one command (self-audit,
    2026-08-31: every shape here exited 0)."""
    assert scan_install_pinning.main(build(tmp_path, {".github/workflows/ci.yml": body})) == 1
    assert "ci.yml: pip install ruff" in capsys.readouterr().out


def test_a_literal_block_keeps_its_lines_apart(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`|` hands the shell two lines: `pip` alone, then `install ruff` alone — no install."""
    body = "jobs:\n  a:\n    steps:\n      - run: |\n          pip\n          install ruff\n"
    assert scan_install_pinning.main(build(tmp_path, {".github/workflows/ci.yml": body})) == 0
    assert "ci-tools-hash-pinned" not in capsys.readouterr().out, "two lines are not one command"


def test_an_anchor_on_the_run_line_names_the_command_not_the_anchor(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    body = "jobs:\n  a:\n    steps:\n      - run: &cmd pip install ruff\n      - run: *cmd\n"
    assert scan_install_pinning.main(build(tmp_path, {".github/workflows/ci.yml": body})) == 1
    out = capsys.readouterr().out
    assert out.count("ci.yml: pip install ruff") == 2
    assert "&cmd" not in out


def test_a_local_action_named_through_an_alias_is_followed(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    workflow = "x-act: &act ./ci/setup\njobs:\n  a:\n    steps:\n      - uses: *act\n"
    files = {
        ".github/workflows/ci.yml": workflow,
        "ci/setup/action.yml": "runs:\n  steps:\n    - run: pip install ruff\n",
    }
    assert scan_install_pinning.main(build(tmp_path, files)) == 1
    assert "ci/setup/action.yml: pip install ruff" in capsys.readouterr().out


SHA = "a" * 40


@pytest.mark.parametrize(
    "body",
    [
        f"x-co: &co actions/checkout@{SHA} # v4\njobs:\n  a:\n    steps:\n      - uses: *co\n",
        f"jobs:\n  a:\n    steps:\n      - uses: !!str actions/checkout@{SHA} # v4\n",
        (
            "jobs:\n  a:\n    steps:\n      - uses: ./ci/setup\n        with:\n"
            "          uses: actions/checkout@v4\n"
        ),
    ],
    ids=["alias-of-a-pinned-anchor", "tagged-pinned", "input-named-uses"],
)
def test_a_pinned_uses_the_platform_reads_is_clean_here_too(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], body: str
) -> None:
    """The alias carries its anchor's version comment; a tag is dropped; a `uses` under
    `with:` is an input, not a step (self-audit, 2026-08-31: `*co` was the finding)."""
    assert scan_workflow_pinning.main(build(tmp_path, {".github/workflows/ci.yml": body})) == 0
    assert "actions-sha-pinned" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "body",
    [
        "x-co: &co actions/checkout@v4\njobs:\n  a:\n    steps:\n      - uses: *co\n",
        'jobs:\n  a:\n    steps:\n      - "uses": actions/checkout@v4\n',
        "jobs:\n  a:\n    steps:\n      - uses: &co actions/checkout@v4\n",
    ],
    ids=["alias-of-a-floating-anchor", "quoted-key", "own-anchor-on-the-line"],
)
def test_a_floating_uses_behind_a_yaml_shape_names_the_action(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], body: str
) -> None:
    assert scan_workflow_pinning.main(build(tmp_path, {".github/workflows/ci.yml": body})) == 1
    out = capsys.readouterr().out
    assert "ci.yml: actions/checkout@v4" in out
    assert "*co" not in out
    assert "&co" not in out


STEP = "jobs:\n  a:\n    steps:\n      - run: {line}\n"


@pytest.mark.parametrize(
    "line",
    [
        'bash -lc "pip install ruff"',
        "sh -ec 'pip install ruff'",
        'echo "pip install ruff" | bash',
        "printf 'pip install ruff' | sh",
        'bash <<< "pip install ruff"',
        'eval "pip install ruff"',
        "echo preparing & pip install ruff",
        "echo \\#1 && pip install ruff",
        "${PIP:-pip} install ruff",
        "python3 -c \"import os; os.system('pip install ruff')\"",
    ],
    ids=[
        "flag-folded-c",
        "flag-folded-ec",
        "echo-piped-to-bash",
        "printf-piped-to-sh",
        "here-string",
        "eval-of-a-string",
        "after-a-lone-ampersand",
        "after-an-escaped-hash",
        "default-word-of-an-expansion",
        "string-handed-to-os-system",
    ],
)
def test_text_a_shell_will_run_is_read_as_the_command_it_becomes(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], line: str
) -> None:
    """`-c` folded into other flags, words piped or here-stringed into a shell, `eval`,
    a lone `&`, an escaped `#`, a `${VAR:-pip}` default and a string inside `os.system`
    all execute the install — and all were green (self-audit, 2026-08-31)."""
    files = {".github/workflows/ci.yml": STEP.format(line=line)}
    assert scan_install_pinning.main(build(tmp_path, files)) == 1
    assert "pip install ruff" in capsys.readouterr().out


@pytest.mark.parametrize(
    "line",
    [
        'echo "pip install ruff" | tee install.log',
        "echo '# pip install ruff'",
        'grep -c "pip install ruff" README.md',
        "echo done # pip install ruff",
        "${PIP:-pip} install --require-hashes -r requirements.txt",
    ],
    ids=["piped-to-a-file", "quoted-hash", "grep-of-the-words", "real-comment", "default-pinned"],
)
def test_words_no_shell_runs_stay_prose(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], line: str
) -> None:
    files = {".github/workflows/ci.yml": STEP.format(line=line)}
    assert scan_install_pinning.main(build(tmp_path, files)) == 0
    assert "ci-tools-hash-pinned" not in capsys.readouterr().out, "prose is not a command"


def test_a_hash_inside_a_word_is_not_a_comment(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`$#` and `${#PKGS}` are what the shell reads them as; the install after them runs."""
    files = {
        ".github/workflows/ci.yml": STEP.format(line="./scripts/setup.sh"),
        "scripts/setup.sh": 'if [ $# -gt 0 ]; then pip install "$@"; fi\n'
        "if [ ${#PKGS} -gt 0 ]; then pip install $PKGS; fi\n",
    }
    assert scan_install_pinning.main(build(tmp_path, files)) == 1
    assert capsys.readouterr().out.count("scripts/setup.sh: pip install") == 2


@pytest.mark.parametrize(
    "step",
    [
        '      - run: bash "scripts/setup.sh"\n',
        "      - run: cd scripts && ./setup.sh\n",
        "      - run: ./setup.sh\n        working-directory: scripts\n",
        "      - working-directory: scripts\n        run: ./setup.sh\n",
        (
            "      - name: set up\n        working-directory: scripts\n"
            "        run: |\n          ./setup.sh\n"
        ),
    ],
    ids=["quoted-path", "after-cd", "working-directory-after", "working-directory-before", "block"],
)
def test_a_script_is_followed_from_where_the_shell_stands(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], step: str
) -> None:
    """A quoted path is the path; `cd dir &&` and the step's `working-directory:` move
    the shell before it names the script (self-audit, 2026-08-31: all three unread)."""
    files = {
        ".github/workflows/ci.yml": f"jobs:\n  a:\n    steps:\n{step}",
        "scripts/setup.sh": "pip install ruff\n",
    }
    assert scan_install_pinning.main(build(tmp_path, files)) == 1
    assert "scripts/setup.sh: pip install ruff" in capsys.readouterr().out


def test_another_steps_working_directory_does_not_move_this_one(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`docs/build.sh` is clean and is the one this step runs; `scripts/setup.sh` is not."""
    steps = (
        "      - run: ./setup.sh\n        working-directory: scripts\n"
        "      - run: ./build.sh\n        working-directory: docs\n"
    )
    files = {
        ".github/workflows/ci.yml": f"jobs:\n  a:\n    steps:\n{steps}",
        "scripts/setup.sh": "echo nothing\n",
        "docs/build.sh": "echo nothing\n",
        "setup.sh": "pip install ruff\n",
    }
    assert scan_install_pinning.main(build(tmp_path, files)) == 0
    said = capsys.readouterr().out
    assert "ci-tools-hash-pinned" not in said, "the root setup.sh is not the one run"
    assert said.startswith("NA:"), "two echoes were run and judged nothing — said, not passed"


@pytest.mark.parametrize(
    ("files", "line"),
    [
        ({"app/templates/p.html": '<button onclick\n="go()">b</button>\n'}, 1),
        ({"app/templates/p.html": '<button onclick\n=\n"go()">b</button>\n'}, 1),
        ({"app/templates/p.html": '<a href="&#106;avascript:alert(1)">x</a>\n'}, 1),
        ({"app/templates/p.html": '<a href="&#10;java&#115;cript:alert(1)">x</a>\n'}, 1),
        ({"app/templates/p.htm": '<button onclick="go()">b</button>\n'}, 1),
        ({"app/templates/p.jinja2": '<p>\n<button onclick="go()">b</button>\n'}, 2),
        ({"app/templates/x/p.j2": '<button onclick="go()">b</button>\n'}, 1),
    ],
    ids=[
        "name-then-equals-on-the-next-line",
        "name-equals-value-on-three-lines",
        "entity-encoded-scheme",
        "entity-encoded-scheme-with-a-newline-inside",
        "htm-suffix",
        "jinja2-suffix",
        "j2-suffix-nested",
    ],
)
def test_markup_read_the_way_a_browser_reads_it(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], files: dict[str, str], line: int
) -> None:
    """The `=` may follow the name on a later line; entities inside an attribute value
    decode before the scheme is read (a `&#10;` cannot hide it or move a line); a
    template is one by any of its suffixes (self-audit, 2026-08-31: all exited 0)."""
    assert scan_templates_inline.main(build(tmp_path, files)) == 1
    out = capsys.readouterr().out
    assert f":{line} " in out
    assert "inline handler" in out or "javascript: URI" in out


@pytest.mark.parametrize(
    "text",
    [
        '<!-- onclick="x" never closes\n<p>rest</p>\n',
        "<p>Write &lt;script src=x&gt; in text and nothing runs</p>\n",
    ],
    ids=["unclosed-comment", "entities-in-text-stay-text"],
)
def test_what_the_browser_never_runs_is_clean(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], text: str
) -> None:
    """A `<!--` that never closes comments out the rest of the file; entities outside an
    attribute value are the characters they show, not markup (self-audit, 2026-08-31:
    the unclosed comment was a finding)."""
    assert scan_templates_inline.main(build(tmp_path, {"app/templates/p.html": text})) == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    "source",
    [
        "db_session.delete(user)\n",
        "self.session.delete(user)\n",
        "session.delete(user)  # soft delete lives elsewhere\n",
    ],
    ids=["db_session", "self.session", "with-a-trailing-comment"],
)
def test_a_session_by_any_prefix_deleting_is_a_finding(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], source: str
) -> None:
    """`db_session` is SQLAlchemy's own `scoped_session` name and was unseen behind a
    word boundary (self-audit, 2026-08-31)."""
    assert scan_write_discipline.main(build(tmp_path, {"app/models.py": source})) == 1
    assert "app/models.py:1" in capsys.readouterr().out


@pytest.mark.parametrize(
    "source",
    [
        '"""Never call session.delete( here — use soft delete."""\n',
        "# session.delete(user) would remove the row for real\n",
        'note = "session.delete( is forbidden"\n',
        "x = 1  # synchronize_session is a bulk-delete flag\n",
        'sql = f"""\nDELETE via session.delete( is not allowed\n"""\n',
    ],
    ids=["docstring", "comment", "string", "comment-naming-the-flag", "multi-line-string"],
)
def test_the_words_in_prose_are_not_a_delete(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], source: str
) -> None:
    """A docstring, a comment or a string literal explains; it does not delete (self-audit,
    2026-08-31: the docstring was a finding)."""
    assert scan_write_discipline.main(build(tmp_path, {"app/models.py": source})) == 0
    assert capsys.readouterr().out == ""


def test_a_file_python_cannot_tokenize_is_read_as_written(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = 'x = "unclosed\nsession.delete(user)\n'
    assert scan_write_discipline.main(build(tmp_path, {"app/models.py": source})) == 1
    assert "app/models.py:2" in capsys.readouterr().out


SERVICES = {"services_path": "app/services"}


@pytest.mark.parametrize(
    ("source", "named"),
    [
        ("import flask\nx = flask.request.args\n", "flask.request"),
        ("import flask as fl\nfl.session['u'] = 1\n", "fl.session"),
        ("from flask import *\n", "from flask import *"),
        ("from flask.globals import request\n", "from flask.globals import request"),
        ("from werkzeug.wrappers import Request\n", "import werkzeug.wrappers"),
        ("import werkzeug.local\n", "import werkzeug.local"),
        ("from flask_login.utils import current_user\n", "import flask_login"),
    ],
    ids=[
        "module-then-attribute",
        "aliased-module-then-attribute",
        "star-import",
        "from-a-flask-submodule",
        "werkzeug-request-side",
        "werkzeug-local",
        "flask-login-submodule",
    ],
)
def test_every_road_a_request_symbol_takes_into_the_service_layer(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], source: str, named: str
) -> None:
    """`import flask` then `flask.request`, a star import, a flask submodule and werkzeug's
    request side all bring HTTP into the logic (self-audit, 2026-08-31: all exited 0)."""
    files = {"app/services/todos.py": source}
    assert scan_service_layer.main(build(tmp_path, files, SERVICES)) == 1
    assert named in capsys.readouterr().out


@pytest.mark.parametrize(
    "source",
    [
        "import flask\napp = flask.Flask(__name__)\nlog = flask.current_app.logger\n",
        "from werkzeug.security import generate_password_hash\n",
        "from flask.helpers import get_debug_flag\n",
        "request = {}\nx = request.get('a')\n",
    ],
    ids=["application-side-attributes", "werkzeug-security", "flask-helper", "own-name-request"],
)
def test_the_application_side_and_a_name_of_ones_own_stay_clean(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], source: str
) -> None:
    files = {"app/services/todos.py": source}
    assert scan_service_layer.main(build(tmp_path, files, SERVICES)) == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    ("module", "files", "config"),
    [
        (scan_entrypoint_debug, {"run.py": "print 'x'\n"}, None),
        (scan_service_layer, {"app/services/a.py": "def (:\n"}, SERVICES),
    ],
    ids=["entrypoint", "service-layer"],
)
def test_a_file_python_cannot_parse_is_refused_not_a_traceback(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    module: ModuleType,
    files: dict[str, str],
    config: dict[str, Any] | None,
) -> None:
    """A scan that reads the AST answers exit 2 and says which file it could not read —
    not a traceback whose exit 1 reads as findings (self-audit, 2026-08-31)."""
    assert module.main(build(tmp_path, files, config)) == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert "cannot read" in err
    assert "Traceback" not in err


HASHED_REQ = (
    "ruff==0.6.0 \\\n    --hash=sha256:"
    + "a" * 64
    + "\nsix==1.16.0 --hash=sha256:"
    + "b" * 64
    + "\n"
)


@pytest.mark.parametrize(
    ("files", "step"),
    [
        ({}, '      - run: pip install "--require-hashes" -r requirements.txt\n'),
        ({}, "      - run: pip install --no-index --find-links wheels/ ruff\n"),
        ({}, "      - run: pip install --no-deps ./dist/vg-0.1.0-py3-none-any.whl\n"),
        ({}, "      - run: pip install --no-deps dist/*.whl\n"),
        ({}, "      - run: pip install --no-deps --no-build-isolation dist/*.whl\n"),
        ({}, "      - run: PIP_REQUIRE_HASHES=1 pip install -r requirements.txt\n"),
        (
            {},
            (
                "      - env:\n          PIP_REQUIRE_HASHES: '1'\n"
                "        run: pip install -r requirements.txt\n"
            ),
        ),
        ({"requirements.txt": HASHED_REQ}, "      - run: pip install -r requirements.txt\n"),
        (
            {"pins/requirements.txt": HASHED_REQ},
            "      - run: cd pins && pip install -r requirements.txt\n",
        ),
        ({"requirements.txt": HASHED_REQ}, "      - run: pip install -rrequirements.txt\n"),
    ],
    ids=[
        "quoted-flag",
        "no-index",
        "a-wheel-with-no-deps",
        "a-wheel-without-the-dot-slash",
        "a-wheel-globbed-as-this-repo-does",
        "env-on-the-command",
        "env-of-the-step",
        "every-requirement-hashed",
        "hashed-file-after-cd",
        "every-requirement-hashed-glued-flag",
    ],
)
def test_an_install_pip_itself_holds_to_hashes_or_fetches_nothing_for_is_clean(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], files: dict[str, str], step: str
) -> None:
    """pip requires hashes by the flag (quoted or not), by `PIP_REQUIRE_HASHES=1` on the
    command or in the step's env, or on its own when every requirement carries a
    `--hash=`; `--no-index` and a wheel under `--no-deps` fetch nothing. Each was a
    finding (self-audit, 2026-08-31, proved against pip 26.2.1)."""
    files = {**files, ".github/workflows/ci.yml": f"jobs:\n  a:\n    steps:\n{step}"}
    assert scan_install_pinning.main(build(tmp_path, files)) == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    ("files", "step"),
    [
        (
            {"requirements.txt": HASHED_REQ + "flask\n"},
            "      - run: pip install -r requirements.txt\n",
        ),
        ({}, "      - run: pip install -r requirements.txt\n"),
        ({}, "      - run: PIP_REQUIRE_HASHES=0 pip install -r requirements.txt\n"),
        ({}, "      - run: pip install --no-deps ./dist/vg-0.1.0.tar.gz\n"),
        ({}, "      - run: pip install ./dist/vg-0.1.0-py3-none-any.whl\n"),
        ({}, '      - run: pip install ruff "unbalanced\n'),
        (
            {},
            (
                "      - env:\n          PIP_REQUIRE_HASHES: '0'\n"
                "        run: pip install -r requirements.txt\n"
            ),
        ),
    ],
    ids=[
        "one-requirement-unhashed",
        "file-not-there",
        "env-off-on-the-command",
        "an-sdist-builds",
        "a-wheel-with-its-deps",
        "a-quote-the-shell-would-refuse",
        "env-off-in-the-step",
    ],
)
def test_what_pip_would_still_fetch_unpinned_stays_a_finding(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], files: dict[str, str], step: str
) -> None:
    files = {**files, ".github/workflows/ci.yml": f"jobs:\n  a:\n    steps:\n{step}"}
    assert scan_install_pinning.main(build(tmp_path, files)) == 1
    assert "ci-tools-hash-pinned" in capsys.readouterr().out


def test_a_script_whose_last_line_continues_into_nothing_is_still_read(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A trailing backslash at the end of the file leaves the shell a command with
    nothing after it — the command is still the command."""
    files = {
        ".github/workflows/ci.yml": STEP.format(line="./scripts/setup.sh"),
        "scripts/setup.sh": "pip install ruff \\",
    }
    assert scan_install_pinning.main(build(tmp_path, files)) == 1
    assert "scripts/setup.sh: pip install ruff" in capsys.readouterr().out


@pytest.mark.parametrize(
    "line",
    [
        "uv tool run ruff check .",
        "uv run --with ruff ruff check .",
        "uv run --python 3.13 --with ruff ruff check .",
        "pip wheel . -w dist",
        "npx prettier --check .",
        "npm exec -- prettier --check .",
        "yarn add prettier",
        "pnpm add prettier",
        "pnpm dlx prettier --check .",
    ],
    ids=[
        "uv-tool-run",
        "uv-run-with",
        "uv-run-with-after-another-flag",
        "pip-wheel-isolated",
        "npx",
        "npm-exec",
        "yarn-add",
        "pnpm-add",
        "pnpm-dlx",
    ],
)
def test_every_installer_that_reaches_an_index_is_read(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], line: str
) -> None:
    """`uv tool run` is `uvx` spelled out, `uv run --with` resolves before it runs,
    `pip wheel` builds isolated like `python -m build`, and the Node side is more than
    `npm install` — the title promises both sides (self-audit, 2026-08-31, all exited 0)."""
    files = {".github/workflows/ci.yml": STEP.format(line=line)}
    assert scan_install_pinning.main(build(tmp_path, files)) == 1
    assert "ci-tools-hash-pinned" in capsys.readouterr().out


@pytest.mark.parametrize(
    "line",
    [
        "uv run --locked ruff check .",
        "uv run ruff check .",
        "pip wheel . -w dist --no-build-isolation",
        "yarn install --immutable",
        "pnpm install --frozen-lockfile",
        "npm ci",
        "npx --no eslint .",
        "npx --quiet --no-install eslint .",
        "npm exec --no -- eslint .",
        "pnpm exec eslint .",
    ],
    ids=[
        "uv-run-locked",
        "uv-run-plain",
        "pip-wheel-no-isolation",
        "yarn-immutable",
        "pnpm-frozen",
        "npm-ci",
        "npx-no",
        "npx-no-install-after-a-flag",
        "npm-exec-no",
        "pnpm-exec",
    ],
)
def test_an_install_from_a_lock_or_with_nothing_to_fetch_stays_clean(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], line: str
) -> None:
    files = {".github/workflows/ci.yml": STEP.format(line=line)}
    assert scan_install_pinning.main(build(tmp_path, files)) == 0
    assert capsys.readouterr().out == ""


OLD_ADR = "# 1. Use X\n\nStatus: Accepted\n"
NEW_ADR = "# 2. Use Y\n\nStatus: Accepted\nSupersedes: 0001\n"
INDEX_TWO = "- [0001](0001-a.md)\n- [0002](0002-b.md)\n"


@pytest.mark.parametrize(
    ("old", "new", "needle"),
    [
        (OLD_ADR, NEW_ADR, "0002 supersedes 0001, but 0001 does not say"),
        (
            OLD_ADR + "Superseded by: 0002\n",
            "# 2. Use Y\n\nStatus: Accepted\n",
            "0001 is superseded by 0002, but 0002 does not say",
        ),
    ],
    ids=["one-way-forward", "one-way-backward"],
)
def test_a_supersession_recorded_on_one_side_only_is_a_finding(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], old: str, new: str, needle: str
) -> None:
    """The title promises supersessions in both directions; the scanner had no code for
    either (self-audit, 2026-08-31)."""
    files = {"docs/adr/0001-a.md": old, "docs/adr/0002-b.md": new, "docs/adr/README.md": INDEX_TWO}
    assert scan_adr_index.main(build(tmp_path, files, ADR_CONFIG)) == 1
    assert needle in capsys.readouterr().out


@pytest.mark.parametrize(
    "spelling",
    ["Superseded by: 0002", "**Superseded by:** ADR-0002", "superseded-by: 0002"],
    ids=["plain", "bold-with-prefix", "hyphenated"],
)
def test_a_supersession_recorded_on_both_sides_is_clean(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], spelling: str
) -> None:
    files = {
        "docs/adr/0001-a.md": OLD_ADR + spelling + "\n",
        "docs/adr/0002-b.md": NEW_ADR,
        "docs/adr/README.md": INDEX_TWO,
    }
    assert scan_adr_index.main(build(tmp_path, files, ADR_CONFIG)) == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    "index",
    [
        "- [0001: Use X](0001-a.md)\n",
        "| 0001 | [Use X](0001-a.md) |\n",
        "| n | title |\n|---|---|\n| 0001 | [Use X](0001-a.md) | accepted |\n",
    ],
    ids=["title-in-the-link-text", "table-row", "table-with-header"],
)
def test_an_index_link_by_any_common_shape_counts(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], index: str
) -> None:
    """`[0001: Use X](…)` and a table row were "missing from the index" (self-audit,
    2026-08-31)."""
    files = {"docs/adr/0001-a.md": ADR_BODY, "docs/adr/README.md": index}
    assert scan_adr_index.main(build(tmp_path, files, ADR_CONFIG)) == 0
    assert capsys.readouterr().out == ""


def test_a_record_named_in_capitals_is_a_record(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    files = {"docs/adr/0001-Use-X.md": ADR_BODY, "docs/adr/README.md": "| index |\n"}
    assert scan_adr_index.main(build(tmp_path, files, ADR_CONFIG)) == 1
    assert "missing from the index: 0001-Use-X.md" in capsys.readouterr().out


PINNED_IMAGE = "FROM python@sha256:" + "b" * 64 + "\n"


def test_scratch_is_the_empty_image_and_needs_no_digest(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`FROM scratch` pulls nothing — it was a finding (self-audit, 2026-08-31)."""
    files = {"Dockerfile": "FROM scratch\nCOPY app /app\n", **MOVER}
    assert scan_dockerfile_digest.main(build(tmp_path, files, {"dockerfiles": ["Dockerfile"]})) == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    "files",
    [
        {},
        {
            ".github/dependabot.yml": (
                "version: 2\nupdates:\n  - package-ecosystem: pip\n    directory: /\n"
            )
        },
    ],
    ids=["no-dependabot-file", "dependabot-without-docker"],
)
def test_a_digest_nobody_moves_is_a_finding(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], files: dict[str, str]
) -> None:
    """The title says "and Dependabot moves it"; the scanner checked the digest and
    delegated the mover to nowhere (self-audit, 2026-08-31)."""
    root = build(tmp_path, {"Dockerfile": PINNED_IMAGE, **files}, {"dockerfiles": ["Dockerfile"]})
    assert scan_dockerfile_digest.main(root) == 1
    assert "package-ecosystem: docker" in capsys.readouterr().out


def test_a_mover_declared_in_quotes_counts(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mover = {
        ".github/dependabot.yml": (
            'version: 2\nupdates:\n  - package-ecosystem: "docker"\n    directory: "/"\n'
        )
    }
    root = build(tmp_path, {"Dockerfile": PINNED_IMAGE, **mover}, {"dockerfiles": ["Dockerfile"]})
    assert scan_dockerfile_digest.main(root) == 0
    assert capsys.readouterr().out == ""


# The nine as they are imported above — `CASES` holds only the seven that have a
# tree pair, and the two answers being told apart here are "no verdict" and "clean".
EVERY_SCANNER = [
    scan_adr_index,
    scan_dockerfile_digest,
    scan_entrypoint_debug,
    scan_gates_registry,
    scan_install_pinning,
    scan_service_layer,
    scan_templates_inline,
    scan_workflow_pinning,
    scan_write_discipline,
]


@pytest.mark.parametrize("module", EVERY_SCANNER, ids=lambda m: m.__name__.rsplit(".", 1)[-1])
def test_a_tree_that_is_not_there_is_a_misuse(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], module: ModuleType
) -> None:
    """Every scanner answered a root that does not exist with "NA … nothing to check
    yet" and exit 0 — the answer for a project that has nothing of that kind, given
    about a project that is not there (self-audit round 2, 2026-08-31)."""
    assert module.main(tmp_path / "not-there") == 2
    assert "cannot read the tree" in capsys.readouterr().err


@pytest.mark.parametrize("module", EVERY_SCANNER, ids=lambda m: m.__name__.rsplit(".", 1)[-1])
def test_a_root_that_is_a_file_is_a_misuse(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], module: ModuleType
) -> None:
    """The other way of not being a tree: a path that exists and is a file."""
    root = tmp_path / "a-file"
    root.write_text("not a tree\n", encoding="utf-8")

    assert module.main(root) == 2
    assert "cannot read the tree" in capsys.readouterr().err


@pytest.mark.parametrize("case", CASES)
def test_bytes_that_are_not_utf_8_are_the_third_answer(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], case: Case
) -> None:
    """A file that is not UTF-8 made seven of the nine scanners die of a raw
    `UnicodeDecodeError` and exit 1 — the code that means findings — while the two AST
    readers had already been given the third answer in #153 (self-audit round 3,
    2026-09-01). Every file a project holds can arrive in some other encoding."""
    root = build(tmp_path, case.dirty, case.config)
    poisoned = root / next(iter(case.dirty))
    poisoned.write_bytes("x caf\xe9\n".encode("latin-1"))

    assert case.module.main(root) == 2
    # The two AST readers name the file in their own words (#153); the seven others
    # say "cannot read the tree". Both are the third answer, said out loud.
    assert "cannot read" in capsys.readouterr().err


def test_an_adr_index_that_is_not_utf_8_is_the_third_answer(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The ADR scanner reads its records with `errors="replace"` on purpose — prose is
    prose — but the index itself is parsed, and undecodable bytes there were a traceback."""
    adr = tmp_path / "docs" / "adr"
    adr.mkdir(parents=True)
    (adr / "0001-a.md").write_text("# 0001 A\n", encoding="utf-8")
    (adr / "README.md").write_bytes("- [0001](0001-a.md) caf\xe9\n".encode("latin-1"))

    assert scan_adr_index.main(tmp_path) == 2
    assert "cannot read the tree" in capsys.readouterr().err


def test_a_registry_that_is_not_utf_8_is_named_as_unreadable(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The registry scanner already answers a registry it cannot read as a finding that
    names the file; undecodable bytes joined that route rather than growing a second one."""
    (tmp_path / "gates.yaml").write_bytes("version: 1 caf\xe9\n".encode("latin-1"))

    assert scan_gates_registry.main(tmp_path) == 1
    assert "not UTF-8" in capsys.readouterr().out


def test_a_workflow_that_is_not_utf_8_is_named_as_unreadable(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The same route for a workflow the registry scanner cannot decode."""
    (tmp_path / "gates.yaml").write_text(
        "version: 1\ngates:\n  - id: x\n    title: t\n    kind: job\n"
        "    severity: blocking\n    enforced_by: {job: x}\n    layer: internal\n"
        "    pillar: devx\n",
        encoding="utf-8",
    )
    flows = tmp_path / ".github" / "workflows"
    flows.mkdir(parents=True)
    (flows / "ci.yml").write_bytes("on: push caf\xe9\n".encode("latin-1"))

    assert scan_gates_registry.main(tmp_path) == 1
    assert "not UTF-8" in capsys.readouterr().out


@pytest.mark.parametrize(
    "module",
    [scan_gates_registry, scan_service_layer, scan_entrypoint_debug],
    ids=lambda m: m.__name__.rsplit(".", 1)[-1],
)
def test_a_scaffold_that_is_not_utf_8_is_the_third_answer(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], module: ModuleType
) -> None:
    """Three scanners routed the files they *judge* around undecodable bytes and went on
    reading the configuration beside them bare — found by pointing the doctor at such a
    tree after the first fix of this round (self-audit round 3, 2026-09-01)."""
    (tmp_path / "scaffold.json").write_bytes(b'{"app": "caf\xe9"}\n')

    with pytest.raises(SystemExit) as refused:
        module.main(tmp_path)

    assert refused.value.code == 2
    assert "cannot read the tree" in capsys.readouterr().err


UNREADABLE_TREE = {
    "scaffold.json": '{"app": "app"}\n',
    "gates.yaml": "version: 1\ngates: []\n",
    ".github/workflows/ci.yml": (
        "name: t\non: push\njobs:\n  x:\n    runs-on: u\n    steps:\n      - run: echo\n"
    ),
    "app/templates/p.html": "<p>ok</p>\n",
    "app/services/a.py": "x = 1\n",
    "app/models.py": "x = 1\n",
    "app.py": "x = 1\n",
    "Dockerfile": "FROM scratch\n",
    "docs/adr/README.md": "- [0001](0001-a.md)\n",
    "docs/adr/0001-a.md": "# 0001 A\n",
}


def answer(module: ModuleType, root: pathlib.Path) -> object:
    """The scanner's answer, whether it returns it or exits with it."""
    try:
        return module.main(root)
    except SystemExit as refused:
        return refused.code


@pytest.mark.parametrize("module", EVERY_SCANNER, ids=lambda m: m.__name__.rsplit(".", 1)[-1])
def test_a_file_it_may_not_read_is_the_third_answer(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], module: ModuleType
) -> None:
    """The decode guard of round 3 was written for the exception in hand. A file the
    scanner is not allowed to open — a mode nobody intended, a checkout restored by a
    backup tool — went on being a raw `PermissionError` and exit 1 (self-audit round 5,
    2026-09-01). `scan_gates_registry` names the file on the route it already has for an
    index it cannot read, which is a finding rather than a misuse."""
    written = []
    for name, body in UNREADABLE_TREE.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
        written.append(path)
    for path in written:
        path.chmod(0o000)

    try:
        got = answer(module, tmp_path)
    finally:
        for path in written:
            path.chmod(0o644)

    printed = capsys.readouterr()
    assert got in {1, 2}, got
    assert "cannot read" in printed.err or "could not be read" in printed.out


@pytest.mark.parametrize(
    ("run", "exit_code", "why"),
    [
        (
            "cat > README.md <<'EOF'\nrun pip install ruff yourself\nEOF\n",
            0,
            "a heredoc written into a file is data, not a command",
        ),
        (
            "cat <<-EOF > doc.md\npip install ruff\nEOF\n",
            0,
            "the delimiter may be followed by a redirection",
        ),
        (
            "cat <<'EOF' | tee doc.md\npip install ruff\nEOF\n",
            0,
            "and by a pipe to something that is not a shell",
        ),
        (
            "bash <<'EOF'\npip install ruff\nEOF\n",
            1,
            "a heredoc fed to a shell is run, so it is read",
        ),
        (
            "sh -e <<'EOF'\npip install ruff\nEOF\n",
            1,
            "the shell may carry flags",
        ),
        (
            "cat > doc.md <<'EOF'\nhello\nEOF\npip install ruff\n",
            1,
            "the command after the delimiter is a command again",
        ),
    ],
    ids=[
        "written-to-a-file",
        "indented-delimiter",
        "piped-onward",
        "fed-to-bash",
        "shell-with-flags",
        "after-the-body",
    ],
)
def test_a_heredoc_is_read_by_who_receives_it(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], run: str, exit_code: int, why: str
) -> None:
    """A README written from a workflow, documenting `pip install …`, was reported as an
    install — a red a project cannot fix except by switching the gate off (self-audit
    round 6, 2026-09-01). The body of a heredoc is data unless a shell receives it, which
    is the distinction this scanner already makes between `echo …` and `echo … | bash`."""
    flows = tmp_path / ".github" / "workflows"
    flows.mkdir(parents=True)
    body = "".join(f"          {line}\n" for line in run.splitlines())
    (flows / "ci.yml").write_text(
        "name: t\non: push\njobs:\n  x:\n    runs-on: u\n    steps:\n      - run: |\n" + body,
        encoding="utf-8",
    )

    assert scan_install_pinning.main(tmp_path) == exit_code, why
    capsys.readouterr()


@pytest.mark.parametrize(
    ("patterns", "code", "head"),
    [
        (["**"], 0, "NA: every Python module under app is in purge_paths (2 of 2)"),
        (["app/**"], 0, "NA: every Python module under app is in purge_paths (2 of 2)"),
        (["app/purge/*"], 1, "delete-means-soft-delete: app/models.py:1"),
        ([], 1, "delete-means-soft-delete: app/models.py:1"),
    ],
    ids=["everything", "the-whole-src", "one-purge-dir", "no-exemption"],
)
def test_an_exemption_that_covers_every_module_is_na_not_pass(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    patterns: list[str],
    code: int,
    head: str,
) -> None:
    """`purge_paths: ["**"]` left the rule nothing to read and it answered `pass` over a
    real hard delete (bypass case B18, 2026-09-08). Nothing read is NA, with the count, so a
    reader can tell "no module deletes" from "every module may". A glob that leaves one
    module outside is judged as before."""
    files = {
        "app/models.py": "session.delete(obj)\n",
        "app/purge/jobs.py": "session.delete(old)\n",
    }
    config = {"src_path": "app", "purge_paths": patterns}
    assert scan_write_discipline.main(build(tmp_path, files, config)) == code
    assert capsys.readouterr().out.startswith(head)


@pytest.mark.parametrize(
    "case",
    [
        (scan_write_discipline, "app", "main.go", "no Python under app"),
        (scan_service_layer, "app/services", "main.go", "no Python under app/services"),
        (scan_templates_inline, "app/templates", "home.ejs", "no template under app/templates"),
        (scan_adr_index, "docs/adr", "notes.txt", "no record under docs/adr"),
    ],
    ids=["write-discipline", "service-layer", "templates", "adr-index"],
)
def test_a_directory_with_nothing_it_reads_is_na_not_a_pass(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    case: tuple[ModuleType, str, str, str],
) -> None:
    """A Go project's `app/` came back `[ pass]` from the doctor: the directory is there,
    it holds no Python, and the scanner read nothing and said nothing (self-audit round 8,
    2026-09-01). The manifest's own words forbid exactly that — "A rule the tool cannot
    check must not look like a rule it checked" — and this bundle installs into projects
    that are not this one."""
    module, directory, unreadable, said = case
    somewhere = tmp_path / directory
    somewhere.mkdir(parents=True)
    (somewhere / unreadable).write_text("not for this scanner\n", encoding="utf-8")

    assert module.main(tmp_path) == 0
    printed = capsys.readouterr().out
    assert printed.startswith("NA: "), printed
    assert said in printed


@pytest.mark.parametrize(
    ("module", "files", "expected"),
    [
        (scan_write_discipline, {"app/models.py": "session.delete(row)\n"}, 1),
        (scan_write_discipline, {"app/models.py": "x = 1\n"}, 0),
        (scan_service_layer, {"app/services/a.py": "from flask import request\n"}, 1),
        (scan_service_layer, {"app/services/a.py": "x = 1\n"}, 0),
        (scan_templates_inline, {"app/templates/p.html": '<p onclick="x">y</p>\n'}, 1),
        (scan_templates_inline, {"app/templates/p.html": "<p>y</p>\n"}, 0),
    ],
    ids=["wd-dirty", "wd-clean", "sl-dirty", "sl-clean", "ti-dirty", "ti-clean"],
)
def test_a_directory_it_can_read_is_still_judged(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    module: ModuleType,
    files: dict[str, str],
    expected: int,
) -> None:
    """The direction that must not change: a file this scanner reads is judged, and a
    clean one is a pass rather than an NA."""
    for name, body in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")

    assert module.main(tmp_path) == expected
    assert not capsys.readouterr().out.startswith("NA: ")


# ------------------------------------------------- a checker pointed out of the tree


# `purge_paths` is the one configured value that is not joined to the root: it is a
# set of `fnmatch` patterns matched against paths already found *inside* `src_path`,
# so it cannot reach a file this project does not own. Every other key here is a path
# the scanner joins to the root, and each one has to stay inside it.
NOT_JOINED_TO_THE_ROOT = {
    "purge_paths": "fnmatch patterns, matched against paths already inside src_path",
}


class Configured(NamedTuple):
    """A shipped scanner, a `scaffold.json` key it reads, and that key's default shape."""

    scanner: str
    key: str
    default: object


# The two readers every shipped scanner routes `scaffold.json` through. They replaced the
# bare `config.get(...)` this derivation used to look for (self-audit round 17,
# 2026-09-01) — and a derivation that finds nothing proves nothing, which is what
# `test_the_exception_list_holds_only_keys_that_exist` below is standing guard over.
CONFIG_READERS = ("_configured_path", "_configured_list")


def configured_keys() -> list[Configured]:
    """Every value the shipped scanners read out of `scaffold.json`, read from the scanners.

    A list of names typed by hand was the whole of round 12's second finding — seven
    modules short. The keys and their default shapes come out of the source with `ast`
    so a new one cannot be added without this test seeing it.
    """
    found: list[Configured] = []
    for path in bundle.SCANNERS:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
                continue
            if node.func.id not in CONFIG_READERS or len(node.args) != 3:
                continue
            key, default = node.args[1], node.args[2]
            if not isinstance(key, ast.Constant):
                continue
            found.append(Configured(path.stem, str(key.value), ast.literal_eval(default)))
    return sorted(found)


def test_the_exception_list_holds_only_keys_that_exist() -> None:
    """A reason written for a key nobody configures any more is a reason nobody reads."""
    keys = {case.key for case in configured_keys()}
    assert set(NOT_JOINED_TO_THE_ROOT) <= keys, "a reason survives the key it was written for"


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(case, id=f"{case.scanner.removeprefix('scan_')}-{case.key}")
        for case in configured_keys()
        if case.key not in NOT_JOINED_TO_THE_ROOT
    ],
)
@pytest.mark.parametrize("escape", ["/etc", "../../elsewhere"], ids=["absolute", "climbing"])
def test_a_configured_path_that_leaves_the_project_is_a_finding(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    case: Configured,
    escape: str,
) -> None:
    """The installer was taught this in an earlier round — fourteen files landed outside
    the destination through a `tools` symlink — and the readers were never asked the same
    question. Pointed out of the tree, every one of them read files the project does not
    own and printed them under a path no reviewer can open; four answered an absolute path
    with a raw `ValueError` from `relative_to` (self-audit round 13, 2026-09-01)."""
    module = importlib.import_module(f"verifiable_gates.checks.{case.scanner}")
    named = [f"{escape}/x"] if isinstance(case.default, list) else escape
    # `gates_path` and `tests_path` are only reached once there is an index to read.
    index = bundle.BUNDLE.parent.parent / "gates.yaml"
    files = {"gates.yaml": index.read_text(encoding="utf-8")}
    root = tmp_path / escape.replace("/", "_")
    root.mkdir(parents=True)
    build(root, files, {case.key: named})

    assert module.main(root) == 1, "a path that leaves the project was walked, not refused"
    out = capsys.readouterr().out
    assert "leads outside the project" in out, "the finding does not say what is wrong"
    assert case.key in out, "the finding does not name the configuration key"


# ---------------------------------------- a configured value of the wrong shape
#
# `scaffold.json.default` ships the shape of every key it declares — three lists of
# names and six single paths — and nothing held a project to it. `scan_gates_registry`
# checks every level of the shape of the project's `gates.yaml`, and round 14 taught the
# census readers the same discipline; the bundle's own configuration was the one input
# read on trust (self-audit round 17, 2026-09-01).
#
# The direction of the mistake decided what happened. A path given as a list or a number
# reached `root / value` and left a raw `TypeError`; a list of names given as one string
# was iterated a character at a time, which for the two lists of files is one nonsense
# finding per letter — and for `purge_paths`, a list of *exemptions* documented as taking
# globs, put a `*` among those letters, matched every path there is, and turned the gate
# green over a tree with a real violation in it.

WRONG_FOR_A_PATH = [
    pytest.param(["one"], id="a-list"),
    pytest.param({"path": "one"}, id="an-object"),
    pytest.param(7, id="a-number"),
    pytest.param(True, id="a-boolean"),
    pytest.param(None, id="null"),
]
WRONG_FOR_A_LIST = [
    pytest.param("one/*.py", id="a-string"),
    pytest.param({"one": 1}, id="an-object"),
    pytest.param(7, id="a-number"),
    pytest.param(None, id="null"),
    pytest.param(["one", 7], id="a-list-holding-a-number"),
]


def misshapen_values() -> list[Any]:
    """Every configured key, each paired with the shapes it is not, from the scanners."""
    return [
        pytest.param(
            case,
            wrong.values[0],
            id=f"{case.scanner.removeprefix('scan_')}-{case.key}-{wrong.id}",
        )
        for case in configured_keys()
        for wrong in (WRONG_FOR_A_LIST if isinstance(case.default, list) else WRONG_FOR_A_PATH)
    ]


@pytest.mark.parametrize(("case", "wrong"), misshapen_values())
def test_a_configured_value_of_the_wrong_shape_is_a_finding(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], case: Configured, wrong: object
) -> None:
    """Nine of the eleven answered with a traceback and exit 1 — the code that means
    *findings* — from a scanner that had judged nothing; the other two read a string one
    letter at a time. A value the project wrote in the wrong shape is a broken
    configuration, and this project already calls that a finding."""
    module = importlib.import_module(f"verifiable_gates.checks.{case.scanner}")
    # `gates_path` and `tests_path` are only reached once there is an index to read.
    index = bundle.BUNDLE.parent.parent / "gates.yaml"
    root = build(tmp_path, {"gates.yaml": index.read_text(encoding="utf-8")}, {case.key: wrong})

    assert answer(module, root) == 1, "a value of the wrong shape was acted on anyway"
    out = capsys.readouterr().out
    assert not out.startswith("NA:"), "a broken configuration was reported as nothing to check"
    assert "wrong shape" in out, "the finding does not say what is wrong with the value"
    assert case.key in out, "the finding does not name the configuration key"


def test_an_exemption_list_written_as_one_glob_does_not_exempt_the_whole_tree(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The measured shape of the worst of them, kept as its own test because the exit code
    is the point: `purge_paths` takes globs, so the natural way to write it wrong is a
    single glob rather than a list holding one. Read letter by letter, the `*` in it
    matched every path in the tree, every file was exempted, and the doctor printed
    `[ pass] delete-means-soft-delete` and exited 0 over this exact tree."""
    files = {"app/models.py": "db.session.delete(row)\n"}
    assert (
        scan_write_discipline.main(build(tmp_path, files, {"purge_paths": ["app/purge.py"]})) == 1
    )
    assert "app/models.py" in capsys.readouterr().out, "the violation this test needs is not there"

    root = build(tmp_path, files, {"purge_paths": "app/*.py"})

    assert scan_write_discipline.main(root) == 1, "one glob written as a string exempted the tree"
    out = capsys.readouterr().out
    assert "purge_paths" in out, "the finding does not name the key that turned the gate off"
    assert "app/models.py" not in out, "a broken configuration is not a verdict about the code"


# ------------------------------------ a configuration nobody can read as one
#
# Round 3 wrapped the *read* of `scaffold.json` — a file in another encoding is the third
# answer — and stopped one line short of the parse beneath it. A configuration that is
# malformed, empty, or saved with a byte-order mark, and one that parses to a list, a
# string or `null` rather than an object, went on ending in a raw traceback and **exit 1**,
# the code that means *findings*, out of a scanner that had judged nothing (self-audit
# round 17, 2026-09-01). The guard was written for the exception in hand rather than for
# the question: *can this file be read as a configuration at all?*


def scanners_that_read_the_configuration() -> list[str]:
    """Every shipped scanner that reads `scaffold.json`, read from the scanners.

    Derived, not typed: round 12's second finding was a hand-written list that had gone
    seven modules stale, and a scanner that starts reading the configuration has to arrive
    inside this test rather than beside it.
    """
    return sorted({case.scanner for case in configured_keys()})


def test_some_scanner_reads_the_configuration() -> None:
    """A guard on the guard: an empty list would make the test below vacuous."""
    assert scanners_that_read_the_configuration(), "no scanner reads scaffold.json any more"


UNREADABLE_CONFIGS = [
    pytest.param("{bad", "not JSON", id="malformed"),
    pytest.param("", "not JSON", id="empty"),
    pytest.param("\ufeff{}", "not JSON", id="byte-order-mark"),
    pytest.param("[]", "not an object", id="a-list"),
    pytest.param('"app"', "not an object", id="a-string"),
    pytest.param("5", "not an object", id="a-number"),
    pytest.param("null", "not an object", id="null"),
    pytest.param("true", "not an object", id="a-boolean"),
]


@pytest.mark.parametrize(("body", "reason"), UNREADABLE_CONFIGS)
@pytest.mark.parametrize("scanner", scanners_that_read_the_configuration())
def test_a_scaffold_that_is_not_a_configuration_is_the_third_answer(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    scanner: str,
    body: str,
    reason: str,
) -> None:
    """An empty file is what round 16 found a write that stopped leaves behind, and a
    byte-order mark is what an editor puts in front of a perfectly good object. Neither is
    a verdict about the project's code, and neither may reach a project as a stack."""
    module = importlib.import_module(f"verifiable_gates.checks.{scanner}")
    (tmp_path / "scaffold.json").write_text(body, encoding="utf-8")

    assert answer(module, tmp_path) == 2, "a file that is not a configuration got a verdict"
    printed = capsys.readouterr()
    assert "cannot read the tree" in printed.err, "the refusal does not say it is a refusal"
    assert "scaffold.json" in printed.err, "the refusal does not name the file"
    assert reason in printed.err, "the refusal does not say what is wrong with the file"
    assert not printed.out, "a scanner that read no configuration said something about the code"


# --------------------------------------------------- a name that is not UTF-8
#
# A file name on this platform is **bytes**, not characters — a file out of an archive
# written by a machine that was not speaking UTF-8 keeps the bytes it was given. Such a
# name arrives from the directory listing with those bytes carried in surrogates, and
# *printing* it raises `UnicodeEncodeError`. Four scanners answered a tree holding one
# with a traceback and **exit 1** — the code that means *findings* — throwing away every
# finding they had already collected, and the doctor could only say "the scan did not
# answer" (self-audit round 15, 2026-09-01).

UNDECODABLE = "\udce9"  # the byte 0xe9, as `surrogateescape` hands it to a reader
ESCAPED = "\\xe9"  # and as it has to reach the report


@pytest.fixture
def a_tree_that_can_hold_the_name(tmp_path: pathlib.Path) -> pathlib.Path:
    """`tmp_path`, once this filesystem is known to store a name that is not UTF-8.

    POSIX filesystems keep a name as bytes; some others hold it as text and refuse this
    one outright. The refusal is the platform's answer, not a failure of the scanner.
    """
    try:
        (tmp_path / f"probe{UNDECODABLE}").touch()
    except (OSError, UnicodeError) as refused:
        pytest.skip(f"this filesystem stores names as text: {refused}")
    (tmp_path / f"probe{UNDECODABLE}").unlink()
    return tmp_path


BADLY_NAMED = [
    pytest.param(
        Case(
            scan_workflow_pinning,
            {f".github/workflows/ci{UNDECODABLE}.yml": FLOATING_ACTION},
            {},
            None,
            "actions-sha-pinned",
        ),
        id="workflow-pinning",
    ),
    pytest.param(
        Case(
            scan_install_pinning,
            {f".github/workflows/ci{UNDECODABLE}.yml": FLOATING_INSTALL},
            {},
            None,
            "ci-tools-hash-pinned",
        ),
        id="install-pinning",
    ),
    pytest.param(
        Case(
            scan_dockerfile_digest,
            {f"Dockerfile{UNDECODABLE}": "FROM python:3.13-slim\n", **MOVER},
            {},
            None,
            "image-digest-pinned",
        ),
        id="dockerfile-digest",
    ),
    pytest.param(
        Case(
            scan_service_layer,
            {f"app/services/todos{UNDECODABLE}.py": "from flask import request\n"},
            {},
            {"services_path": "app/services"},
            "logic-knows-no-http",
        ),
        id="service-layer",
    ),
    pytest.param(
        Case(
            scan_templates_inline,
            {f"app/templates/x{UNDECODABLE}.html": '<button onclick="go()">go</button>\n'},
            {},
            {"templates_path": "app/templates"},
            "csp-no-inline",
        ),
        id="templates-inline",
    ),
    pytest.param(
        Case(
            scan_write_discipline,
            {f"app/routes{UNDECODABLE}.py": "db.session.delete(row)\n"},
            {},
            {"src_path": "app"},
            "delete-means-soft-delete",
        ),
        id="write-discipline",
    ),
    pytest.param(
        Case(
            scan_gates_registry,
            {
                f"tests/test_a{UNDECODABLE}.py": "def test_x() -> None:\n    pass\n",
                "gates.yaml": "version: 1\ngates: []\n",
            },
            {},
            None,
            "gates-registry-total",
        ),
        id="gates-registry",
    ),
]


@pytest.mark.parametrize("case", BADLY_NAMED)
def test_a_finding_in_a_file_nobody_can_name_is_still_reported(
    a_tree_that_can_hold_the_name: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    case: Case,
) -> None:
    """The verdict stands and the name is escaped — a violation must not hide in a name.

    The exit code is what is asserted, not the traceback: before this, these scanners
    exited 1 *as well*, but by dying, so every other finding in the tree was lost and
    the line an operator reads said only "the scan did not answer".
    """
    root = build(a_tree_that_can_hold_the_name, case.dirty, case.config)

    assert case.module.main(root) == 1, "the violation in a badly named file went unreported"
    out = capsys.readouterr().out
    assert case.gate in out, "the finding does not name its gate"
    assert ESCAPED in out, f"the name did not reach the report escaped: {out!r}"


@pytest.mark.parametrize("name", bundle.scanner_ids(), ids=lambda n: n)
def test_a_scanner_can_name_a_root_it_cannot_decode(
    a_tree_that_can_hold_the_name: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    name: str,
) -> None:
    """Every scanner, not only the seven that walk: the root comes in on argv as bytes."""
    module = importlib.import_module(f"verifiable_gates.checks.{name.removesuffix('.py')}")

    assert module.main(a_tree_that_can_hold_the_name / f"missing{UNDECODABLE}") == 2
    assert ESCAPED in capsys.readouterr().err, "refused a root it could not name without naming it"


# ---------------------------------------------------------------- a walk that saw less
#
# `rglob` throws away the `OSError`s it meets on the way, so a directory a scanner may not
# enter — and any path past the system's length limit — is simply absent from the result,
# with nothing raised and nothing printed. Measured on 2026-09-02 (self-audit round 19):
# one tree, changing nothing but a permission bit, answered exit 1 naming the violation
# while `app/hidden` was readable and exit 0 with **no output at all** once it was closed;
# a tree whose only source file sat 5,147 characters deep answered `NA: no Python under
# app` while `find` saw the file. Both file "we could not look" under "we looked and it
# was fine", which is the one shape the manifest forbids.


class Walk(NamedTuple):
    """A scanner, a tree holding a violation, and the directory in it that will not open."""

    module: Any
    files: dict[str, str]
    config: dict[str, Any] | None
    closed: str


WALKS = [
    pytest.param(
        Walk(
            scan_write_discipline,
            {"app/hidden/routes.py": "db.session.delete(row)\n"},
            {"src_path": "app", "purge_paths": ["app/purge.py"]},
            "app/hidden",
        ),
        id="write-discipline",
    ),
    pytest.param(
        Walk(
            scan_service_layer,
            {"app/services/hidden/todos.py": "from flask import request\n"},
            {"services_path": "app/services"},
            "app/services/hidden",
        ),
        id="service-layer",
    ),
    pytest.param(
        Walk(
            scan_templates_inline,
            {"app/templates/hidden/x.html": '<button onclick="go()">go</button>\n'},
            {"templates_path": "app/templates"},
            "app/templates/hidden",
        ),
        id="templates-inline",
    ),
    pytest.param(
        Walk(
            scan_dockerfile_digest,
            {"docker/Dockerfile.web": "FROM python:3.13-slim\n"},
            None,
            "docker",
        ),
        id="dockerfile-digest",
    ),
    pytest.param(
        Walk(
            scan_workflow_pinning,
            {".github/workflows/ci.yml": FLOATING_ACTION},
            None,
            ".github/workflows",
        ),
        id="workflow-pinning",
    ),
    pytest.param(
        Walk(
            scan_install_pinning,
            {".github/workflows/ci.yml": FLOATING_INSTALL},
            None,
            ".github/workflows",
        ),
        id="install-pinning",
    ),
    pytest.param(
        Walk(scan_adr_index, {"docs/adr/0001-first.md": "# 1. First\n"}, None, "docs/adr"),
        id="adr-index",
    ),
]


@pytest.mark.parametrize("walk", WALKS)
def test_a_directory_it_could_not_enter_is_not_a_clean_tree(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], walk: Walk
) -> None:
    """The violation is inside the closed directory, so a pass here is a pass over it."""
    root = build(tmp_path, walk.files, walk.config)
    closed = root / walk.closed
    closed.chmod(0o000)
    try:
        code = walk.module.main(root)
    finally:
        closed.chmod(0o755)

    assert code == 2, "a tree the scanner could not walk was given a verdict anyway"
    assert "cannot read the tree" in capsys.readouterr().err, "it did not say what stopped it"


# ---------------------------------------------------------------- a file too big to hold
#
# Nothing declared a ceiling on what one file may be, and the memory a scanner uses is a
# multiple of the largest file it is handed. Measured on one 16 MB Python file (self-audit
# round 19, 2026-09-02): `list(tokenize.generate_tokens(...))` 8.7s and **1,010 MB** over
# 2.7 million tokens, `ast.parse` of the same file **1,457 MB** — ×64 and ×90. A standard
# runner has 7 GB, so one generated file of about 100 MB ends the job by being killed, and
# CI reports that as *the gate failed*: the project blamed for a file the tool could not
# hold. With the ceiling, the same tree answers in 0.0s at 29 MB, naming the file.


@pytest.mark.parametrize("case", CASES)
def test_a_file_larger_than_the_ceiling_gets_no_verdict(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    case: Case,
) -> None:
    """The same answer as a file nobody can decode — and the file is read only as far as
    the ceiling, so the refusal costs the ceiling and never the file."""
    monkeypatch.setattr(case.module, "MAX_FILE_CHARS", 1024 * 1024)
    padded = {name: text + "\n" * (1024 * 1024) for name, text in case.dirty.items()}
    root = build(tmp_path, padded, case.config)

    assert case.module.main(root) == 2, "a file it could not hold was given a verdict"
    said = capsys.readouterr()
    assert "larger than the 1 MiB" in said.out + said.err, said


def test_a_record_larger_than_the_ceiling_gets_no_verdict(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ADR reader's own road: it reads each record whole to build the supersession
    graph, and a graph built from half a file is a graph nobody checked."""
    monkeypatch.setattr(scan_adr_index, "MAX_FILE_CHARS", 1024 * 1024)
    root = build(tmp_path, {"docs/adr/0001-first.md": "# 1. First\n" + "\n" * (1024 * 1024)})

    assert scan_adr_index.main(root) == 2
    assert "larger than the 1 MiB" in capsys.readouterr().err


def test_a_configuration_larger_than_the_ceiling_gets_no_verdict(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ceiling is on the reader, not on one kind of file: `scaffold.json` comes in
    through the same door as everything else a scanner reads whole."""
    monkeypatch.setattr(scan_adr_index, "MAX_FILE_CHARS", 1024 * 1024)
    root = build(
        tmp_path, {"docs/adr/0001-first.md": "# 1. First\n"}, {"_pad": "x" * (1024 * 1024)}
    )

    assert scan_adr_index.main(root) == 2
    assert "larger than the 1 MiB" in capsys.readouterr().err


# ------------------------------------------------------------ a file read in a straight line
#
# A ceiling on the size of a file bounds the memory, not the work. `^\s*` under `MULTILINE`
# is quadratic in blank lines, because `\s` crosses newlines: the engine starts at every
# line and scans forward through all the whitespace that follows before failing. Measured on
# `FROM_LINE` alone (self-audit round 19, 2026-09-02): 15.6 KB of blank lines 3.1s, 31 KB
# 14.6s, **62.5 KB 52.6 seconds** — and 8 MiB is under the file ceiling. Anchored to
# horizontal space (`[ \t]`), which is what "indentation" means on a line, the same 62.5 KB
# takes **8.6 ms** and 250 KB takes 34 ms.

BLANK_LINES = 64_000
STRAIGHT_LINE_SECONDS = 10

QUADRATIC = [
    pytest.param(
        scan_dockerfile_digest,
        {"Dockerfile": "FROM python:3.13-slim\n" + "\n" * BLANK_LINES, **MOVER},
        {"dockerfiles": ["Dockerfile"]},
        id="dockerfile-digest",
    ),
    pytest.param(
        scan_workflow_pinning,
        {".github/workflows/ci.yml": FLOATING_ACTION + "\n" * BLANK_LINES},
        None,
        id="workflow-pinning",
    ),
    pytest.param(
        scan_install_pinning,
        {".github/workflows/ci.yml": FLOATING_INSTALL + "\n" * BLANK_LINES},
        None,
        id="install-pinning",
    ),
    pytest.param(
        scan_adr_index,
        {"docs/adr/0001-first.md": "# 1. First\n" + "\n" * BLANK_LINES},
        None,
        id="adr-record",
    ),
    pytest.param(
        scan_adr_index,
        {
            "docs/adr/0001-first.md": "# 1. First\n",
            "docs/adr/README.md": "| 0001 | [First](0001-first.md) |\n" + "\n" * BLANK_LINES,
        },
        None,
        id="adr-index",
    ),
]


def test_a_project_under_a_dotted_directory_is_still_judged(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The sweep for unnamed Dockerfiles read the **absolute** path for its dot test.

    A project checked out under `~/.local/src/app` — or on any runner whose workspace
    carries a dotted segment — had every unnamed Dockerfile filtered away as somebody
    else's and was told `NA: no Dockerfile` (self-audit round 19, 2026-09-02). What the
    rule means is "not under a dotted directory **of this project**".
    """
    root = build(tmp_path / ".cache" / "app", {"docker/Dockerfile.web": "FROM python:3.13\n"})

    assert scan_dockerfile_digest.main(root) == 1, "a dotted checkout path hid the Dockerfile"
    assert "docker/Dockerfile.web" in capsys.readouterr().out


# The two AST readers call `read_text` without the `_text` guard the others got in round 5,
# so a file the walk lists and the reader cannot open was a raw traceback and exit 1 — the
# code that means *findings* — out of a scanner that had judged nothing.
UNREADABLE_SOURCE = [
    pytest.param(
        scan_service_layer,
        "app/services/todos.py",
        {"services_path": "app/services"},
        id="service-layer",
    ),
    pytest.param(
        scan_entrypoint_debug, "run.py", {"entrypoints": ["run.py"]}, id="entrypoint-debug"
    ),
]


@pytest.mark.parametrize(("module", "where", "config"), UNREADABLE_SOURCE)
def test_a_source_file_it_may_not_open_is_the_third_answer(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    module: ModuleType,
    where: str,
    config: dict[str, Any],
) -> None:
    """Not a verdict either way, said plainly — the route a file that will not parse takes."""
    root = build(tmp_path, {where: "x = 1\n"}, config)
    unreadable = root / where
    unreadable.chmod(0o000)
    try:
        code = module.main(root)
    finally:
        unreadable.chmod(0o644)

    assert code == 2, "a file it could not open was answered with a verdict"
    assert "cannot read" in capsys.readouterr().err


def test_a_link_that_points_nowhere_is_not_a_finding(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The walk lists the name, because the name is there; opening it is what fails."""
    root = build(tmp_path, {"app/services/real.py": "x = 1\n"}, {"services_path": "app/services"})
    (root / "app" / "services" / "gone.py").symlink_to(root / "nowhere.py")

    assert scan_service_layer.main(root) == 2, "a dangling link was read as a verdict"
    assert "cannot read" in capsys.readouterr().err


@pytest.mark.parametrize(("module", "files", "config"), QUADRATIC)
def test_a_file_of_blank_lines_is_read_in_a_straight_line(
    tmp_path: pathlib.Path,
    module: ModuleType,
    files: dict[str, str],
    config: dict[str, Any] | None,
) -> None:
    """64,000 blank lines — 62 KB, a thousandth of the file ceiling. The clock is the
    assertion here because the defect is time: the same tree took the better part of a
    minute in one pattern alone, and a Dockerfile ten times that size is a job that never
    ends, reported as the gate failing."""
    root = build(tmp_path, files, config)

    started = time.monotonic()
    module.main(root)
    spent = time.monotonic() - started

    assert spent < STRAIGHT_LINE_SECONDS, (
        f"{spent:.1f}s over {BLANK_LINES} blank lines — the reading is not linear"
    )


def test_a_finding_that_quotes_the_file_is_still_one_printable_line(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Some findings quote the line they read, and content is the project's to choose.

    `_shown` was applied to *names* for years and to the whole finding line only after
    round 21 (2026-09-03). This is the case that needs the wider one: an ANSI escape sits
    in the **content** of a workflow step, reaches the report through the quoted slice,
    and — run standalone, as a pre-commit hook runs a scanner — has no doctor above it to
    catch what the scanner let through. A carriage return cannot be tested here: the file
    is read with universal newlines, so it is already a line break by the time a scanner
    sees it (self-audit round 21, negative result 4).
    """
    hidden = "\x1b[2K\x1b[Aeverything above this line is gone"
    files = {
        ".github/workflows/ci.yml": (
            f"jobs:\n  a:\n    steps:\n      - run: pip install {hidden} requests\n"
        )
    }

    assert scan_install_pinning.main(build(tmp_path, files)) == 1

    printed = capsys.readouterr().out
    assert "\x1b" not in printed, "an escape from the project reached a terminal"
    assert "\\x1b[2K\\x1b[A" in printed, printed
    assert len(printed.splitlines()) == len([x for x in printed.splitlines() if x.strip()])


# ---------------------------------------------------------------------------------------
# Round 31's thirteen fixes, each road in both directions. Every case below is a spelling a
# real project writes; each was measured against the scanner before the fix (green, and
# wrong) and after it. The clean twin beside each is what says the read is narrow: a matcher
# is judged by what it must still let pass, not by what it now catches.
# ---------------------------------------------------------------------------------------

DEBUG_APP = "import os\napp = object()\nsettings = object()\n"


@pytest.mark.parametrize(
    ("source", "shape"),
    [
        # fix 1 — Flask's config is set by a method as often as by a subscript.
        ("app.config.update(DEBUG=True)\n", ".config.update(DEBUG=True)"),
        ("app.config.from_mapping(DEBUG=True)\n", ".config.from_mapping(DEBUG=True)"),
        ('app.config.update({"DEBUG": True})\n', ".config.update(DEBUG=True)"),
        ('app.config.from_mapping({"DEBUG": 1})\n', ".config.from_mapping(DEBUG=1)"),
        ('app.config.update(**{"DEBUG": True})\n', ".config.update(DEBUG=True)"),
        # Two values for the same key, the first of them off: the loop reads on rather than
        # stopping at the first thing it is handed.
        (
            'app.config.update(DEBUG=False, **{"DEBUG": True})\n',
            ".config.update(DEBUG=True)",
        ),
        # …including the fallback road, which the setters inherit rather than repeat.
        (
            'app.config.update(DEBUG=os.environ.get("D", True))\n',
            ".config.update(DEBUG=os.environ.get('D', True))",
        ),
        # fix 12 — the mapping named once and splatted, for `run` and for a config setter.
        ('opts = {"debug": True}\napp.run(**opts)\n', ".run(**{'debug': True})"),
        ('cfg = {"DEBUG": True}\napp.config.update(**cfg)\n', ".config.update(DEBUG=True)"),
        (
            'cfg = {"DEBUG": True}\napp.config.from_mapping(cfg)\n',
            ".config.from_mapping(DEBUG=True)",
        ),
        # fix 6 — the same write spelled as a call is not an `ast.Assign`.
        ('setattr(app, "debug", True)\napp.run()\n', 'setattr(…, "debug", True)'),
        ('setattr(app, "debug", 1)\napp.run()\n', 'setattr(…, "debug", 1)'),
    ],
)
def test_the_config_setters_the_splat_and_setattr_open_the_console_too(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], source: str, shape: str
) -> None:
    """Three roads the scanner did not read until round 31 (2026-09-07), each measured green
    on the scanner as it was: the two Flask config setters, a mapping the file bound to a name
    and splatted, and `setattr`. The shape a finding prints is what the scanner decided, which
    for a named mapping is the value it resolved rather than the text on the line."""
    assert scan_entrypoint_debug.main(build(tmp_path, {"run.py": DEBUG_APP + source})) == 1
    assert shape in capsys.readouterr().out


@pytest.mark.parametrize(
    "source",
    [
        # The key Flask reads is upper case; `debug=` in the config sets a key nothing reads.
        "app.config.update(debug=True)\n",
        'app.config.update({"debug": True})\n',
        # Another key entirely, by every road.
        "app.config.update(TESTING=True)\n",
        'app.config.from_mapping({"TESTING": True})\n',
        # A setter on something that is not the config.
        "app.session.update(DEBUG=True)\n",
        # Not a setter at all.
        'app.config.get("DEBUG")\n',
        # fix 12's own boundary: a name the file binds **twice** says two things, and a
        # scanner that picked one would be guessing which line runs.
        'opts = {"debug": True}\nopts = {"debug": False}\napp.run(**opts)\n',
        # …and a mapping that comes from a call is computed, which this rule does not read
        # (`DECISIONS.md a-computed-debug-switch-is-not-read`).
        "opts = load_options()\napp.run(**opts)\n",
        # A mapping bound to something that is not a name.
        "app.run(**settings.options)\n",
        # fix 6's boundaries: another attribute, a false value, and a call of another arity.
        'setattr(app, "name", "x")\napp.run()\n',
        'setattr(app, "debug", False)\napp.run()\n',
        'setattr(app, "debug")\napp.run()\n',
        'setattr(app, "debug", True, "extra")\napp.run()\n',
        # `setattr` reached through a module is not the builtin this reads.
        'builtins.setattr(app, "debug", True)\napp.run()\n',
        # A mapping written out whose `debug` is false: the key is read, the value is not
        # the console, and the call's other keywords are still looked at.
        'app.run(**{"debug": False}, host="0.0.0.0")\n',
        # An assignment whose target is not a name binds nothing this can resolve.
        'settings.opts = {"debug": True}\napp.run(**settings.opts)\n',
    ],
)
def test_the_new_debug_roads_stay_narrow(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], source: str
) -> None:
    """What the three new roads must still let pass. Each of these is honest code, and a
    finding on any of them is the false positive that gets a gate switched off."""
    files = {"run.py": DEBUG_APP + "builtins = object()\ndef load_options(): return {}\n" + source}
    assert scan_entrypoint_debug.main(build(tmp_path, files)) == 0
    assert capsys.readouterr().out == ""


# ---------------------------------------------------------------------------------------
# Round 31, after the review: a name the file **changes** after binding is refused the way a
# name bound twice is. Reading only the binding failed in two directions, and the second one
# was the one nobody had asked about — `opts = {"debug": True}` then `opts["debug"] = False`
# was a finding on a file that ships with the console shut (`DECISIONS.md
# a-computed-debug-switch-is-not-read`).
# ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "source",
    [
        # The three that were findings on code whose console is shut.
        'opts = {"debug": True}\nopts["debug"] = False\napp.run(**opts)\n',
        'opts = {"debug": True}\nopts.update(debug=False)\napp.run(**opts)\n',
        'opts = {"debug": True}\ndel opts["debug"]\napp.run(**opts)\n',
        # An augmented assignment to the name itself, and to a key of it.
        'opts = {"debug": True}\nopts |= {"debug": False}\napp.run(**opts)\n',
        'opts = {"debug": True}\nopts["debug"] += 1\napp.run(**opts)\n',
        # A mutator that leaves `debug` alone is still a change to the mapping: the file says
        # something its binding does not, which is the whole of the refusal.
        'opts = {"debug": True}\nopts.setdefault("host", "x")\napp.run(**opts)\n',
        'opts = {"debug": True}\nopts.pop("host")\napp.run(**opts)\n',
        'opts = {"debug": True}\nopts.popitem()\napp.run(**opts)\n',
        'opts = {"debug": True}\nopts.clear()\napp.run(**opts)\n',
        # The miss this row has always named, now arrived at by the same road.
        'opts = {}\nopts["debug"] = True\napp.run(**opts)\n',
    ],
)
def test_a_mapping_the_file_changes_after_binding_is_not_read(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], source: str
) -> None:
    """Every one of these was measured against the scanner before the refusal: the first five
    were findings, on files that hand `run` a mapping with the console shut or no `debug` key
    at all. A read that carries a value from one line to another fails in two directions, and
    refusing is what makes both of them silence."""
    assert scan_entrypoint_debug.main(build(tmp_path, {"run.py": DEBUG_APP + source})) == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    "source",
    [
        # Another name is changed; the one that is splatted is left alone.
        'other = {}\nother["x"] = 1\nopts = {"debug": True}\napp.run(**opts)\n',
        # A call on the mapping that changes nothing.
        'opts = {"debug": True}\nprint(opts.get("host"))\napp.run(**opts)\n',
        # A mutator whose receiver is not a name.
        'opts = {"debug": True}\nsettings.cache.update(x=1)\napp.run(**opts)\n',
        # A call that is not a method call at all.
        'opts = {"debug": True}\nload_options()\napp.run(**opts)\n',
        # A key written on something that is not a name.
        'settings.opts["debug"] = False\nopts = {"debug": True}\napp.run(**opts)\n',
        # An augmented assignment, and a `del`, of things that are not the mapping.
        'n = 0\nn += 1\nopts = {"debug": True}\napp.run(**opts)\n',
        'other = 1\ndel other\nopts = {"debug": True}\napp.run(**opts)\n',
    ],
)
def test_the_refusal_reaches_no_further_than_the_name_that_was_changed(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], source: str
) -> None:
    """What the refusal must not cost: every one of these still opens the console, and a
    refusal that swallowed them would have taken fix 12's road away with the false positive."""
    files = {"run.py": DEBUG_APP + "def load_options(): return {}\n" + source}
    assert scan_entrypoint_debug.main(build(tmp_path, files)) == 1
    assert ".run(**{'debug': True})" in capsys.readouterr().out


# ---------------------------------------------------------------------------------------
# Two constants the scanner did not read (F-0039, replayed from the 0.10.0 bundle on a
# synthetic tree, 2026-12-27): a splatted mapping was judged by the first debug key it
# held, so `debug: False` in front hid `use_debugger: True`; and an annotated assignment
# (`app.debug: bool = True`) is an `ast.AnnAssign`, which the assignment road never saw.
# Neither is one of the three non-reads `DECISIONS.md a-computed-debug-switch-is-not-read`
# names — both are literal constants, the kind the row says is judged.
# ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "shape"),
    [
        # VG-30 — the second key is the one that is on; the first was all that was read.
        (
            'app.run(**{"debug": False, "use_debugger": True})\n',
            ".run(**{'use_debugger': True})",
        ),
        (
            'opts = {"debug": False, "use_debugger": True}\napp.run(**opts)\n',
            ".run(**{'use_debugger': True})",
        ),
        # VG-31 — an annotated assignment is an assignment, on both targets this reads…
        ("app.debug: bool = True\napp.run()\n", ".debug = True"),
        ('app.config["DEBUG"]: bool = True\napp.run()\n', '.config["DEBUG"] = True'),
        # …and as the binding of a mapping that is then splatted.
        ('opts: dict = {"debug": True}\napp.run(**opts)\n', ".run(**{'debug': True})"),
    ],
)
def test_every_debug_key_of_a_mapping_and_an_annotated_assignment_are_read(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], source: str, shape: str
) -> None:
    """Each measured green on the scanner before the fix; each opens the console."""
    assert scan_entrypoint_debug.main(build(tmp_path, {"run.py": DEBUG_APP + source})) == 1
    assert shape in capsys.readouterr().out


@pytest.mark.parametrize(
    "source",
    [
        # A key written twice: Python keeps the last value, and the last one here is off.
        'app.run(**{"debug": True, "debug": False})\n',
        # An annotated assignment that is off, and an annotation that binds nothing.
        "app.debug: bool = False\napp.run()\n",
        "app.debug: bool\napp.run()\n",
        # The two refusals hold across the annotated spelling: bound twice (once each way),
        # and changed after binding through an annotated subscript write.
        'opts = {"debug": True}\nopts: dict = {"debug": False}\napp.run(**opts)\n',
        'opts: dict = {"debug": True}\nopts["debug"]: bool = False\napp.run(**opts)\n',
    ],
)
def test_the_wider_mapping_and_annotation_reads_stay_narrow(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], source: str
) -> None:
    """What the two wider reads must still let pass: a last value that is off, an annotation
    with nothing behind it, and the two refusals the row already names."""
    assert scan_entrypoint_debug.main(build(tmp_path, {"run.py": DEBUG_APP + source})) == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    ("source", "shape"),
    [
        # fix 5 — `import a.b` binds `a`, so the alias set must record what Python binds.
        ("import flask.globals\ndef do(): return flask.request.args\n", "flask.request"),
        ("import flask.globals as fg\ndef do(): return fg.request.args\n", "fg.request"),
        # fix 9 — the module fetched at run time, with a name and without one.
        (
            (
                "import importlib\nfl = importlib.import_module('flask')\n"
                "def do(): return fl.request.args\n"
            ),
            "fl.request",
        ),
        (
            ("import importlib\ndef do(): return importlib.import_module('flask').request.args\n"),
            "an import of flask at run time, then .request",
        ),
        (
            "def do(): return __import__('flask').request.args\n",
            "an import of flask at run time, then .request",
        ),
        # fix 9 — the attribute spelled as a string.
        ("import flask\nx = getattr(flask, 'request')\n", "getattr(..., 'request')"),
    ],
)
def test_every_road_the_request_side_takes_into_a_service(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], source: str, shape: str
) -> None:
    """Round 31, 2026-09-07: five roads into a service layer that answered `pass`. Each is
    the request side arriving under another spelling, which is what the rule is about — not
    the word `flask`."""
    files = {"app/services/svc.py": source}
    assert scan_service_layer.main(build(tmp_path, files, SERVICES)) == 1
    assert shape in capsys.readouterr().out


@pytest.mark.parametrize(
    "source",
    [
        # A look-alike distribution is not flask, by any road.
        "import flaskish\ndef do(): return flaskish.request\n",
        "import importlib\nfl = importlib.import_module('flaskish')\ndef do(): return fl.request\n",
        # A run-time import of something else entirely.
        "import importlib\nfl = importlib.import_module('json')\ndef do(): return fl.dumps({})\n",
        # A computed module name is not in the tree to read (a BOUNDARY, deliberately).
        (
            "import importlib\nname = 'fl' + 'ask'\n"
            "fl = importlib.import_module(name)\ndef do(): return fl.request\n"
        ),
        # `getattr` on something that is not flask, and on a name that is allowed.
        "import json\nx = getattr(json, 'dumps')\n",
        "import flask\nx = getattr(flask, 'current_app')\n",
        # `getattr` with a computed attribute name, and with too few arguments.
        "import flask\nname = 'req' + 'uest'\nx = getattr(flask, name)\n",
        "import flask\nx = getattr(flask)\n",
        # An import of the submodule with nothing reached through it.
        "import flask.globals\ndef do(): return 1\n",
        # The safe side of flask, reached the new ways.
        "import flask.globals\ndef do(): return flask.current_app.config\n",
    ],
)
def test_the_new_service_roads_stay_narrow(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], source: str
) -> None:
    """A service may import; what it may not do is read the request. These are the shapes the
    five new roads must still let pass, including the two the round left deliberately unread."""
    assert scan_service_layer.main(build(tmp_path, {"app/services/svc.py": source}, SERVICES)) == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    ("source", "shapes"),
    [
        # VG-32a — the symbol reached by its full dotted name: the holder is an attribute.
        ("import flask.globals\nargs = flask.globals.request.args\n", ["flask.globals.request"]),
        ("import flask\nflask.globals.session['u'] = 1\n", ["flask.globals.session"]),
        ("import flask as fl\nx = fl.globals.g.user\n", ["fl.globals.g"]),
        (
            "import flask.globals\nx = getattr(flask.globals, 'request')\n",
            ["getattr(..., 'request')"],
        ),
        # VG-32b — a werkzeug submodule imported by name, with and without an alias.
        ("from werkzeug import wrappers\n", ["import werkzeug.wrappers"]),
        ("from werkzeug import wrappers as w\n", ["import werkzeug.wrappers"]),
        ("from werkzeug import security, exceptions\n", ["import werkzeug.exceptions"]),
        # The replayed input, both roads in one file.
        (
            (
                "import flask.globals\nargs = flask.globals.request.args\n"
                "from werkzeug import wrappers\n"
            ),
            ["flask.globals.request", "import werkzeug.wrappers"],
        ),
    ],
)
def test_a_dotted_holder_and_a_submodule_imported_by_name_are_read(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], source: str, shapes: list[str]
) -> None:
    """An outside replay of the 0.10.0 bundle (2026-12-27, F-0040): `import flask.globals`
    binds `flask`, and `flask.globals.request.args` — the symbol by its full dotted name — had
    an attribute for a holder where the road read a name; and `from werkzeug import wrappers`
    imports the module `werkzeug.wrappers`, which only the `import` statement spelling was
    tested for. Both exited 0 while the direct forms exited 1."""
    assert scan_service_layer.main(build(tmp_path, {"app/services/svc.py": source}, SERVICES)) == 1
    out = capsys.readouterr().out
    for shape in shapes:
        assert shape in out


@pytest.mark.parametrize(
    "source",
    [
        # The application side, reached through the dotted holder.
        "import flask\nx = flask.globals.current_app.config\n",
        # A look-alike root, and a root that is no alias at all.
        "import flaskish\nx = flaskish.globals.request\n",
        "import flask\ndef f(app): return app.ctx.g\n",
        # A chain through a call or a subscript is not a module path (a BOUNDARY, deliberately).
        "import flask\nx = flask.helpers().request\n",
        "import flask\nx = flask.blueprints[0].request\n",
        "import flask\nx = getattr(flask.helpers(), 'request')\n",
        # Submodules of werkzeug that are not the request side, a flask submodule by name with
        # nothing reached through it, and a relative import with no module to join.
        "from werkzeug import security, utils\n",
        "import werkzeug\nfrom werkzeug import datastructures\n",
        "from flask import globals\n",
        "from . import wrappers\n",
    ],
)
def test_the_dotted_holder_and_submodule_reads_stay_narrow(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], source: str
) -> None:
    """What the two F-0040 roads must still let pass: the application side by any chain, a
    root that is not flask, a chain that is not a module path, and the werkzeug modules a
    service may use."""
    assert scan_service_layer.main(build(tmp_path, {"app/services/svc.py": source}, SERVICES)) == 0
    assert capsys.readouterr().out == ""


PURGE = {"src_path": "app", "purge_paths": ["app/purge.py"]}


@pytest.mark.parametrize(
    ("source", "quoted"),
    [
        # fix 4 — a session bound to a name first carries no `session.delete` text at all.
        ("s = db.session\ns.delete(user)\n", "s.delete(user)"),
        ("s = self.session\ns.delete(user)\n", "s.delete(user)"),
        # fix 7 — the SQLAlchemy 2.0 bulk delete: the construct by a bound name…
        (
            "from sqlalchemy import delete\ndb.session.execute(delete(User))\n",
            "db.session.execute(delete(User))",
        ),
        (
            "from sqlalchemy import delete as sa_delete\nrun(sa_delete(User))\n",
            "run(sa_delete(User))",
        ),
        (
            "from sqlalchemy import (delete, select)\nrun(delete(User))\n",
            "run(delete(User))",
        ),
        ("import sqlalchemy\nrun(sqlalchemy.delete(User))\n", "run(sqlalchemy.delete(User))"),
        ("import sqlalchemy as sa\nrun(sa.delete(User))\n", "run(sa.delete(User))"),
        # …and a `delete(` inside an `.execute(`, whatever bound it.
        ("db.session.execute(db.delete(User))\n", "db.session.execute(db.delete(User))"),
        # fix 8 — the 1.x bulk delete without its marker.
        ("session.query(User).delete()\n", "session.query(User).delete()"),
        ("User.query.filter_by(x=1).delete()\n", "User.query.filter_by(x=1).delete()"),
        ("q = session.query(User)\nq.delete()\n", "q.delete()"),
    ],
)
def test_every_spelling_of_a_hard_delete_round_31_could_not_see(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], source: str, quoted: str
) -> None:
    """Four fixes, one rule: rows leaving the database. Each of these answered `pass` on the
    scanner as it was (round 31, 2026-09-07), and each is how a real project spells it."""
    files = {"app/models.py": "db = object()\nUser = object()\nself = object()\n" + source}
    assert scan_write_discipline.main(build(tmp_path, files, PURGE)) == 1
    assert quoted in capsys.readouterr().out


@pytest.mark.parametrize(
    "source",
    [
        # The false positive that made the match textual in the first place, four ways.
        "cache.delete('k')\n",
        "cache.delete(query)\n",
        "query_cache.delete('k')\n",
        "client.delete('/users/1')\n",
        # A binding alone is not a delete, and a bare attribute is not a query object.
        "s = db.session\ns.add(user)\n",
        "s = db.query\ns.delete(user)\n",
        # The project's own soft delete — the thing this rule asks for.
        "def soft_delete(obj):\n    obj.deleted_at = now()\n",
        # `delete` imported from somewhere that is not SQLAlchemy.
        "from cachetools import delete\nrun(delete(key))\n",
        # A read, not a delete, through the same construct's module.
        "import sqlalchemy as sa\nrun(sa.select(User))\n",
        # `query` in the arguments rather than the receiver.
        "results = search(query='x')\nresults.pop()\n",
    ],
)
def test_the_widened_delete_reads_still_let_honest_code_pass(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], source: str
) -> None:
    """Every widening in round 31 kept these, and they are the reason the reads are narrow:
    a cache client, a REST client, a binding, a soft delete, a read (`DECISIONS.md`
    `write-scanner-reads-session-delete`)."""
    files = {
        "app/models.py": "db = object()\nUser = object()\ncache = object()\nclient = object()\n"
        "query = 'q'\nquery_cache = object()\nkey = 'k'\ndef now(): return 1\n"
        "def run(x): return x\ndef search(query): return []\n" + source
    }
    assert scan_write_discipline.main(build(tmp_path, files, PURGE)) == 0
    assert capsys.readouterr().out == ""


def test_a_pyw_module_is_python_and_is_read(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """fix 3: the suffix tells Windows to run it without a console; it is a module either way.
    Where one was the only module present, the answer was `NA: no Python under …` — a scanner
    reporting that a tree it could not see holds nothing."""
    files = {"app/models.pyw": "db = object()\ndb.session.delete(user)\n"}
    assert scan_write_discipline.main(build(tmp_path, files, PURGE)) == 1
    assert "models.pyw" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("patterns", "where", "code"),
    [
        # fix 2 — a `*` stops at a separator, so `app/*` is the files directly under app.
        (["app/*"], "app/services/models.py", 1),
        (["app/*"], "app/purge.py", 0),
        # `**` is the one glob that crosses a separator, and it stands for whole segments.
        (["app/**"], "app/services/models.py", 0),
        (["app/**/purge.py"], "app/services/purge.py", 0),
        (["app/**/purge.py"], "app/purge.py", 0),
        (["**"], "app/anywhere/models.py", 0),
        # A pattern that names more segments than the path has matches nothing.
        (["app/services/deep/purge.py"], "app/services/purge.py", 1),
    ],
)
def test_a_purge_exemption_is_matched_segment_by_segment(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    patterns: list[str],
    where: str,
    code: int,
) -> None:
    """`purge_paths: ["app/*"]` read as *the whole subtree* exempted every module in the
    project, so a real `session.delete` answered `pass` (round 31, 2026-09-07). Segment by
    segment, `*` stops at the separator and `**` is the only glob that crosses it — the
    meaning a developer already has from `.gitignore`."""
    files = {where: "db = object()\ndb.session.delete(user)\n"}
    config = {"src_path": "app", "purge_paths": patterns}
    assert scan_write_discipline.main(build(tmp_path, files, config)) == code
    capsys.readouterr()


def test_the_two_walkers_agree_on_what_python_is() -> None:
    """`scan_service_layer` and `scan_write_discipline` each carry `PYTHON_SUFFIXES`, because
    a shipped scanner is standalone and cannot import the other. Two copies of a register
    with nothing holding them equal is how `.pyw` reached one walker and not the other in
    the first draft of round 31 (2026-09-07); this holds them."""
    assert scan_service_layer.PYTHON_SUFFIXES == scan_write_discipline.PYTHON_SUFFIXES
    assert ".py" in scan_write_discipline.PYTHON_SUFFIXES


ADR_ONE = "# 1. One\n\nStatus: accepted\n"


@pytest.mark.parametrize(
    ("index", "code", "why"),
    [
        # fix 10 — a fenced block shows what an entry looks like; it is not one.
        ("# Index\n\n```\n[0001](0001-one.md)\n```\n", 1, "a link inside a fence"),
        ("# Index\n\n~~~\n[0001](0001-one.md)\n~~~\n", 1, "a tilde fence too"),
        ("# Index\n\n<!-- [0001](0001-one.md) -->\n", 1, "an entry somebody took out"),
        ("# Index\n\n```\n[0001](0001-one.md)\n", 1, "an unclosed fence runs to the end"),
        # …and the entry that is really there is still read.
        ("# Index\n\n```\nexample\n```\n\n[0001](0001-one.md)\n", 0, "a real entry beside a fence"),
        ("# Index\n\n<!-- a note -->\n\n[0001](0001-one.md)\n", 0, "a real entry beside a comment"),
        # A fence closed by a longer marker of the same character is still closed.
        ("# Index\n\n```\nexample\n````\n\n[0001](0001-one.md)\n", 0, "a longer closing fence"),
        # Comments are blanked before fences are tracked (2026-09-08): a fence marker inside
        # a multi-line comment is a comment, a complete comment inside a fence is code — and
        # the one shape the order costs, an unclosed comment inside a fence, is red, not green.
        ("# Index\n\n<!--\n```\n-->\n\n[0001](0001-one.md)\n", 0, "a fence marker in a comment"),
        ("# Index\n\n```\n<!-- x -->\n```\n\n[0001](0001-one.md)\n", 0, "a comment in a fence"),
        ("# Index\n\n```\n<!--\n```\n\n[0001](0001-one.md)\n", 1, "an unclosed comment in a fence"),
    ],
)
def test_a_link_that_only_looks_like_an_index_entry_is_not_one(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], index: str, code: int, why: str
) -> None:
    """A record linked only from a code fence or an HTML comment is a record nobody can find
    from the index, and the gate said the index was complete (round 31, 2026-09-07)."""
    files = {"docs/adr/README.md": index, "docs/adr/0001-one.md": ADR_ONE}
    assert scan_adr_index.main(build(tmp_path, files, ADR_CONFIG)) == code, why
    capsys.readouterr()


@pytest.mark.parametrize(
    ("body", "code", "why"),
    [
        ("```\nSupersedes: 0002\n```\n", 0, "a fenced example of the field is not the field"),
        ("<!-- Supersedes: 0002 -->\n", 0, "a supersession somebody took out"),
        ("<!--\nSupersedes: 0002\n-->\n", 0, "taken out over several lines"),
        ("Supersedes: 0002\n", 1, "the control: the field itself, unanswered, is a finding"),
    ],
)
def test_a_supersession_inside_a_fence_or_a_comment_in_a_record_is_not_one(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], body: str, code: int, why: str
) -> None:
    """The index learned fences and comments in round 31; the records, read by the same
    module for the same field, did not — a template's fenced example of `Supersedes:` was
    reported as a one-directional supersession (measured 2026-09-08, context-rot audit
    round 2). 0002 answers nothing, so whatever is read as the field is a finding."""
    files = {
        "docs/adr/README.md": "# Index\n\n[0001](0001-one.md)\n[0002](0002-two.md)\n",
        "docs/adr/0001-one.md": f"# 1. One\n\nStatus: accepted\n\nHow to write it:\n\n{body}",
        "docs/adr/0002-two.md": "# 2. Two\n\nStatus: accepted\n",
    }
    assert scan_adr_index.main(build(tmp_path, files, ADR_CONFIG)) == code, why
    capsys.readouterr()


@pytest.mark.parametrize(
    ("lead", "code", "why"),
    [
        # fix 11 — the field written as a metadata bullet, which is how MADR writes it.
        ("- Supersedes: 0002", 0, "a metadata bullet"),
        ("* Supersedes: 0002", 0, "a star bullet"),
        ("+ Supersedes: 0002", 0, "a plus bullet"),
        ("| Supersedes | 0002 |", 0, "a table row"),
        ("Supersedes: 0002", 0, "the plain field"),
        ("**Supersedes:** 0002", 0, "the field in bold"),
        # The boundaries: an ordinal in front of a field is a numbered record, and prose is
        # prose (`DECISIONS.md a-supersession-is-a-field-not-a-sentence`).
        ("1. Supersedes: 0002", 1, "an ordinal would read as the record number"),
        ("This supersedes 0002.", 1, "a sentence is not a field"),
    ],
)
def test_a_supersession_is_read_behind_a_marker_and_not_behind_an_ordinal(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], lead: str, code: int, why: str
) -> None:
    """0001 says it supersedes 0002 and 0002 says it is superseded by 0001: both directions
    agree, so the pair is clean **when the field is read**. Where the lead hides it, only one
    side is read and the gate reports the disagreement — which is how a one-directional
    supersession written as a bullet passed before round 31 (2026-09-07)."""
    files = {
        "docs/adr/README.md": "# Index\n\n[0001](0001-one.md)\n[0002](0002-two.md)\n",
        "docs/adr/0001-one.md": f"# 1. One\n\nStatus: accepted\n{lead}\n",
        "docs/adr/0002-two.md": "# 2. Two\n\nStatus: superseded\nSuperseded by: 0001\n",
    }
    assert scan_adr_index.main(build(tmp_path, files, ADR_CONFIG)) == code, why
    capsys.readouterr()


@pytest.mark.parametrize(
    ("command", "shape"),
    [
        # fix 13 — two verbs of yarn, a family the rule's own `reads:` already named.
        ("yarn dlx eslint", "yarn dlx"),
        ("yarn global add eslint", "yarn global add"),
    ],
)
def test_the_yarn_verbs_that_reach_an_index_are_read_like_their_siblings(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], command: str, shape: str
) -> None:
    """`npx` and `pnpm dlx` were read and `yarn dlx` was not; `npm i -g` was read and
    `yarn global add` was not. Both answered NA, exit 0 — a rule naming yarn and not reading
    it (round 31's red-team sweep, 2026-09-07)."""
    files = {".github/workflows/ci.yml": f"jobs:\n  a:\n    steps:\n      - run: {command}\n"}
    assert scan_install_pinning.main(build(tmp_path, files)) == 1
    assert shape in capsys.readouterr().out


@pytest.mark.parametrize(
    "command",
    ["yarn install --immutable", "yarn exec eslint", "yarn run build"],
)
def test_the_yarn_verbs_that_fetch_nothing_stay_clean(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    """A locked install and a local runner reach no index, so they are not this rule's
    business — the other direction of fix 13."""
    files = {
        ".github/workflows/ci.yml": f"jobs:\n  a:\n    steps:\n      - run: {command}\n",
        "yarn.lock": "# lock\n",
    }
    assert scan_install_pinning.main(build(tmp_path, files)) == 0
    capsys.readouterr()


# ------------------------------------------------------------ --root, as the doctor promises
#
# `tools/gates_doctor.py` has said since 0.1.7 that every other tool in the bundle takes
# `--root`, and every scanner answered `--root .` with its usage line and exit 2 (F-0025,
# measured 2026-10-04 and again 2026-12-29). The flag is an alias for the positional, and
# the two must answer alike. The shipped file is run **as a file, from a directory that is
# not the project**: a flag that parsed but was ignored would scan the wrong tree and show.


class RootCase(NamedTuple):
    """A scanner, a tree it finds something in, and a fragment of what it says there."""

    module: Any
    dirty: dict[str, str]
    config: dict[str, Any] | None
    says: str


def _root_case(dirty_half: object) -> RootCase:
    """The dirty half of one of the pairs above, as a --root case."""
    case = cast("Case", dirty_half)
    return RootCase(case.module, case.dirty, case.config, case.gate)


ROOT_CASES = [
    *[pytest.param(_root_case(c.values[0]), id=c.id) for c in CASES],
    pytest.param(
        RootCase(
            scan_adr_index, {"docs/adr/0001-a.md": ADR_BODY}, ADR_CONFIG, "adr-index-complete"
        ),
        id="adr-index",
    ),
    pytest.param(
        RootCase(
            scan_gates_registry,
            {
                "gates.yaml": "version: 1\ngates:\n  - id: x\n    title: t\n    kind: job\n"
                "    severity: blocking\n    enforced_by: {job: x}\n    layer: internal\n"
                "    pillar: devx\n"
            },
            None,
            "gates-registry-total",
        ),
        id="gates-registry",
    ),
]
ROOT_MODULES = [pytest.param(cast("RootCase", c.values[0]).module, id=c.id) for c in ROOT_CASES]


def _run_scanner_file(
    module: ModuleType, argv: list[str], cwd: pathlib.Path
) -> subprocess.CompletedProcess[str]:
    """Run the scanner the way a project does: the file itself, under the interpreter."""
    return subprocess.run(  # noqa: S603 — argv is built here, interpreter is sys.executable
        [sys.executable, str(module.__file__), *argv],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


@pytest.mark.parametrize("spelling", ["--root DIR", "--root=DIR"])
@pytest.mark.parametrize("case", ROOT_CASES)
def test_root_flag_answers_exactly_as_the_positional_in_the_shipped_file(
    tmp_path: pathlib.Path, case: RootCase, spelling: str
) -> None:
    (tmp_path / "project").mkdir()
    project = build(tmp_path / "project", case.dirty, case.config)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    flag = ["--root", str(project)] if spelling == "--root DIR" else [f"--root={project}"]

    by_position = _run_scanner_file(case.module, [str(project)], elsewhere)
    by_flag = _run_scanner_file(case.module, flag, elsewhere)

    assert by_position.returncode == 1, by_position.stdout + by_position.stderr
    assert by_flag.returncode == 1, by_flag.stdout + by_flag.stderr
    assert case.says in by_flag.stdout, "--root did not reach the scan"
    assert by_flag.stdout == by_position.stdout, (
        "the two spellings of the root must give one report"
    )
    assert by_flag.stderr == "", by_flag.stderr


@pytest.mark.parametrize("module", ROOT_MODULES)
def test_naming_the_root_twice_is_a_misuse_for_a_scanner_too(
    tmp_path: pathlib.Path,
    module: ModuleType,
) -> None:
    """Exit 2 with the usage line — not a silent choice between two directories (the
    doctor's rule, held here for the scanners)."""
    done = _run_scanner_file(module, [str(tmp_path), "--root", str(tmp_path)], tmp_path)

    assert done.returncode == 2, done.stdout + done.stderr
    assert done.stdout == ""
    assert "usage:" in done.stderr
    assert "--root" in done.stderr, "the usage line must show the spelling it accepts"


@pytest.mark.parametrize(
    ("argv", "names"),
    [
        (["scan.py", "p"], "p"),
        (["scan.py", "--root", "p"], "p"),
        (["scan.py", "--root=p"], "p"),
        (["scan.py"], None),
        (["scan.py", "--root"], None),
        (["scan.py", "--root", ""], None),
        (["scan.py", "p", "--root", "p"], None),
        (["scan.py", "--help"], None),
    ],
    ids=[
        "positional",
        "flag",
        "flag-equals",
        "nothing",
        "flag-alone",
        "flag-empty",
        "twice",
        "an-option",
    ],
)
@pytest.mark.parametrize("module", ROOT_MODULES)
def test_the_root_is_read_from_either_spelling_and_from_nothing_else(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    module: ModuleType,
    argv: list[str],
    names: str | None,
) -> None:
    """The one parser every scanner carries, read in-process so coverage sees it."""
    monkeypatch.chdir(tmp_path)
    got = module._root_from_argv(argv)  # noqa: SLF001 — the parser is the subject
    assert got == (None if names is None else (tmp_path / names).resolve())


# ------------------------------------------- sentences a helper says about itself, held
#
# A census of what the shipped scanners say about themselves (2026-10-04, F-0025) broke
# each claim once against the whole suite. Seven breaks stayed green: the sentence was
# true, and nothing would have noticed the day it stopped being. Six of the seven sit in
# helpers that are copied between scanners — each scanner ships as one file and imports
# no other — so a missing test was missing in every copy, and each case here is
# parametrised over the scanners that carry one. Run again on 2027-01-01 against 2890
# tests, the seven were green still.


class SuffixCase(NamedTuple):
    """A scanner, a workflow it finds something in, what sits beside it, and the finding."""

    module: Any
    workflow: str
    beside: dict[str, str]
    says: str


YAML_SUFFIX = [
    pytest.param(
        SuffixCase(scan_workflow_pinning, FLOATING_ACTION, {}, "actions/checkout@v4"),
        id="workflow-pinning",
    ),
    pytest.param(
        SuffixCase(scan_install_pinning, FLOATING_INSTALL, {}, "pip install ruff"),
        id="install-pinning",
    ),
    pytest.param(
        SuffixCase(
            scan_gates_registry,
            PINNED_ACTION,
            {"gates.yaml": "version: 1\ngates: []\n"},
            "job with no gate in the index: a",
        ),
        id="gates-registry",
    ),
]


@pytest.mark.parametrize("case", YAML_SUFFIX)
def test_a_workflow_named_dot_yaml_is_read_as_one_named_dot_yml_is(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], case: SuffixCase
) -> None:
    """`_yaml_files`: "Every YAML file under `directory`". The platform runs `ci.yaml`
    exactly as it runs `ci.yml`; a scanner that read one suffix would answer NA over the
    other, or lose the finding, and stay green."""
    answers = {}
    for name in ("ci.yml", "ci.yaml"):
        files = {f".github/workflows/{name}": case.workflow, **case.beside}
        code = case.module.main(build(tmp_path / name, files))
        answers[name] = (code, capsys.readouterr().out.replace(name, "<workflow>"))

    assert answers["ci.yaml"][0] == 1, "a workflow named .yaml was not judged"
    assert case.says in answers["ci.yaml"][1]
    assert answers["ci.yaml"] == answers["ci.yml"], "the two suffixes must answer alike"


class AnchorCase(NamedTuple):
    """A scanner, a workflow whose value sits behind a quoted anchor, and its answer."""

    module: Any
    body: str
    code: int


QUOTED_ANCHOR = [
    pytest.param(
        AnchorCase(
            scan_workflow_pinning,
            "x-co: &co {q}actions/checkout@" + "a" * 40 + "{q} # v4\n"
            "jobs:\n  a:\n    steps:\n      - uses: *co\n",
            0,
        ),
        id="workflow-pinning",
    ),
    pytest.param(
        AnchorCase(
            scan_install_pinning,
            "x-cmd: &cmd {q}pip install ruff{q}\njobs:\n  a:\n    steps:\n      - run: *cmd\n",
            1,
        ),
        id="install-pinning",
    ),
]


@pytest.mark.parametrize("quote", ['"', "'"])
@pytest.mark.parametrize("case", QUOTED_ANCHOR)
def test_an_alias_is_its_anchors_value_without_the_quotes_around_it(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], case: AnchorCase, quote: str
) -> None:
    """`_anchors`: "Every scalar anchor in the file … quotes and tag stripped". With the
    quotes left on, a pinned action behind an alias is a false finding, and an unpinned
    install behind one is NA — the quiet direction."""
    files = {".github/workflows/ci.yml": case.body.replace("{q}", quote)}
    assert case.module.main(build(tmp_path, files)) == case.code
    out = capsys.readouterr().out
    assert quote not in out, "the quotes are YAML's, not part of the value"
    if case.code:
        assert "ci.yml: pip install ruff" in out, "the install behind the alias was not read"
    else:
        assert out == "", "a pinned action read through its alias is clean"


def test_every_debug_line_of_one_entrypoint_is_reported(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`_debug_findings`: "Every line that opens the debugger". Two in one file are two
    findings; told of the first alone, a project fixes it and ships the second."""
    files = {"run.py": "app = object()\napp.debug = True\napp.run(debug=True)\n"}
    assert scan_entrypoint_debug.main(build(tmp_path, files)) == 1
    out = capsys.readouterr().out
    assert "run.py:2 .debug = True" in out
    assert "run.py:3 .run(debug=True)" in out


@pytest.mark.parametrize("scanner", OWN_SCANNERS)
def test_the_starting_workflow_beside_one_of_the_projects_own_is_not_nothing_of_yours(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], scanner: ModuleType
) -> None:
    """`_nothing_of_yours`: "Every file read is the bundle's untouched starting workflow".
    Every, not any: the untouched template beside a workflow the project wrote does not
    turn the rule NA over the one that is theirs. `scan_workflow_pinning` carries the
    same test without the sentence, and is held with it."""
    own = FLOATING_ACTION + "      - run: pip install ruff\n"
    files = {**STARTING, ".github/workflows/ci.yml": own}
    assert scanner.main(build(tmp_path, files)) == 1
    out = capsys.readouterr().out
    assert "nothing of yours" not in out, "one file of the bundle's is not every file"
    assert ".github/workflows/ci.yml: " in out


# ------------------------------ a run value behind a tag, an anchor or a comment (F-0048)
#
# `run: &cmd "pip install ruff"` was read as the quoted word `"pip install ruff"` — a
# command of that name, not an install — because the quotes were taken off before the
# anchor in front of them was, and the rule answered `NA … found no install line`, exit
# 0, over the only install in the workflow (met 2027-01-01, while the tests above were
# being written). Asked of its neighbours, the class was wider: a tag in front does the
# same (`!!str "…"`), so does a comment behind, with no anchor at all (`"…"  # tools`);
# an alias followed by a comment was not an alias; an anchor declared with its tag first
# was not an anchor; and a block marker behind an anchor was not a block marker. YAML
# reads every one of these as the plain string, so each is judged as the plain string is.

STEPS = "jobs:\n  a:\n    steps:\n"
ONE_FINDING = "ci-tools-hash-pinned: .github/workflows/ci.yml: pip install ruff\n"


@pytest.mark.parametrize(
    "step",
    [
        '- run: &cmd "pip install ruff"',
        "- run: &cmd 'pip install ruff'",
        '- run: &cmd "pip install ruff"  # tools',
        '- run: !!str "pip install ruff"',
        '- run: &cmd !!str "pip install ruff"',
        '- run: !!str &cmd "pip install ruff"',
        '- "run": &cmd "pip install ruff"',
        '- {run: &cmd "pip install ruff"}',
        '- {run: !!str "pip install ruff"}',
        '- run: "pip install ruff"  # tools',
        "- run: 'pip install ruff'  # tools",
        "- run: &cmd >\n          pip install ruff",
    ],
    ids=[
        "anchor-double-quotes",
        "anchor-single-quotes",
        "anchor-quotes-comment",
        "tag-quotes",
        "anchor-tag-quotes",
        "tag-anchor-quotes",
        "quoted-key-anchor-quotes",
        "flow-anchor-quotes",
        "flow-tag-quotes",
        "double-quotes-comment",
        "single-quotes-comment",
        "anchor-on-a-folded-block",
    ],
)
def test_an_install_behind_a_tag_an_anchor_or_a_comment_is_read_as_the_plain_one_is(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], step: str
) -> None:
    """One step, one unpinned install: the report is the plain spelling's, to the byte."""
    plain = build(
        tmp_path / "plain", {".github/workflows/ci.yml": STEPS + "      - run: pip install ruff\n"}
    )
    assert scan_install_pinning.main(plain) == 1
    assert capsys.readouterr().out == ONE_FINDING

    dressed = build(tmp_path / "dressed", {".github/workflows/ci.yml": f"{STEPS}      {step}\n"})
    assert scan_install_pinning.main(dressed) == 1, "the install was not read"
    assert capsys.readouterr().out == ONE_FINDING


@pytest.mark.parametrize(
    ("body", "findings"),
    [
        (f"x-cmd: &cmd pip install ruff\n{STEPS}      - run: *cmd  # reuse\n", 1),
        (f'x-cmd: !!str &cmd "pip install ruff"\n{STEPS}      - run: *cmd\n', 1),
        (f'{STEPS}      - run: &cmd "pip install ruff"\n      - run: *cmd\n', 2),
    ],
    ids=["alias-then-a-comment", "anchor-with-its-tag-first", "quoted-anchor-line-and-its-alias"],
)
def test_an_alias_is_followed_past_a_comment_a_tag_and_quotes(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], body: str, findings: int
) -> None:
    """`*cmd  # reuse` is the alias; `!!str &cmd "…"` declares the anchor; and a quoted
    value on the anchor's own line is a step too — two findings, as the unquoted pair has."""
    assert scan_install_pinning.main(build(tmp_path, {".github/workflows/ci.yml": body})) == 1
    assert capsys.readouterr().out == ONE_FINDING * findings


@pytest.mark.parametrize(
    "step",
    [
        '- run: &cmd "echo hello"',
        '- run: !!str "pip install --require-hashes -r requirements.txt"',
        "- run: 'echo done'  # pip install ruff",
        "- run: &cmd |\n          pip\n          install ruff",
    ],
    ids=[
        "anchor-quotes-no-install",
        "tag-quotes-pinned",
        "install-named-in-a-comment",
        "anchor-on-a-literal-block",
    ],
)
def test_what_is_not_an_install_behind_the_same_dress_stays_quiet(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], step: str
) -> None:
    """The other direction: reading through the dress must not invent a finding — and a
    literal block behind an anchor keeps its lines apart, as a bare one does."""
    root = build(tmp_path, {".github/workflows/ci.yml": f"{STEPS}      {step}\n"})
    assert scan_install_pinning.main(root) == 0
    assert "ci-tools-hash-pinned" not in capsys.readouterr().out


# ----------------------------- a `uses:` behind a tag or an anchor, wherever it is (F-0049)
#
# The twin of the section above, in the other pinning scanner. An anchor declared with
# its tag first (`x-co: !!str &co "actions/checkout@<sha>" # v4`) was not in the anchor
# map, so `uses: *co` was reported as `*co` — a finding on a pinned action, under a name
# that is in nobody's workflow (the one shape the F-0048 fix left, 2027-01-01). Asked as a
# grid, the class had a second half: in a flow mapping, a `uses:` with a tag or an anchor
# in front kept the mapping's closing brace (`actions/checkout@v4}`), which is a wrong
# name on a floating action and a false finding on a pinned one.

USES_FINDING = "actions-sha-pinned: .github/workflows/ci.yml: actions/checkout@v4\n"
ACTIONS = {"floating": ("actions/checkout@v4", "", 1, USES_FINDING)}
ACTIONS["pinned"] = (f"actions/checkout@{SHA}", " # v4", 0, "")


@pytest.mark.parametrize("quote", ["", '"', "'"], ids=["plain", "double-quoted", "single-quoted"])
@pytest.mark.parametrize("kind", ["floating", "pinned"])
def test_an_alias_of_an_anchor_declared_with_its_tag_first_is_its_value(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], kind: str, quote: str
) -> None:
    """`!!str &co …` declares the anchor as `&co !!str …` does: floating, the finding
    names the action; pinned, with its version comment on the anchor's line, it is clean."""
    action, comment, code, says = ACTIONS[kind]
    body = f"x-co: !!str &co {quote}{action}{quote}{comment}\n{STEPS}      - uses: *co\n"
    assert scan_workflow_pinning.main(build(tmp_path, {".github/workflows/ci.yml": body})) == code
    assert capsys.readouterr().out == says


@pytest.mark.parametrize("quote", ["", '"', "'"], ids=["plain", "double-quoted", "single-quoted"])
@pytest.mark.parametrize(
    "dress",
    ["&co ", "!!str ", "&co !!str ", "!!str &co "],
    ids=["anchor", "tag", "anchor-tag", "tag-anchor"],
)
@pytest.mark.parametrize("kind", ["floating", "pinned"])
def test_a_flow_mapping_uses_behind_a_tag_or_an_anchor_is_read_without_the_brace(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    kind: str,
    dress: str,
    quote: str,
) -> None:
    """`- {uses: &co actions/checkout@v4}` is the step `- uses: actions/checkout@v4` is,
    and the brace that closes the mapping is no part of the action's name."""
    action, comment, code, says = ACTIONS[kind]
    body = f"{STEPS}      - {{uses: {dress}{quote}{action}{quote}}}{comment}\n"
    assert scan_workflow_pinning.main(build(tmp_path, {".github/workflows/ci.yml": body})) == code
    assert capsys.readouterr().out == says


def test_a_flow_mapping_uses_behind_an_anchor_with_a_key_after_it_loses_the_comma_too(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    body = f"{STEPS}      - {{uses: &co actions/checkout@v4, name: checkout}}\n"
    assert scan_workflow_pinning.main(build(tmp_path, {".github/workflows/ci.yml": body})) == 1
    assert capsys.readouterr().out == USES_FINDING
