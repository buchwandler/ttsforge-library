# TTSForge Library

TTSForge Library is a local TTSForge addon for finding and acquiring free, DRM-free
ebooks and creating local M4B editions. It has a standalone `ttsforge-library` command
and an optional `ttsforge library` command group. Catalogue search is offline after
synchronization. No hosted service, account, telemetry, remote rendering, audio
distribution, or Hub installation is used.

The addon does not bundle books, covers, voices, or models. Users remain responsible for
rights in their jurisdiction. A provider's free or public-domain label is not a
worldwide rights determination. Gutenberg's United States status does not establish
status in Germany or elsewhere, and translations, illustrations, and covers may have
separate rights. Restricted or DRM-protected acquisitions are unsupported. Unknown
rights are identified and require acknowledgement before download.

## Install

Install the catalogue-only standalone command:

```console
uv tool install ttsforge-library
```

Install the optional TTSForge conversion integration too:

```console
uv tool install 'ttsforge-library[conversion]'
```

To expose the addon as `ttsforge library` in the same tool environment as TTSForge,
install both together:

```console
uv tool install ttsforge --with ttsforge-library
```

Installing TTSForge and the addon in separate isolated tool environments does not make
the addon's entry point visible to the core CLI. The standalone command remains
available without TTSForge. The conversion extra is lazy: importing or using catalogue
features does not initialize an engine or model.

The library addon independently declares TTSForge addon API version 1. Its optional
conversion dependency is `ttsforge>=0.5.4,<0.6`. A host API mismatch is rejected by
TTSForge rather than being hidden by the addon.

For an existing virtual environment, install with
`uv pip install 'ttsforge-library[conversion]'` or
`pip install 'ttsforge-library[conversion]'`. To work from this checkout, run
`uv sync --extra dev --extra conversion`, then prefix commands with `uv run`.

## First run and catalogue lifecycle

Synchronize metadata explicitly. Gutenberg is enabled by default; Standard Ebooks is
disabled by default; enable it from Providers or in the configuration file.

A catalogue sync downloads metadata, not the ebook files. In an interactive terminal,
sync shows the current provider, phase, and elapsed time. Gutenberg download displays
byte progress when the response provides a reliable total. Parsing reports rows
processed without inventing a percentage, and database publication shows imported
records against the known snapshot count. Providers without a reliable download total
show indeterminate activity during network fetch. Non-interactive output and `--json`
remain unchanged.

When invoked without a subcommand in an interactive terminal, the standalone command and
the integrated command open the same keyboard-operated root menu: Sync catalogue,
Search, Browse, Downloaded books, Audiobooks, Providers, Settings, and Exit. In non-TTY
use, the command prints help and never prompts.

Choose Sync catalogue to open its submenu. It can synchronize all enabled providers,
synchronize one selected provider, force synchronization for all enabled providers or
one provider, or show per-provider sync status. Force synchronization asks for
confirmation and defaults to No. Synchronization is explicit. Startup never performs
network access automatically. The root-menu sequence to sync all enabled providers and
exit is `1`, then `1`, then `5` to return, then `8` to exit.

On an interactive Search or Browse request, the library checks local catalogue
readiness. If no catalogue has been initialized and providers are enabled, it asks
before the first sync. Declining leaves the catalogue and network untouched. An ordinary
zero-result query against an initialized catalogue does not trigger a sync. If no
provider is enabled, use Providers to enable one first.

The Providers submenu lists status, adds public OPDS 1.2 or 2.0 feeds, enables or
disables providers, synchronizes a selected provider, and removes configured providers.
Removal disables the provider and retains metadata, downloads, and audiobook records.
Provider state can also be inspected with `providers list`.

```console
ttsforge-library sync
ttsforge-library search "pride and prejudice"
ttsforge-library show gutenberg:1342
ttsforge-library download gutenberg:1342 --variant epub-no-images
ttsforge-library books --json
```

Use stable provider-qualified book IDs, not result row numbers, in scripts. `show`
reports provider rights and available acquisitions. Select a free, DRM-free EPUB
variant. If rights are unknown, acknowledge that explicitly in non-interactive use:

```console
ttsforge-library download gutenberg:1342 --variant epub-no-images --acknowledge-unknown-rights
```

The download is streamed, bounded, validated as an EPUB, hashed, atomically published,
and accompanied by a local provenance manifest. Repeated downloads reuse a valid cached
file. Source ebooks are not automatically deleted by conversion or uninstall.

Standard Ebooks sync uses only its documented public new-releases feed. That feed is a
partial snapshot, so books not present in the current feed may not be available for
provider detail lookup. The addon does not use member-only feeds or assume unrestricted
bulk access.

Register a public OPDS feed with an explicit version:

```console
ttsforge-library providers add https://catalog.example/opds.json --version 2.0 --id example
```

Custom OPDS URLs are treated as untrusted network input. HTTPS is preferred. HTTP is
allowed only for an explicitly enabled loopback feed. The addon does not bypass
authentication, payment, or DRM. Removing a provider disables it and retains local
records.

Search uses the local database and remains available offline after sync. Catalogue
updates and downloads need network access. The addon does not run a background sync
service. Use `providers list` and `settings` to inspect provider and storage state.

## Create an audiobook edition

The `convert` command accepts a locally downloaded **acquisition ID**, shown by
`ttsforge-library books --json`. It requires explicit language, engine, target, and
voice selectors, so it never silently chooses an arbitrary voice. Inspect available
choices with the TTSForge commands `ttsforge engines`,
`ttsforge targets --engine ENGINE_ID`, and
`ttsforge voices --engine ENGINE_ID --target TARGET_ID`.

