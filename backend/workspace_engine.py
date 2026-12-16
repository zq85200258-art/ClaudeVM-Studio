"""Workspace Workbench engine: Shadow Worktree isolation, filtered airlock sync, and AF_HYPERV/loopback/mock transport.

Pure Python 3.12+ stdlib with optional runtime pythonnet (`clr`) when connecting over
AF_HYPERV via `native/ClaudeVMHvSock.dll` or opening the Windows FolderBrowserDialog.
"""

from __future__ import annotations

import base64
from collections import deque
from contextlib import suppress
from copy import deepcopy
import difflib
import fnmatch
import hashlib
import importlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import select
import shutil
import socket
import stat
import struct
import subprocess
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory
from threading import Event, Lock, RLock, Thread
from time import monotonic
from typing import Any, Callable
from uuid import UUID, uuid4

from bridge import gate as airlock_gate
from bridge.config_loader import EFFORT_LEVELS

from .common import (
    ROOT,
    BackendError,
    atomic_json,
    is_device_name,
    is_reparse,
    is_unsafe_path_str,
    iso_utc,
    read_json,
    reject_reparse_chain,
    retry_sharing,
)

DEFAULT_SERVICE_GUID = "a8d4c7f1-6b2e-4e9a-9c5d-3f7e1a2b4c80"
ENV_LOOPBACK = "CLAUDEVM_HVSOCK_LOOPBACK"
ENV_SERVICE_GUID = "CLAUDEVM_HVSOCK_SERVICE_GUID"

MAX_FRAME_BYTES = 8 * 1024 * 1024      # 8 MiB frame cap matching HvSocketBridge
MAX_FILE_BYTES = 2 * 1024 * 1024       # 2 MiB per-file sync cap
MAX_STAGED_TOTAL_BYTES = 16 * 1024 * 1024
MAX_DIFF_CHARS = 256 * 1024
MAX_SCAN_FILES = 10_000
MAX_VIOLATIONS_PER_FILE = 8
MAX_VIOLATIONS_TOTAL = 200
MAX_PROMPT_BYTES = 256 * 1024
MAX_TURNS_LIMIT = 500
MIN_TIMEOUT_SEC = 30
MAX_TIMEOUT_SEC = 86400
MID_FRAME_TIMEOUT_SEC = 60.0
EVENT_RING_MAX = 10_000
RUN_HISTORY_MAX = 32

VALID_MODELS = frozenset({"opus", "sonnet"})
VALID_RESUME_MODES = frozenset({"auto", "new"})
VALID_EVENT_KINDS = frozenset({"status", "sync", "text", "text_delta", "tool_use", "tool_result", "stderr", "done"})
PROJECT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,47}$", re.ASCII)
RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,63}$", re.ASCII)
INVALID_WIN_PART_RE = re.compile(r'[<>:"|?*\x00-\x1f\x7f]')
SHORT_NAME_RE = re.compile(r"~[0-9]")


def _is_reserved_win_name(name: str) -> bool:
    stem = name.split(".", 1)[0].rstrip(" ")
    return is_device_name(name) or stem.upper() == "CLOCK$"

# Always-ignored / forbidden security-sensitive directories (case-insensitive)
FORBIDDEN_DIR_CATEGORIES: dict[str, str] = {
    ".git": ".git",
    ".svn": ".git",
    ".hg": ".git",
    ".vscode": "ide_config",
    ".idea": "ide_config",
    ".ssh": "secrets_files",
    ".aws": "secrets_files",
    ".claude": "secrets_files",
    ".gemini": "secrets_files",
    ".secrets": "secrets_files",
    ".gnupg": "secrets_files",
    ".kube": "secrets_files",
}

# Build/dependency directories always auto-ignored during sync
BUILD_IGNORE_DIR_CATEGORIES: dict[str, str] = {
    "node_modules": "node_modules",
    "dist": "build_artifacts",
    "build": "build_artifacts",
    "target": "build_artifacts",
    "__pycache__": "build_artifacts",
    ".venv": "build_artifacts",
    "venv": "build_artifacts",
    ".mypy_cache": "build_artifacts",
    ".pytest_cache": "build_artifacts",
    ".ruff_cache": "build_artifacts",
    ".next": "build_artifacts",
    ".nuxt": "build_artifacts",
    "coverage": "build_artifacts",
}

ALL_IGNORED_DIRS: dict[str, str] = {**FORBIDDEN_DIR_CATEGORIES, **BUILD_IGNORE_DIR_CATEGORIES}

FORBIDDEN_SECRET_BASENAMES = frozenset({
    ".mcp.json",
    "id_rsa",
    "id_ed25519",
    ".envrc",
    ".netrc",
    ".npmrc",
    ".pypirc",
    "credentials.json",
    ".credentials.json",
})

FORBIDDEN_SECRET_EXTENSIONS = frozenset({
    ".pem", ".key", ".pfx", ".p12", ".dpapi", ".jks", ".keystore",
})

BINARY_EXTENSIONS = frozenset({
    ".exe", ".dll", ".so", ".dylib", ".pyd", ".pyc", ".pyo", ".obj", ".o", ".a", ".lib", ".pdb",
    ".bin", ".dat", ".db", ".sqlite", ".sqlite3", ".zip", ".tar", ".gz", ".tgz", ".7z", ".rar",
    ".bz2", ".xz", ".whl", ".egg", ".jar", ".class", ".png", ".jpg", ".jpeg", ".gif", ".webp",
    ".ico", ".bmp", ".tif", ".tiff", ".svgz", ".mp3", ".mp4", ".wav", ".flac", ".ogg", ".avi",
    ".mov", ".mkv", ".pdf", ".docx", ".xlsx", ".pptx", ".blend", ".aep", ".psd", ".ttf", ".otf",
    ".woff", ".woff2", ".eot", ".iso", ".img", ".vhdx", ".vhd",
})

# Gate denylist rules that are ALWAYS blocking regardless of strict_ascii
ALWAYS_BLOCK_DENYLIST_RULES = frozenset({"host_vm_id"})

_HV_CLIENT_CACHE: dict[str, Any] = {}


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _normalize_path_key(path: Path) -> str:
    text = str(path.resolve() if path.exists() else path.absolute()).replace("\\", "/").rstrip("/")
    return text.casefold() if os.name == "nt" else text


def _is_descendant_or_equal(path: Path, ancestor: Path) -> bool:
    p = _normalize_path_key(path)
    a = _normalize_path_key(ancestor)
    return p == a or p.startswith(a + "/")


