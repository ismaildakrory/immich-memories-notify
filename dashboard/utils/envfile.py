"""Shared .env value parsing — exact inverse of secrets._sanitize_env_value.

The writer wraps values containing special characters in double quotes and
backslash-escapes \\ " $ ` inside them. Every reader must undo that, otherwise
secrets with those characters come back corrupted (e.g. pa$s -> pa\\$s).
"""

import hashlib
import re


def unquote_env_value(value: str) -> str:
    """Strip surrounding quotes and undo backslash escapes from a .env value."""
    value = value.strip()
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        return re.sub(r'\\(.)', r'\1', value[1:-1])
    if len(value) >= 2 and value[0] == "'" and value[-1] == "'":
        return value[1:-1]
    return value


def parse_env_line(line: str) -> tuple | None:
    """Parse one .env line into (key, value), or None for comments/blanks."""
    line = line.strip()
    if not line or line.startswith('#') or '=' not in line:
        return None
    key, _, raw = line.partition('=')
    return key.strip(), unquote_env_value(raw)


_ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*", re.ASCII)


def is_valid_env_name(name: str) -> bool:
    """True if a shell can export this name. One bad name makes the whole cron env file unreadable."""
    return bool(_ENV_NAME_RE.fullmatch(name))


def env_suffix(user_name: str) -> str:
    """User name as the last part of an environment variable name, e.g. "Mary Ann" -> MARY_ANN.

    Names with other characters (hyphens, Arabic letters, ...) get a short hash, so the
    result is always valid and two different users never share a variable.
    """
    plain = user_name.upper().replace(" ", "_")
    if re.fullmatch(r"[A-Z0-9_]+", plain, re.ASCII):
        return plain
    digest = hashlib.sha256(user_name.encode("utf-8")).hexdigest()[:8].upper()
    base = re.sub(r"[^A-Z0-9]+", "_", plain, flags=re.ASCII).strip("_")
    return f"{base}_{digest}" if base else f"USER_{digest}"
