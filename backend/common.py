"""Shared response and file helpers."""

import json
import math
import os
import re
import stat
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import sleep


ROOT = Path(__file__).resolve().parent.parent
MAX_JSON_BYTES = 4 * 1024 * 1024
_DEVICE_NAME = re.compile(r"CON(?:IN\$|OUT\$)?|PRN|AUX|NUL|(?:COM|LPT)[0-9¹²³]", re.IGNORECASE)


class BackendError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def iso_utc(value: float | None = None) -> str:
    instant = datetime.now(UTC) if value is None else datetime.fromtimestamp(value, UTC)
    return instant.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_time(value) -> float | None:
    try:
        if isinstance(value, str):
            try:
                value = float(value)
            except ValueError:
                instant = datetime.fromisoformat(value)
                value = instant.replace(tzinfo=instant.tzinfo or UTC).timestamp()
        if type(value) in (int, float) and math.isfinite(value):
            datetime.fromtimestamp(value, UTC)
            return float(value)
    except (ValueError, OSError, OverflowError):
        pass
    return None


def timestamp_or_none(value) -> str | None:
    parsed = parse_time(value)
    return iso_utc(parsed) if parsed is not None else None


def is_device_name(name: str) -> bool:
    return _DEVICE_NAME.fullmatch(name.split(".", 1)[0].rstrip(" ")) is not None


def is_unsafe_path_str(value: str) -> bool:
    if any(ord(char) < 32 for char in value) or value.replace("/", "\\").startswith("\\\\"):
        return True
    drive = re.match(r"^[A-Za-z]:", value)
    if drive and value[2:3] not in ("/", "\\"):
        return True
    tail = value[2:] if drive else value
    return ":" in tail or any(is_device_name(part) for part in re.split(r"[/\\]", tail))


def scheduler_task_parts(name: str) -> tuple[str, str]:
    if not isinstance(name, str):
        raise ValueError("Expected a task name.")
    parts = name.removeprefix("\\").split("\\")
    if any(
        not part or part != part.strip() or part.endswith(".")
        or re.search(r'[\x00-\x1f\x7f/*?\[\]:"<>|]', part)
        for part in parts
    ):
        raise ValueError("Expected an exact task path.")
    return "\\".join(("", *parts[:-1], "")), parts[-1]


def is_reparse(path: Path) -> bool:
    try:
        return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())
    except OSError:
        return False


def reject_reparse_chain(path: Path, stop_at: Path | None = None, *, allow_unreadable: bool = False) -> None:
    if is_unsafe_path_str(str(path)):
        raise ValueError("Unsafe local path.")
    chain = []
    for component in (path, *path.parents):
        chain.append(component)
        if component == stop_at:
            break
    for component in reversed(chain):
        if is_reparse(component):
            raise ValueError("Reparse paths are forbidden.")
        try:
            info = component.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            if allow_unreadable:
                continue
            raise
        if stat.S_ISLNK(info.st_mode) or (getattr(info, "st_file_attributes", 0) or 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("Reparse paths are forbidden.")


def is_sharing_error(exc: OSError) -> bool:
    return getattr(exc, "winerror", None) in (5, 32)


def retry_sharing(operation, *values, **options):
    for attempt in range(5):
        try:
            return operation(*values, **options)
        except OSError as exc:
            if attempt == 4 or not is_sharing_error(exc):
                raise
            sleep(0.02 + attempt * 0.01)


def read_json(path: Path, max_bytes=MAX_JSON_BYTES):
    data = read_json_bytes(path, max_bytes)
    return json.loads(data.decode("utf-8-sig"))


def read_json_bytes(path: Path, max_bytes=MAX_JSON_BYTES) -> bytes:
    return retry_sharing(_read_json_bytes, path, max_bytes)


def _open_json_fd(path: Path) -> int:
    if os.name != "nt":
        return os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))

    import _winapi
    import msvcrt

    # The CRT maps sharing violations from os.open() to errno 13 and discards the WinError.
    share_read_write_delete = 0x7
    open_reparse_point_anonymous = 0x00300000
    handle = _winapi.CreateFile(
        str(path), _winapi.GENERIC_READ, share_read_write_delete, 0,
        _winapi.OPEN_EXISTING, open_reparse_point_anonymous, 0,
    )
    try:
        return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except OSError:
        _winapi.CloseHandle(handle)
        raise


def _read_json_bytes(path: Path, max_bytes: int) -> bytes:
    reject_reparse_chain(path.absolute())
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
        raise ValueError("Expected a bounded regular JSON file.")
    with os.fdopen(_open_json_fd(path), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if (not stat.S_ISREG(opened.st_mode) or opened.st_size > max_bytes
                or getattr(opened, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError("Expected a bounded regular JSON file.")
        reject_reparse_chain(path.absolute())
        data = stream.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError("JSON file exceeds the size limit.")
    return data


def _check_json_destination(path: Path) -> None:
    reject_reparse_chain(path.absolute())
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return
    if not stat.S_ISREG(mode):
        raise ValueError("Expected a regular JSON destination.")


def _replace_json(temp: Path, path: Path, before_replace=None) -> None:
    _check_json_destination(path)
    reject_reparse_chain(temp.absolute(), path.parent.absolute())
    if before_replace is not None:
        before_replace()
    os.replace(temp, path)


def atomic_json(path: Path, value, *, before_replace=None) -> None:
    retry_sharing(_check_json_destination, path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=".studio-", suffix=".tmp", delete=False
        ) as stream:
            temp = Path(stream.name)
            json.dump(value, stream, ensure_ascii=False, allow_nan=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        if before_replace is None:
            retry_sharing(_replace_json, temp, path)
        else:
            retry_sharing(_replace_json, temp, path, before_replace)
    finally:
        if temp is not None:
            try:
                reject_reparse_chain(temp.parent.absolute())
                temp.unlink(missing_ok=True)
            except (OSError, ValueError):
                pass


def as_dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def read_telemetry(path: Path | None, max_bytes=MAX_JSON_BYTES):
    if path is None:
        return None
    try:
        return read_json(path, max_bytes)
    except (OSError, ValueError, RecursionError):
        return None


def count(value) -> int:
    return max(0, value) if type(value) is int else 0
