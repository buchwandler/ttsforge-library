"""Validated TOML configuration and platform-aware storage defaults."""

from __future__ import annotations

import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib

from platformdirs import user_cache_path, user_config_path, user_data_path

APP_NAME = "ttsforge-library"
SCHEMA_VERSION = 1

_STORAGE_KEYS = {
    "root_dir",
    "ebook_dir",
    "audiobook_dir",
    "project_dir",
    "cover_cache_dir",
    "catalogue_path",
}
_NETWORK_KEYS = {
    "timeout_seconds",
    "max_download_mib",
    "max_archive_expansion_mib",
    "max_retries",
}
_PROVIDER_KEYS = {"enabled", "url", "allow_http"}
_ROOT_KEYS = {"schema_version", "storage", "network", "providers"}


class ConfigError(ValueError):
    """Raised when configuration is malformed or unsupported."""


@dataclass(frozen=True, slots=True)
class StorageConfig:
    root_dir: Path
    ebook_dir: Path
    audiobook_dir: Path
    project_dir: Path
    cover_cache_dir: Path
    catalogue_path: Path


@dataclass(frozen=True, slots=True)
class NetworkConfig:
    timeout_seconds: float
    max_download_mib: int
    max_archive_expansion_mib: int
    max_retries: int


@dataclass(frozen=True, slots=True)
class ProviderConfig:
    enabled: bool
    url: str | None = None
    allow_http: bool = False


@dataclass(frozen=True, slots=True)
class LibraryConfig:
    schema_version: int
    storage: StorageConfig
    network: NetworkConfig
    providers: dict[str, ProviderConfig]


def _defaults() -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "storage": {"root_dir": str(user_data_path(APP_NAME))},
        "network": {
            "timeout_seconds": 30.0,
            "max_download_mib": 100,
            "max_archive_expansion_mib": 500,
            "max_retries": 3,
        },
        "providers": {
            "gutenberg": {"enabled": True},
            "standardebooks": {"enabled": False},
        },
    }


def _validate_keys(data: Mapping[str, Any], location: str, allowed: set[str]) -> None:
    unknown = sorted(set(data) - allowed)
    if unknown:
        names = ", ".join(unknown)
        raise ConfigError(f"Unknown configuration key(s) at {location}: {names}.")


def _validate_shape(data: Mapping[str, Any]) -> None:
    _validate_keys(data, "root", _ROOT_KEYS)
    for key, allowed in (("storage", _STORAGE_KEYS), ("network", _NETWORK_KEYS)):
        value = data.get(key, {})
        if not isinstance(value, Mapping):
            raise ConfigError(f"Configuration section {key!r} must be a table.")
        _validate_keys(value, key, allowed)

    providers = data.get("providers", {})
    if not isinstance(providers, Mapping):
        raise ConfigError("Configuration section 'providers' must be a table.")
    for provider_id, provider in providers.items():
        if not isinstance(provider_id, str) or not re.fullmatch(
            r"[a-z0-9][a-z0-9._-]{0,63}", provider_id
        ):
            raise ConfigError(f"Invalid provider ID: {provider_id!r}.")
        if not isinstance(provider, Mapping):
            raise ConfigError(
                f"Provider configuration {provider_id!r} must be a table."
            )
        _validate_keys(provider, f"providers.{provider_id}", _PROVIDER_KEYS)


def _merge(target: dict[str, Any], overrides: Mapping[str, Any]) -> None:
    for key, value in overrides.items():
        if isinstance(value, Mapping) and isinstance(target.get(key), dict):
            _merge(target[key], value)
        else:
            target[key] = value


def _environment_overrides(environment: Mapping[str, str]) -> dict[str, Any]:
    storage: dict[str, str] = {}
    for variable, key in (
        ("TTSFORGE_LIBRARY_ROOT_DIR", "root_dir"),
        ("TTSFORGE_LIBRARY_EBOOK_DIR", "ebook_dir"),
        ("TTSFORGE_LIBRARY_AUDIOBOOK_DIR", "audiobook_dir"),
        ("TTSFORGE_LIBRARY_PROJECT_DIR", "project_dir"),
        ("TTSFORGE_LIBRARY_COVER_CACHE_DIR", "cover_cache_dir"),
        ("TTSFORGE_LIBRARY_CATALOGUE_PATH", "catalogue_path"),
    ):
        if variable in environment:
            storage[key] = environment[variable]

    network: dict[str, int | float] = {}
    for variable, key, convert in (
        ("TTSFORGE_LIBRARY_TIMEOUT_SECONDS", "timeout_seconds", float),
        ("TTSFORGE_LIBRARY_MAX_DOWNLOAD_MIB", "max_download_mib", int),
        (
            "TTSFORGE_LIBRARY_MAX_ARCHIVE_EXPANSION_MIB",
            "max_archive_expansion_mib",
            int,
        ),
        ("TTSFORGE_LIBRARY_MAX_RETRIES", "max_retries", int),
    ):
        if variable in environment:
            try:
                network[key] = convert(environment[variable])
            except ValueError as exc:
                raise ConfigError(f"Invalid value for {variable}.") from exc

    result: dict[str, Any] = {}
    if storage:
        result["storage"] = storage
    if network:
        result["network"] = network
    return result


