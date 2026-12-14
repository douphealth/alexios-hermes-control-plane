"""The portfolio's ownership matrix: which engine owns which scope, and which scope each write kind
touches (douphealth/aeo-optimization `contracts/ownership.yaml`, docs/engine-contracts.md C29.B and
C32.B).

Verified against the file on main (version 3, updated 2026-12-13) and its reader aeo/ownership.py,
which refuses a file without a known version; so does this one. Read here:
  version: <int>                    refused unless in KNOWN_VERSIONS
  updated: "YYYY-MM-DD"
  engines:  <engine>: {repo: owner/name, owns: [scope, ...]}
  writes:   <write kind>: <scope>   every WordPress write kind -> the one scope it writes
  conflicts: <write kind>: {...}    write kinds in a scope another engine owns (keys only)
Other top-level blocks (defer, protect, siblings) are skipped.

The file is block YAML with flow lists. Hermes takes no YAML dependency for it: this parser accepts
exactly the subset the contract uses for the blocks above (two-space indentation, plain or quoted
scalars, `[a, b]` lists, `#` comments) and refuses anything else in them (OwnershipError), so an
edit that changes the file's shape is reported instead of being half read.
"""

import re
from dataclasses import dataclass, field

PATH = "contracts/ownership.yaml"
KNOWN_VERSIONS = frozenset({3})
_TOP = re.compile(r"([A-Za-z_][A-Za-z0-9_-]*):(?:\s+(.*))?")
_PAIR = re.compile(r"([A-Za-z_][A-Za-z0-9_.-]*):(?:\s+(.*))?")
_WORD = re.compile(r"[A-Za-z0-9_.-]+")


class OwnershipError(ValueError):
    pass


@dataclass(frozen=True)
class Engine:
    name: str
    repo: str | None
    owns: tuple[str, ...]


@dataclass(frozen=True)
class Ownership:
    version: int
    updated: str | None
    engines: dict[str, Engine] = field(default_factory=dict)
    writes: dict[str, str] = field(default_factory=dict)
    conflicts: frozenset[str] = frozenset()

    def scope_of(self, kind: str) -> str | None:
        """The scope a write kind touches; None when the matrix does not list the kind."""
        return self.writes.get(kind)

    def owner_of(self, scope: str) -> str | None:
        """The engine that owns a scope; None when no engine (or more than one) claims it."""
        owners = self.claimants(scope)
        return owners[0] if len(owners) == 1 else None

    def claimants(self, scope: str) -> tuple[str, ...]:
        """Every engine whose `owns` lists the scope (one in a well-formed contract)."""
        return tuple(e.name for e in self.engines.values() if scope in e.owns)

    def repo_of(self, engine: str) -> str | None:
        entry = self.engines.get(engine)
        return entry.repo if entry else None


def _strip_comment(line: str) -> str:
    quote = ""
    for index, char in enumerate(line):
        if quote:
            if char == quote:
                quote = ""
        elif char in "\"'":
            quote = char
        elif char == "#" and (index == 0 or line[index - 1] in " \t"):
            return line[:index].rstrip()
    return line.rstrip()


def _scalar(text: str) -> str:
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1]
    return text


def _flow_list(text: str, where: str) -> tuple[str, ...]:
    text = text.strip()
    if not (text.startswith("[") and text.endswith("]")):
        raise OwnershipError(f"{where}: expected [a, b, ...]")
    items = tuple(_scalar(part) for part in text[1:-1].split(",") if part.strip())
    if not all(_WORD.fullmatch(item) for item in items):
        raise OwnershipError(f"{where}: unexpected list item")
    return items


def _blocks(text: str) -> tuple[dict[str, str], dict[str, list[tuple[int, str]]]]:
    """Top-level scalars, and the indented (indent, content) lines under each top-level block."""
    scalars: dict[str, str] = {}
    blocks: dict[str, list[tuple[int, str]]] = {}
    current: str | None = None
    for number, raw in enumerate(text.splitlines(), start=1):
        if "\t" in raw[: len(raw) - len(raw.lstrip())]:
            raise OwnershipError(f"line {number}: tab indentation")
        line = _strip_comment(raw)
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent == 0:
            match = _TOP.fullmatch(line)
            if not match:
                raise OwnershipError(f"line {number}: not a top-level key")
            key, value = match.group(1), (match.group(2) or "").strip()
            if key in scalars or key in blocks:
                raise OwnershipError(f"line {number}: duplicate key {key}")
            if value:
                scalars[key] = _scalar(value)
                current = None
            else:
                blocks[key] = []
                current = key
        elif current is None:
            raise OwnershipError(f"line {number}: indented line outside a block")
        else:
            blocks[current].append((indent, line.strip()))
    return scalars, blocks


