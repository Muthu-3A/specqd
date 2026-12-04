"""Zero-dependency Markdown + YAML frontmatter task specification parser."""

from __future__ import annotations

import codecs
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

_HEADING_RE = re.compile(r"^\s*#\s+(.+?)\s*$", re.MULTILINE)
_SLUG_INVALID_RE = re.compile(r"[^a-zA-Z0-9._-]+")
_INT_RE = re.compile(r"^[+-]?\d+$")
_FLOAT_RE = re.compile(r"^[+-]?(?:\d+\.\d*|\.\d+)(?:[eE][+-]?\d+)?$|^[+-]?\d+[eE][+-]?\d+$")


def slugify(text: str, max_length: int = 48) -> str:
    """Convert arbitrary text into a filesystem- and git-branch-safe slug."""
    cleaned = _SLUG_INVALID_RE.sub("-", text.strip().lower()).strip("-._")
    if not cleaned:
        return "task"
    return cleaned[:max_length].rstrip("-._") or "task"


def _looks_like_bomless_utf16(raw: bytes) -> str | None:
    """Detect BOM-less UTF-16 LE/BE text (e.g. ASCII-heavy text with alternating NULs)."""
    if len(raw) < 4 or len(raw) % 2 != 0:
        return None

    sample = raw[:4096]
    pairs = len(sample) // 2
    even_nulls = sum(1 for i in range(0, len(sample), 2) if sample[i] == 0)
    odd_nulls = sum(1 for i in range(1, len(sample), 2) if sample[i] == 0)
    double_nulls = sum(
        1 for i in range(0, len(sample), 2) if sample[i] == 0 and sample[i + 1] == 0
    )
    if double_nulls > 0:
        return None

    if odd_nulls >= max(2, int(pairs * 0.4)) and even_nulls == 0:
        return "utf-16-le"
    if even_nulls >= max(2, int(pairs * 0.4)) and odd_nulls == 0:
        return "utf-16-be"
    return None


def read_task_text(path: Path) -> str:
    """Read a Markdown task file resiliently across UTF-8, UTF-16 (PowerShell 5.1), UTF-32, and CP1252.

    Raises ValueError if the file appears to be binary or contains undecodable NUL bytes.
    """
    task_path = Path(path)
    raw = task_path.read_bytes()
    if not raw:
        return ""

    # 1. Explicit Unicode BOMs (check 4-byte UTF-32 before 2-byte UTF-16!)
    if raw.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        text = raw.decode("utf-32")
    elif raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        text = raw.decode("utf-16")
    elif raw.startswith(codecs.BOM_UTF8):
        text = raw.decode("utf-8-sig")
    else:
        # 2. Strict UTF-8
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            # 3. BOM-less UTF-16 LE/BE heuristic
            utf16_enc = _looks_like_bomless_utf16(raw)
            if utf16_enc is not None:
                text = raw.decode(utf16_enc)
            elif b"\x00" in raw:
                raise ValueError(
                    f"Task file {task_path.name!r} appears to be binary or corrupt (contains NUL bytes)."
                ) from None
            else:
                # 4. Legacy single-byte Windows-1252 / Latin-1 text fallback
                try:
                    text = raw.decode("cp1252")
                except UnicodeDecodeError:
                    text = raw.decode("latin-1")

    if "\x00" in text:
        raise ValueError(
            f"Task file {task_path.name!r} contains embedded NUL characters after decoding."
        )

    return text


def _strip_inline_comment(value: str) -> str:
    """Strip an unquoted trailing `# comment` from a YAML scalar line."""
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(value):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            continue
        if ch == "#" and not in_single and not in_double:
            if idx == 0 or value[idx - 1].isspace():
                return value[:idx].rstrip()
    return value.rstrip()


def _parse_scalar(raw: str) -> Any:
    """Parse a single YAML scalar token without external dependencies."""
    val = _strip_inline_comment(raw.strip())
    if not val:
        return None

    # Double-quoted string
    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
        inner = val[1:-1]
        return (
            inner.replace('\\"', '"')
            .replace("\\n", "\n")
            .replace("\\r", "\r")
            .replace("\\t", "\t")
            .replace("\\\\", "\\")
        )

    # Single-quoted string (YAML escapes '' as ')
    if len(val) >= 2 and val[0] == "'" and val[-1] == "'":
        return val[1:-1].replace("''", "'")

    lower = val.lower()
    if lower in ("null", "~", "none"):
        return None
    if lower in ("true", "yes", "on"):
        return True
    if lower in ("false", "no", "off"):
        return False

    if _INT_RE.match(val):
        try:
            return int(val)
        except ValueError:
            pass
    if _FLOAT_RE.match(val):
        try:
            return float(val)
        except ValueError:
            pass

    return val


def _split_inline_list(inner: str) -> list[Any]:
    """Split a YAML inline list body (`a, "b, c", 'd'`) into parsed elements."""
    items: list[Any] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    escaped = False

    for ch in inner:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if ch == "\\" and in_double:
            buf.append(ch)
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
            continue
        if ch == "," and not in_single and not in_double:
            token = "".join(buf).strip()
            if token:
                items.append(_parse_scalar(token))
            buf = []
            continue
        buf.append(ch)

    trailing = "".join(buf).strip()
    if trailing:
        items.append(_parse_scalar(trailing))
    return items


