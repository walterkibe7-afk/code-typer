#!/usr/bin/env python3
"""
code-typer — open an editor, type a snippet out keystroke by keystroke, optionally run it.

    python typer.py config.json
    python typer.py config.json "D:\\Programs\\BG REMOVER" "D:\\Programs\\FRAME CUTTER"
    python typer.py config.json --preview          # no editor, just the plan + stats

The snippets named in config.json are resolved from ./snippets first, then from any of the
project directories given on the command line, so you can type code straight out of a real
project without touching it.

The typing rhythm and the typos are decided here, not in the editor. Each snippet becomes a
flat list of ops (type / backspace / wait), and the extension just replays that list. That
keeps the output deterministic and lets `--preview` and the test suite verify a run without
launching VS Code at all.

The mouse (cursor.py) moves only while the editor has paused typing. The editor waits
for it to finish before sending more keystrokes.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

try:
    import cursor as cursor_ctl
except Exception:  # cursor control is Windows-only and strictly optional
    cursor_ctl = None

ROOT = Path(__file__).resolve().parent
SNIPPETS_DIR = ROOT / "snippets"
EXTENSION_DIR = ROOT / "extension"
JOB_DIR = Path(tempfile.gettempdir()) / "code-typer"
JOB_FILE = JOB_DIR / "job.json"
STATUS_FILE = JOB_DIR / "status.json"
STOP_FILE = JOB_DIR / "stop.flag"
MOUSE_READY_FILE = JOB_DIR / "mouse-ready.json"
HEARTBEAT_FILE = JOB_DIR / "heartbeat.json"

# Never copied into the workspace, and never used to resolve a snippet source.
SKIP_DIRS = {
    ".venv", "venv", "env", "__pycache__", "node_modules", ".git",
    "dist", "build", ".idea", ".mypy_cache", ".pytest_cache", "output_images",
}

PUNCT = ";,.!?:"

EDITOR_SETTINGS = {
    "editor.autoClosingBrackets": "never",
    "editor.autoClosingComments": "never",
    "editor.autoClosingQuotes": "never",
    "editor.autoClosingOvertype": "never",
    "editor.autoIndent": "none",
    "editor.formatOnType": False,
    "editor.formatOnPaste": False,
    "editor.acceptSuggestionOnEnter": "off",
    "editor.acceptSuggestionOnCommitCharacter": False,
    "editor.tabCompletion": "off",
    # Any open suggest widget steals the `type` command and the run silently stalls.
    "editor.suggestOnTriggerCharacters": False,
    "editor.quickSuggestions": {"other": False, "comments": False, "strings": False},
    "editor.wordBasedSuggestions": "off",
    "editor.suggest.showWords": False,
    "editor.suggest.showSnippets": False,
    "editor.inlineSuggest.enabled": False,
    "editor.parameterHints.enabled": False,
    "editor.hover.enabled": False,
    "editor.lightbulb.enabled": "off",
    "editor.codeActionsOnSave": {},
    "files.autoSave": "off",
    "files.eol": "\n",
    "files.trimTrailingWhitespace": False,
    "files.insertFinalNewline": False,
    "editor.detectIndentation": False,
    "workbench.startupEditor": "none",
    "window.restoreWindows": "none",
    "explorer.confirmDelete": False,
    "git.enabled": False,
    "python.analysis.autoImportCompletions": False,
    # The workspace is generated and disposable; never let a trust prompt eat the run.
    "security.workspace.trust.enabled": False,
    "security.workspace.trust.startupPrompt": "never",
    "security.workspace.trust.banner": "never",
    "security.workspace.trust.emptyWindow": False,
    "security.workspace.trust.untrustedFiles": "open",
}

NUM = (int, float)


class TyperError(Exception):
    pass


# --------------------------------------------------------------------------- schema

TYPING_SCHEMA = {
    "chars_per_second": NUM,
    "seed": int,
    "word_pause_ms": NUM,
    "punct_pause_ms": NUM,
    "burst_chance": NUM,
    "burst_min_chars": int,
    "burst_max_chars": int,
    "burst_chars_per_second": NUM,
    "think_chance": NUM,
    "think_min_ms": NUM,
    "think_max_ms": NUM,
    "tabSize": int,
    "countdownMs": int,
    "target_minutes": NUM,
}

TYPO_SCHEMA = {
    "probability_per_char": NUM,
    "kinds": list,
    "min_gap_chars": int,
}

TYPO_KINDS = ("adjacent", "double", "swap", "skip")

SNIPPET_SCHEMA = {
    "source": str,
    "file": str,
    "run": str,
    "run_wait_ms": int,
}

MOUSE_SCHEMA = {
    "enabled": bool,
    "focus_click": bool,
    "drift": bool,
    "speed_px_per_second": NUM,
    "idle_min_ms": NUM,
    "idle_max_ms": NUM,
    "drift_radius_px": int,
    "pause_on_user_ms": NUM,
}

MOUSE_DEFAULTS = {
    "enabled": True,
    "focus_click": True,
    "drift": True,
    "speed_px_per_second": 1000,
    "idle_min_ms": 7000,
    "idle_max_ms": 10000,
    "drift_radius_px": 200,
    "pause_on_user_ms": 1200,
}

TOP_SCHEMA = {
    "app": str,
    "workspace": str,
    "disableExtensions": bool,
    "maxChars": int,
    "typing": dict,
    "typos": dict,
    "mouse": dict,
    "snippets": list,
    "projects": list,
}


def _check_block(
    obj: dict, schema: dict, where: str, optional: tuple[str, ...] = ()
) -> None:
    if not isinstance(obj, dict):
        raise TyperError(f"{where} must be an object")

    missing = [k for k in schema if k not in obj and k not in optional]
    if missing:
        raise TyperError(f"{where} is missing required key(s): {', '.join(sorted(missing))}")

    unknown = [k for k in obj if k not in schema]
    if unknown:
        raise TyperError(f"{where} has unknown key(s): {', '.join(sorted(unknown))}")

    for key, want in schema.items():
        if key not in obj:
            continue
        value = obj[key]
        if want is NUM:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise TyperError(f"{where}.{key} must be a number, got {type(value).__name__}")
        elif want is int:
            if isinstance(value, bool) or not isinstance(value, int):
                raise TyperError(f"{where}.{key} must be an integer, got {type(value).__name__}")
        elif want is list:
            if not isinstance(value, list) or not value:
                raise TyperError(f"{where}.{key} must be a non-empty list")
        elif not isinstance(value, want):
            raise TyperError(f"{where}.{key} must be {want.__name__}, got {type(value).__name__}")


def load_config(path: Path) -> dict:
    if not path.exists():
        raise TyperError(f"config not found: {path}")
    try:
        cfg = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise TyperError(f"{path.name} is not valid JSON: {exc}") from exc

    _check_block(cfg, TOP_SCHEMA, "config", optional=("mouse", "projects"))
    _check_block(cfg["typing"], TYPING_SCHEMA, "config.typing", optional=("target_minutes",))
    _check_block(cfg["typos"], TYPO_SCHEMA, "config.typos")

    cfg["typing"].setdefault("target_minutes", 0)

    cfg["mouse"] = {**MOUSE_DEFAULTS, **cfg.get("mouse", {})}
    _check_block(cfg["mouse"], MOUSE_SCHEMA, "config.mouse")

    typing, typos = cfg["typing"], cfg["typos"]

    if typing["chars_per_second"] <= 0:
        raise TyperError("config.typing.chars_per_second must be greater than 0")
    if typing["burst_chars_per_second"] <= 0:
        raise TyperError("config.typing.burst_chars_per_second must be greater than 0")
    if typing["burst_min_chars"] < 1 or typing["burst_max_chars"] < typing["burst_min_chars"]:
        raise TyperError("config.typing.burst_min_chars must be >= 1 and <= burst_max_chars")
    if not 0.0 <= typos["probability_per_char"] <= 1.0:
        raise TyperError("config.typos.probability_per_char must be between 0 and 1")
    if typos["min_gap_chars"] < 0:
        raise TyperError("config.typos.min_gap_chars must be >= 0")

    bad = [k for k in typos["kinds"] if k not in TYPO_KINDS]
    if bad:
        raise TyperError(
            f"config.typos.kinds has unknown kind(s): {', '.join(bad)} "
            f"(allowed: {', '.join(TYPO_KINDS)})"
        )

    mouse = cfg["mouse"]
    if mouse["speed_px_per_second"] <= 0:
        raise TyperError("config.mouse.speed_px_per_second must be greater than 0")
    if mouse["idle_min_ms"] <= 0 or mouse["idle_max_ms"] < mouse["idle_min_ms"]:
        raise TyperError("config.mouse.idle_min_ms must be > 0 and <= idle_max_ms")
    if mouse["drift_radius_px"] < 0:
        raise TyperError("config.mouse.drift_radius_px must be >= 0")
    if mouse["pause_on_user_ms"] < 0:
        raise TyperError("config.mouse.pause_on_user_ms must be >= 0")
    if typing["target_minutes"] < 0:
        raise TyperError("config.typing.target_minutes must be >= 0")

    if not isinstance(cfg["snippets"], list) or not cfg["snippets"]:
        raise TyperError('config needs a non-empty "snippets" list')

    for i, snip in enumerate(cfg["snippets"]):
        where = f"config.snippets[{i}]"
        _check_block(snip, SNIPPET_SCHEMA, where, optional=("run", "run_wait_ms"))
        if snip.get("run") and not snip.get("run_wait_ms"):
            raise TyperError(f'{where} has "run" but no "run_wait_ms" — both are required together')
        if not snip.get("run") and snip.get("run_wait_ms"):
            raise TyperError(f'{where} has "run_wait_ms" but no "run"')

    return cfg


SOURCE_EXTENSIONS = {
    ".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".html",
    ".css", ".sql", ".ps1", ".bat", ".sh",
}


def project_snippets(projects: list) -> list[dict]:
    """Discover source files without including hidden, generated, or dependency trees."""
    snippets = []
    names = set()
    for project in projects:
        if not isinstance(project, str):
            raise TyperError("config.projects entries must be directory paths")
        root = Path(project).resolve()
        if not root.is_dir():
            raise TyperError(f"project directory not found: {root}")
        if root.name.lower() in names:
            raise TyperError(f"project directory names must be distinct: {root.name}")
        names.add(root.name.lower())
        for directory, dirs, files in os.walk(root):
            dirs[:] = sorted(
                d for d in dirs if not d.startswith(".") and d.lower() not in SKIP_DIRS
            )
            for name in sorted(files):
                source = Path(directory) / name
                if name.startswith(".") or source.suffix.lower() not in SOURCE_EXTENSIONS:
                    continue
                if source.stat().st_size == 0:
                    continue
                target = Path("projects") / root.name / source.relative_to(root)
                snippets.append({"source": str(source), "file": str(target)})
    return snippets


# --------------------------------------------------------------------------- key layout

_KEY_ROWS = ["qwertyuiop", "asdfghjkl", "zxcvbnm"]


def key_neighbours(ch: str) -> list[str]:
    """Letters physically next to `ch` on a QWERTY board."""
    low = ch.lower()
    for row_index, row in enumerate(_KEY_ROWS):
        if low in row:
            col = row.index(low)
            out: list[str] = []
            for d_row in (-1, 0, 1):
                r = row_index + d_row
                if not 0 <= r < len(_KEY_ROWS):
                    continue
                for d_col in (-1, 0, 1):
                    c = col + d_col
                    if d_row == 0 and d_col == 0:
                        continue
                    if 0 <= c < len(_KEY_ROWS[r]):
                        out.append(_KEY_ROWS[r][c])
            return out
    return []


# --------------------------------------------------------------------------- plan


def _char_delay(rng: random.Random, ch: str, typing: dict, in_burst: bool) -> int:
    if in_burst:
        ms = (1000.0 / typing["burst_chars_per_second"]) * rng.uniform(0.7, 1.3)
    else:
        ms = (1000.0 / typing["chars_per_second"]) * rng.uniform(0.65, 1.35)

    if ch == " ":
        ms += typing["word_pause_ms"] * rng.uniform(0.5, 1.2)
    elif ch in PUNCT:
        ms += typing["punct_pause_ms"] * rng.uniform(0.6, 1.2)

    return max(4, int(ms))


def _pick_typo(
    rng: random.Random, text: str, i: int, typos: dict
) -> tuple[str, str, int] | None:
    """Return (wrong, correct, span) for a typo starting at i, or None."""
    tail = rng.randint(0, 3)

    span = 1
    while span < 1 + tail and i + span < len(text) and text[i + span] != "\n":
        span += 1

    correct = text[i : i + span]

    kinds = [k for k in typos["kinds"] if k not in ("swap", "skip") or span >= 2]
    if not kinds:
        return None

    kind = rng.choice(kinds)

    if kind == "adjacent":
        neighbours = key_neighbours(correct[0])
        if not neighbours:
            return None
        wrong_char = rng.choice(neighbours)
        if correct[0].isupper():
            wrong_char = wrong_char.upper()
        wrong = wrong_char + correct[1:]
    elif kind == "double":
        wrong = correct[0] + correct
    elif kind == "swap":
        wrong = correct[1] + correct[0] + correct[2:]
    else:  # skip
        wrong = correct[1:]

    if wrong == correct:
        return None

    return wrong, correct, span


def build_plan(text: str, typing: dict, typos: dict, seed: int) -> tuple[list[dict], dict]:
    """Turn source text into a deterministic list of keystroke ops."""
    rng = random.Random(seed)
    ops: list[dict] = []

    p_typo = typos["probability_per_char"]
    gap = typos["min_gap_chars"]

    i = 0
    last_typo = -(10**9)
    burst_left = 0
    burst_active = False
    typos_made = 0
    backspaces = 0

    def emit_type(ch: str, in_burst: bool, wrong: bool = False) -> None:
        # `wrong` marks the deliberately mistyped chars of a typo; the extension uses
        # it to tell an in-progress typo from real divergence.
        op: dict[str, object] = {"op": "type", "t": ch, "ms": _char_delay(rng, ch, typing, in_burst)}
        if wrong:
            op["wrong"] = True
        ops.append(op)

    while i < len(text):
        ch = text[i]

        if ch == "\n":
            delay = _char_delay(rng, ch, typing, False)
            if rng.random() < typing["think_chance"]:
                delay += int(rng.uniform(typing["think_min_ms"], typing["think_max_ms"]))
            ops.append({"op": "type", "t": "\n", "ms": delay})
            i += 1
            burst_active = False
            burst_left = 0
            continue

        if burst_left <= 0:
            burst_active = False
            if rng.random() < typing["burst_chance"]:
                burst_active = True
                burst_left = rng.randint(typing["burst_min_chars"], typing["burst_max_chars"])

        want_typo = (
            p_typo > 0.0
            and ch.isalpha()
            and (i - last_typo) >= gap
            and rng.random() < p_typo
        )

        if want_typo:
            picked = _pick_typo(rng, text, i, typos)
            if picked is not None:
                wrong, correct, span = picked
                for wc in wrong:
                    emit_type(wc, burst_active, wrong=True)
                    if burst_active:
                        burst_left -= 1
                ops.append({"op": "wait", "ms": int(rng.uniform(180, 420))})
                for _ in wrong:
                    ops.append({"op": "backspace", "ms": int(rng.uniform(60, 140))})
                    backspaces += 1
                for cc in correct:
                    emit_type(cc, False)
                typos_made += 1
                last_typo = i + span
                i += span
                burst_active = False
                burst_left = 0
                continue

        emit_type(ch, burst_active)
        if burst_active:
            burst_left -= 1
        i += 1

    stats = {
        "chars": len(text),
        "ops": len(ops),
        "typos": typos_made,
        "backspaces": backspaces,
        "duration_ms": sum(op["ms"] for op in ops),
    }
    return ops, stats


def replay(ops: list[dict]) -> str:
    """Apply an op list to an empty buffer. Used by tests and --preview."""
    out: list[str] = []
    for op in ops:
        if op["op"] == "type":
            out.append(op["t"])
        elif op["op"] == "backspace":
            if out and out[-1] != "\n":
                out.pop()
        # wait ops change nothing
    return "".join(out)


# Long idle stretches are what make a two-hour session look like a person working:
# typing comes in natural bursts, then the desk sits untouched for minutes.

BREAK_MIN_MS = 90_000
BREAK_MAX_MS = 420_000


def _insert_waits(ops: list[dict], budget_ms: int, rng: random.Random) -> int:
    """Spread ~budget_ms of idle time over line boundaries in `ops`. Returns ms added."""
    if budget_ms <= 0 or not ops:
        return 0

    spots = [
        i
        for i, op in enumerate(ops)
        if op["op"] == "type" and op.get("t") == "\n" and not op.get("wrong")
    ]
    if len(spots) < 2:
        spots = [
            i
            for i, op in enumerate(ops)
            if op["op"] == "type" and not op.get("wrong")
        ]
    if not spots:
        return 0

    count = max(1, int(round(budget_ms / ((BREAK_MIN_MS + BREAK_MAX_MS) / 2.0))))
    count = min(count, len(spots))

    lengths = [rng.uniform(BREAK_MIN_MS, BREAK_MAX_MS) for _ in range(count)]
    scale = budget_ms / sum(lengths)
    lengths = [max(1, int(n * scale)) for n in lengths]
    lengths[-1] = max(1, lengths[-1] + budget_ms - sum(lengths))

    chosen = sorted(rng.sample(range(len(spots)), count))
    inserts = {spots[pos]: length for pos, length in zip(chosen, lengths)}

    out: list[dict] = []
    inserted = 0
    for i, op in enumerate(ops):
        length = inserts.get(i)
        if length:
            out.append({"op": "wait", "ms": length})
            inserted += length
        out.append(op)
    ops[:] = out
    return inserted


def stretch(resolved: list[dict], target_ms: int, seed: int) -> None:
    """Pad the job with idle time until it runs for about `target_ms` in total."""
    total = sum(item["stats"]["duration_ms"] for item in resolved)
    deficit = target_ms - total
    if deficit <= 0:
        return

    rng = random.Random(seed ^ 0x5EED)
    for item in resolved:
        share = item["stats"]["duration_ms"] / total if total else 1.0 / len(resolved)
        added = _insert_waits(item["ops"], int(deficit * share), rng)
        item["stats"]["duration_ms"] += added
        item["stats"]["ops"] = len(item["ops"])


# --------------------------------------------------------------------------- snippets


def resolve_source(source: str, roots: list[Path]) -> tuple[Path, Path | None]:
    """Return (file, project_root) for a snippet source. Root is None when it came from ./snippets."""
    raw = Path(source)

    if raw.is_absolute():
        if raw.is_file():
            return raw, None
        raise TyperError(f"source not found: {source}")

    direct = SNIPPETS_DIR / raw
    if direct.is_file():
        return direct, None

    for root in roots:
        exact = root / raw
        if exact.is_file():
            return exact, root

    for root in roots:
        for hit in root.rglob(raw.name):
            if hit.is_file() and not any(part in SKIP_DIRS for part in hit.parts):
                return hit, root

    for hit in SNIPPETS_DIR.glob(source):
        if hit.is_file():
            return hit, None

    looked = ", ".join(str(r) for r in roots) or "no project directories given"
    raise TyperError(f"could not resolve source {source!r} (looked in {SNIPPETS_DIR} and {looked})")


def read_snippet(path: Path, tab_size: int) -> str:
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text.replace("\t", " " * tab_size)


# --------------------------------------------------------------------------- workspace


def prepare_workspace(cfg: dict, resolved: list[dict], keep: bool) -> Path:
    ws = Path(cfg["workspace"])
    if not ws.is_absolute():
        ws = ROOT / ws
    ws = ws.resolve()

    if ws.exists() and not keep:
        shutil.rmtree(ws, ignore_errors=True)
    ws.mkdir(parents=True, exist_ok=True)

    vscode_dir = ws / ".vscode"
    vscode_dir.mkdir(exist_ok=True)
    (vscode_dir / "settings.json").write_text(
        json.dumps(EDITOR_SETTINGS, indent=2), encoding="utf-8"
    )

    typed_names = {item["file"] for item in resolved}

    # If a snippet is going to be run, the project's supporting files need to be present.
    for item in resolved:
        root = item["root"]
        if not item.get("run") or root is None:
            continue
        for entry in sorted(root.iterdir()):
            if not entry.is_file() or entry.name in typed_names or entry.name == ".env":
                continue
            target = ws / entry.name
            if not target.exists():
                shutil.copy2(entry, target)

    for item in resolved:
        target = ws / item["file"]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("", encoding="utf-8")

    return ws


# --------------------------------------------------------------------------- editor


def find_editor(app: str) -> Path:
    candidate = Path(app)
    if candidate.is_file():
        return candidate

    known = {
        "code": [
            Path(os.environ.get("LOCALAPPDATA", "")) / "Programs/Microsoft VS Code/Code.exe",
            Path("C:/Program Files/Microsoft VS Code/Code.exe"),
        ],
        "antigravity": [
            Path(os.environ.get("LOCALAPPDATA", "")) / "Programs/Antigravity IDE/Antigravity IDE.exe",
        ],
    }

    for path in known.get(candidate.stem.lower(), []):
        if path.is_file():
            return path

    found = shutil.which(app)
    if found:
        return Path(found)

    raise TyperError(
        f"could not find editor {app!r}. Is 'code' on PATH? "
        f'If not, reinstall VS Code with "Add to PATH" ticked, or set "app" to a full .exe path.'
    )


def close_stale_editors(editor: Path) -> None:
    """Close leftover automation windows that use our dedicated VS Code profile.

    Only processes whose command line carries the code-typer editor-profile dir are
    touched, so the user's normal VS Code windows are never affected. This prevents an
    old window from a stopped or crashed run from competing with the new one.
    """
    if sys.platform != "win32" or editor.name.lower() != "code.exe":
        return
    pattern = f"*{JOB_DIR.name}*editor-profile*"
    script = (
        "Get-CimInstance Win32_Process -Filter \"Name='Code.exe'\" | "
        "Where-Object { $_.CommandLine -like $env:CODE_TYPER_PROFILE_MATCH } | "
        "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
    )
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            env={**os.environ, "CODE_TYPER_PROFILE_MATCH": pattern},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        pass


def spawn(editor: Path, args: list[str]) -> subprocess.Popen:
    if editor.suffix.lower() in (".cmd", ".bat"):
        command = ["cmd", "/c", str(editor), *args]
    else:
        command = [str(editor), *args]
    with (JOB_DIR / "editor.log").open("w", encoding="utf-8") as log:
        return subprocess.Popen(
            command,
            stdout=log,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )


# --------------------------------------------------------------------------- job


def build_job(cfg: dict, roots: list[Path], allow_long: bool) -> tuple[dict, list[dict]]:
    typing, typos = cfg["typing"], cfg["typos"]
    max_chars = cfg["maxChars"]

    resolved: list[dict] = []
    for index, snip in enumerate(cfg["snippets"]):
        source, root = resolve_source(snip["source"], roots)
        text = read_snippet(source, typing["tabSize"])

        if not text.strip():
            raise TyperError(f"{source.name} is empty")
        if len(text) > max_chars and not allow_long:
            raise TyperError(
                f"{source.name} is {len(text)} chars, over the {max_chars} char limit. "
                f'Trim it, raise "maxChars" in config.json, or pass --allow-long.'
            )

        ops, stats = build_plan(text, typing, typos, typing["seed"] + index)

        if replay(ops) != text:
            raise TyperError(f"{source.name}: generated plan does not reproduce the source")

        resolved.append(
            {
                "file": snip["file"],
                "text": text,
                "ops": ops,
                "stats": stats,
                "run": snip.get("run"),
                "run_wait_ms": snip.get("run_wait_ms") or 0,
                "source": source,
                "root": root,
            }
        )

    if typing["target_minutes"] > 0:
        stretch(resolved, int(typing["target_minutes"] * 60_000), typing["seed"])

    job = {
        "id": uuid.uuid4().hex,
        "workspace": "",
        "countdownMs": typing["countdownMs"],
        "steps": [
            {
                "file": item["file"],
                "ops": item["ops"],
                "expect": item["text"],
                "run": item["run"],
                "run_wait_ms": item["run_wait_ms"],
            }
            for item in resolved
        ],
    }
    return job, resolved


def write_job(job: dict) -> None:
    JOB_DIR.mkdir(parents=True, exist_ok=True)
    STOP_FILE.unlink(missing_ok=True)
    STATUS_FILE.unlink(missing_ok=True)
    MOUSE_READY_FILE.unlink(missing_ok=True)
    HEARTBEAT_FILE.unlink(missing_ok=True)
    (JOB_DIR / "trace.log").unlink(missing_ok=True)
    (JOB_DIR / "mouse.log").unlink(missing_ok=True)
    temporary = JOB_DIR / "job.tmp"
    temporary.write_text(json.dumps(job), encoding="utf-8")
    temporary.replace(JOB_FILE)


def heartbeat_age() -> float | None:
    """Seconds since the editor extension last reported it was alive, or None."""
    try:
        return max(0.0, time.time() - HEARTBEAT_FILE.stat().st_mtime)
    except OSError:
        return None


def heartbeat_fresh(max_age: float = 5.0) -> bool:
    age = heartbeat_age()
    return age is not None and age <= max_age


def read_status() -> dict | None:
    try:
        return json.loads(STATUS_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def wait_for_job(
    job: dict, timeout: float, editor_process: subprocess.Popen | None = None
) -> tuple[str, str]:
    deadline = time.monotonic() + timeout
    startup_deadline = time.monotonic() + 60.0
    started = False
    last_alive = time.monotonic()
    last_line = ""
    while time.monotonic() < deadline:
        status = read_status()
        if status and status.get("id") == job["id"]:
            started = True
            state = status.get("state")
            if state == "typing":
                done, total = status.get("done", 0), status.get("total") or 1
                pct = int(done * 100 / total)
                line = f"  typing {status.get('file', '?')}  {pct:3d}%"
            elif state == "mouse":
                line = f"  moving mouse (typing paused)  {status.get('file', '?')}"
            elif state == "running":
                line = f"  step {status.get('step', 0)}/{status.get('of', 0)}  {status.get('file', '')}"
            elif state == "ready":
                line = f"  opening {status.get('file', '?')}"
            else:
                line = ""
            if line != last_line:
                sys.stdout.write("\r" + line.ljust(64))
                sys.stdout.flush()
                last_line = line

            if state in ("done", "stopped", "error", "untrusted"):
                sys.stdout.write("\r" + " " * 64 + "\r")
                sys.stdout.flush()
                return state, str(status.get("message") or "")
        if not started:
            log_path = JOB_DIR / "editor.log"
            exit_code = editor_process.poll() if editor_process is not None else None
            if exit_code not in (None, 0) or time.monotonic() >= startup_deadline:
                try:
                    log = log_path.read_text(encoding="utf-8", errors="replace")
                except FileNotFoundError:
                    log = ""
                if "Code is currently being updated" in log:
                    return "startup_error", (
                        "VS Code is currently being updated. Finish the update and restart "
                        "VS Code, then run this command again."
                    )
                return "startup_error", (
                    f"VS Code did not start the typing extension. See {log_path}."
                )
        if started:
            # The extension writes a heartbeat every second. If the window is closed
            # mid-job, stop waiting instead of hanging until the (possibly hours-long)
            # typing timeout expires.
            age = heartbeat_age()
            if age is not None and age < 4.0:
                last_alive = time.monotonic()
            elif time.monotonic() - last_alive > 15.0:
                sys.stdout.write("\r" + " " * 64 + "\r")
                sys.stdout.flush()
                return "editor_lost", "the editor stopped responding (no heartbeat)"
        time.sleep(0.2)

    sys.stdout.write("\r" + " " * 64 + "\r")
    return "timeout", ""


# --------------------------------------------------------------------------- main


def preview(resolved: list[dict], cfg: dict) -> None:
    typos = cfg["typos"]
    print()
    print(f'{"file":<28}{"chars":>7}{"ops":>7}{"typos":>7}{"secs":>8}{"chars/s":>9}')
    for item in resolved:
        st = item["stats"]
        secs = st["duration_ms"] / 1000.0
        rate = st["chars"] / secs if secs else 0.0
        print(
            f'{item["file"]:<28}{st["chars"]:>7}{st["ops"]:>7}{st["typos"]:>7}'
            f'{secs:>8.1f}{rate:>9.1f}'
        )

    total_chars = sum(item["stats"]["chars"] for item in resolved)
    total_typos = sum(item["stats"]["typos"] for item in resolved)
    total_secs = sum(item["stats"]["duration_ms"] for item in resolved) / 1000.0
    observed = total_typos / total_chars if total_chars else 0.0

    print()
    print(f"typos     : {total_typos} over {total_chars} chars ({observed * 100:.2f}%)")
    print(f"configured: {typos['probability_per_char'] * 100:.2f}% of letters, kinds={','.join(typos['kinds'])}")
    print(f"seed      : {cfg['typing']['seed']}  (change it for a different take)")
    runtime = f"{total_secs:.0f}s"
    if total_secs >= 3600:
        runtime += f"  ({total_secs / 3600:.1f}h)"
    print(f"runtime   : ~{runtime}")


def run_project_queue(
    cfg: dict, roots: list[Path], args: argparse.Namespace, session: dict | None = None
) -> int:
    if session is None:
        session = {}
    snippets = [*cfg["snippets"], *project_snippets(cfg["projects"])]
    if args.random:
        # Shuffling from the typing seed keeps a run reproducible when --seed is passed.
        random.Random(cfg["typing"]["seed"] ^ 0x5A17).shuffle(snippets)
    lengths = []
    for snip in snippets:
        source, _ = resolve_source(snip["source"], roots)
        text = read_snippet(source, cfg["typing"]["tabSize"])
        if not text.strip():
            raise TyperError(f"{source} is empty")
        if len(text) > cfg["maxChars"] and not args.allow_long:
            raise TyperError(f"{source} exceeds maxChars; raise it or pass --allow-long")
        lengths.append(len(text))

    total_chars = sum(lengths)
    workspace = Path(cfg["workspace"])
    if not workspace.is_absolute():
        workspace = ROOT / workspace
    workspace = workspace.resolve()
    is_preview = args.preview or args.dry_run
    mouse_on = bool(cfg["mouse"]["enabled"] and cursor_ctl is not None and sys.platform == "win32")
    editor = None if is_preview else find_editor(cfg["app"])
    if not is_preview and not EXTENSION_DIR.is_dir():
        raise TyperError(f"extension folder missing: {EXTENSION_DIR}")
    if not is_preview and cfg["mouse"]["enabled"] and not mouse_on:
        print("warning: mouse control unavailable; typing only", file=sys.stderr)

    print(f"workspace : {workspace}")
    print(f"files     : {len(snippets)}")
    print(f"seed      : {cfg['typing']['seed']}")
    if not is_preview:
        print(f"editor    : {editor}")
        print(f"mouse     : {'periodic pauses' if mouse_on and cfg['mouse']['drift'] else 'focus only' if mouse_on else 'off'}")

    total_ms = 0
    # Reuse the editor window from the previous loop pass while it is still alive, so
    # looping never leaves several old windows competing over the same job.
    launched = bool(session.get("launched")) and heartbeat_fresh()
    session["launched"] = launched
    started = time.monotonic()
    for index, snip in enumerate(snippets):
        typing = dict(cfg["typing"])
        typing["seed"] += index
        typing["target_minutes"] *= lengths[index] / total_chars
        batch_cfg = {**cfg, "typing": typing, "snippets": [snip]}
        job, resolved = build_job(batch_cfg, roots, args.allow_long)
        item = resolved[0]
        total_ms += item["stats"]["duration_ms"]
        print(f'[{index + 1}/{len(snippets)}] {item["file"]} ({lengths[index]} chars)')

        if is_preview:
            continue

        if args.timeout and time.monotonic() - started >= args.timeout:
            print("timed out waiting for the editor.", file=sys.stderr)
            return 1
        prepare_workspace(cfg, resolved, keep=True)
        job["workspace"] = str(workspace)
        job["trace"] = bool(args.trace)
        job["mouseSync"] = mouse_on
        job["mouseDrift"] = bool(cfg["mouse"]["drift"])
        job["mouseMinMs"] = cfg["mouse"]["idle_min_ms"]
        job["mouseMaxMs"] = cfg["mouse"]["idle_max_ms"]
        write_job(job)
        editor_process = None
        if not launched:
            launch = [
                str(workspace),
                f"--extensionDevelopmentPath={EXTENSION_DIR}",
                f"--user-data-dir={JOB_DIR / 'editor-profile'}",
                "--new-window",
                "--skip-welcome",
                "--disable-workspace-trust",
            ]
            if cfg["disableExtensions"]:
                launch.append("--disable-extensions")
            close_stale_editors(editor)
            editor_process = spawn(editor, launch)
            launched = True
            session["launched"] = True

        stop_event = threading.Event()
        mouse_thread = None
        if mouse_on:
            mouse_thread = cursor_ctl.Choreographer(
                job=job, cfg=cfg["mouse"], status_file=STATUS_FILE, stop=stop_event,
                log_path=JOB_DIR / "mouse.log",
            )
            mouse_thread.start()
        estimate = item["stats"]["duration_ms"] / 1000.0
        timeout = max(120.0, estimate * 1.6 + 60.0)
        if args.timeout:
            timeout = max(0.0, args.timeout - (time.monotonic() - started))
        try:
            state, message = wait_for_job(job, timeout, editor_process)
        finally:
            stop_event.set()
            if mouse_thread is not None:
                mouse_thread.join(timeout=3.0)
        if state != "done":
            if state in ("timeout", "startup_error", "editor_lost"):
                STOP_FILE.write_text("1", encoding="utf-8")
            if state in ("startup_error", "editor_lost"):
                session["launched"] = False
            if state == "stopped":
                print("stopped by request.")
                return 130
            print(f"editor reported: {state} {message}".strip(), file=sys.stderr)
            return 1

    print(f"estimated typing time: {total_ms / 3600000:.1f} hours")
    if is_preview:
        print("nothing launched or modified")
    else:
        print(f"done. files are in {workspace}")
    return 0


def _run_once(args: argparse.Namespace, session: dict) -> int:
    try:
        cfg = load_config(Path(args.config).resolve())
        if args.seed is not None:
            cfg["typing"]["seed"] = args.seed
        if args.random and args.seed is None:
            cfg["typing"]["seed"] = random.SystemRandom().randrange(2**31)
        roots = [Path(r).resolve() for r in args.roots]

        for root in roots:
            if not root.is_dir():
                print(f"warning: project directory does not exist: {root}", file=sys.stderr)

        if cfg.get("projects"):
            return run_project_queue(cfg, roots, args, session)

        job, resolved = build_job(cfg, roots, args.allow_long)
        workspace = Path(cfg["workspace"])
        if not workspace.is_absolute():
            workspace = ROOT / workspace
        workspace = workspace.resolve()

        print(f"workspace : {workspace}")
        for item in resolved:
            origin = item["source"] if item["root"] is None else f'{item["source"]}  (from {item["root"]})'
            print(f'  {item["file"]:<28} {len(item["text"]):>6} chars   <- {origin}')

        if args.preview or args.dry_run:
            preview(resolved, cfg)
            print("\nnothing launched")
            return 0

        prepare_workspace(cfg, resolved, args.keep)
        job["workspace"] = str(workspace)
        job["trace"] = bool(args.trace)
        editor = find_editor(cfg["app"])
        if not EXTENSION_DIR.is_dir():
            raise TyperError(f"extension folder missing: {EXTENSION_DIR}")

        mouse_on = bool(
            cfg["mouse"]["enabled"] and cursor_ctl is not None and sys.platform == "win32"
        )

        job["mouseSync"] = mouse_on
        job["mouseDrift"] = bool(cfg["mouse"]["drift"])
        job["mouseMinMs"] = cfg["mouse"]["idle_min_ms"]
        job["mouseMaxMs"] = cfg["mouse"]["idle_max_ms"]
        write_job(job)

        launch = [
            str(workspace),
            f"--extensionDevelopmentPath={EXTENSION_DIR}",
            f"--user-data-dir={JOB_DIR / 'editor-profile'}",
            "--new-window",
            "--skip-welcome",
            "--disable-workspace-trust",
        ]
        if cfg["disableExtensions"]:
            launch.append("--disable-extensions")

        print(f"editor    : {editor}")
        print(f"seed      : {cfg['typing']['seed']}")
        print(f"mouse     : {'focus click + idle drift' if mouse_on else 'off'}")
        if cfg["mouse"]["enabled"] and not mouse_on:
            print("warning: mouse control unavailable; typing only", file=sys.stderr)
        launched = bool(session.get("launched")) and heartbeat_fresh()
        session["launched"] = launched
        editor_process = None
        if not launched:
            close_stale_editors(editor)
            editor_process = spawn(editor, launch)
            session["launched"] = True

        stop_event = threading.Event()
        mouse_thread = None
        if mouse_on:
            mouse_thread = cursor_ctl.Choreographer(
                job=job,
                cfg=cfg["mouse"],
                status_file=STATUS_FILE,
                stop=stop_event,
                log_path=JOB_DIR / "mouse.log",
            )
            mouse_thread.start()

        estimate = sum(item["stats"]["duration_ms"] for item in resolved) / 1000.0
        timeout = args.timeout or max(120.0, estimate * 1.6 + 60.0)

        print("typing ...")
        try:
            state, message = wait_for_job(job, timeout, editor_process)
        finally:
            stop_event.set()
            if mouse_thread is not None:
                mouse_thread.join(timeout=3.0)

        if state in ("timeout", "startup_error", "editor_lost"):
            STOP_FILE.write_text("1", encoding="utf-8")
            if state in ("startup_error", "editor_lost"):
                session["launched"] = False
        if state == "done":
            print(f"done. files are in {workspace}")
            return 0
        if state == "stopped":
            print("stopped by request.")
            return 130
        if state == "untrusted":
            print(
                "error: VS Code opened the workspace in Restricted Mode, so the extension "
                "refused to type.\n"
                "       The trust settings in .vscode/settings.json should prevent this. "
                "If it persists, check for a workspace-level policy or a pending trust dialog.",
                file=sys.stderr,
            )
            return 3
        if state == "timeout":
            print("timed out waiting for the editor. Is the extension loaded?", file=sys.stderr)
            return 1
        print(f"editor reported: {state} {message}".strip(), file=sys.stderr)
        return 1

    except TyperError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        JOB_DIR.mkdir(parents=True, exist_ok=True)
        STOP_FILE.write_text("1", encoding="utf-8")
        print("\nstopped.")
        return 130


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="typer.py", description="Type snippets out in VS Code, keystroke by keystroke."
    )
    parser.add_argument("config", nargs="?", default="config.json", help="path to config.json")
    parser.add_argument("roots", nargs="*", help="project directories to resolve sources from")
    parser.add_argument("--preview", action="store_true", help="print the plan and stats, do not launch")
    parser.add_argument("--dry-run", action="store_true", help="same as --preview")
    parser.add_argument("--allow-long", action="store_true", help="ignore the maxChars limit")
    parser.add_argument("--keep", action="store_true", help="reuse the existing workspace folder")
    parser.add_argument("--timeout", type=float, default=0, help="hard timeout in seconds")
    parser.add_argument("--trace", action="store_true", help="ask the extension to log every op")
    parser.add_argument(
        "--random",
        action="store_true",
        help="pick a fresh typing seed and shuffle the file queue for this run",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=None,
        help="override typing.seed (with --random, reproduces that exact shuffled run)",
    )
    parser.add_argument(
        "--loop",
        action="store_true",
        help="keep restarting the queue after it finishes or fails (Ctrl+C to stop)",
    )
    # argparse cannot mix optionals with a trailing nargs="*" positional, and paths may
    # appear either side of a flag. Collect leftovers by hand instead.
    args, extra = parser.parse_known_args(argv)
    unknown = [item for item in extra if item.startswith("-")]
    if unknown:
        parser.error(f"unrecognized arguments: {' '.join(unknown)}")
    args.roots = [*args.roots, *extra]

    session: dict = {}
    while True:
        code = _run_once(args, session)
        if not args.loop or args.preview or args.dry_run or code == 130:
            return code
        delay = 3.0 if code == 0 else 10.0
        if code == 0:
            print(f"\npass complete; starting a new randomized pass in {delay:.0f}s "
                  f"(Ctrl+C to stop).", flush=True)
        else:
            print(f"\nrun exited with code {code}; restarting in {delay:.0f}s "
                  f"(Ctrl+C to stop).", file=sys.stderr, flush=True)
        try:
            time.sleep(delay)
        except KeyboardInterrupt:
            JOB_DIR.mkdir(parents=True, exist_ok=True)
            STOP_FILE.write_text("1", encoding="utf-8")
            print("\nstopped.")
            return 130


if __name__ == "__main__":
    raise SystemExit(main())