def _writes(lines: list[tuple[int, str]]) -> dict[str, str]:
    writes: dict[str, str] = {}
    for indent, content in lines:
        match = _PAIR.fullmatch(content)
        value = _scalar(match.group(2) or "") if match else ""
        if indent != 2 or not match or not _WORD.fullmatch(value):
            raise OwnershipError(f"writes: unexpected line {content[:60]!r}")
        writes[match.group(1)] = value
    return writes


def _engines(lines: list[tuple[int, str]]) -> dict[str, Engine]:
    found: dict[str, dict[str, object]] = {}
    name: str | None = None
    for indent, content in lines:
        match = _PAIR.fullmatch(content)
        if not match:
            raise OwnershipError(f"engines: unexpected line {content[:60]!r}")
        key, value = match.group(1), (match.group(2) or "").strip()
        if indent == 2 and not value:
            name = key
            found[name] = {}
        elif indent == 4 and name is not None:
            if key == "owns":
                found[name]["owns"] = _flow_list(value, f"engines.{name}.owns")
            elif key == "repo":
                found[name]["repo"] = _scalar(value)
        else:
            raise OwnershipError(f"engines: unexpected line {content[:60]!r}")
    engines: dict[str, Engine] = {}
    for key, values in found.items():
        owns = values.get("owns")
        repo = values.get("repo")
        engines[key] = Engine(
            key,
            repo if isinstance(repo, str) and repo else None,
            owns if isinstance(owns, tuple) else (),
        )
    return engines


def parse_ownership(text: str) -> Ownership:
    """The matrix, or OwnershipError when the version is unknown or a block has another shape."""
    scalars, blocks = _blocks(text)
    raw_version = scalars.get("version", "")
    if not raw_version.isdigit() or int(raw_version) not in KNOWN_VERSIONS:
        raise OwnershipError(f"unknown ownership version {raw_version[:20]!r}")
    writes = _writes(blocks.get("writes", []))
    engines = _engines(blocks.get("engines", []))
    if not writes or not engines:
        raise OwnershipError("ownership file has no engines or no writes map")
    conflicts = frozenset(
        match.group(1)
        for indent, content in blocks.get("conflicts", [])
        if indent == 2 and (match := _PAIR.fullmatch(content.split(":", 1)[0] + ":"))
    )
    updated = scalars.get("updated") or None
    return Ownership(int(raw_version), updated, engines, writes, conflicts)


def ownership_from_payload(payload: object) -> Ownership | None:
    """The matrix back from an `engine_ownership` evidence payload (activities/engine_evidence.py
    ownership_payload), or None when the payload is not one or names an unknown version."""
    if not isinstance(payload, dict):
        return None
    version = payload.get("version")
    engines = payload.get("engines")
    writes = payload.get("writes")
    if (
        isinstance(version, bool)
        or not isinstance(version, int)
        or version not in KNOWN_VERSIONS
        or not isinstance(engines, dict)
        or not isinstance(writes, dict)
    ):
        return None
    found: dict[str, Engine] = {}
    for name, entry in engines.items():
        if not isinstance(entry, dict) or not isinstance(entry.get("owns"), list):
            return None
        owns = tuple(str(scope) for scope in entry["owns"] if isinstance(scope, str))
        repo = entry.get("repo")
        found[str(name)] = Engine(str(name), repo if isinstance(repo, str) and repo else None, owns)
    kinds = {str(k): str(v) for k, v in writes.items() if isinstance(v, str)}
    if not found or not kinds:
        return None
    conflicts = payload.get("conflicts")
    updated = payload.get("updated")
    return Ownership(
        version,
        updated if isinstance(updated, str) and updated else None,
        found,
        kinds,
        frozenset(str(c) for c in conflicts) if isinstance(conflicts, list) else frozenset(),
    )
