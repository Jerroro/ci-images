# ci-images Agent Guidelines

Public repository that builds, smoke-tests, and publishes zero-secret container images (`ghcr.io/jerroro/{infra-ci,mihomo-ci,agent-dev}`) and Fedora `noarch` RPM packages (`mihomo-desk`) on `ubuntu-24.04` runners.

## Repository Layout

- `images/{infra-ci,mihomo-ci,agent-dev}/`: `Containerfile`, provisioning scripts, and strict `.dockerignore` / `.containerignore` allowlists.
- `locks/infra/` & `locks/mihomo/`: Mirrored public dependency lockfiles synced from downstream repositories to pre-bake offline caches.
- `packages/mihomo-desk/`: Standalone Mihomo desktop manager CLI, systemd units, bundled DNF repo definition, asset manifest, Fedora `noarch` RPM spec/build script, and black-box `pytest` suite.
- `tests/test_contracts.py`: Static contract, allowlist parity, geodata manifest parity, and leak checks.
- `.github/workflows/{contracts,build,mihomo-desk}.yml`: Shared contract/hygiene gate, parallel Podman image builds, Fedora RPM build/`dnf upgrade` smoke tests, GHCR image publication, and GitHub Pages static DNF repo deployment.

## Verification Commands

```bash
python3 -m unittest discover -s tests -v
shellcheck images/*/*.sh images/agent-dev/scripts/*.sh packages/mihomo-desk/*.sh
actionlint .github/workflows/*.yml
hadolint images/*/Containerfile
```

## Hard Constraints

- **Public-repo zero-leak boundary**: Never include credentials, tokens, private URLs, internal IP addresses, private hostnames, or topology details in files, comments, commit messages, or image layers.
- **Podman / Buildah compatibility**: Do not use Dockerfile heredocs (`RUN <<EOF`); keep `.dockerignore` and `.containerignore` byte-identical in each image directory.
- **Deterministic & offline-ready images**: Pin external container images by `@sha256` and standalone archive downloads by SHA-256; do not manually edit mirrored files under `locks/` (they are updated from upstream lockfiles and excluded from `renovate.json`); preserve `--network=none --read-only` smoke-test compatibility (including checkpointing Nix SQLite WAL before finalizing `infra-ci`).
- **First-principles implementation**: Derive build steps directly from container/OS primitives and standard linters (`shellcheck`, `actionlint`, `hadolint`) for a single-maintainer setup; replace obsolete scaffolding directly rather than layering defensive wrappers.
- **Black-box contracts, no tombstones**: Keep tests focused on build-context allowlists, leak hygiene, and runtime smoke behavior; do not lock onto incidental script text or retain negative assertions for retired components.
- **Issue & PR workflow (no manual pushes to `main`)**: Develop all changes on a branch or `git worktree` and merge via GitHub PR (`gh pr create`) after `gh pr checks` pass; never commit or push directly to `main` manually. Check related Issues and `git log` / `gh pr` history before changing existing designs, record rationale and verification in the PR body, and clean up merged branches and resolved Issues afterward.