def _forbidden_os_dirs() -> tuple[list[Path], list[Path]]:
    """Return (subtree_blocked_dirs, exact_blocked_dirs) on the current host."""
    subtree: list[Path] = []
    exact: list[Path] = []
    if os.name == "nt":
        for var, fallback in (
            ("SystemRoot", r"C:\Windows"),
            ("WINDIR", r"C:\Windows"),
            ("ProgramData", r"C:\ProgramData"),
            ("ProgramFiles", r"C:\Program Files"),
            ("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        ):
            raw = os.environ.get(var, "").strip() or fallback
            if raw:
                subtree.append(Path(raw))
        sys_drive = os.environ.get("SystemDrive", "C:").strip() or "C:"
        if not sys_drive.endswith("\\"):
            sys_drive += "\\"
        exact.append(Path(sys_drive) / "Users")
        exact.append(Path(sys_drive) / "Users" / "Public")
        exact.append(Path(sys_drive) / "Users" / "Default")
        for var in ("USERPROFILE", "HOME"):
            raw = os.environ.get(var, "").strip()
            if raw:
                exact.append(Path(raw))
        with suppress(RuntimeError):
            exact.append(Path.home())
    else:
        for raw in ("/etc", "/usr", "/bin", "/sbin", "/var", "/proc", "/sys", "/dev", "/boot"):
            subtree.append(Path(raw))
        with suppress(RuntimeError):
            exact.append(Path.home())
    return subtree, exact


def validate_host_dir(raw_path: str, *, state_dir: Path | None = None) -> Path:
    """Validate that raw_path is a safe, existing local project directory."""
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise BackendError("CONFIG_INVALID", "A local directory path is required.")
    cleaned = raw_path.strip()
    if is_unsafe_path_str(cleaned):
        raise BackendError("CONFIG_INVALID", "UNC, device, and control-character paths are forbidden.")
    if os.name == "nt":
        if not re.match(r"^[A-Za-z]:[/\\]", cleaned):
            raise BackendError("CONFIG_INVALID", "Use an absolute local drive path (e.g. C:\\Projects\\app).")
    else:
        if not cleaned.startswith("/"):
            raise BackendError("CONFIG_INVALID", "Use an absolute local directory path.")

    candidate = Path(os.path.abspath(cleaned))
    if candidate == candidate.parent:
        raise BackendError("CONFIG_INVALID", "Binding an entire drive or filesystem root is forbidden.")

    try:
        reject_reparse_chain(candidate)
    except (OSError, ValueError) as exc:
        raise BackendError("CONFIG_INVALID", f"Host directory failed reparse safety check: {exc}") from None

    try:
        info = candidate.lstat()
    except OSError:
        raise BackendError("CONFIG_INVALID", "The selected host directory does not exist.") from None
    if not stat.S_ISDIR(info.st_mode):
        raise BackendError("CONFIG_INVALID", "The selected host path must be an existing directory.")

    subtree_blocked, exact_blocked = _forbidden_os_dirs()
    for blocked in subtree_blocked:
        if _is_descendant_or_equal(candidate, blocked):
            raise BackendError("CONFIG_INVALID", "Binding Windows or operating system directories is forbidden.")
    cand_key = _normalize_path_key(candidate)
    for blocked in exact_blocked:
        if cand_key == _normalize_path_key(blocked):
            raise BackendError("CONFIG_INVALID", "Binding the user profile root directory directly is forbidden.")

    if state_dir is not None and _is_descendant_or_equal(candidate, state_dir):
        raise BackendError("CONFIG_INVALID", "Binding ClaudeVM internal state directories is forbidden.")

    return candidate


def validate_workspace_rel_path(rel_path: str) -> str:
    """Validate and normalize a relative POSIX path for staging/apply/discard.

    Raises BackendError("INVALID_PAYLOAD", ...) if unsafe or targeting forbidden paths.
    """
    if not isinstance(rel_path, str) or not rel_path.strip():
        raise BackendError("INVALID_PAYLOAD", "Relative file path must be a non-empty string.")
    if is_unsafe_path_str(rel_path):
        raise BackendError("INVALID_PAYLOAD", "Unsafe path format is forbidden.")
    if rel_path.startswith(("/", "\\")) or ":" in rel_path:
        raise BackendError("INVALID_PAYLOAD", "Absolute paths and colons are forbidden.")

    unified = rel_path.replace("\\", "/")
    if unified.startswith("/") or unified.endswith("/"):
        raise BackendError("INVALID_PAYLOAD", "Leading or trailing slashes are forbidden.")

    parts = unified.split("/")
    for part in parts:
        if not part or part in (".", "..") or INVALID_WIN_PART_RE.search(part):
            raise BackendError("INVALID_PAYLOAD", f"Invalid or traversal path component: {part!r}.")
        if part.endswith(" ") or part.endswith("."):
            raise BackendError("INVALID_PAYLOAD", f"Path component ending in space or dot is forbidden: {part!r}.")
        if _is_reserved_win_name(part):
            raise BackendError("INVALID_PAYLOAD", f"Reserved Windows device name is forbidden: {part!r}.")
        if SHORT_NAME_RE.search(part):
            raise BackendError("INVALID_PAYLOAD", f"NTFS 8.3 short-name alias segment is forbidden: {part!r}.")
        lowered = part.rstrip(" .").lower()
        if lowered in FORBIDDEN_DIR_CATEGORIES:
            raise BackendError("INVALID_PAYLOAD", f"Forbidden protected directory in path: {part!r}.")

    basename = parts[-1].lower()
    if (
        basename == ".env"
        or basename.startswith(".env.")
        or basename in FORBIDDEN_SECRET_BASENAMES
        or basename in FORBIDDEN_SECRET_EXTENSIONS
    ):
        raise BackendError("INVALID_PAYLOAD", f"Forbidden sensitive file target: {parts[-1]!r}.")
    for suffix in PurePosixPath(basename).suffixes:
        if suffix in FORBIDDEN_SECRET_EXTENSIONS:
            raise BackendError("INVALID_PAYLOAD", f"Forbidden sensitive file extension: {suffix!r}.")

    return "/".join(parts)


def _derive_slug(
    raw_name: str,
    existing_slugs: set[str],
    *,
    runtime_patterns: tuple[re.Pattern[str], ...] = (),
) -> str:
    cleaned = re.sub(r"[^a-z0-9._-]+", "-", raw_name.strip().lower())
    cleaned = re.sub(r"\.{2,}", "-", cleaned)
    cleaned = cleaned.strip(".-_")
    if (
        not cleaned
        or _is_reserved_win_name(cleaned)
        or SHORT_NAME_RE.search(cleaned)
        or not airlock_gate.PROJECT_SLUG_RE.fullmatch(cleaned)
    ):
        cleaned = "workspace"
    cleaned = cleaned[:48].rstrip(".-_") or "workspace"
    if _scan_path_violations(cleaned, strict_ascii=True, runtime_patterns=runtime_patterns):
        cleaned = "workspace"
    if cleaned not in existing_slugs and airlock_gate.PROJECT_SLUG_RE.fullmatch(cleaned):
        return cleaned
    for idx in range(2, 1000):
        candidate = f"{cleaned[:42]}-{idx}"
        if candidate not in existing_slugs and airlock_gate.PROJECT_SLUG_RE.fullmatch(candidate):
            return candidate
    return f"ws-{uuid4().hex[:8]}"


def _validate_slug(slug: str, existing_slugs: set[str]) -> str:
    if not isinstance(slug, str) or not slug.strip():
        raise BackendError("INVALID_PAYLOAD", "Project slug must be a non-empty ASCII string.")
    s = slug.strip().lower()
    if (
        not s.isascii()
        or ".." in s
        or _is_reserved_win_name(s)
        or SHORT_NAME_RE.search(s)
        or not airlock_gate.PROJECT_SLUG_RE.fullmatch(s)
    ):
        raise BackendError(
            "INVALID_PAYLOAD",
            "Project slug must be lowercase ASCII alphanumeric (with '.', '_', '-') and not a reserved name.",
        )
    if s in existing_slugs:
        raise BackendError("CONFIG_INVALID", f"Project slug {s!r} is already in use.")
    return s


def _validate_ignore_patterns(patterns: Any) -> list[str]:
    if patterns is None:
        return []
    if not isinstance(patterns, list) or len(patterns) > 200:
        raise BackendError("INVALID_PAYLOAD", "ignore_patterns must be a list of at most 200 strings.")
    cleaned: list[str] = []
    for item in patterns:
        if not isinstance(item, str) or any(ord(c) < 32 for c in item):
            raise BackendError("INVALID_PAYLOAD", "Each ignore pattern must be a printable string.")
        stripped = item.strip()
        if stripped:
            cleaned.append(stripped)
    return cleaned


def _matches_custom_ignore(rel_posix: str, is_dir: bool, patterns: list[str]) -> bool:
    if not patterns:
        return False
    parts = rel_posix.split("/")
    name = parts[-1]
    for raw in patterns:
        pat = raw.replace("\\", "/").lstrip("/")
        if not pat:
            continue
        dir_only = pat.endswith("/")
        pat_clean = pat.rstrip("/")
        if not pat_clean:
            continue
        if dir_only:
            if is_dir and (fnmatch.fnmatchcase(rel_posix, pat_clean) or fnmatch.fnmatchcase(name, pat_clean)):
                return True
            if any(fnmatch.fnmatchcase(part, pat_clean) for part in (parts if is_dir else parts[:-1])):
                return True
            continue
        if "/" in pat_clean:
            if fnmatch.fnmatchcase(rel_posix, pat_clean):
                return True
            if pat_clean.startswith("**/") and fnmatch.fnmatchcase(rel_posix, pat_clean[3:]):
                return True
            if pat_clean.endswith("/**"):
                prefix = pat_clean[:-3]
                if rel_posix == prefix or rel_posix.startswith(prefix + "/"):
                    return True
        else:
            if fnmatch.fnmatchcase(name, pat_clean) or any(fnmatch.fnmatchcase(p, pat_clean) for p in parts):
                return True
    return False


def _classify_builtin_file_ignore(basename: str) -> str | None:
    lower = basename.lower()
    if lower == ".env" or lower.startswith(".env."):
        return ".env"
    if lower in FORBIDDEN_SECRET_BASENAMES:
        return "secrets_files"
    if lower in FORBIDDEN_SECRET_EXTENSIONS:
        return "secrets_files"
    for suffix in PurePosixPath(lower).suffixes:
        if suffix in FORBIDDEN_SECRET_EXTENSIONS:
            return "secrets_files"
        if suffix in BINARY_EXTENSIONS:
            return "binary"
    if _is_reserved_win_name(basename) or SHORT_NAME_RE.search(basename):
        return "unsafe_path"
    if INVALID_WIN_PART_RE.search(basename) or basename.endswith((" ", ".")):
        return "unsafe_path"
    return None


def _is_binary_bytes(raw: bytes) -> bool:
    if not raw:
        return False
    if b"\x00" in raw[:8192] or b"\x00" in raw:
        return True
    try:
        raw.decode("utf-8")
        return False
    except UnicodeDecodeError:
        return True


def _run_git(args: list[str], *, cwd: Path, timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
    kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
        "check": False,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return subprocess.run(["git", *args], **kwargs)


def _detect_git_root_with_head(host_path: Path) -> bool:
    try:
        inside = _run_git(["rev-parse", "--is-inside-work-tree"], cwd=host_path, timeout=10.0)
        if inside.returncode != 0 or inside.stdout.strip().lower() != "true":
            return False
        top = _run_git(["rev-parse", "--show-toplevel"], cwd=host_path, timeout=10.0)
        if top.returncode != 0 or not top.stdout.strip():
            return False
        top_path = Path(top.stdout.strip())
        if _normalize_path_key(top_path) != _normalize_path_key(host_path):
            return False
        head = _run_git(["rev-parse", "--verify", "HEAD"], cwd=host_path, timeout=10.0)
        return head.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _safe_rmtree(path: Path) -> None:
    if not path.exists() and not path.is_symlink():
        return
    if is_reparse(path):
        path.unlink(missing_ok=True)
        return

    def _on_error(func, target, _exc_info):
        with suppress(OSError):
            os.chmod(target, stat.S_IWRITE | stat.S_IREAD)
            func(target)

    shutil.rmtree(path, onerror=_on_error)


def _atomic_write_bytes(target: Path, data: bytes, *, stop_at: Path) -> None:
    reject_reparse_chain(target.absolute(), stop_at=stop_at.absolute())
    target.parent.mkdir(parents=True, exist_ok=True)
    reject_reparse_chain(target.parent.absolute(), stop_at=stop_at.absolute())
    temp: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="wb", dir=target.parent, prefix=".cvm-", suffix=".tmp", delete=False
        ) as stream:
            temp = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())

        def _replace():
            reject_reparse_chain(target.absolute(), stop_at=stop_at.absolute())
            try:
                mode = target.lstat().st_mode
                if not stat.S_ISREG(mode):
                    raise ValueError("Target is not a regular file.")
            except FileNotFoundError:
                pass
            os.replace(temp, target)

        retry_sharing(_replace)
    finally:
        if temp is not None:
            with suppress(OSError, ValueError):
                if temp.exists():
                    temp.unlink(missing_ok=True)


def _make_unified_diff(rel_path: str, old_bytes: bytes, new_bytes: bytes, op: str) -> tuple[str, dict[str, int]]:
    old_lines = [] if op == "added" else old_bytes.decode("utf-8", errors="replace").splitlines()
    new_lines = [] if op == "deleted" else new_bytes.decode("utf-8", errors="replace").splitlines()
    diff_lines = list(
        difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile="/dev/null" if op == "added" else f"a/{rel_path}",
            tofile="/dev/null" if op == "deleted" else f"b/{rel_path}",
            lineterm="",
        )
    )
    additions = sum(1 for ln in diff_lines if ln.startswith("+") and not ln.startswith("+++"))
    deletions = sum(1 for ln in diff_lines if ln.startswith("-") and not ln.startswith("---"))
    text = "\n".join(diff_lines)
    if len(text) > MAX_DIFF_CHARS:
        text = text[:MAX_DIFF_CHARS] + "\n... (diff truncated)"
    return text, {"additions": additions, "deletions": deletions}


def _scan_text_violations(
    rel_path: str,
    text: str,
    *,
    strict_ascii: bool,
    runtime_patterns: tuple[re.Pattern[str], ...],
    max_per_file: int = MAX_VIOLATIONS_PER_FILE,
) -> list[dict[str, Any]]:
    """Scan UTF-8 text reusing bridge.gate scanner rules with structured severity output."""
    violations: list[dict[str, Any]] = []
    if not text:
        return violations

    def add(line: int, rule: str, severity: str, message: str) -> None:
        if len(violations) < max_per_file:
            violations.append({
                "path": rel_path,
                "line": line,
                "rule": rule,
                "severity": severity,
                "message": message,
            })

    lines = text.splitlines()

    # 1. Check non-ASCII / control characters line-by-line (never echo raw binary/secret content)
    if not text.isascii() or any(ord(ch) not in airlock_gate.ALLOWED_ASCII_BYTES for ch in text):
        non_ascii_sev = "block" if strict_ascii else "warn"
        for lineno, line_text in enumerate(lines, start=1):
            bad_char = next((ch for ch in line_text if ord(ch) not in airlock_gate.ALLOWED_ASCII_BYTES), None)
            if bad_char is not None:
                code = ord(bad_char)
                kind = f"non-ASCII character (U+{code:04X})" if code > 127 else f"control character (U+{code:04X})"
                add(
                    lineno,
                    "non_ascii",
                    non_ascii_sev,
                    f"Contains {kind} ({'blocked in strict ASCII mode' if strict_ascii else 'warning in relaxed ASCII mode'}).",
                )
                if len(violations) >= max_per_file:
                    break

    # 2. Check secrets, AUP, evasion, and denylist rules from bridge.gate (with fast whole-file prefilter)
    cs_hit = bool(airlock_gate._FAST_CS_RE.search(text))
    ci_hit = bool(airlock_gate._FAST_CI_RE.search(text))
    rt_hit = bool(runtime_patterns and any(p.search(text) for p in runtime_patterns))
    if not (cs_hit or ci_hit or rt_hit):
        return violations

    for lineno, line_text in enumerate(lines, start=1):
        if len(violations) >= max_per_file:
            break
        line_fixed = (cs_hit and bool(airlock_gate._FAST_CS_RE.search(line_text))) or (
            ci_hit and bool(airlock_gate._FAST_CI_RE.search(line_text))
        )
        if line_fixed:
            for rule_name, pattern in airlock_gate.SECRETS_PATTERNS:
                if pattern.search(line_text):
                    add(lineno, rule_name, "block", f"Blocked secret/credential pattern ({rule_name}).")
            for rule_name, pattern in airlock_gate.AUP_POLICY_PATTERNS:
                if pattern.search(line_text):
                    add(lineno, rule_name, "block", f"Blocked by Anthropic Usage Policy guard ({rule_name}).")
            for rule_name, pattern in airlock_gate.EVASION_PATTERNS:
                if pattern.search(line_text):
                    sev = "block" if strict_ascii else "warn"
                    add(lineno, rule_name, sev, f"Matched redaction-evasion token ({rule_name}).")
            for rule_name, pattern in airlock_gate.DENYLIST_PATTERNS:
                if pattern.search(line_text):
                    if rule_name in ALWAYS_BLOCK_DENYLIST_RULES:
                        add(lineno, rule_name, "block", f"Blocked host/VM/proxy infrastructure identifier ({rule_name}).")
                    else:
                        sev = "block" if strict_ascii else "warn"
                        add(lineno, rule_name, sev, f"Matched zero-CN airlock denylist rule ({rule_name}).")
        if rt_hit and any(p.search(line_text) for p in runtime_patterns):
            add(lineno, "host_vm_id", "block", "Blocked host/deployment identifier (host_vm_id).")

    return violations


def _scan_path_violations(
    rel_path: str,
    *,
    strict_ascii: bool,
    runtime_patterns: tuple[re.Pattern[str], ...],
    subject: str = "File path",
    display_path: str | None = None,
) -> list[dict[str, Any]]:
    reported_path = rel_path if display_path is None else display_path
    violations: list[dict[str, Any]] = []
    if not rel_path.isascii():
        violations.append({
            "path": reported_path,
            "line": 0,
            "rule": "non_ascii",
            "severity": "block" if strict_ascii else "warn",
            "message": f"{subject} contains non-ASCII characters.",
        })
    for rule_name, pattern in airlock_gate.SECRETS_PATTERNS:
        if pattern.search(rel_path):
            violations.append({
                "path": reported_path, "line": 0, "rule": rule_name, "severity": "block",
                "message": f"{subject} matched secret pattern ({rule_name}).",
            })
    for rule_name, pattern in airlock_gate.AUP_POLICY_PATTERNS:
        if pattern.search(rel_path):
            violations.append({
                "path": reported_path, "line": 0, "rule": rule_name, "severity": "block",
                "message": f"{subject} matched Anthropic Usage Policy rule ({rule_name}).",
            })
    for rule_name, pattern in airlock_gate.EVASION_PATTERNS:
        if pattern.search(rel_path):
            sev = "block" if strict_ascii else "warn"
            violations.append({
                "path": reported_path, "line": 0, "rule": rule_name, "severity": sev,
                "message": f"{subject} matched redaction-evasion rule ({rule_name}).",
            })
    for rule_name, pattern in airlock_gate.DENYLIST_PATTERNS:
        if pattern.search(rel_path):
            sev = "block" if (rule_name in ALWAYS_BLOCK_DENYLIST_RULES or strict_ascii) else "warn"
            violations.append({
                "path": reported_path, "line": 0, "rule": rule_name, "severity": sev,
                "message": f"{subject} matched denylist rule ({rule_name}).",
            })
    if runtime_patterns and any(p.search(rel_path) for p in runtime_patterns):
        violations.append({
            "path": reported_path, "line": 0, "rule": "host_vm_id", "severity": "block",
            "message": f"{subject} contains blocked host/deployment identifier.",
        })
    return violations