def _parse_yaml_fallback(frontmatter_text: str) -> dict[str, Any]:
    """Minimal zero-dependency YAML mapping parser for task frontmatter."""
    data: dict[str, Any] = {}
    lines = frontmatter_text.splitlines()
    idx = 0
    total = len(lines)

    while idx < total:
        line = lines[idx]
        stripped = line.strip()
        idx += 1

        if not stripped or stripped.startswith("#"):
            continue

        if ":" not in line:
            continue

        key_part, _, rest = line.partition(":")
        key = key_part.strip().strip("\"'")
        if not key:
            continue

        value_str = _strip_inline_comment(rest.strip())

        # Inline list: [a, b, c]
        if value_str.startswith("[") and value_str.endswith("]"):
            data[key] = _split_inline_list(value_str[1:-1])
            continue

        # Block list on subsequent indented `- item` lines
        if value_str == "":
            block_items: list[Any] = []
            lookahead = idx
            while lookahead < total:
                next_line = lines[lookahead]
                next_stripped = next_line.strip()
                if not next_stripped or next_stripped.startswith("#"):
                    lookahead += 1
                    continue
                if next_stripped.startswith("- ") or next_stripped == "-":
                    item_raw = next_stripped[1:].strip()
                    block_items.append(_parse_scalar(item_raw))
                    lookahead += 1
                else:
                    break
            if block_items:
                data[key] = block_items
                idx = lookahead
            else:
                data[key] = None
            continue

        data[key] = _parse_scalar(value_str)

    return data


def _parse_yaml_mapping(frontmatter_text: str) -> dict[str, Any]:
    """Parse YAML frontmatter using PyYAML if installed, else zero-dep fallback."""
    try:
        import yaml  # type: ignore[import-not-found]
    except ImportError:
        return _parse_yaml_fallback(frontmatter_text)

    try:
        loaded = yaml.safe_load(frontmatter_text)
    except Exception:
        return _parse_yaml_fallback(frontmatter_text)

    if isinstance(loaded, dict):
        return {str(k): v for k, v in loaded.items()}
    return {}


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Extract optional YAML frontmatter (`--- ... ---`) and return `(metadata, body)`."""
    content = text.lstrip("\ufeff")
    lines = content.splitlines(keepends=True)
    if not lines:
        return {}, ""

    if lines[0].strip() != "---":
        return {}, content

    closing_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() in ("---", "..."):
            closing_idx = idx
            break

    if closing_idx is None:
        return {}, content

    fm_text = "".join(lines[1:closing_idx])
    body = "".join(lines[closing_idx + 1 :]).lstrip("\r\n")
    metadata = _parse_yaml_mapping(fm_text)
    return metadata, body


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        lower = value.strip().lower()
        if lower in ("true", "yes", "on", "1"):
            return True
        if lower in ("false", "no", "off", "0", ""):
            return False
    return default


def _as_int(value: Any, default: int) -> int:
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if item is not None and str(item).strip()]
    text = str(value).strip()
    return [text] if text else []


@dataclass
class TaskSpec:
    """Parsed task specification ready for execution by a worker."""

    source_name: str
    run_id: str
    title: str
    body: str
    raw_content: str
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def slug(self) -> str:
        raw_id = self.metadata.get("id") or self.metadata.get("slug")
        if raw_id:
            return slugify(str(raw_id))
        return slugify(Path(self.source_name).stem)

    @property
    def runner(self) -> str:
        value = self.metadata.get("runner") or self.metadata.get("agent") or "agy"
        return str(value).strip().lower() or "agy"

    @property
    def repo(self) -> str | None:
        value = self.metadata.get("repo") or self.metadata.get("repository")
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    @property
    def base_ref(self) -> str:
        value = self.metadata.get("base_ref") or self.metadata.get("branch") or "HEAD"
        text = str(value).strip()
        return text or "HEAD"

    @property
    def add_dirs(self) -> list[str]:
        return _as_str_list(self.metadata.get("add_dirs"))

    @property
    def pass_env(self) -> list[str]:
        return _as_str_list(self.metadata.get("pass_env"))

    @property
    def model(self) -> str | None:
        value = self.metadata.get("model")
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    @property
    def effort(self) -> str | None:
        value = self.metadata.get("effort")
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    @property
    def timeout(self) -> int:
        return max(1, _as_int(self.metadata.get("timeout"), 1800))

    @property
    def sandbox(self) -> bool:
        return _as_bool(self.metadata.get("sandbox"), False)

    @property
    def skip_permissions(self) -> bool:
        return _as_bool(self.metadata.get("skip_permissions"), False)

    @property
    def disable_slash_commands(self) -> bool:
        return _as_bool(self.metadata.get("disable_slash_commands"), True)


def _extract_title(metadata: dict[str, Any], body: str, fallback: str) -> str:
    fm_title = metadata.get("title")
    if fm_title is not None and str(fm_title).strip():
        return str(fm_title).strip()
    match = _HEADING_RE.search(body)
    if match:
        return match.group(1).strip()
    return fallback


def generate_run_id(slug: str, now: datetime | None = None) -> str:
    """Build a timestamped run identifier safe for directory and git branch names."""
    ts = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    return f"{ts}_{slugify(slug)}"


def parse_task_file(path: Path, run_id: str | None = None) -> TaskSpec:
    """Read and parse a Markdown task file into a TaskSpec."""
    task_path = Path(path)
    raw_content = read_task_text(task_path)
    metadata, body = parse_frontmatter(raw_content)

    raw_slug = metadata.get("id") or metadata.get("slug") or task_path.stem
    slug = slugify(str(raw_slug))
    resolved_run_id = run_id or generate_run_id(slug)
    title = _extract_title(metadata, body, fallback=task_path.stem)

    return TaskSpec(
        source_name=task_path.name,
        run_id=resolved_run_id,
        title=title,
        body=body.strip(),
        raw_content=raw_content,
        metadata=metadata,
    )
