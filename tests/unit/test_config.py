from __future__ import annotations

from pathlib import Path

import pytest

from ttsforge_library import config


def test_defaults_use_platform_paths_and_provider_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "user_data_path", lambda name: tmp_path / "data")
    monkeypatch.setattr(config, "user_cache_path", lambda name: tmp_path / "cache")
    monkeypatch.setattr(config, "user_config_path", lambda name: tmp_path / "config")

    settings = config.load_config(environ={})

    assert settings.schema_version == 1
    assert settings.storage.root_dir == tmp_path / "data"
    assert settings.storage.ebook_dir == tmp_path / "data" / "ebooks"
    assert settings.storage.audiobook_dir == tmp_path / "data" / "audiobooks"
    assert settings.storage.project_dir == tmp_path / "data" / "projects"
    assert settings.storage.cover_cache_dir == tmp_path / "cache" / "covers"
    assert settings.storage.catalogue_path == tmp_path / "data" / "catalogue.sqlite3"
    assert settings.network.timeout_seconds == 30
    assert settings.providers["gutenberg"].enabled
    assert not settings.providers["standardebooks"].enabled


def test_cli_overrides_environment_and_user_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        '[storage]\nroot_dir = "~/Stored"\naudiobook_dir = "~/Audio-file"\n'
        "[network]\ntimeout_seconds = 20\nmax_download_mib = 80\n",
        encoding="utf-8",
    )

    settings = config.load_config(
        config_path,
        environ={
            "TTSFORGE_LIBRARY_EBOOK_DIR": "~/EnvBooks",
            "TTSFORGE_LIBRARY_TIMEOUT_SECONDS": "45",
            "TTSFORGE_LIBRARY_MAX_DOWNLOAD_MIB": "120",
        },
        overrides={
            "storage": {"ebook_dir": "~/CliBooks"},
            "network": {"timeout_seconds": 10},
        },
    )

    assert settings.storage.root_dir == tmp_path / "Stored"
    assert settings.storage.ebook_dir == tmp_path / "CliBooks"
    assert settings.storage.audiobook_dir == tmp_path / "Audio-file"
    assert settings.storage.project_dir == tmp_path / "Stored" / "projects"
    assert settings.network.timeout_seconds == 10
    assert settings.network.max_download_mib == 120


def test_environment_can_select_the_config_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = tmp_path / "user-library.toml"
    monkeypatch.setenv("HOME", str(tmp_path))
    config_path.write_text('[storage]\nebook_dir = "~/Books"\n', encoding="utf-8")

    settings = config.load_config(
        environ={"HOME": str(tmp_path), "TTSFORGE_LIBRARY_CONFIG": str(config_path)}
    )

    assert settings.storage.ebook_dir == tmp_path / "Books"


@pytest.mark.parametrize(
    ("contents", "message"),
    [
        ("unexpected = true\n", "root: unexpected"),
        ("[storage]\nunknown = true\n", "storage: unknown"),
        ("[providers.custom]\nunknown = true\n", "providers.custom: unknown"),
        ("schema_version = 2\n", "Unsupported configuration schema_version"),
        ("[network]\ntimeout_seconds = 0\n", "timeout_seconds"),
        ("[network]\nmax_download_mib = 0\n", "max_download_mib"),
        ("[network]\nmax_retries = -1\n", "max_retries"),
        ("[providers.gutenberg]\nenabled = \"yes\"\n", "must be boolean"),
    ],
)
def test_invalid_config_is_rejected(
    tmp_path: Path, contents: str, message: str
) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text(contents, encoding="utf-8")

    with pytest.raises(config.ConfigError, match=message):
        config.load_config(config_path, environ={})


def test_custom_provider_requires_url(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text("[providers.my-feed]\nenabled = true\n", encoding="utf-8")

    with pytest.raises(config.ConfigError, match="requires a URL"):
        config.load_config(config_path, environ={})


def test_http_provider_requires_explicit_opt_in(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        '[providers.local-feed]\nurl = "http://127.0.0.1:8080/opds"\n',
        encoding="utf-8",
    )

    with pytest.raises(config.ConfigError, match="allow_http = true"):
        config.load_config(config_path, environ={})

    config_path.write_text(
        '[providers.local-feed]\nurl = "http://127.0.0.1:8080/opds"\n'
        "allow_http = true\n",
        encoding="utf-8",
    )
    settings = config.load_config(config_path, environ={})

    assert settings.providers["local-feed"].allow_http



def test_invalid_provider_url_raises_config_error(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        '[providers.local-feed]\nurl = "http://[bad"\nallow_http = true\n',
        encoding="utf-8",
    )

    with pytest.raises(config.ConfigError, match="Invalid provider URL"):
        config.load_config(config_path, environ={})

def test_config_rejects_malformed_toml_and_invalid_environment_values(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text("[storage\n", encoding="utf-8")
    with pytest.raises(config.ConfigError, match="Could not read configuration"):
        config.load_config(config_path, environ={})

    with pytest.raises(config.ConfigError, match="TTSFORGE_LIBRARY_MAX_RETRIES"):
        config.load_config(
            tmp_path / "missing.toml",
            environ={"TTSFORGE_LIBRARY_MAX_RETRIES": "many"},
        )