def _parse_loopback_env() -> tuple[str, int] | None:
    raw = os.environ.get(ENV_LOOPBACK, "").strip()
    if not raw:
        return None
    if ":" not in raw:
        return None
    host, _, port_str = raw.rpartition(":")
    host = host.strip()
    if host.lower() == "localhost":
        host = "127.0.0.1"
    if host != "127.0.0.1":
        return None
    try:
        port = int(port_str.strip())
    except ValueError:
        return None
    if not 1 <= port <= 65535:
        return None
    return host, port


def _service_guid() -> str:
    raw = os.environ.get(ENV_SERVICE_GUID, "").strip()
    if raw:
        try:
            return str(UUID(raw))
        except ValueError:
            pass
    return DEFAULT_SERVICE_GUID


class LoopbackFramingClient:
    """4-byte big-endian uint32 length-prefixed UTF-8 JSON framing over IPv4 loopback TCP."""

    def __init__(self, host: str, port: int, *, connect_timeout: float = 3.0):
        if host not in ("127.0.0.1", "localhost") or not (1 <= port <= 65535):
            raise BackendError("CONFIG_INVALID", "Loopback transport requires 127.0.0.1:<port>.")
        try:
            self._sock = socket.create_connection(("127.0.0.1", port), timeout=connect_timeout)
        except OSError as exc:
            raise BackendError(
                "WORKSPACE_TRANSPORT_UNAVAILABLE",
                f"Loopback workspace agent is unreachable on 127.0.0.1:{port} ({exc}).",
            ) from None
        with suppress(OSError):
            self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        with suppress(OSError):
            self._sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._send_lock = Lock()
        self._closed = False

    def send_frame(self, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(raw) > MAX_FRAME_BYTES:
            raise BackendError("PAYLOAD_TOO_LARGE", "Wire frame exceeds 8 MiB limit.")
        header = struct.pack(">I", len(raw))
        with self._send_lock:
            if self._closed:
                raise BackendError("WORKSPACE_TRANSPORT_UNAVAILABLE", "Transport connection is closed.")
            try:
                self._sock.sendall(header + raw)
            except OSError as exc:
                raise BackendError("WORKSPACE_TRANSPORT_UNAVAILABLE", f"Failed to send frame: {exc}") from None

    def _recv_exact(self, length: int) -> bytes:
        buf = bytearray()
        while len(buf) < length:
            chunk = self._sock.recv(length - len(buf))
            if not chunk:
                raise EOFError("Connection closed by peer.")
            buf.extend(chunk)
        return bytes(buf)

    def read_frame(self, timeout: float = 5.0) -> dict[str, Any] | None:
        # Wait for readability before consuming any header bytes so an idle poll timeout
        # never discards a partial 4-byte length prefix or cuts off a large in-flight frame.
        try:
            readable, _, _ = select.select([self._sock], [], [], max(0.0, float(timeout)))
        except (OSError, ValueError) as exc:
            raise BackendError("WORKSPACE_TRANSPORT_UNAVAILABLE", f"Connection lost: {exc}") from None
        if not readable:
            return None

        self._sock.settimeout(MID_FRAME_TIMEOUT_SEC)
        try:
            header = self._recv_exact(4)
        except (TimeoutError, OSError, EOFError) as exc:
            raise BackendError("WORKSPACE_TRANSPORT_UNAVAILABLE", f"Connection lost: {exc}") from None
        (frame_len,) = struct.unpack(">I", header)
        if frame_len == 0 or frame_len > MAX_FRAME_BYTES:
            raise BackendError("WORKSPACE_TRANSPORT_UNAVAILABLE", f"Invalid wire frame length: {frame_len}.")
        try:
            body = self._recv_exact(frame_len)
        except (TimeoutError, OSError, EOFError) as exc:
            raise BackendError("WORKSPACE_TRANSPORT_UNAVAILABLE", f"Truncated wire frame: {exc}") from None
        try:
            parsed = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise BackendError("WORKSPACE_TRANSPORT_UNAVAILABLE", f"Malformed JSON frame: {exc}") from None
        if not isinstance(parsed, dict):
            raise BackendError("WORKSPACE_TRANSPORT_UNAVAILABLE", "Wire frame payload must be a JSON object.")
        return parsed

    def close(self) -> None:
        with self._send_lock:
            if self._closed:
                return
            self._closed = True
            with suppress(OSError):
                self._sock.shutdown(socket.SHUT_RDWR)
            with suppress(OSError):
                self._sock.close()


def _load_hv_socket_client_type(native_dir: Path):
    if os.name != "nt":
        return None
    dll_path = Path(native_dir) / "ClaudeVMHvSock.dll"
    key = str(dll_path)
    cached = _HV_CLIENT_CACHE.get(key)
    if cached is not None:
        return cached
    if not dll_path.is_file():
        return None
    try:
        reject_reparse_chain(dll_path.absolute())
        clr = importlib.import_module("clr")
        native_str = str(native_dir)
        if native_str not in sys.path:
            sys.path.append(native_str)
        clr.AddReference(key)
        from ClaudeVMNative.HvSocket import HvSocketClient
        _HV_CLIENT_CACHE[key] = HvSocketClient
        return HvSocketClient
    except Exception:
        return None


class HvSockFramingClient:
    """AF_HYPERV framing client backed by native/ClaudeVMHvSock.dll via pythonnet."""

    def __init__(self, native_dir: Path, vm_id: str, service_guid: str, *, connect_timeout: float = 5.0):
        if not vm_id:
            raise BackendError(
                "WORKSPACE_TRANSPORT_UNAVAILABLE",
                "Configure a Hyper-V VM ID before connecting over AF_HYPERV.",
            )
        client_type = _load_hv_socket_client_type(native_dir)
        if client_type is None:
            raise BackendError(
                "WORKSPACE_TRANSPORT_UNAVAILABLE",
                "AF_HYPERV native bridge (native/ClaudeVMHvSock.dll + pythonnet) is unavailable.",
            )
        self._send_lock = Lock()
        self._closed = False
        self._client = client_type()
        try:
            self._client.ConnectHv(str(vm_id), str(service_guid), int(connect_timeout * 1000))
        except Exception as exc:
            self.close()
            raise BackendError(
                "WORKSPACE_TRANSPORT_UNAVAILABLE",
                f"Could not connect to guest agent over AF_HYPERV: {exc}",
            ) from None

    def send_frame(self, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if len(raw.encode("utf-8")) > MAX_FRAME_BYTES:
            raise BackendError("PAYLOAD_TOO_LARGE", "Wire frame exceeds 8 MiB limit.")
        with self._send_lock:
            if self._closed:
                raise BackendError("WORKSPACE_TRANSPORT_UNAVAILABLE", "AF_HYPERV socket is closed.")
            try:
                self._client.SendFrame(raw)
            except Exception as exc:
                raise BackendError("WORKSPACE_TRANSPORT_UNAVAILABLE", f"AF_HYPERV send failed: {exc}") from None

    def read_frame(self, timeout: float = 5.0) -> dict[str, Any] | None:
        try:
            text = self._client.ReadFrame(max(50, int(timeout * 1000)))
        except TimeoutError:
            return None
        except Exception as exc:
            msg = str(exc).lower()
            if "timed out" in msg or "timeout" in msg:
                return None
            raise BackendError("WORKSPACE_TRANSPORT_UNAVAILABLE", f"AF_HYPERV receive failed: {exc}") from None
        if not text:
            return None
        try:
            parsed = json.loads(str(text))
        except ValueError as exc:
            raise BackendError("WORKSPACE_TRANSPORT_UNAVAILABLE", f"Malformed AF_HYPERV JSON frame: {exc}") from None
        if not isinstance(parsed, dict):
            raise BackendError("WORKSPACE_TRANSPORT_UNAVAILABLE", "AF_HYPERV frame must be a JSON object.")
        return parsed

    def close(self) -> None:
        with self._send_lock:
            if self._closed:
                return
            self._closed = True
            with suppress(Exception):
                self._client.Close()


class _RunRecord:
    def __init__(
        self,
        state: dict[str, Any],
        *,
        profile_scope: str = "default",
        max_events: int = EVENT_RING_MAX,
    ):
        self.state: dict[str, Any] = state
        self.profile_scope: str = profile_scope
        self.max_events: int = max(1, int(max_events))
        self.events: deque[dict[str, Any]] = deque()
        self.next_seq: int = 1
        self.cancel_event = Event()
        self.transport: Any = None
        self.thread: Thread | None = None

    def _compact(self) -> None:
        if len(self.events) < self.max_events:
            return
        # 1. Drop superseded text_delta entries strictly preceding the latest finalized text block.
        last_final_seq = 0
        for ev in reversed(self.events):
            if ev["kind"] == "text" and (ev.get("meta") or {}).get("from_final"):
                last_final_seq = ev["seq"]
                break
        if last_final_seq > 0:
            self.events = deque(
                ev for ev in self.events
                if not (ev["kind"] == "text_delta" and ev["seq"] < last_final_seq)
            )
            if len(self.events) < self.max_events:
                return
        # 2. If still full (e.g. a single huge turn > max_events tokens), evict oldest text_delta
        #    before evicting status/sync/tool_use/tool_result/final text history.
        to_drop = len(self.events) - self.max_events + 1
        if to_drop > 0 and any(ev["kind"] == "text_delta" for ev in self.events):
            kept: deque[dict[str, Any]] = deque()
            dropped = 0
            for ev in self.events:
                if ev["kind"] == "text_delta" and dropped < to_drop:
                    dropped += 1
                    continue
                kept.append(ev)
            self.events = kept
            if len(self.events) < self.max_events:
                return
        # 3. Hard ceiling fallback
        while len(self.events) >= self.max_events:
            self.events.popleft()

    def append_event(self, kind: str, title: str, text: str, meta: dict[str, Any] | None = None, ts: str | None = None) -> dict[str, Any]:
        safe_kind = kind if kind in VALID_EVENT_KINDS else "text"
        event: dict[str, Any] = {
            "seq": self.next_seq,
            "ts": ts or iso_utc(),
            "kind": safe_kind,
            "title": str(title),
            "text": str(text),
        }
        if meta:
            event["meta"] = deepcopy(meta)
        self.next_seq += 1
        if len(self.events) >= self.max_events:
            self._compact()
        self.events.append(event)
        return event


class WorkspaceEngine:
    """Core manager for Workspace Workbench projects, shadow worktrees, airlock scans, runs, and diffs."""

    def __init__(
        self,
        *,
        state_dir: Path | None = None,
        native_dir: Path | None = None,
        mock: bool = False,
        desktop: bool = False,
        dock: Any = None,
        vm_id_provider: Callable[[], str] | None = None,
        config_provider: Callable[[], dict[str, Any]] | None = None,
        profile_scope_provider: Callable[[], str] | None = None,
        mock_step_delay: float = 0.14,
    ):
        self._mock = bool(mock)
        self._desktop = bool(desktop)
        self._dock = dock
        self._native_dir = Path(native_dir) if native_dir is not None else (ROOT / "native")
        self._vm_id_provider = vm_id_provider or (lambda: "")
        self._config_provider = config_provider
        self._profile_scope_provider = profile_scope_provider or (lambda: "default")
        self._mock_step_delay = max(0.0, float(mock_step_delay))
        self._lock = RLock()
        self._browse_lock = Lock()
        self._closed = False

        self._mock_tmpdir: TemporaryDirectory[str] | None = None
        if self._mock:
            self._state_dir: Path | None = None
        else:
            self._state_dir = Path(state_dir) if state_dir is not None else (ROOT / "state")

        self._projects: dict[str, dict[str, Any]] = {}
        self._runs: dict[str, _RunRecord] = {}
        self._run_order: deque[str] = deque()
        self._active_run_id: str | None = None
        # staging[run_id] = {"project_id": str, "run_id": str, "files": {rel_path: {...}}, "blobs": {rel_path: bytes}}
        self._staging: dict[str, dict[str, Any]] = {}

        if not self._mock:
            self._load_persisted_state()

    def _ensure_shadow_base(self) -> Path:
        if self._mock:
            if self._mock_tmpdir is None:
                self._mock_tmpdir = TemporaryDirectory(prefix="claudevm-mock-ws-")
            base = Path(self._mock_tmpdir.name) / "workspace_shadows"
            base.mkdir(parents=True, exist_ok=True)
            return base
        assert self._state_dir is not None
        base = self._state_dir / "workspace_shadows"
        base.mkdir(parents=True, exist_ok=True)
        return base

    def _staging_root(self) -> Path | None:
        if self._mock or self._state_dir is None:
            return None
        return self._state_dir / "workspace_staging"

    def _projects_file(self) -> Path | None:
        if self._mock or self._state_dir is None:
            return None
        return self._state_dir / "workspace_projects.json"

    def _load_persisted_state(self) -> None:
        projects_path = self._projects_file()
        if projects_path is not None and projects_path.is_file():
            try:
                raw = read_json(projects_path)
                items = raw.get("projects", []) if isinstance(raw, dict) else []
                if isinstance(items, list):
                    for item in items:
                        if isinstance(item, dict) and isinstance(item.get("id"), str) and PROJECT_ID_RE.fullmatch(item["id"]):
                            self._projects[item["id"]] = self._normalize_project_record(item)
            except (OSError, ValueError):
                pass

        staging_root = self._staging_root()
        if staging_root is not None and staging_root.is_dir():
            try:
                reject_reparse_chain(staging_root.absolute())
                for entry in sorted(staging_root.iterdir()):
                    if not entry.is_dir() or is_reparse(entry):
                        continue
                    manifest_path = entry / "manifest.json"
                    if not manifest_path.is_file():
                        continue
                    try:
                        manifest = read_json(manifest_path)
                    except (OSError, ValueError):
                        continue
                    run_id = manifest.get("run_id")
                    project_id = manifest.get("project_id")
                    files = manifest.get("files")
                    if (
                        isinstance(run_id, str) and RUN_ID_RE.fullmatch(run_id)
                        and isinstance(project_id, str) and project_id in self._projects
                        and isinstance(files, dict)
                    ):
                        blobs: dict[str, bytes] = {}
                        files_root = entry / "files"
                        for rel_path, meta in list(files.items()):
                            try:
                                norm = validate_workspace_rel_path(rel_path)
                            except BackendError:
                                files.pop(rel_path, None)
                                continue
                            if meta.get("op") in ("added", "modified") and not meta.get("applied") and not meta.get("discarded"):
                                blob_path = files_root / Path(*norm.split("/"))
                                try:
                                    reject_reparse_chain(blob_path.absolute(), stop_at=entry.absolute())
                                    if blob_path.is_file():
                                        blobs[norm] = blob_path.read_bytes()
                                    else:
                                        files.pop(rel_path, None)
                                except (OSError, ValueError):
                                    files.pop(rel_path, None)
                        if any(not f.get("applied") and not f.get("discarded") for f in files.values()):
                            self._staging[run_id] = {
                                "project_id": project_id,
                                "run_id": run_id,
                                "created_at": manifest.get("created_at") or iso_utc(),
                                "files": files,
                                "blobs": blobs,
                            }
            except (OSError, ValueError):
                pass
        self._recompute_pending_counts_locked()

    def _current_profile_scope(self) -> str:
        try:
            raw = self._profile_scope_provider()
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
        except Exception:
            pass
        return "default"

    @staticmethod
    def _normalize_project_record(raw: dict[str, Any]) -> dict[str, Any]:
        raw_scopes = raw.get("session_ids_by_scope")
        scoped_sessions: dict[str, str] = {}
        if isinstance(raw_scopes, dict):
            for k, v in raw_scopes.items():
                if isinstance(k, str) and k.strip() and isinstance(v, str) and airlock_gate.UUID_RE.fullmatch(v):
                    scoped_sessions[k.strip()] = v
        return {
            "id": str(raw["id"]),
            "name": str(raw.get("name") or raw.get("slug") or raw["id"]),
            "slug": str(raw.get("slug") or raw["id"]),
            "host_path": str(raw.get("host_path") or ""),
            "isolation_mode": "git_worktree" if raw.get("isolation_mode") == "git_worktree" else "shadow_copy",
            "shadow_path": str(raw.get("shadow_path") or ""),
            "branch_name": str(raw.get("branch_name") or ""),
            "strict_ascii": bool(raw.get("strict_ascii", True)),
            "ignore_patterns": list(raw.get("ignore_patterns") or []),
            "last_synced_at": raw.get("last_synced_at") if isinstance(raw.get("last_synced_at"), str) else None,
            "last_session_id": None,
            "pending_changes_count": int(raw.get("pending_changes_count") or 0),
            "_session_ids_by_scope": scoped_sessions,
        }

    def _project_view(self, project: dict[str, Any], *, scope: str | None = None) -> dict[str, Any]:
        active_scope = self._current_profile_scope() if scope is None else scope
        sessions = project.get("_session_ids_by_scope") or {}
        scoped_sid = sessions.get(active_scope)
        return {
            "id": project["id"],
            "name": project["name"],
            "slug": project["slug"],
            "host_path": project["host_path"],
            "isolation_mode": project["isolation_mode"],
            "shadow_path": project["shadow_path"],
            "branch_name": project["branch_name"],
            "strict_ascii": project["strict_ascii"],
            "ignore_patterns": list(project["ignore_patterns"]),
            "last_synced_at": project["last_synced_at"],
            "last_session_id": scoped_sid if isinstance(scoped_sid, str) and scoped_sid else None,
            "pending_changes_count": project["pending_changes_count"],
        }

    def _save_projects_locked(self) -> None:
        path = self._projects_file()
        if path is None:
            return
        serialized = []
        for p in self._projects.values():
            entry = {k: v for k, v in p.items() if not k.startswith("_")}
            entry["last_session_id"] = None
            entry["session_ids_by_scope"] = dict(p.get("_session_ids_by_scope") or {})
            serialized.append(entry)
        payload = {"version": 1, "projects": serialized}
        try:
            atomic_json(path, payload)
        except (OSError, ValueError) as exc:
            raise BackendError("CONFIG_WRITE_FAILED", f"Failed to persist workspace registry: {exc}") from None

    def _save_staging_locked(self, run_id: str) -> None:
        staging_root = self._staging_root()
        if staging_root is None:
            return
        record = self._staging.get(run_id)
        run_dir = staging_root / run_id
        if record is None or not any(
            not item.get("applied") and not item.get("discarded") for item in record["files"].values()
        ):
            _safe_rmtree(run_dir)
            return
        run_dir.mkdir(parents=True, exist_ok=True)
        files_root = run_dir / "files"
        files_root.mkdir(parents=True, exist_ok=True)
        for rel_path, meta in record["files"].items():
            target = files_root / Path(*rel_path.split("/"))
            if meta.get("applied") or meta.get("discarded") or meta.get("op") == "deleted":
                with suppress(OSError):
                    target.unlink(missing_ok=True)
            elif rel_path in record["blobs"] and not target.exists():
                _atomic_write_bytes(target, record["blobs"][rel_path], stop_at=run_dir)
        manifest = {
            "version": 1,
            "run_id": run_id,
            "project_id": record["project_id"],
            "created_at": record.get("created_at") or iso_utc(),
            "files": record["files"],
        }
        atomic_json(run_dir / "manifest.json", manifest)

    def _recompute_pending_counts_locked(self) -> None:
        for pid, project in self._projects.items():
            latest = self._latest_staging_for_project_locked(pid)
            if latest is None:
                project["pending_changes_count"] = 0
            else:
                project["pending_changes_count"] = sum(
                    1 for meta in latest["files"].values()
                    if not meta.get("applied") and not meta.get("discarded")
                )

    def _latest_staging_for_project_locked(self, project_id: str) -> dict[str, Any] | None:
        candidates = [
            rec for rec in self._staging.values()
            if rec["project_id"] == project_id
            and any(not m.get("applied") and not m.get("discarded") for m in rec["files"].values())
        ]
        if not candidates:
            return None
        candidates.sort(key=lambda r: r.get("created_at", ""), reverse=True)
        return candidates[0]

    def _transport_status(self) -> tuple[str, bool, bool]:
        agent_exe = self._native_dir / "ClaudeVMGuestAgent.exe"
        hvsock_dll = self._native_dir / "ClaudeVMHvSock.dll"
        if self._mock:
            return "mock", agent_exe.is_file(), True
        loopback = _parse_loopback_env()
        if loopback is not None:
            host, port = loopback
            built = agent_exe.is_file()
            reachable = self._probe_loopback(host, port)
            return "loopback", built, reachable
        built = agent_exe.is_file() and hvsock_dll.is_file()
        reachable = self._probe_hv() if built else False
        return "af_hyperv", built, reachable

    def _probe_loopback(self, host: str, port: int) -> bool:
        client = None
        try:
            client = LoopbackFramingClient(host, port, connect_timeout=0.4)
            req_id = uuid4().hex
            client.send_frame({"type": "ping", "id": req_id})
            resp = client.read_frame(timeout=0.5)
            return isinstance(resp, dict) and resp.get("type") == "pong"
        except Exception:
            return False
        finally:
            if client is not None:
                client.close()

    def _probe_hv(self) -> bool:
        vm_id = (self._vm_id_provider() or "").strip()
        if not vm_id:
            return False
        client_type = _load_hv_socket_client_type(self._native_dir)
        if client_type is None:
            return False
        try:
            return bool(client_type.PingHv(vm_id, _service_guid(), 500))
        except Exception:
            return False

    def _runtime_denylist(self) -> tuple[re.Pattern[str], ...]:
        cfg: dict[str, Any] = {"airlock": {"auto_protect_host_env": True}, "vm": {}, "gateway": {}}
        if self._config_provider is not None:
            with suppress(Exception):
                studio_cfg = self._config_provider() or {}
                vm = studio_cfg.get("vm") or {}
                net = studio_cfg.get("network") or {}
                cfg["vm"] = {
                    "name": str(vm.get("vm_name") or ""),
                    "id": str(vm.get("vm_id") or ""),
                    "guest_computer_name": str(vm.get("computer_name") or ""),
                }
                cfg["gateway"] = {"expected_exit_ip": str(net.get("expected_exit_ip") or "")}
        return airlock_gate.build_runtime_denylist(config=cfg)

    def _active_run_state_locked(self) -> dict[str, Any] | None:
        if self._active_run_id and self._active_run_id in self._runs:
            rec = self._runs[self._active_run_id]
            if rec.state["status"] in ("syncing", "running"):
                return deepcopy(rec.state)
            self._active_run_id = None
        return None

    def quiesce(self, reason: str = "Active profile changed.") -> None:
        """Cancel and wait for any active workspace run before a profile/binding switch."""
        with self._lock:
            active_id = self._active_run_id
            rec = self._runs.get(active_id) if active_id else None
        if rec is None:
            return
        rec.cancel_event.set()
        transport = rec.transport
        if transport is not None:
            with suppress(Exception):
                transport.send_frame({"type": "run_cancel", "id": uuid4().hex, "run_id": rec.state["run_id"]})
        if rec.thread is not None and rec.thread.is_alive():
            rec.thread.join(timeout=1.5)
        if rec.thread is not None and rec.thread.is_alive():
            if transport is not None:
                with suppress(Exception):
                    transport.close()
            rec.thread.join(timeout=1.0)
        with self._lock:
            if rec.state["status"] in ("syncing", "running"):
                rec.state["status"] = "cancelled"
                rec.state["finished_at"] = iso_utc()
                rec.state["error"] = reason
                rec.append_event("done", "Cancelled", reason, meta={"status": "cancelled"})
            if self._active_run_id == rec.state["run_id"]:
                self._active_run_id = None

    def close(self) -> None:
        with self._lock:
            self._closed = True
        self.quiesce("Workspace engine closed.")
        with self._lock:
            if self._mock_tmpdir is not None:
                with suppress(Exception):
                    self._mock_tmpdir.cleanup()
                self._mock_tmpdir = None

    # ------------------------------------------------------------------
    # Public API operations
    # ------------------------------------------------------------------

    def list_workspaces(self) -> dict[str, Any]:
        mode, built, reachable = self._transport_status()
        scope = self._current_profile_scope()
        with self._lock:
            self._recompute_pending_counts_locked()
            projects = [self._project_view(p, scope=scope) for p in self._projects.values()]
            active_run = self._active_run_state_locked()
        return {
            "transport_mode": mode,
            "agent_built": built,
            "agent_reachable": reachable,
            "projects": projects,
            "active_run": active_run,
        }

    def browse_dir(self) -> dict[str, Any]:
        if self._mock or not self._desktop or os.name != "nt":
            return {"path": None, "cancelled": True}
        if not self._browse_lock.acquire(blocking=False):
            return {"path": None, "cancelled": True}
        try:
            return self._open_winforms_folder_dialog()
        finally:
            self._browse_lock.release()

    def _open_winforms_folder_dialog(self) -> dict[str, Any]:
        """Run WinForms FolderBrowserDialog on a dedicated STA thread without blocking RdpDock."""
        try:
            clr = importlib.import_module("clr")
            clr.AddReference("System.Windows.Forms")
            from System.Threading import ApartmentState, Thread as DotNetThread, ThreadStart
            from System.Windows.Forms import DialogResult, FolderBrowserDialog
        except Exception:
            return {"path": None, "cancelled": True}

        result: dict[str, Any] = {"path": None, "cancelled": True}

        def _show():
            dialog = None
            try:
                dialog = FolderBrowserDialog()
                dialog.Description = "Select local project folder to bind to ClaudeVM Workspace"
                dialog.UseDescriptionForTitle = True
                dialog.ShowNewFolderButton = False
                if dialog.ShowDialog() == DialogResult.OK and dialog.SelectedPath:
                    result["path"] = str(dialog.SelectedPath)
                    result["cancelled"] = False
            except Exception:
                pass
            finally:
                if dialog is not None:
                    with suppress(Exception):
                        dialog.Dispose()

        try:
            sta_thread = DotNetThread(ThreadStart(_show))
            sta_thread.SetApartmentState(ApartmentState.STA)
            sta_thread.IsBackground = True
            sta_thread.Start()
            sta_thread.Join()
        except Exception:
            return {"path": None, "cancelled": True}
        return result

    def bind_project(
        self,
        host_path: str,
        *,
        name: str | None = None,
        slug: str | None = None,
        strict_ascii: bool = True,
        ignore_patterns: list[str] | None = None,
    ) -> dict[str, Any]:
        validated_host = validate_host_dir(host_path, state_dir=self._state_dir)
        cleaned_patterns = _validate_ignore_patterns(ignore_patterns)
        display_name = name.strip() if isinstance(name, str) and name.strip() else validated_host.name

        runtime_patterns = self._runtime_denylist()
        scope = self._current_profile_scope()
        with self._lock:
            host_key = _normalize_path_key(validated_host)
            for existing in self._projects.values():
                if _normalize_path_key(Path(existing["host_path"])) == host_key:
                    raise BackendError("CONFIG_INVALID", "This host directory is already bound.")
            existing_slugs = {p["slug"] for p in self._projects.values()}
            final_slug = (
                _validate_slug(slug, existing_slugs)
                if slug is not None
                else _derive_slug(display_name, existing_slugs, runtime_patterns=runtime_patterns)
            )
            project_id = f"ws_{uuid4().hex[:12]}"
            shadow_parent = self._ensure_shadow_base() / project_id

        isolation_mode, shadow_path, branch_name = self._create_shadow(
            validated_host, shadow_parent, final_slug, project_id, cleaned_patterns,
        )

        record = {
            "id": project_id,
            "name": display_name,
            "slug": final_slug,
            "host_path": str(validated_host),
            "isolation_mode": isolation_mode,
            "shadow_path": str(shadow_path),
            "branch_name": branch_name,
            "strict_ascii": bool(strict_ascii),
            "ignore_patterns": cleaned_patterns,
            "last_synced_at": None,
            "last_session_id": None,
            "pending_changes_count": 0,
            "_session_ids_by_scope": {},
        }

        with self._lock:
            # Re-check uniqueness under lock after slow shadow creation
            for existing in self._projects.values():
                if _normalize_path_key(Path(existing["host_path"])) == host_key or existing["slug"] == final_slug:
                    self._cleanup_shadow(record)
                    raise BackendError("CONFIG_INVALID", "A workspace with this host path or slug already exists.")
            self._projects[project_id] = record
            self._save_projects_locked()
            return {
                "project": self._project_view(record, scope=scope),
                "projects": [self._project_view(p, scope=scope) for p in self._projects.values()],
            }

    def _create_shadow(
        self,
        host_path: Path,
        shadow_parent: Path,
        slug: str,
        project_id: str,
        ignore_patterns: list[str],
    ) -> tuple[str, Path, str]:
        shadow_parent.mkdir(parents=True, exist_ok=True)
        if not self._mock and _detect_git_root_with_head(host_path):
            worktree_path = shadow_parent / "worktree"
            branch_name = f"claudevm-shadow/{slug}"
            res = _run_git(["worktree", "add", "-B", branch_name, str(worktree_path), "HEAD"], cwd=host_path)
            if res.returncode != 0:
                branch_name = f"claudevm-shadow/{slug}-{project_id[-6:]}"
                res = _run_git(["worktree", "add", "-B", branch_name, str(worktree_path), "HEAD"], cwd=host_path)
            if res.returncode == 0 and worktree_path.is_dir():
                self._refresh_shadow_files(host_path, worktree_path, ignore_patterns, preserve_git=True)
                return "git_worktree", worktree_path, branch_name
            _safe_rmtree(worktree_path)

        copy_path = shadow_parent / "copy"
        copy_path.mkdir(parents=True, exist_ok=True)
        self._refresh_shadow_files(host_path, copy_path, ignore_patterns, preserve_git=False)
        return "shadow_copy", copy_path, ""

    def _cleanup_shadow(self, project: dict[str, Any]) -> None:
        shadow_path = Path(project["shadow_path"]) if project.get("shadow_path") else None
        host_path = Path(project["host_path"]) if project.get("host_path") else None
        if project.get("isolation_mode") == "git_worktree" and not self._mock and host_path and host_path.is_dir():
            if shadow_path:
                with suppress(OSError, subprocess.SubprocessError):
                    _run_git(["worktree", "remove", "--force", str(shadow_path)], cwd=host_path, timeout=15.0)
            with suppress(OSError, subprocess.SubprocessError):
                _run_git(["worktree", "prune"], cwd=host_path, timeout=15.0)
            branch = project.get("branch_name") or ""
            if branch.startswith("claudevm-shadow/"):
                with suppress(OSError, subprocess.SubprocessError):
                    _run_git(["branch", "-D", branch], cwd=host_path, timeout=15.0)
        if shadow_path is not None:
            shadow_parent = shadow_path.parent
            if shadow_parent.name == project["id"]:
                _safe_rmtree(shadow_parent)
            else:
                _safe_rmtree(shadow_path)

    def _collect_filtered_tree(
        self,
        root: Path,
        ignore_patterns: list[str],
    ) -> tuple[dict[str, dict[str, Any]], int, dict[str, int]]:
        """Walk root safely (no symlinks/reparse), returning (candidates, ignored_count, ignored_summary)."""
        reject_reparse_chain(root.absolute())
        candidates: dict[str, dict[str, Any]] = {}
        ignored_count = 0
        ignored_summary: dict[str, int] = {}

        def record_ignore(category: str) -> None:
            nonlocal ignored_count
            ignored_count += 1
            ignored_summary[category] = ignored_summary.get(category, 0) + 1

        excluded_roots: list[Path] = []
        if self._state_dir is not None:
            excluded_roots.append(self._state_dir)
        if self._mock_tmpdir is not None:
            excluded_roots.append(Path(self._mock_tmpdir.name))

        root_str = str(root)
        for dirpath, dirnames, filenames in os.walk(root_str, topdown=True, followlinks=False):
            current = Path(dirpath)
            rel_dir = "" if current == root else current.relative_to(root).as_posix()

            kept_dirs: list[str] = []
            for dname in sorted(dirnames):
                child = current / dname
                rel_child = f"{rel_dir}/{dname}" if rel_dir else dname
                if any(_is_descendant_or_equal(child, excl) for excl in excluded_roots):
                    record_ignore("internal_state")
                    continue
                if is_reparse(child):
                    record_ignore("reparse")
                    continue
                lowered = dname.lower()
                if lowered in ALL_IGNORED_DIRS:
                    record_ignore(ALL_IGNORED_DIRS[lowered])
                    continue
                if (
                    _is_reserved_win_name(dname)
                    or SHORT_NAME_RE.search(dname)
                    or INVALID_WIN_PART_RE.search(dname)
                    or dname.endswith((" ", "."))
                ):
                    record_ignore("unsafe_path")
                    continue
                if _matches_custom_ignore(rel_child, True, ignore_patterns):
                    record_ignore("custom_ignore")
                    continue
                kept_dirs.append(dname)
            dirnames[:] = kept_dirs

            for fname in sorted(filenames):
                child = current / fname
                rel_child = f"{rel_dir}/{fname}" if rel_dir else fname
                if is_reparse(child):
                    record_ignore("reparse")
                    continue
                builtin_cat = _classify_builtin_file_ignore(fname)
                if builtin_cat is not None:
                    record_ignore(builtin_cat)
                    continue
                if _matches_custom_ignore(rel_child, False, ignore_patterns):
                    record_ignore("custom_ignore")
                    continue
                try:
                    st = child.lstat()
                except OSError:
                    record_ignore("unreadable")
                    continue
                if not stat.S_ISREG(st.st_mode):
                    record_ignore("reparse")
                    continue
                if st.st_size > MAX_FILE_BYTES:
                    record_ignore("oversized")
                    continue
                if len(candidates) >= MAX_SCAN_FILES:
                    record_ignore("file_limit")
                    continue
                try:
                    raw = child.read_bytes()
                except OSError:
                    record_ignore("unreadable")
                    continue
                if len(raw) > MAX_FILE_BYTES:
                    record_ignore("oversized")
                    continue
                if _is_binary_bytes(raw):
                    record_ignore("binary")
                    continue
                candidates[rel_child] = {
                    "size": len(raw),
                    "sha256": _sha256_bytes(raw),
                    "bytes": raw,
                }

        return candidates, ignored_count, ignored_summary

    def _refresh_shadow_files(
        self,
        host_path: Path,
        shadow_path: Path,
        ignore_patterns: list[str],
        *,
        preserve_git: bool,
    ) -> tuple[dict[str, dict[str, Any]], int, dict[str, int]]:
        """Mirror filtered files from host_path into shadow_path without touching host_path."""
        candidates, ignored_count, ignored_summary = self._collect_filtered_tree(host_path, ignore_patterns)
        shadow_path.mkdir(parents=True, exist_ok=True)
        reject_reparse_chain(shadow_path.absolute())

        # Remove stale files from shadow that are no longer in candidates (never touch .git!)
        expected = set(candidates.keys())
        for dirpath, dirnames, filenames in os.walk(str(shadow_path), topdown=True, followlinks=False):
            current = Path(dirpath)
            if preserve_git and current == shadow_path and ".git" in dirnames:
                dirnames.remove(".git")
            for dname in list(dirnames):
                if is_reparse(current / dname):
                    dirnames.remove(dname)
            rel_dir = "" if current == shadow_path else current.relative_to(shadow_path).as_posix()
            for fname in filenames:
                if preserve_git and current == shadow_path and fname == ".git":
                    continue
                rel_child = f"{rel_dir}/{fname}" if rel_dir else fname
                if rel_child not in expected:
                    target = current / fname
                    with suppress(OSError):
                        target.unlink(missing_ok=True)

        # Write changed or missing candidate files into shadow
        for rel_path, info in candidates.items():
            target = shadow_path / Path(*rel_path.split("/"))
            raw = info["bytes"]
            needs_write = True
            if target.is_file() and not is_reparse(target):
                with suppress(OSError):
                    existing_bytes = target.read_bytes()
                    if len(existing_bytes) == len(raw) and _sha256_bytes(existing_bytes) == info["sha256"]:
                        needs_write = False
            if needs_write:
                _atomic_write_bytes(target, raw, stop_at=shadow_path)

        return candidates, ignored_count, ignored_summary

    def update_project(
        self,
        project_id: str,
        *,
        strict_ascii: bool | None = None,
        ignore_patterns: list[str] | None = None,
        name: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            project = self._projects.get(project_id)
            if project is None:
                raise BackendError("NOT_FOUND", "Workspace project not found.")
            if strict_ascii is not None:
                project["strict_ascii"] = bool(strict_ascii)
            if ignore_patterns is not None:
                project["ignore_patterns"] = _validate_ignore_patterns(ignore_patterns)
            if name is not None:
                cleaned = name.strip()
                if not cleaned or any(ord(c) < 32 for c in cleaned):
                    raise BackendError("INVALID_PAYLOAD", "Project name must be a non-empty printable string.")
                project["name"] = cleaned
            self._save_projects_locked()
            return {"project": self._project_view(project)}

    def unbind_project(self, project_id: str) -> dict[str, Any]:
        scope = self._current_profile_scope()
        with self._lock:
            project = self._projects.get(project_id)
            if project is None:
                raise BackendError("NOT_FOUND", "Workspace project not found.")
            active = self._active_run_state_locked()
            if active is not None and active["project_id"] == project_id:
                raise BackendError("ACTION_BUSY", "Cannot unbind a workspace while a run is active on it.")
            removed = self._projects.pop(project_id)
            for rid in [rid for rid, stg in self._staging.items() if stg["project_id"] == project_id]:
                self._staging.pop(rid, None)
                staging_root = self._staging_root()
                if staging_root is not None:
                    _safe_rmtree(staging_root / rid)
            self._save_projects_locked()
            remaining = [self._project_view(p, scope=scope) for p in self._projects.values()]

        self._cleanup_shadow(removed)
        return {"removed": True, "projects": remaining}

    def _scan_project(self, project: dict[str, Any]) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
        host_path = validate_host_dir(project["host_path"], state_dir=self._state_dir)
        shadow_path = Path(project["shadow_path"])
        preserve_git = project["isolation_mode"] == "git_worktree"
        candidates, ignored_count, ignored_summary = self._refresh_shadow_files(
            host_path, shadow_path, project["ignore_patterns"], preserve_git=preserve_git,
        )
        strict_ascii = bool(project["strict_ascii"])
        runtime_patterns = self._runtime_denylist()
        violations: list[dict[str, Any]] = []
        total_bytes = 0

        # Scan project slug too (passed as guest workspace subdirectory name in Claude's cwd)
        slug_hits = _scan_path_violations(
            project["slug"],
            strict_ascii=strict_ascii,
            runtime_patterns=runtime_patterns,
            subject="Project slug",
            display_path=f"<slug>:{project['slug']}",
        )
        violations.extend(slug_hits[:MAX_VIOLATIONS_TOTAL])

        for rel_path, info in candidates.items():
            total_bytes += info["size"]
            if len(violations) >= MAX_VIOLATIONS_TOTAL:
                continue
            path_hits = _scan_path_violations(
                rel_path, strict_ascii=strict_ascii, runtime_patterns=runtime_patterns,
            )
            violations.extend(path_hits[: max(0, MAX_VIOLATIONS_TOTAL - len(violations))])
            if len(violations) >= MAX_VIOLATIONS_TOTAL:
                continue
            text = info["bytes"].decode("utf-8", errors="replace")
            content_hits = _scan_text_violations(
                rel_path, text, strict_ascii=strict_ascii, runtime_patterns=runtime_patterns,
            )
            violations.extend(content_hits[: max(0, MAX_VIOLATIONS_TOTAL - len(violations))])

        passed = not any(v["severity"] == "block" for v in violations)
        report = {
            "project_id": project["id"],
            "scanned_files": len(candidates) + ignored_count,
            "synced_candidates": len(candidates),
            "ignored_files": ignored_count,
            "total_bytes": total_bytes,
            "passed": passed,
            "strict_ascii": strict_ascii,
            "violations": violations,
            "ignored_summary": ignored_summary,
        }
        return report, candidates

    def scan_project(self, project_id: str) -> dict[str, Any]:
        with self._lock:
            project = self._projects.get(project_id)
            if project is None:
                raise BackendError("NOT_FOUND", "Workspace project not found.")
            project_copy = deepcopy(project)
        report, _ = self._scan_project(project_copy)
        return report

    def start_run(
        self,
        project_id: str,
        prompt: str,
        *,
        model: str = "opus",
        effort: str = "auto",
        allow_bash: bool = False,
        resume_mode: str = "auto",
        max_turns: int = 15,
        timeout_sec: int = 0,
    ) -> dict[str, Any]:
        if not isinstance(prompt, str) or not prompt.strip():
            raise BackendError("INVALID_PAYLOAD", "Prompt must be a non-empty string.")
        if len(prompt.encode("utf-8")) > MAX_PROMPT_BYTES:
            raise BackendError("PAYLOAD_TOO_LARGE", "Prompt exceeds 256 KiB limit.")
        if model not in VALID_MODELS:
            raise BackendError("INVALID_PAYLOAD", f"model must be one of {sorted(VALID_MODELS)}.")
        if effort not in EFFORT_LEVELS:
            raise BackendError("INVALID_PAYLOAD", f"effort must be one of {EFFORT_LEVELS}.")
        if resume_mode not in VALID_RESUME_MODES:
            raise BackendError("INVALID_PAYLOAD", f"resume_mode must be one of {sorted(VALID_RESUME_MODES)}.")
        if type(allow_bash) is not bool:
            raise BackendError("INVALID_PAYLOAD", "allow_bash must be a boolean.")
        if type(max_turns) is not int or not (1 <= max_turns <= MAX_TURNS_LIMIT):
            raise BackendError("INVALID_PAYLOAD", f"max_turns must be an integer between 1 and {MAX_TURNS_LIMIT}.")
        if type(timeout_sec) is not int or (timeout_sec != 0 and not (MIN_TIMEOUT_SEC <= timeout_sec <= MAX_TIMEOUT_SEC)):
            raise BackendError(
                "INVALID_PAYLOAD",
                f"timeout_sec must be 0 (unlimited) or an integer between {MIN_TIMEOUT_SEC} and {MAX_TIMEOUT_SEC}.",
            )

        profile_scope = self._current_profile_scope()
        with self._lock:
            project = self._projects.get(project_id)
            if project is None:
                raise BackendError("NOT_FOUND", "Workspace project not found.")
            if self._active_run_state_locked() is not None:
                raise BackendError("ACTION_BUSY", "Another workspace run is already active.")
            project_copy = self._project_view(project, scope=profile_scope)

        # 1. Prompt airlock validation
        runtime_patterns = self._runtime_denylist()
        prompt_hits = _scan_text_violations(
            "prompt",
            prompt,
            strict_ascii=bool(project_copy["strict_ascii"]),
            runtime_patterns=runtime_patterns,
        )
        prompt_blocks = [v for v in prompt_hits if v["severity"] == "block"]
        if prompt_blocks:
            rules = ", ".join(sorted({v["rule"] for v in prompt_blocks}))
            raise BackendError(
                "WORKSPACE_GATE_BLOCKED",
                f"Prompt blocked by airlock ({len(prompt_blocks)} violation(s): {rules}).",
            )

        # 2. Pre-sync file airlock scan
        scan_report, base_manifest = self._scan_project(project_copy)
        file_blocks = [v for v in scan_report["violations"] if v["severity"] == "block"]
        if file_blocks:
            raise BackendError(
                "WORKSPACE_GATE_BLOCKED",
                f"Pre-sync airlock blocked {len(file_blocks)} violation(s). Run workspace_scan to inspect details.",
            )

        # Determine resume_session_id
        resume_session_id = ""
        if resume_mode == "auto" and project_copy.get("last_session_id"):
            if airlock_gate.UUID_RE.fullmatch(project_copy["last_session_id"]):
                resume_session_id = project_copy["last_session_id"]

        run_id = f"run_{uuid4().hex[:12]}"
        run_state = {
            "run_id": run_id,
            "project_id": project_id,
            "status": "syncing",
            "started_at": iso_utc(),
            "finished_at": None,
            "model": model,
            "effort": effort,
            "session_id": resume_session_id,
            "synced_count": 0,
            "error": "",
            "pending_diff_count": 0,
        }
        record = _RunRecord(run_state, profile_scope=profile_scope)
        prompt_warns = [v for v in prompt_hits if v["severity"] == "warn"]
        if prompt_warns:
            record.append_event(
                "status",
                "Relaxed ASCII Mode",
                f"Proceeding with {len(prompt_warns)} non-ASCII warning(s) in prompt.",
            )

        with self._lock:
            if project_id not in self._projects:
                raise BackendError("NOT_FOUND", "Workspace project no longer exists.")
            if self._active_run_state_locked() is not None:
                raise BackendError("ACTION_BUSY", "Another workspace run is already active.")
            self._runs[run_id] = record
            self._run_order.append(run_id)
            while len(self._run_order) > RUN_HISTORY_MAX:
                oldest = self._run_order.popleft()
                if oldest != self._active_run_id and oldest not in self._staging:
                    self._runs.pop(oldest, None)
            self._active_run_id = run_id

        worker = Thread(
            target=self._run_worker,
            name=f"workspace-run-{run_id}",
            args=(
                record,
                project_copy,
                base_manifest,
                prompt,
                model,
                effort,
                allow_bash,
                resume_session_id,
                max_turns,
                timeout_sec,
            ),
            daemon=True,
        )
        record.thread = worker
        worker.start()

        with self._lock:
            return {"run": deepcopy(record.state)}

    def _open_live_transport(self):
        loopback = _parse_loopback_env()
        if loopback is not None:
            host, port = loopback
            return LoopbackFramingClient(host, port, connect_timeout=5.0)
        vm_id = (self._vm_id_provider() or "").strip()
        return HvSockFramingClient(self._native_dir, vm_id, _service_guid(), connect_timeout=5.0)

    def _run_worker(
        self,
        record: _RunRecord,
        project: dict[str, Any],
        base_manifest: dict[str, dict[str, Any]],
        prompt: str,
        model: str,
        effort: str,
        allow_bash: bool,
        resume_session_id: str,
        max_turns: int,
        timeout_sec: int,
    ) -> None:
        if self._mock:
            self._run_mock_worker(
                record, project, base_manifest, prompt, model, effort, allow_bash, resume_session_id,
            )
            return
        self._run_live_worker(
            record, project, base_manifest, prompt, model, effort, allow_bash, resume_session_id, max_turns, timeout_sec,
        )

    def _finish_run(
        self,
        record: _RunRecord,
        *,
        status: str,
        error: str = "",
        session_id: str = "",
        staged_files: dict[str, dict[str, Any]] | None = None,
        staged_blobs: dict[str, bytes] | None = None,
        summary_text: str = "",
    ) -> None:
        run_id = record.state["run_id"]
        project_id = record.state["project_id"]
        with self._lock:
            if session_id and airlock_gate.UUID_RE.fullmatch(session_id):
                record.state["session_id"] = session_id
                if project_id in self._projects:
                    sessions = self._projects[project_id].setdefault("_session_ids_by_scope", {})
                    sessions[record.profile_scope] = session_id

            pending_count = 0
            if staged_files:
                self._staging[run_id] = {
                    "project_id": project_id,
                    "run_id": run_id,
                    "created_at": iso_utc(),
                    "files": staged_files,
                    "blobs": staged_blobs or {},
                }
                pending_count = len(staged_files)
                with suppress(Exception):
                    self._save_staging_locked(run_id)

            record.state["status"] = status
            record.state["finished_at"] = iso_utc()
            record.state["error"] = error
            record.state["pending_diff_count"] = pending_count
            self._recompute_pending_counts_locked()
            with suppress(Exception):
                self._save_projects_locked()

            done_text = summary_text or (
                f"Run {status}" + (f": {error}" if error else f" ({pending_count} pending file change(s)).")
            )
            record.append_event(
                "done",
                "Completed" if status == "completed" else status.capitalize(),
                done_text,
                meta={"status": status, "pending_diff_count": pending_count, "session_id": record.state["session_id"]},
            )
            if self._active_run_id == run_id:
                self._active_run_id = None

    def _fetch_omitted_changed(
        self,
        transport: Any,
        slug: str,
        changed: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Hydrate any run_done changed entries whose content was omitted for frame budget via file_get."""
        hydrated: list[dict[str, Any]] = []
        for item in changed:
            if not isinstance(item, dict):
                continue
            if item.get("too_large"):
                continue
            if item.get("op") in ("added", "modified") and item.get("content_omitted") and not item.get("content_b64"):
                raw_path = item.get("path")
                try:
                    norm = validate_workspace_rel_path(raw_path)
                except BackendError:
                    continue
                expected_sha = item.get("sha256")
                if not isinstance(expected_sha, str) or not expected_sha:
                    raise BackendError("WORKSPACE_SYNC_FAILED", f"Missing expected SHA-256 for omitted file {norm!r}.")

                req_id = uuid4().hex
                transport.send_frame({
                    "type": "file_get",
                    "id": req_id,
                    "slug": slug,
                    "path": norm,
                })
                deadline = monotonic() + 30.0
                resp = None
                while True:
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        raise BackendError("WORKSPACE_SYNC_FAILED", f"Timed out fetching omitted file {norm!r}.")
                    frame = transport.read_frame(timeout=min(1.0, remaining))
                    if frame is None:
                        continue
                    if frame.get("id") == req_id:
                        resp = frame
                        break
                    # Ignore late asynchronous stream/cancel frames from the finished run
                    if frame.get("type") in ("cancel_ack", "run_event"):
                        continue
                    raise BackendError(
                        "WORKSPACE_SYNC_FAILED",
                        f"Unexpected wire frame {frame.get('type')!r} while awaiting file_data for {norm!r}.",
                    )

                if (
                    not isinstance(resp, dict)
                    or resp.get("type") != "file_data"
                    or not resp.get("ok")
                    or not isinstance(resp.get("content_b64"), str)
                ):
                    err = resp.get("error") if isinstance(resp, dict) else "Invalid file_data response"
                    raise BackendError("WORKSPACE_SYNC_FAILED", f"Failed to fetch omitted file {norm!r}: {err}")

                resp_sha = resp.get("sha256")
                if isinstance(resp_sha, str) and resp_sha and resp_sha.lower() != expected_sha.lower():
                    raise BackendError("WORKSPACE_SYNC_FAILED", f"SHA-256 mismatch in file_data header for {norm!r}.")
                try:
                    decoded = base64.b64decode(resp["content_b64"].encode("ascii"), validate=True)
                except (ValueError, UnicodeEncodeError):
                    raise BackendError("WORKSPACE_SYNC_FAILED", f"Invalid base64 payload in file_data for {norm!r}.") from None
                if _sha256_bytes(decoded).lower() != expected_sha.lower():
                    raise BackendError("WORKSPACE_SYNC_FAILED", f"SHA-256 mismatch on file_data bytes for {norm!r}.")

                merged = dict(item)
                merged["content_b64"] = resp["content_b64"]
                merged["sha256"] = expected_sha
                hydrated.append(merged)
                continue
            hydrated.append(item)
        return hydrated

    def _stage_changed_items(
        self,
        changed: list[dict[str, Any]],
        base_manifest: dict[str, dict[str, Any]],
    ) -> tuple[dict[str, dict[str, Any]], dict[str, bytes]]:
        staged_files: dict[str, dict[str, Any]] = {}
        staged_blobs: dict[str, bytes] = {}
        total_staged = 0

        for item in changed:
            if not isinstance(item, dict):
                continue
            raw_path = item.get("path")
            op = item.get("op")
            if op not in ("added", "modified", "deleted"):
                continue
            try:
                norm = validate_workspace_rel_path(raw_path)
            except BackendError:
                continue

            base_info = base_manifest.get(norm)
            base_bytes = base_info["bytes"] if base_info is not None else b""
            base_sha = base_info["sha256"] if base_info is not None else ""

            if op == "deleted":
                new_bytes = b""
                new_sha = ""
            else:
                b64 = item.get("content_b64")
                if not isinstance(b64, str):
                    continue
                try:
                    new_bytes = base64.b64decode(b64.encode("ascii"), validate=True)
                except (ValueError, UnicodeEncodeError):
                    continue
                if len(new_bytes) > MAX_FILE_BYTES or total_staged + len(new_bytes) > MAX_STAGED_TOTAL_BYTES:
                    continue
                new_sha = _sha256_bytes(new_bytes)
                claimed_sha = item.get("sha256")
                if isinstance(claimed_sha, str) and claimed_sha and claimed_sha.lower() != new_sha.lower():
                    continue
                if base_info is not None and new_sha == base_sha:
                    continue
                total_staged += len(new_bytes)
                staged_blobs[norm] = new_bytes

            actual_op = op
            if op == "modified" and base_info is None:
                actual_op = "added"
            elif op == "added" and base_info is not None:
                actual_op = "modified"

            diff_text, stats = _make_unified_diff(norm, base_bytes, new_bytes, actual_op)
            staged_files[norm] = {
                "path": norm,
                "op": actual_op,
                "base_sha256": base_sha,
                "new_sha256": new_sha,
                "stats": stats,
                "unified_diff": diff_text,
                "applied": False,
                "discarded": False,
            }

        return staged_files, staged_blobs

    def _run_live_worker(
        self,
        record: _RunRecord,
        project: dict[str, Any],
        base_manifest: dict[str, dict[str, Any]],
        prompt: str,
        model: str,
        effort: str,
        allow_bash: bool,
        resume_session_id: str,
        max_turns: int,
        timeout_sec: int,
    ) -> None:
        run_id = record.state["run_id"]
        slug = project["slug"]
        transport = None
        try:
            with self._lock:
                record.append_event("status", "Connecting", "Opening workspace channel to guest agent...")
            transport = self._open_live_transport()
            with self._lock:
                record.transport = transport

            if record.cancel_event.is_set():
                self._finish_run(record, status="cancelled", summary_text="Cancelled before sync.")
                return

            # Step 1: Incremental SHA-256 sync_manifest
            manifest_payload = {
                rel: {"sha256": info["sha256"], "size": info["size"]}
                for rel, info in base_manifest.items()
            }
            transport.send_frame({
                "type": "sync_manifest",
                "id": uuid4().hex,
                "slug": slug,
                "files": manifest_payload,
            })
            plan = transport.read_frame(timeout=30.0)
            if not isinstance(plan, dict) or plan.get("type") != "sync_plan" or plan.get("ok") is False:
                err = plan.get("error") if isinstance(plan, dict) else "Invalid sync_plan response"
                raise BackendError("WORKSPACE_SYNC_FAILED", f"Guest agent rejected sync_manifest: {err}")

            need = [p for p in (plan.get("need") or []) if isinstance(p, str)]
            extra = [p for p in (plan.get("extra") or []) if isinstance(p, str)]
            rejected = [p for p in (plan.get("rejected") or []) if isinstance(p, str)]
            if rejected:
                raise BackendError(
                    "WORKSPACE_SYNC_FAILED",
                    f"Guest agent rejected {len(rejected)} manifest path(s) as unsafe or forbidden.",
                )
            with self._lock:
                record.append_event(
                    "sync",
                    "Incremental Sync Plan",
                    f"Uploading {len(need)} changed file(s), deleting {len(extra)} stale file(s) ({len(base_manifest)} total).",
                    meta={"need": len(need), "extra": len(extra), "total": len(base_manifest), "rejected": 0},
                )

            # Step 2: Upload only needed files
            synced = 0
            for rel_path in need:
                if record.cancel_event.is_set():
                    self._finish_run(record, status="cancelled", summary_text="Cancelled during sync.")
                    return
                info = base_manifest.get(rel_path)
                if info is None:
                    raise BackendError("WORKSPACE_SYNC_FAILED", f"Guest requested unknown file: {rel_path!r}.")
                transport.send_frame({
                    "type": "sync_put",
                    "id": uuid4().hex,
                    "slug": slug,
                    "path": rel_path,
                    "content_b64": base64.b64encode(info["bytes"]).decode("ascii"),
                    "sha256": info["sha256"],
                })
                ack = transport.read_frame(timeout=30.0)
                if not isinstance(ack, dict) or ack.get("type") != "sync_ack" or not ack.get("ok"):
                    err = ack.get("error") if isinstance(ack, dict) else "No acknowledgment"
                    raise BackendError("WORKSPACE_SYNC_FAILED", f"Failed to sync {rel_path}: {err}")
                synced += 1
                with self._lock:
                    record.state["synced_count"] = synced

            # Step 3: Delete extra stale files on guest
            safe_extra: list[str] = []
            for p in extra:
                with suppress(BackendError):
                    safe_extra.append(validate_workspace_rel_path(p))
            if safe_extra:
                if record.cancel_event.is_set():
                    self._finish_run(record, status="cancelled", summary_text="Cancelled during sync cleanup.")
                    return
                transport.send_frame({
                    "type": "sync_delete",
                    "id": uuid4().hex,
                    "slug": slug,
                    "paths": safe_extra,
                })
                ack = transport.read_frame(timeout=30.0)
                if not isinstance(ack, dict) or ack.get("type") != "sync_ack" or not ack.get("ok"):
                    err = ack.get("error") if isinstance(ack, dict) else "No acknowledgment"
                    raise BackendError("WORKSPACE_SYNC_FAILED", f"Failed to delete stale guest files: {err}")

            with self._lock:
                if project["id"] in self._projects:
                    self._projects[project["id"]]["last_synced_at"] = iso_utc()
                    with suppress(Exception):
                        self._save_projects_locked()
                record.state["status"] = "running"
                record.append_event(
                    "status",
                    "Running Claude Code",
                    f"Sync complete ({synced} uploaded). Executing model={model}, effort={effort}.",
                )

            if record.cancel_event.is_set():
                self._finish_run(record, status="cancelled", summary_text="Cancelled before execution.")
                return

            # Step 4: Send run_start and stream frames until run_done
            transport.send_frame({
                "type": "run_start",
                "id": uuid4().hex,
                "run_id": run_id,
                "slug": slug,
                "prompt": prompt,
                "model": model,
                "effort": effort,
                "allow_bash": allow_bash,
                "resume_session_id": resume_session_id,
                "max_turns": max_turns,
                "timeout_sec": timeout_sec,
            })

            deadline = (monotonic() + timeout_sec + 30.0) if timeout_sec > 0 else None
            cancel_sent = False
            while True:
                if record.cancel_event.is_set() and not cancel_sent:
                    cancel_sent = True
                    with suppress(Exception):
                        transport.send_frame({"type": "run_cancel", "id": uuid4().hex, "run_id": run_id})

                if deadline is not None:
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        with suppress(Exception):
                            transport.send_frame({"type": "run_cancel", "id": uuid4().hex, "run_id": run_id})
                        self._finish_run(record, status="failed", error="Workspace run exceeded hard wall-clock timeout.")
                        return
                    read_timeout = min(0.5, remaining)
                else:
                    read_timeout = 0.5

                frame = transport.read_frame(timeout=read_timeout)
                if frame is None:
                    continue

                ftype = frame.get("type")
                if ftype == "run_event":
                    kind = str(frame.get("kind") or "text")
                    title = str(frame.get("title") or kind)
                    text = str(frame.get("text") or "")
                    meta = frame.get("meta") if isinstance(frame.get("meta"), dict) else None
                    ts = frame.get("ts") if isinstance(frame.get("ts"), str) else None
                    with self._lock:
                        if meta and isinstance(meta.get("session_id"), str) and airlock_gate.UUID_RE.fullmatch(meta["session_id"]):
                            record.state["session_id"] = meta["session_id"]
                        record.append_event(kind, title, text, meta=meta, ts=ts)
                elif ftype == "cancel_ack":
                    with self._lock:
                        record.append_event("status", "Cancellation Acknowledged", "Guest agent terminating task...")
                elif ftype == "run_done":
                    done_status = str(frame.get("status") or "error")
                    err_msg = str(frame.get("error") or "")
                    sess_id = str(frame.get("session_id") or "")
                    changed = frame.get("changed") if isinstance(frame.get("changed"), list) else []

                    if done_status == "ok":
                        final_status = "completed"
                    elif done_status == "cancelled" or record.cancel_event.is_set():
                        final_status = "cancelled"
                    elif done_status == "timeout":
                        final_status = "failed"
                        err_msg = err_msg or "Guest Claude execution timed out."
                    else:
                        final_status = "failed"
                        err_msg = err_msg or f"Guest Claude exited with status {done_status} (code {frame.get('exit_code')})."

                    staged_files, staged_blobs = ({}, {})
                    if changed and final_status != "cancelled":
                        hydrated = self._fetch_omitted_changed(transport, slug, changed)
                        staged_files, staged_blobs = self._stage_changed_items(hydrated, base_manifest)

                    self._finish_run(
                        record,
                        status=final_status,
                        error=err_msg,
                        session_id=sess_id,
                        staged_files=staged_files,
                        staged_blobs=staged_blobs,
                    )
                    return
                elif ftype == "error":
                    raise BackendError("COMMAND_FAILED", str(frame.get("error") or "Guest agent reported an error."))
        except BackendError as exc:
            if record.cancel_event.is_set():
                self._finish_run(record, status="cancelled", summary_text="Workspace run cancelled.")
            else:
                self._finish_run(record, status="failed", error=exc.message)
        except Exception as exc:
            if record.cancel_event.is_set():
                self._finish_run(record, status="cancelled", summary_text="Workspace run cancelled.")
            else:
                self._finish_run(record, status="failed", error=f"Unexpected workspace error: {exc}")
        finally:
            with self._lock:
                record.transport = None
            if transport is not None:
                transport.close()

    def _run_mock_worker(
        self,
        record: _RunRecord,
        project: dict[str, Any],
        base_manifest: dict[str, dict[str, Any]],
        prompt: str,
        model: str,
        effort: str,
        allow_bash: bool,
        resume_session_id: str,
    ) -> None:
        delay = self._mock_step_delay

        def pause(factor: float = 1.0) -> bool:
            if delay <= 0:
                return record.cancel_event.is_set()
            return record.cancel_event.wait(delay * factor)

        try:
            with self._lock:
                record.append_event("status", "Mock AF_HYPERV Channel", "Connected to simulated guest workspace agent.")
            if pause(0.5):
                self._finish_run(record, status="cancelled", summary_text="Mock run cancelled during connect.")
                return

            total = len(base_manifest)
            with self._lock:
                record.state["synced_count"] = total
                if project["id"] in self._projects:
                    self._projects[project["id"]]["last_synced_at"] = iso_utc()
                record.append_event(
                    "sync",
                    "Incremental Sync",
                    f"Synced {total} filtered file(s) to isolated guest shadow ({project['slug']}).",
                    meta={"need": total, "extra": 0, "total": total},
                )
            if pause():
                self._finish_run(record, status="cancelled", summary_text="Mock run cancelled during sync.")
                return

            session_id = resume_session_id or str(uuid4())
            with self._lock:
                record.state["status"] = "running"
                record.state["session_id"] = session_id
                record.append_event(
                    "status",
                    "Running Claude Code (Mock)",
                    f"Model: {model} | Effort: {effort} | Bash: {'enabled' if allow_bash else 'disabled'}",
                    meta={"session_id": session_id},
                )
            if pause():
                self._finish_run(record, status="cancelled", summary_text="Mock run cancelled before reading.")
                return

            sorted_paths = sorted(base_manifest.keys())
            target_file = next(
                (p for p in sorted_paths if Path(p).suffix.lower() in {".py", ".ts", ".tsx", ".js", ".md", ".txt", ".json"}),
                sorted_paths[0] if sorted_paths else None,
            )

            if target_file:
                preview_lines = base_manifest[target_file]["bytes"].decode("utf-8", errors="replace").splitlines()[:6]
                with self._lock:
                    record.append_event("tool_use", "Read", f"Reading {target_file}", meta={"tool": "Read", "path": target_file})
                if pause():
                    self._finish_run(record, status="cancelled", summary_text="Mock run cancelled.")
                    return
                with self._lock:
                    record.append_event(
                        "tool_result",
                        "Read Result",
                        "\n".join(preview_lines) or "(empty file)",
                        meta={"tool": "Read", "path": target_file},
                    )
            if pause():
                self._finish_run(record, status="cancelled", summary_text="Mock run cancelled.")
                return

            # Build realistic staged proposal without modifying host_path
            changed_items: list[dict[str, Any]] = []
            short_prompt = " ".join(prompt.strip().split())[:72]
            if target_file:
                old_text = base_manifest[target_file]["bytes"].decode("utf-8", errors="replace")
                ext = Path(target_file).suffix.lower()
                if ext == ".py":
                    note = f"\n# ClaudeVM review note: {short_prompt}\n"
                elif ext in {".ts", ".tsx", ".js", ".cs"}:
                    note = f"\n// ClaudeVM review note: {short_prompt}\n"
                elif ext == ".json":
                    note = ""
                else:
                    note = f"\n\n<!-- ClaudeVM review note: {short_prompt} -->\n"

                if note:
                    new_bytes = (old_text.rstrip("\n") + note).encode("utf-8")
                    changed_items.append({
                        "path": target_file,
                        "op": "modified",
                        "sha256": _sha256_bytes(new_bytes),
                        "size": len(new_bytes),
                        "content_b64": base64.b64encode(new_bytes).decode("ascii"),
                    })
                    with self._lock:
                        record.append_event("tool_use", "Edit", f"Staging proposed edit to {target_file}", meta={"tool": "Edit", "path": target_file})
            if not changed_items:
                new_path = "CLAUDEVM_MOCK_PATCH.md"
                content = f"# ClaudeVM Workspace Summary\n\nPrompt: {short_prompt}\nModel: {model}\n"
                new_bytes = content.encode("utf-8")
                changed_items.append({
                    "path": new_path,
                    "op": "added" if new_path not in base_manifest else "modified",
                    "sha256": _sha256_bytes(new_bytes),
                    "size": len(new_bytes),
                    "content_b64": base64.b64encode(new_bytes).decode("ascii"),
                })
                with self._lock:
                    record.append_event("tool_use", "Write", f"Staging {new_path}", meta={"tool": "Write", "path": new_path})

            if pause():
                self._finish_run(record, status="cancelled", summary_text="Mock run cancelled before completion.")
                return

            summary_chunks = (
                f"Completed simulated analysis for '{short_prompt}'. ",
                f"Staged {len(changed_items)} file change(s) ",
                "for review before applying to host.",
            )
            for idx, chunk in enumerate(summary_chunks):
                with self._lock:
                    record.append_event("text_delta", "Assistant", chunk, meta={"index": idx})
                if pause(0.35):
                    self._finish_run(record, status="cancelled", summary_text="Mock run cancelled during streaming.")
                    return

            with self._lock:
                record.append_event(
                    "text",
                    "Assistant",
                    "".join(summary_chunks),
                    meta={"from_final": True},
                )

            staged_files, staged_blobs = self._stage_changed_items(changed_items, base_manifest)
            self._finish_run(
                record,
                status="completed",
                session_id=session_id,
                staged_files=staged_files,
                staged_blobs=staged_blobs,
            )
        except Exception as exc:
            self._finish_run(record, status="failed", error=f"Mock runner failed: {exc}")

    def poll_run(self, run_id: str, *, after_seq: int = 0) -> dict[str, Any]:
        if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
            raise BackendError("INVALID_PAYLOAD", "Invalid run_id.")
        if type(after_seq) is not int or after_seq < 0:
            raise BackendError("INVALID_PAYLOAD", "after_seq must be a non-negative integer.")
        with self._lock:
            rec = self._runs.get(run_id)
            if rec is None:
                raise BackendError("NOT_FOUND", "Workspace run not found.")
            events = [deepcopy(ev) for ev in rec.events if ev["seq"] > after_seq]
            return {"run": deepcopy(rec.state), "events": events}

    def cancel_run(self, run_id: str) -> dict[str, Any]:
        if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
            raise BackendError("INVALID_PAYLOAD", "Invalid run_id.")
        with self._lock:
            rec = self._runs.get(run_id)
            if rec is None:
                raise BackendError("NOT_FOUND", "Workspace run not found.")
            if rec.state["status"] not in ("syncing", "running"):
                return {"run": deepcopy(rec.state)}
            rec.cancel_event.set()
            transport = rec.transport
            state_snapshot = deepcopy(rec.state)

        if transport is not None:
            with suppress(Exception):
                transport.send_frame({"type": "run_cancel", "id": uuid4().hex, "run_id": run_id})
        if self._mock and rec.thread is not None:
            rec.thread.join(timeout=1.0)
            with self._lock:
                state_snapshot = deepcopy(rec.state)
        return {"run": state_snapshot}

    def _resolve_staging_locked(self, project_id: str, run_id: str | None) -> tuple[dict[str, Any], dict[str, Any] | None]:
        project = self._projects.get(project_id)
        if project is None:
            raise BackendError("NOT_FOUND", "Workspace project not found.")
        if run_id is not None and run_id != "":
            if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
                raise BackendError("INVALID_PAYLOAD", "Invalid run_id.")
            rec = self._staging.get(run_id)
            if rec is not None and rec["project_id"] != project_id:
                raise BackendError("NOT_FOUND", "The specified run does not belong to this workspace project.")
            if rec is None and run_id not in self._runs:
                raise BackendError("NOT_FOUND", "Workspace run not found.")
            return project, rec
        return project, self._latest_staging_for_project_locked(project_id)

    @staticmethod
    def _detect_conflict(host_root: Path, rel_path: str, meta: dict[str, Any]) -> tuple[bool, str]:
        target = host_root / Path(*rel_path.split("/"))
        try:
            reject_reparse_chain(target.absolute(), stop_at=host_root.absolute())
        except (OSError, ValueError):
            return True, "Host destination contains a symlink or reparse point."

        current_sha = ""
        exists = False
        try:
            info = target.lstat()
            if not stat.S_ISREG(info.st_mode):
                return True, "Host destination is not a regular file."
            exists = True
            current_sha = _sha256_bytes(target.read_bytes())
        except FileNotFoundError:
            exists = False
        except OSError:
            return True, "Host file could not be read for conflict verification."

        op = meta["op"]
        base_sha = meta.get("base_sha256") or ""
        new_sha = meta.get("new_sha256") or ""

        if op == "added":
            if exists and current_sha != new_sha:
                return True, "File was created on host after the run started."
            return False, ""
        if op == "modified":
            if not exists:
                return True, "File was deleted on host after the run started."
            if current_sha != base_sha:
                return True, "File was modified on host after the run started."
            return False, ""
        if op == "deleted":
            if exists and base_sha and current_sha != base_sha:
                return True, "File was modified on host after the run started."
            return False, ""
        return False, ""

    def get_diff(self, project_id: str, *, run_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            project, staging = self._resolve_staging_locked(project_id, run_id)
            host_root = Path(project["host_path"])
            if staging is None:
                return {"project_id": project_id, "run_id": run_id or "", "files": []}
            resolved_run_id = staging["run_id"]
            items = [
                deepcopy(meta) for meta in staging["files"].values()
                if not meta.get("applied") and not meta.get("discarded")
            ]

        files_out: list[dict[str, Any]] = []
        for meta in sorted(items, key=lambda m: m["path"]):
            conflict, reason = self._detect_conflict(host_root, meta["path"], meta)
            files_out.append({
                "path": meta["path"],
                "op": meta["op"],
                "conflict": conflict,
                "conflict_reason": reason,
                "stats": deepcopy(meta["stats"]),
                "unified_diff": meta["unified_diff"],
                "base_sha256": meta["base_sha256"],
                "new_sha256": meta["new_sha256"],
            })

        return {
            "project_id": project_id,
            "run_id": resolved_run_id,
            "files": files_out,
        }

    def apply_changes(
        self,
        project_id: str,
        paths: list[str],
        *,
        run_id: str | None = None,
        force_conflicts: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
            raise BackendError("INVALID_PAYLOAD", "paths must be a list of relative path strings.")
        if type(force_conflicts) is not bool:
            raise BackendError("INVALID_PAYLOAD", "force_conflicts must be a boolean.")

        # Validate every requested path strictly upfront
        normalized_paths = [validate_workspace_rel_path(p) for p in paths]

        with self._lock:
            project, staging = self._resolve_staging_locked(project_id, run_id)
            active = self._active_run_state_locked()
            if active is not None and active["project_id"] == project_id:
                raise BackendError("ACTION_BUSY", "Cannot apply changes while a run is active on this project.")
            if not normalized_paths:
                rem = 0 if staging is None else sum(
                    1 for m in staging["files"].values() if not m.get("applied") and not m.get("discarded")
                )
                return {"applied": [], "skipped": [], "conflicts": [], "remaining_count": rem}
            if staging is None:
                raise BackendError("NOT_FOUND", "No pending staged changes found for this workspace project.")

            host_root = validate_host_dir(project["host_path"], state_dir=self._state_dir)
            shadow_root = Path(project["shadow_path"])
            applied: list[str] = []
            skipped: list[str] = []
            conflicts: list[str] = []

            for norm in dict.fromkeys(normalized_paths):
                meta = staging["files"].get(norm)
                if meta is None or meta.get("applied") or meta.get("discarded"):
                    skipped.append(norm)
                    continue

                conflict, _ = self._detect_conflict(host_root, norm, meta)
                if conflict and not force_conflicts:
                    conflicts.append(norm)
                    continue

                host_target = host_root / Path(*norm.split("/"))
                try:
                    resolved_host = host_root.resolve()
                    resolved_parent = host_target.parent.resolve()
                    resolved_parent.relative_to(resolved_host)
                    reject_reparse_chain(host_target.absolute(), stop_at=host_root.absolute())
                    canonical_candidate = (resolved_parent / host_target.name).relative_to(resolved_host).as_posix()
                    validate_workspace_rel_path(canonical_candidate)
                    if host_target.exists():
                        canonical_existing = host_target.resolve().relative_to(resolved_host).as_posix()
                        validate_workspace_rel_path(canonical_existing)
                except BackendError:
                    raise
                except (OSError, ValueError):
                    raise BackendError("INVALID_PAYLOAD", f"Target path escapes host workspace or uses reparse points: {norm}") from None

                op = meta["op"]
                if op == "deleted":
                    try:
                        info = host_target.lstat()
                        if stat.S_ISREG(info.st_mode):
                            host_target.unlink(missing_ok=True)
                    except FileNotFoundError:
                        pass
                    except OSError as exc:
                        raise BackendError("CONFIG_WRITE_FAILED", f"Failed to delete {norm}: {exc}") from None
                    shadow_target = shadow_root / Path(*norm.split("/"))
                    with suppress(OSError, ValueError):
                        reject_reparse_chain(shadow_target.absolute(), stop_at=shadow_root.absolute())
                        shadow_target.unlink(missing_ok=True)
                else:
                    blob = staging["blobs"].get(norm)
                    if blob is None:
                        skipped.append(norm)
                        continue
                    try:
                        _atomic_write_bytes(host_target, blob, stop_at=host_root)
                    except (OSError, ValueError) as exc:
                        raise BackendError("CONFIG_WRITE_FAILED", f"Failed to write {norm}: {exc}") from None
                    if shadow_root.is_dir():
                        shadow_target = shadow_root / Path(*norm.split("/"))
                        with suppress(OSError, ValueError):
                            _atomic_write_bytes(shadow_target, blob, stop_at=shadow_root)

                meta["applied"] = True
                staging["blobs"].pop(norm, None)
                applied.append(norm)

            remaining_count = sum(
                1 for m in staging["files"].values() if not m.get("applied") and not m.get("discarded")
            )
            resolved_run_id = staging["run_id"]
            if remaining_count == 0:
                self._staging.pop(resolved_run_id, None)
            self._save_staging_locked(resolved_run_id)
            if resolved_run_id in self._runs:
                self._runs[resolved_run_id].state["pending_diff_count"] = remaining_count
            self._recompute_pending_counts_locked()
            self._save_projects_locked()

            return {
                "applied": applied,
                "skipped": skipped,
                "conflicts": conflicts,
                "remaining_count": remaining_count,
            }

    def discard_changes(
        self,
        project_id: str,
        *,
        run_id: str | None = None,
        paths: list[str] | None = None,
    ) -> dict[str, Any]:
        normalized: list[str] | None = None
        if paths is not None:
            if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
                raise BackendError("INVALID_PAYLOAD", "paths must be a list of relative path strings.")
            normalized = [validate_workspace_rel_path(p) for p in paths]

        with self._lock:
            _project, staging = self._resolve_staging_locked(project_id, run_id)
            if staging is None:
                return {"discarded": [], "remaining_count": 0}

            discarded: list[str] = []
            targets = (
                list(staging["files"].keys())
                if normalized is None
                else list(dict.fromkeys(normalized))
            )
            for norm in targets:
                meta = staging["files"].get(norm)
                if meta is not None and not meta.get("applied") and not meta.get("discarded"):
                    meta["discarded"] = True
                    staging["blobs"].pop(norm, None)
                    discarded.append(norm)

            remaining_count = sum(
                1 for m in staging["files"].values() if not m.get("applied") and not m.get("discarded")
            )
            resolved_run_id = staging["run_id"]
            if remaining_count == 0:
                self._staging.pop(resolved_run_id, None)
            self._save_staging_locked(resolved_run_id)
            if resolved_run_id in self._runs:
                self._runs[resolved_run_id].state["pending_diff_count"] = remaining_count
            self._recompute_pending_counts_locked()
            self._save_projects_locked()

            return {
                "discarded": discarded,
                "remaining_count": remaining_count,
            }