```console
ttsforge-library convert ACQUISITION_ID \
  --language en-US \
  --engine kokoro \
  --target en-us-model \
  --voice voice-id \
  --speech-profile /path/to/speech-profile.toml \
  --chapters 1-4 \
  --bitrate 96k \
  --pause-timing engaging
```

`--speech-profile`, `--chapters`, `--bitrate`, and `--pause-timing` are optional. The
conversion extra must be installed. TTSForge owns setup validation, preflight,
rendering, export verification, and cleanup. The addon records an edition as complete
only after the core conversion API returns successfully and the expected non-empty
output can be hashed. It uses TTSForge's `final` retention policy, so intermediate audio
cleanup is delegated to the core after verified export. The source EPUB is preserved.

From the interactive root menu, choose Downloaded books and a displayed book number to
start conversion. The flow shows the source EPUB and configured audiobook directory,
then prompts for language, engine, target, and voice. Optional speech-profile, chapters,
bitrate, and pause-timing values remain unset, matching the scriptable command defaults.
If a recorded output file already exists for that download, conversion requires
confirmation, with the default set to No. On success, the actual output path is printed
and persisted audiobook records are refreshed. A failed or cancelled conversion
preserves the source EPUB. Routine tests use a fake core boundary and do not render
audio. A real conversion requires a locally available TTSForge engine and model and is
not implied by fixture-test success.

A canonical request identity includes the source hash, core version, language, engine,
target/model, voice, speech-profile hash, chapter selection, and audio settings. A
different voice or speech profile gets a separate TTSForge project and output without
downloading the EPUB again. Repeating the same request reuses the same project and can
resume after failure or cancellation. A second process cannot run the same edition
concurrently; distinct editions have separate locks.

Examples:

```console
ttsforge-library convert ACQUISITION_ID --language en-US --engine kokoro --target en-us-model --voice voice-id --json
ttsforge-library audiobooks --json
```

The JSON result contains lifecycle status, project and output paths, and source/output
hashes. JSON goes to stdout; errors go to stderr. A cancelled or failed conversion
remains resumable and is not listed as complete. If the TTSForge process exits
successfully but the expected output is absent or empty, the edition is recorded as
missing, not complete.

The integrated form uses the same service and options:

```console
ttsforge library convert ACQUISITION_ID --language en-US --engine kokoro --target en-us-model --voice voice-id
```

## Configuration and storage

Use `--config PATH` or `TTSFORGE_LIBRARY_CONFIG` to select a TOML file. Environment
variables override TOML values; command-line configuration overrides both. Supported
storage variables are `TTSFORGE_LIBRARY_ROOT_DIR`, `TTSFORGE_LIBRARY_EBOOK_DIR`,
`TTSFORGE_LIBRARY_AUDIOBOOK_DIR`, `TTSFORGE_LIBRARY_PROJECT_DIR`,
`TTSFORGE_LIBRARY_COVER_CACHE_DIR`, and `TTSFORGE_LIBRARY_CATALOGUE_PATH`. Network
limits can be set with `TTSFORGE_LIBRARY_TIMEOUT_SECONDS`,
`TTSFORGE_LIBRARY_MAX_DOWNLOAD_MIB`, `TTSFORGE_LIBRARY_MAX_ARCHIVE_EXPANSION_MIB`, and
`TTSFORGE_LIBRARY_MAX_RETRIES`.

A minimal config file can move the managed directories and disable a provider:

```toml
schema_version = 1

[storage]
root_dir = "~/Books/TTSForge"
audiobook_dir = "~/Audiobooks"

[providers.standardebooks]
enabled = false
```

Defaults use platform-specific user data, cache, and configuration directories.
`ttsforge-library settings` shows the effective locations. The managed data contains the
catalogue database, downloaded EPUBs and provenance, M4B outputs, TTSForge project
state, and cover cache. Uninstalling the package does not delete these files. Back them
up before manually removing any data directory.

## Offline behavior and troubleshooting

- `search`, `show`, `books`, and `audiobooks` read local state. Run `sync` when you need
  newer provider metadata.
- A provider/network error does not erase the last usable catalogue snapshot. Check
  `providers list` and retry `sync` when the provider is reachable.
- `TTSForge is not installed` means the conversion extra is missing. Install
  `ttsforge-library[conversion]`, or use the shared TTSForge tool installation above.
- A conversion selector error usually means the language, engine, target, or voice ID is
  unavailable in the installed TTSForge environment. Check with the TTSForge catalog
  commands and ensure the required engine/model is installed.
- A speech-profile error means the selected file is missing or changed during
  conversion. Keep the profile in place while rendering and retry with its current
  content.
- A `missing` edition means TTSForge did not leave the expected output after returning.
  Review the project path in `audiobooks --json`, fix the core issue, then rerun the
  same conversion request.
- If conversion is cancelled, rerun the same options to resume. Changing the voice,
  profile content, chapters, or audio settings creates a distinct edition.

## Uninstall

For an isolated uv tool, remove the standalone addon with
`uv tool uninstall ttsforge-library`. If it was installed into the same environment as
TTSForge, uninstall or update that shared tool environment rather than removing TTSForge
unintentionally. For a virtual environment, use `uv pip uninstall ttsforge-library` or
`pip uninstall ttsforge-library`. These commands remove package code only; they do not
delete catalogue data, ebooks, provenance files, TTSForge projects, or audiobook
outputs.

## Provider and core references

- [Project Gutenberg offline catalogs](https://www.gutenberg.org/ebooks/offline_catalogs.html)
- [Project Gutenberg robot access policy](https://www.gutenberg.org/policy/robot_access.html)
- [Standard Ebooks public feeds](https://standardebooks.org/feeds)
- [OPDS 1.2](https://specs.opds.io/opds-1.2)
- [OPDS 2.0](https://specs.opds.io/opds-2.0)
