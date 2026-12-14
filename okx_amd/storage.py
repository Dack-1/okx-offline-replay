"""Deterministic encoding and atomic local output."""

import hashlib
import json
import os
import tempfile
from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

HOUR = 3_600_000
DAY = 24 * HOUR
CONFIG = {'aggregation_hours': [4]}


def utc(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat().replace("+00:00", "Z")


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def timestamp(date):
    return int(datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()) * 1000


def ms(value):
    if isinstance(value, str) and value.isascii() and value.isdigit():
        value = int(value)
    if type(value) is not int or not 10**12 <= value < 10**13:
        raise ValueError("expected Unix UTC milliseconds")
    return value


def decimal(value):
    if type(value) not in (int, str, Decimal):
        raise ValueError("expected an exact decimal")
    result = Decimal(value)
    if not result.is_finite():
        raise ValueError("non-finite decimal")
    return result


def json_value(value):
    if isinstance(value, Decimal):
        fixed = format(value, "f")
        if not value:
            return "0"
        return fixed.rstrip("0").rstrip(".") if "." in fixed else fixed
    if is_dataclass(value):
        return asdict(value)
    raise TypeError(type(value))


def encode(value):
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        allow_nan=False, default=json_value,
    ).encode()


def sha(content):
    return hashlib.sha256(content).hexdigest()


def atomic(path, content, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        os.link(temporary, path)  # Atomically refuse to overwrite an existing target.
    finally:
        Path(temporary).unlink(missing_ok=True)


def write_json(path, value):
    atomic(path, encode(value) + b"\n")


