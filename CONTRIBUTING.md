# Contributing

Thanks for helping out! Bug reports with logs and diagnostics, testing betas on real hardware, and pull requests are all welcome.

## Development setup

The easiest way is the included [dev container](.devcontainer/README.md): open the repository in VS Code and choose **Reopen in Container**. It installs everything with `uv sync --all-groups` and sets up the pre-commit hooks.

Without the dev container, install [uv](https://docs.astral.sh/uv/) and run:

```sh
uv sync --all-groups
uv run prek install
```

## Running Home Assistant with the integration

```sh
scripts/run
```

This starts Home Assistant on port 8123 with its configuration in `config/` (git ignores it) and this integration loaded from `custom_components/`.

## Tests and linting

```sh
uv run pytest tests
uv run prek run --all-files
```

- Pass `tests` to pytest. A bare `pytest` also collects anything under `config/`.
- prek only checks files git knows about, so `git add` new files before running it. Otherwise CI's lint job can fail on files that passed locally.
- Ruff comes from `uv.lock`, so your editor, prek and CI all use the same version.

## Project layout

- `custom_components/nest_protect/`: the Home Assistant integration (config flow, entities, session handling).
- `custom_components/nest_protect/pynest/`: the client for Nest's APIs. `client.py` handles Google sign-in and the REST API (Protects, temperature sensors). `grpc_client.py` handles the gRPC API (Nest x Yale locks).
- `protobuf/`: the `.proto` sources. Regenerate `pynest/protobuf_gen/` with `scripts/generate_protos.py` (see the script's docstring for the protobuf version requirement).
- `chrome_extension/`: the Nest Auth Helper extension that captures sign-in credentials.

## Pull requests

- Target `main`. PRs are squash-merged, so the PR title becomes the commit message.
- Add tests for bug fixes and new behavior.
- Say whether you tested on a real Nest account and with which devices. Many changes can only be fully checked against Nest's live API, so "not tested on hardware" is fine, as long as it's stated.
- Never include credentials, cookies, tokens or unredacted logs in issues or PRs. Diagnostics downloaded from Home Assistant are redacted already.

## Releases (maintainers)

Publish a GitHub release with a `vX.Y.Z` tag (`vX.Y.ZbN` for a beta, marked as pre-release). The release workflow then sets the version in `manifest.json` and `pyproject.toml`, moves the tag to that commit (which is what HACS installs), and attaches the Chrome extension zip. If `main` has moved on since the commit you released, it warns instead of bumping `main`, so bump the version there by hand (`manifest.json`, and `uv version <version>` for `pyproject.toml`).
