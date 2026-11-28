# ci-images

Public container image recipes, lockfile snapshots, RPM packages, contract tests, and GitHub Actions workflows for three pre-baked images published to GitHub Container Registry (GHCR) and the `mihomo-desk` Fedora `noarch` RPM repository published via GitHub Pages:

| Image | Registry Reference | Base | Contents |
| --- | --- | --- | --- |
| `infra-ci` | `ghcr.io/jerroro/infra-ci` | `ghcr.io/actions/actions-runner` (pinned `@sha256`) | System CI tools (`nftables`, `iproute2`, `jq`, `PyYAML`, `util-linux`, `shellcheck`), digest-pinned `actionlint`, single-user Nix, and pre-baked upstream `flake.lock` closure (`SQLite` WAL checkpointed for read-only/stateless execution). |
| `mihomo-ci` | `ghcr.io/jerroro/mihomo-ci` | `ghcr.io/actions/actions-runner` (pinned `@sha256`) | Digest-pinned `uv`, locked Python runtime, `mihomo`, `sops`, `actionlint`, `shellcheck`, `Country.mmdb` geodata, offline wheelhouse, and pre-synced locked virtual environment. |
| `agent-dev` | `ghcr.io/jerroro/agent-dev` | `ubuntu:24.04` + multi-stage toolchains (pinned `@sha256`) | Developer environment with Python, Node, Go, Rust, native C/C++ build tools, static linters, coding CLIs, `tini`, and foreground OpenSSH. |

## Packages

- `packages/mihomo-desk/`: Standalone Mihomo desktop subscription, geodata, static WebUI, and systemd service manager packaged as a Fedora `noarch` RPM (`mihomo-desk`) with a bundled `/etc/yum.repos.d/mihomo-desk.repo` (`gpgcheck=0`, HTTPS root of trust). Built, tested (`pytest`), and install/`dnf upgrade`/uninstall smoke-tested in clean `fedora:44` containers by `.github/workflows/mihomo-desk.yml`, and published as a static `createrepo_c` DNF repository to GitHub Pages (`https://jerroro.github.io/ci-images/rpm/`):
  - First-time install: `sudo dnf install https://jerroro.github.io/ci-images/rpm/mihomo-desk.noarch.rpm`
  - Ongoing updates: `sudo dnf upgrade` (monotonic release numbers derived from `git rev-list --count HEAD -- packages/mihomo-desk locks/mihomo/geodata.json`; RPM `Country.mmdb` metadata is merged from `locks/mihomo/geodata.json` at build time)

## Repository Layout

```text
images/
  infra-ci/        # Containerfile, strict allowlist ignore files, provision.sh
  mihomo-ci/       # Containerfile, strict allowlist ignore files, provision.sh
  agent-dev/       # Containerfile, scripts, sshd_config, isolated SSH test, docs
locks/
  infra/           # flake.lock snapshot for pre-baking the Nix store closure
  mihomo/          # pyproject.toml, uv.lock, .python-version, geodata.json
packages/
  mihomo-desk/     # CLI, systemd units, pinned asset manifest, RPM spec, build script, tests
tests/
  test_contracts.py
renovate.json      # Automated digest and tool updates (excluding mirrored locks/)
.github/
  workflows/contracts.yml
  workflows/build.yml
  workflows/mihomo-desk.yml
```

## Automated Build, Lockfile Sync & Dependency Maintenance

1. **Lockfile Sync**: Downstream consumers push updated lockfile snapshots into `locks/infra/` or `locks/mihomo/` on `main` (or trigger `repository_dispatch` with event type `sync-locks` to rebuild lock snapshots already committed on `main`).
2. **Automated Upstream Updates (`renovate.json`)**: Renovate refreshes `@sha256` digests and non-major tool tags across `Containerfile` stages and workflows while ignoring `locks/**` so mirrored lockfiles stay owned by downstream consumers.
3. **Contract Gate (`contracts` job)**: Runs `shellcheck`, digest-pinned `actionlint` and `hadolint`, and `python3 -m unittest discover -s tests -v` on `ubuntu-24.04` to validate shell scripts, workflows, Containerfiles (no heredocs, immutable `@sha256` pins), strict `.containerignore`/`.dockerignore` allowlists, and public-repository leak checks.
4. **Parallel Image Builds & Offline Smoke Tests**: Each affected image builds cleanly (`--pull=always --no-cache`) with Podman on `ubuntu-24.04` and passes strict `--network=none --read-only` smoke tests (plus an isolated loopback SSH/SFTP/recreation check for `agent-dev`).
5. **Immutable Publication**: On `main` (non-PR), images are pushed to `ghcr.io/jerroro/<image>` as `:sha-<commit>` and `:latest` (when HEAD is still current on `main`), emitting the immutable `@sha256:<digest>` pin in the workflow summary for downstream consumers and Renovate digest updates.

## Local Contract Verification

```bash
python3 -m unittest discover -s tests -v
```