def _read_user_config(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"Could not read configuration file {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"Configuration file {path} must contain a TOML table.")
    return data


def _path_value(value: object, key: str) -> Path:
    if not isinstance(value, (str, Path)) or not str(value).strip():
        raise ConfigError(f"Configuration value {key!r} must be a non-empty path.")
    return Path(value).expanduser()


def _positive_number(
    data: Mapping[str, Any], key: str, default: int | float
) -> float:
    value = data.get(key, default)
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        raise ConfigError(f"Configuration value {key!r} must be greater than zero.")
    return float(value)


def _positive_int(data: Mapping[str, Any], key: str, default: int) -> int:
    value = data.get(key, default)
    if type(value) is not int or value <= 0:
        raise ConfigError(f"Configuration value {key!r} must be a positive integer.")
    return value


def _provider_config(provider_id: str, data: Mapping[str, Any]) -> ProviderConfig:
    enabled = data.get("enabled", provider_id != "standardebooks")
    allow_http = data.get("allow_http", False)
    url = data.get("url")
    if type(enabled) is not bool:
        raise ConfigError(
            f"Configuration value 'providers.{provider_id}.enabled' must be boolean."
        )
    if type(allow_http) is not bool:
        raise ConfigError(
            f"Configuration value 'providers.{provider_id}.allow_http' must be boolean."
        )
    if url is not None:
        if not isinstance(url, str) or not url.strip():
            raise ConfigError(
                f"Configuration value 'providers.{provider_id}.url' must be a URL."
            )
        try:
            parsed = urlsplit(url)
        except ValueError as exc:
            raise ConfigError(f"Invalid provider URL for {provider_id!r}.") from exc
        if parsed.scheme not in {"https", "http"} or not parsed.netloc:
            raise ConfigError(
                f"Provider URL for {provider_id!r} must use HTTP or HTTPS."
            )
        if parsed.username is not None or parsed.password is not None:
            raise ConfigError("Provider URLs must not contain embedded credentials.")
        if parsed.scheme == "http" and not allow_http:
            raise ConfigError(
                f"Provider {provider_id!r} uses HTTP; set allow_http = true explicitly."
            )
    if provider_id not in {"gutenberg", "standardebooks"} and url is None:
        raise ConfigError(f"Custom provider {provider_id!r} requires a URL.")
    return ProviderConfig(enabled=enabled, url=url, allow_http=allow_http)


def _parse_config(data: Mapping[str, Any]) -> LibraryConfig:
    schema_version = data.get("schema_version", SCHEMA_VERSION)
    if type(schema_version) is not int or schema_version != SCHEMA_VERSION:
        raise ConfigError(
            f"Unsupported configuration schema_version {schema_version!r}; "
            f"expected {SCHEMA_VERSION}."
        )

    storage_data = data.get("storage", {})
    root_dir = _path_value(
        storage_data.get("root_dir", user_data_path(APP_NAME)), "storage.root_dir"
    )
    storage = StorageConfig(
        root_dir=root_dir,
        ebook_dir=_path_value(
            storage_data.get("ebook_dir", root_dir / "ebooks"), "storage.ebook_dir"
        ),
        audiobook_dir=_path_value(
            storage_data.get("audiobook_dir", root_dir / "audiobooks"),
            "storage.audiobook_dir",
        ),
        project_dir=_path_value(
            storage_data.get("project_dir", root_dir / "projects"),
            "storage.project_dir",
        ),
        cover_cache_dir=_path_value(
            storage_data.get("cover_cache_dir", user_cache_path(APP_NAME) / "covers"),
            "storage.cover_cache_dir",
        ),
        catalogue_path=_path_value(
            storage_data.get("catalogue_path", root_dir / "catalogue.sqlite3"),
            "storage.catalogue_path",
        ),
    )

    network_data = data.get("network", {})
    timeout = _positive_number(network_data, "timeout_seconds", 30.0)
    max_download = _positive_int(network_data, "max_download_mib", 100)
    max_archive_expansion = _positive_int(
        network_data, "max_archive_expansion_mib", 500
    )
    max_retries = network_data.get("max_retries", 3)
    if type(max_retries) is not int or max_retries < 0:
        raise ConfigError(
            "Configuration value 'max_retries' must be a non-negative integer."
        )
    network = NetworkConfig(
        timeout_seconds=float(timeout),
        max_download_mib=max_download,
        max_archive_expansion_mib=max_archive_expansion,
        max_retries=max_retries,
    )

    providers_data = data.get("providers", {})
    providers = {
        provider_id: _provider_config(provider_id, provider_data)
        for provider_id, provider_data in providers_data.items()
    }
    return LibraryConfig(
        schema_version=schema_version,
        storage=storage,
        network=network,
        providers=providers,
    )


def load_config(
    config_path: Path | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    overrides: Mapping[str, Any] | None = None,
) -> LibraryConfig:
    """Load defaults, user TOML, environment overrides, then CLI overrides."""
    environment = os.environ if environ is None else environ
    if config_path is None:
        environment_path = environment.get("TTSFORGE_LIBRARY_CONFIG")
        config_path = (
            Path(environment_path).expanduser()
            if environment_path
            else Path(user_config_path(APP_NAME)) / "config.toml"
        )
    else:
        config_path = Path(config_path).expanduser()

    file_data = _read_user_config(config_path)
    _validate_shape(file_data)
    merged = _defaults()
    _merge(merged, file_data)

    env_data = _environment_overrides(environment)
    _validate_shape(env_data)
    _merge(merged, env_data)

    cli_data = {} if overrides is None else dict(overrides)
    _validate_shape(cli_data)
    _merge(merged, cli_data)
    return _parse_config(merged)
