"""File-backed credential store with layered environment and ``.env`` fallback.

Counterpart of ``packages/credentials/credentials-local/src/index.ts``.

Precedence order when resolving a credential reference (for example
``DEEPSEEK_API_KEY`` or a custom provider key)::

    <home>/.credentials.yaml (or .credentials.json when PyYAML is absent)
    > inherited process environment (os.environ)
    > <cwd>/.env
    > <home>/.env

The managed store always ranks first so credentials saved through the product
take effect consistently. Both JSON and YAML documents are supported cleanly:
when ``PyYAML`` is installed the default file is ``.credentials.yaml``; when
``PyYAML`` is absent the default file is ``.credentials.json``, while existing
``.yaml``/``.yml`` documents remain readable and writable via a strict built-in
version-1 YAML subset codec.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

try:
    import yaml as _pyyaml  # type: ignore[import-not-found]
except ImportError:
    _pyyaml = None

__all__ = [
    "CREDENTIALS_JSON_FILENAME",
    "CREDENTIALS_YAML_FILENAME",
    "DOCUMENT_VERSION",
    "CredentialInfo",
    "CredentialKeyInfo",
    "CredentialSource",
    "CredentialStore",
    "LocalCredentialStore",
    "ResolvedCredential",
    "mask_credential",
    "parse_dotenv",
    "validate_credential_ref",
]

DOCUMENT_VERSION = 1
"""Document layout version read and written by this store."""

CREDENTIALS_YAML_FILENAME = ".credentials.yaml"
"""Default managed credentials filename when PyYAML is available."""

CREDENTIALS_JSON_FILENAME = ".credentials.json"
"""Fallback managed credentials filename when PyYAML is absent."""

CredentialSource = Literal["file", "env", "project-env", "user-env"]
"""Origin layer that supplied one resolved credential."""

_REF_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_DOTENV_LINE = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")


@dataclass(frozen=True)
class ResolvedCredential:
    """One resolved credential value paired with the layer that supplied it."""

    value: str
    source: CredentialSource


@dataclass(frozen=True)
class CredentialInfo:
    """Safe, non-secret status metadata for one credential reference."""

    configured: bool
    source: CredentialSource | None = None
    writable: bool = True
    masked: str | None = None


@dataclass(frozen=True)
class CredentialKeyInfo:
    """One entry returned by :meth:`CredentialStore.list_keys`."""

    ref: str
    configured: bool
    source: CredentialSource | None = None
    writable: bool = True
    masked: str | None = None


def validate_credential_ref(ref: str) -> str:
    """Validate that a credential reference is a POSIX identifier.

    :param ref: candidate reference name such as ``"DEEPSEEK_API_KEY"``.
    :returns: the validated reference name.
    :raises ValueError: when ``ref`` is not a valid POSIX identifier.
    """
    if not isinstance(ref, str) or not _REF_PATTERN.match(ref):
        raise ValueError(
            f"credentials: invalid credential reference {ref!r}; expected a POSIX identifier [A-Za-z_][A-Za-z0-9_]*"
        )
    return ref


def mask_credential(value: str) -> str:
    """Mask one credential value while preserving a short non-sensitive preview.

    1:1 port of ``maskCredential`` from
    ``packages/credentials/credentials-local/src/index.ts``: keeps an optional
    provider prefix ending at the first ``-`` or ``_`` plus 5 leading and 4
    trailing code points only when at least 8 code points remain hidden;
    otherwise masks the entire string.

    :param value: raw secret string.
    :returns: same-length masked string using ``•`` (U+2022).
    """
    chars = list(value)
    provider_end = 0
    for idx, ch in enumerate(chars):
        if ch in ("-", "_"):
            provider_end = idx + 1
            break
    hidden = len(chars) - provider_end - 5 - 4
    if hidden < 8:
        return "•" * len(chars)
    prefix = "".join(chars[: provider_end + 5])
    suffix = "".join(chars[-4:])
    return f"{prefix}{'•' * hidden}{suffix}"


def _unquote_dotenv_value(raw: str) -> str:
    """Decode one ``.env`` value token, honoring single/double quotes and inline comments."""
    text = raw.strip()
    if not text:
        return ""
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        inner = text[1:-1]
        return (
            inner.replace("\\n", "\n")
            .replace("\\r", "\r")
            .replace("\\t", "\t")
            .replace('\\"', '"')
            .replace("\\\\", "\\")
        )
    if len(text) >= 2 and text[0] == "'" and text[-1] == "'":
        return text[1:-1]
    # Strip trailing unquoted `# comment` preceded by whitespace.
    for idx, ch in enumerate(text):
        if ch == "#" and idx > 0 and text[idx - 1].isspace():
            return text[:idx].rstrip()
    return text


def parse_dotenv(text: str) -> dict[str, str]:
    """Parse ``.env`` file text into a key-to-string mapping.

    :param text: raw ``.env`` file content.
    :returns: non-empty key/value pairs in file order (later entries win).
    """
    result: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _DOTENV_LINE.match(line)
        if not match:
            continue
        key, raw_value = match.group(1), match.group(2)
        value = _unquote_dotenv_value(raw_value)
        if value:
            result[key] = value
    return result


def _read_dotenv_file(path: Path) -> dict[str, str]:
    """Read and parse one ``.env`` file if it exists, ignoring absent files."""
    if not path.is_file():
        return {}
    try:
        return parse_dotenv(path.read_text(encoding="utf-8"))
    except OSError:
        return {}


def _is_yaml_path(path: Path) -> bool:
    """Whether a path should be serialized as YAML rather than JSON."""
    return path.suffix.lower() in (".yaml", ".yml")


def _parse_yaml_scalar(raw: str) -> Any:
    """Parse one simple YAML scalar value without PyYAML."""
    text = raw.strip()
    if text == "" or text in ("null", "~"):
        return None
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        return json.loads(text)
    if len(text) >= 2 and text[0] == "'" and text[-1] == "'":
        return text[1:-1].replace("''", "'")
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    # Strip trailing comment on unquoted value.
    for idx, ch in enumerate(text):
        if ch == "#" and idx > 0 and text[idx - 1].isspace():
            return text[:idx].rstrip()
    return text


def _parse_yaml_subset(text: str, filename: str) -> dict[str, Any]:
    """Parse a version-1 or flat credentials YAML document without PyYAML."""
    stripped = text.strip()
    if not stripped:
        return {}
    if stripped.startswith("{"):
        parsed = json.loads(stripped)
        if not isinstance(parsed, dict):
            raise ValueError(f"credentials: {filename} must be a mapping")
        return parsed

    root: dict[str, Any] = {}
    current_section: str | None = None
    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        without_comment = raw_line.rstrip()
        if not without_comment.strip() or without_comment.lstrip().startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        if "\t" in raw_line[:indent]:
            raise ValueError(f"credentials: invalid indentation at {filename} line {line_no}")
        content = raw_line[indent:]
        if ":" not in content:
            raise ValueError(f"credentials: invalid YAML entry at {filename} line {line_no}")
        key_part, value_part = content.split(":", 1)
        key = key_part.strip()
        if len(key) >= 2 and ((key[0] == '"' and key[-1] == '"') or (key[0] == "'" and key[-1] == "'")):
            key = str(_parse_yaml_scalar(key))
        val_stripped = value_part.strip()
        if indent == 0:
            if val_stripped == "" or val_stripped.startswith("#"):
                current_section = key
                root[key] = {}
            else:
                current_section = None
                root[key] = _parse_yaml_scalar(val_stripped)
        else:
            if current_section is None or not isinstance(root.get(current_section), dict):
                raise ValueError(f"credentials: unexpected nested key at {filename} line {line_no}")
            root[current_section][key] = _parse_yaml_scalar(val_stripped)
    return root


def _dump_yaml_subset(data: dict[str, Any]) -> str:
    """Serialize one version-1 credentials mapping to clean YAML without PyYAML."""
    lines = [f"version: {DOCUMENT_VERSION}"]
    refs = data.get("refs")
    if isinstance(refs, dict) and refs:
        lines.append("refs:")
        for key in sorted(refs):
            value = refs[key]
            lines.append(f"  {key}: {json.dumps(str(value), ensure_ascii=False)}")
    else:
        lines.append("refs: {}")
    return "\n".join(lines) + "\n"


def _parse_document(text: str, path: Path) -> dict[str, str]:
    """Parse a JSON or YAML credentials document into a validated ``refs`` map.

    Supports both version-1 ``{version: 1, refs: {...}}`` documents and legacy
    flat ``{KEY: value}`` documents so hand-edited files remain interoperable.
    Error diagnostics never quote secret values.
    """
    filename = str(path)
    if not text.strip():
        return {}

    raw: Any
    if _is_yaml_path(path):
        if _pyyaml is not None:
            try:
                raw = _pyyaml.safe_load(text)
            except Exception as error:  # noqa: BLE001 - never leak secret lines from YAML parser
                raise ValueError(f"credentials: invalid YAML document at {filename}") from error
        else:
            raw = _parse_yaml_subset(text, filename)
    else:
        try:
            raw = json.loads(text)
        except ValueError as error:
            raise ValueError(f"credentials: invalid JSON document at {filename}") from error

    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise TypeError(f"credentials: {filename} must be a mapping")
    if not raw:
        return {}

    if "version" in raw:
        version = raw["version"]
        if version != DOCUMENT_VERSION:
            raise ValueError(
                f"credentials: {filename} declares version {version!r}; this build reads version {DOCUMENT_VERSION}"
            )
        section = raw.get("refs")
        if section is None:
            return {}
        if not isinstance(section, dict):
            raise TypeError(f'credentials: "refs" in {filename} must be a mapping')
        source_map = section
    elif "refs" in raw and isinstance(raw["refs"], dict) and len(raw) == 1:
        source_map = raw["refs"]
    else:
        # Flat layout fallback: every key must be a valid credential ref with a non-empty string value.
        source_map = raw

    refs: dict[str, str] = {}
    for key, value in source_map.items():
        validate_credential_ref(str(key))
        if not isinstance(value, str):
            raise TypeError(f'credentials: the value for "{key}" in {filename} must be a string')
        if value == "":
            raise ValueError(f'credentials: the value for "{key}" in {filename} is empty; remove the key instead')
        refs[str(key)] = value
    return refs


def _serialize_document(refs: dict[str, str], path: Path) -> str:
    """Serialize validated ``refs`` to JSON or YAML matching ``path``'s format."""
    payload: dict[str, Any] = {
        "version": DOCUMENT_VERSION,
        "refs": {key: refs[key] for key in sorted(refs)},
    }
    if _is_yaml_path(path):
        if _pyyaml is not None:
            return str(_pyyaml.safe_dump(payload, sort_keys=False, allow_unicode=True))
        return _dump_yaml_subset(payload)
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def _atomic_write_secret(path: Path, text: str) -> None:
    """Write ``text`` atomically to ``path``, enforcing owner-only modes on POSIX."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
    fd, tmp_name = tempfile.mkstemp(prefix=".credentials-", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        if os.name != "nt":
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        if os.name != "nt":
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _resolve_store_path(home: Path, explicit_path: Path | str | None) -> Path:
    """Pick the managed credentials file path under ``home``.

    If ``explicit_path`` is supplied it wins. Otherwise an existing
    ``.credentials.yaml`` or ``.credentials.json`` is reused; if neither exists,
    ``.credentials.yaml`` is selected when PyYAML is installed and
    ``.credentials.json`` when PyYAML is absent.
    """
    if explicit_path is not None:
        return Path(explicit_path).expanduser().resolve()
    yaml_path = (home / CREDENTIALS_YAML_FILENAME).resolve()
    json_path = (home / CREDENTIALS_JSON_FILENAME).resolve()
    if yaml_path.is_file():
        return yaml_path
    if json_path.is_file():
        return json_path
    return yaml_path if _pyyaml is not None else json_path


def _default_home() -> Path:
    """Resolve the isolated harness home directory (``$DSH_FASTAPI_HOME`` or ``<project-root>/.dsh-home``)."""
    env_home = os.environ.get("DSH_FASTAPI_HOME")
    if env_home:
        return Path(env_home).expanduser().resolve()
    return (Path(__file__).resolve().parents[3] / ".dsh-home").resolve()


class CredentialStore:
    """File-backed credential store with environment and ``.env`` fallback.

    :param home: harness home directory holding the managed credentials file
        and optional user ``.env``. Defaults to ``$DSH_HOME`` or ``~/.dsh``.
    :param path: explicit path to a ``.yaml``/``.yml`` or ``.json`` credentials
        file; overrides the default file under ``home``.
    :param cwd: project directory whose ``.env`` ranks between ``os.environ``
        and ``<home>/.env``. Pass ``None`` to skip project ``.env`` lookup.
    :param env: optional environment mapping overriding ``os.environ`` (useful
        for deterministic tests).
    """

    def __init__(
        self,
        home: Path | str | None = None,
        *,
        path: Path | str | None = None,
        cwd: Path | str | None = None,
        env: dict[str, str] | None = None,
    ) -> None:
        self._home = Path(home).expanduser().resolve() if home is not None else _default_home()
        self._path = _resolve_store_path(self._home, path)
        self._cwd = Path(cwd).expanduser().resolve() if cwd is not None else None
        self._env_override = env
        self._refs: dict[str, str] = {}
        self._listeners: list[Callable[[str], None]] = []
        self.reload()

    # -- properties -------------------------------------------------------

    @property
    def home(self) -> Path:
        """Resolved harness home directory."""
        return self._home

    @property
    def path(self) -> Path:
        """Resolved managed credentials file path."""
        return self._path

    @property
    def uses_yaml(self) -> bool:
        """Whether the managed file uses YAML serialization."""
        return _is_yaml_path(self._path)

    # -- loading ----------------------------------------------------------

    def reload(self) -> None:
        """Re-read the managed credentials file wholesale from disk."""
        if not self._path.is_file():
            self._refs = {}
            return
        text = self._path.read_text(encoding="utf-8")
        self._refs = _parse_document(text, self._path)

    # -- resolution -------------------------------------------------------

    def _env_value(self, ref: str) -> str | None:
        env = self._env_override if self._env_override is not None else os.environ
        value = env.get(ref)
        return value if isinstance(value, str) and value != "" else None

    def _dotenv_layers(self) -> list[tuple[CredentialSource, dict[str, str]]]:
        layers: list[tuple[CredentialSource, dict[str, str]]] = []
        if self._cwd is not None:
            project_env = _read_dotenv_file(self._cwd / ".env")
            if project_env:
                layers.append(("project-env", project_env))
        user_env_path = self._home / ".env"
        if self._cwd is None or user_env_path.resolve() != (self._cwd / ".env").resolve():
            user_env = _read_dotenv_file(user_env_path)
            if user_env:
                layers.append(("user-env", user_env))
        return layers

    def resolve(self, ref: str) -> ResolvedCredential | None:
        """Resolve one credential reference across all precedence layers.

        Precedence: managed file -> process environment -> ``<cwd>/.env`` ->
        ``<home>/.env``.

        :param ref: POSIX credential reference name.
        :returns: the winning value and source layer, or ``None`` when unset.
        """
        validate_credential_ref(ref)
        stored = self._refs.get(ref)
        if stored is not None:
            return ResolvedCredential(value=stored, source="file")
        env_val = self._env_value(ref)
        if env_val is not None:
            return ResolvedCredential(value=env_val, source="env")
        for source, entries in self._dotenv_layers():
            val = entries.get(ref)
            if val:
                return ResolvedCredential(value=val, source=source)
        return None

    def get(self, ref: str) -> str | None:
        """Resolve one credential reference and return its raw value, or ``None``.

        :param ref: POSIX credential reference name.
        :returns: the secret string, or ``None`` when unconfigured.
        """
        resolved = self.resolve(ref)
        return resolved.value if resolved is not None else None

    def describe(self, ref: str) -> CredentialInfo:
        """Describe one credential reference without exposing its secret value.

        :param ref: POSIX credential reference name.
        :returns: safe status metadata including masked preview when configured.
        """
        resolved = self.resolve(ref)
        if resolved is None:
            return CredentialInfo(configured=False, source=None, writable=True, masked=None)
        return CredentialInfo(
            configured=True,
            source=resolved.source,
            writable=True,
            masked=mask_credential(resolved.value),
        )

    # -- mutations --------------------------------------------------------

    def set(self, ref: str, value: str) -> None:
        """Store or update one credential reference in the managed file.

        :param ref: POSIX credential reference name.
        :param value: non-empty secret string.
        :raises ValueError: when ``ref`` is invalid or ``value`` is empty.
        """
        validate_credential_ref(ref)
        if not isinstance(value, str) or value == "":
            raise ValueError(f'credentials: an empty value cannot be stored for "{ref}"; use delete instead')
        # Re-read from disk before mutating so external edits are preserved.
        self.reload()
        next_refs = dict(self._refs)
        next_refs[ref] = value
        _atomic_write_secret(self._path, _serialize_document(next_refs, self._path))
        self._refs = next_refs
        self._notify(ref)

    def delete(self, ref: str) -> bool:
        """Remove one credential reference from the managed file.

        Any fallback in ``os.environ`` or ``.env`` becomes visible again.

        :param ref: POSIX credential reference name.
        :returns: ``True`` if the key existed in the managed file and was removed.
        """
        validate_credential_ref(ref)
        self.reload()
        if ref not in self._refs:
            return False
        next_refs = dict(self._refs)
        del next_refs[ref]
        _atomic_write_secret(self._path, _serialize_document(next_refs, self._path))
        self._refs = next_refs
        self._notify(ref)
        return True

    def unset(self, ref: str) -> bool:
        """Alias of :meth:`delete` matching the TypeScript provider API."""
        return self.delete(ref)

    # -- inspection -------------------------------------------------------

    def list_keys(
        self,
        *,
        extra_refs: Sequence[str] = (),
        include_dotenv: bool = True,
    ) -> list[CredentialKeyInfo]:
        """List stored and known credential keys with masked previews.

        Raw secret values are never returned.

        :param extra_refs: additional reference names (e.g. ``DEEPSEEK_API_KEY``
            or configured provider ``apiKeyRef`` values) to include in the listing.
        :param include_dotenv: when ``True``, also include keys discovered in
            ``.env`` fallback files.
        :returns: sorted list of :class:`CredentialKeyInfo` entries.
        """
        names: set[str] = set(self._refs.keys())
        for ref in extra_refs:
            validate_credential_ref(ref)
            names.add(ref)
        if include_dotenv:
            for _source, entries in self._dotenv_layers():
                names.update(entries.keys())
        results: list[CredentialKeyInfo] = []
        for ref in sorted(names):
            info = self.describe(ref)
            results.append(
                CredentialKeyInfo(
                    ref=ref,
                    configured=info.configured,
                    source=info.source,
                    writable=info.writable,
                    masked=info.masked,
                )
            )
        return results

    # -- observers --------------------------------------------------------

    def subscribe(self, listener: Callable[[str], None]) -> Callable[[], None]:
        """Subscribe to managed credential updates.

        :param listener: invoked with the changed credential reference name.
        :returns: disposer removing the listener.
        """
        self._listeners.append(listener)

        def dispose() -> None:
            try:
                self._listeners.remove(listener)
            except ValueError:
                return

        return dispose

    def _notify(self, ref: str) -> None:
        for listener in tuple(self._listeners):
            try:
                listener(ref)
            except Exception:  # noqa: BLE001 - observer failures are isolated
                continue


LocalCredentialStore = CredentialStore
