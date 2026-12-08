"""Minimal repository contract tests complementing shellcheck, actionlint, and hadolint."""

from __future__ import annotations

import json
from pathlib import Path
import re
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
CONTAINERFILES = (
    REPO_ROOT / "images/infra-ci/Containerfile",
    REPO_ROOT / "images/mihomo-ci/Containerfile",
    REPO_ROOT / "images/agent-dev/Containerfile",
)
EXPECTED_IGNORE_RULES: dict[str, list[str]] = {
    "images/infra-ci": ["*", "**", "!Containerfile"],
    "images/mihomo-ci": ["*", "**", "!Containerfile"],
    "images/agent-dev": [
        "*",
        "**",
        "!Containerfile",
        "!sshd_config",
        "!scripts/",
        "scripts/**",
        "!scripts/entrypoint.sh",
        "!scripts/smoke.sh",
        "!scripts/versions.py",
        "!scripts/configure-environment.py",
    ],
}

HOME_PATH_RE = re.compile(r"/home/([A-Za-z0-9._-]+)")
ALLOWED_HOME_USERS = frozenset({"runner", "dev"})
SOURCE_LABEL_RE = re.compile(r"org\.opencontainers\.image\.source=([^\s\"']+)")
PINNED_IMAGE_RE = re.compile(r"^[a-z0-9][a-z0-9./_-]*:[A-Za-z0-9_][A-Za-z0-9_.-]*@sha256:[0-9a-f]{64}$")
ARG_DEF_RE = re.compile(r"^ARG\s+([A-Za-z_][A-Za-z0-9_]*)(?:=(.*))?$")
FROM_RE = re.compile(r"^FROM\s+(?:--platform=\S+\s+)?(\S+)(?:\s+AS\s+(\S+))?$", re.IGNORECASE)
GITHUB_RELEASE_DOWNLOAD_RE = re.compile(
    r"https?://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/releases/download/\S+",
    re.IGNORECASE,
)
CONTAINER_CMD_RE = re.compile(
    r"(?:^|[;&|(\s])(?:sudo\s+(?:-\S+\s+)*)?(?:docker|podman)\s+(?:container\s+|image\s+)?(?:run|create|pull)\b(.*)$"
)
SHELL_TOKEN_RE = re.compile(r"""(?:"[^"]*"|'[^']*'|[^\s"';&|)]+)+""")
CONTAINER_VALUE_FLAGS = frozenset({
    "-e", "--env", "--env-file", "-v", "--volume", "--mount", "--tmpfs",
    "-u", "--user", "-w", "--workdir", "--entrypoint", "--name",
    "--network", "--net", "--pull", "--cgroups", "--cgroupns",
    "--uts", "--ipc", "--pid", "--platform", "-l", "--label",
    "--security-opt", "--cap-add", "--cap-drop", "--device",
    "-p", "--publish", "--expose", "-h", "--hostname", "--add-host",
    "--dns", "--log-driver", "--log-opt", "-m", "--memory", "--cpus",
    "--shm-size", "--ulimit", "--restart", "--cidfile", "--group-add",
    "--authfile", "--arch", "--os", "--variant",
})
FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("RFC1918 10.x IPv4", re.compile(r"\b10\.(?:\d{1,3}\.){2}\d{1,3}\b")),
    ("RFC1918 192.168.x IPv4", re.compile(r"\b192\.168\.\d{1,3}\.\d{1,3}\b")),
    ("RFC1918 172.16-31.x IPv4", re.compile(r"\b172\.(?:1[6-9]|2\d|3[0-1])\.\d{1,3}\.\d{1,3}\b")),
    ("CGNAT 100.64-127.x IPv4", re.compile(r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b")),
    ("Private .arpa domain", re.compile(r"[A-Za-z0-9-]+\.arpa\b", re.IGNORECASE)),
    ("Personal /Users path", re.compile(r"/Users/[a-zA-Z0-9._-]+")),
    ("Host /srv path", re.compile(r"(?<![A-Za-z0-9_])/srv/")),
    ("Runtime /run/secrets path", re.compile(r"/run/secrets/")),
    ("Hardcoded proxy URL", re.compile(r"(?:http|https|all)_proxy\s*=\s*['\"]?https?://", re.IGNORECASE)),
    ("Foreign Jerroro GitHub repo", re.compile(r"github\.com/Jerroro/(?!ci-images\b)[A-Za-z0-9._-]+", re.IGNORECASE)),
    ("Foreign Jerroro repo shorthand", re.compile(r"(?<!users/)\bJerroro/(?!ci-images\b)[A-Za-z0-9._-]+")),
    ("Foreign GHCR image", re.compile(r"ghcr\.io/jerroro/(?!(?:infra-ci|mihomo-ci|agent-dev|\$\{pkg\})\b)[A-Za-z0-9._-]+", re.IGNORECASE)),
    ("GitHub classic PAT", re.compile(r"\bgh[pou]_[A-Za-z0-9]{20,}\b")),
    ("GitHub fine-grained PAT", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("Age private key", re.compile(r"AGE-SECRET-KEY-")),
    ("PEM private key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
)


def _iter_repo_files() -> list[Path]:
    return [
        path
        for path in sorted(REPO_ROOT.rglob("*"))
        if path.is_file() and not {".git", "__pycache__", ".pytest_cache"}.intersection(path.relative_to(REPO_ROOT).parts)
    ]


def _scan_text_for_hygiene_violations(rel: str, text: str) -> list[str]:
    violations: list[str] = []
    for match in HOME_PATH_RE.finditer(text):
        if match.group(1) not in ALLOWED_HOME_USERS:
            line_no = text.count("\n", 0, match.start()) + 1
            violations.append(f"{rel}:{line_no}: matched Personal /home path")
    for label, pattern in FORBIDDEN_PATTERNS:
        for match in pattern.finditer(text):
            line_no = text.count("\n", 0, match.start()) + 1
            violations.append(f"{rel}:{line_no}: matched {label}")
    for match in SOURCE_LABEL_RE.finditer(text):
        if match.group(1) != "https://github.com/Jerroro/ci-images":
            line_no = text.count("\n", 0, match.start()) + 1
            violations.append(f"{rel}:{line_no}: non-canonical org.opencontainers.image.source label")
    return violations


def _extract_container_command_images(text: str) -> list[str]:
    joined = re.sub(r"\\\r?\n", " ", text)
    images: list[str] = []
    for raw_line in joined.splitlines():
        if raw_line.lstrip().startswith("#"):
            continue
        match = CONTAINER_CMD_RE.search(raw_line)
        if not match:
            continue
        tokens = SHELL_TOKEN_RE.findall(match.group(1))
        skip_next = False
        end_of_opts = False
        for tok in tokens:
            if skip_next:
                skip_next = False
                continue
            if not end_of_opts and tok == "--":
                end_of_opts = True
                continue
            if not end_of_opts and tok.startswith("-"):
                if tok in CONTAINER_VALUE_FLAGS:
                    skip_next = True
                continue
            images.append(tok.strip("\"'"))
            break
    return images


class RepositoryContractTests(unittest.TestCase):
    def test_build_context_ignore_files_match_exact_minimal_allowlist(self) -> None:
        for rel_dir, expected_rules in EXPECTED_IGNORE_RULES.items():
            ctx = REPO_ROOT / rel_dir
            c_ignore = ctx / ".containerignore"
            d_ignore = ctx / ".dockerignore"
            self.assertTrue(c_ignore.is_file(), f"Missing {c_ignore}")
            self.assertTrue(d_ignore.is_file(), f"Missing {d_ignore}")
            self.assertEqual(
                c_ignore.read_bytes(),
                d_ignore.read_bytes(),
                f".containerignore and .dockerignore differ in {rel_dir}",
            )
            rules = [
                line.strip()
                for line in c_ignore.read_text(encoding="utf-8").splitlines()
                if line.strip() and not line.lstrip().startswith("#")
            ]
            self.assertEqual(rules, expected_rules, f"Unexpected allowlist rules in {rel_dir}")

    def test_containerfiles_forbid_heredocs_for_buildah_133_parity(self) -> None:
        for path in CONTAINERFILES:
            self.assertNotIn("<<", path.read_text(encoding="utf-8"), f"Dockerfile heredoc forbidden in {path}")

    def test_containerfile_external_images_pin_immutable_sha256_digests(self) -> None:
        for path in CONTAINERFILES:
            rel = path.relative_to(REPO_ROOT)
            global_args: dict[str, str] = {}
            stages: set[str] = {"scratch"}
            seen_from = False
            for line_no, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                if not seen_from and (arg_match := ARG_DEF_RE.match(line)):
                    name, val = arg_match.group(1), (arg_match.group(2) or "").strip().strip("\"'")
                    global_args[name] = val
                    continue
                if from_match := FROM_RE.match(line):
                    seen_from = True
                    ref, alias = from_match.group(1), from_match.group(2)
                    if ref.startswith("${") and ref.endswith("}"):
                        arg_name = ref[2:-1]
                        self.assertIn(arg_name, global_args, f"{rel}:{line_no}: unresolved global ARG {ref}")
                        ref = global_args[arg_name]
                    if ref.lower() not in stages:
                        self.assertRegex(
                            ref,
                            PINNED_IMAGE_RE,
                            f"{rel}:{line_no}: external image must pin tag@sha256:<64-hex>, got {ref!r}",
                        )
                    if alias:
                        stages.add(alias.lower())

    def test_renovate_ignores_mirrored_locks_and_tracks_workflow_image_pins(self) -> None:
        cfg = json.loads((REPO_ROOT / "renovate.json").read_text(encoding="utf-8"))
        self.assertIn(":dependencyDashboard", cfg.get("extends", []))
        self.assertTrue({"dockerfile", "github-actions", "custom.regex"}.issubset(set(cfg.get("enabledManagers", []))))
        self.assertIn("locks/**", cfg.get("ignorePaths", []))
        custom_res = [
            re.compile(re.sub(r"\(\?<([A-Za-z_][A-Za-z0-9_]*)>", r"(?P<\1>", pat))
            for mgr in cfg.get("customManagers", [])
            for pat in mgr.get("matchStrings", [])
        ]
        env_img_re = re.compile(r"^\s*[A-Z0-9_]+_IMAGE:\s*['\"]?(\S+?)['\"]?\s*$", re.MULTILINE)
        for wf_path in sorted((REPO_ROOT / ".github/workflows").glob("*.y*ml")):
            text = wf_path.read_text(encoding="utf-8")
            pins = env_img_re.findall(text)
            for pin in pins:
                self.assertRegex(pin, PINNED_IMAGE_RE, f"{wf_path.name}: unpinned workflow image {pin!r}")
                self.assertTrue(
                    any(pin in m.group(0) and m.groupdict().get("currentDigest") == "sha256:" + pin.rsplit("@sha256:", 1)[1] for rx in custom_res for m in rx.finditer(text)),
                    f"{wf_path.name}: workflow image {pin!r} is not matched by renovate.json customManagers",
                )

    def test_workflow_container_commands_use_tracked_image_variables(self) -> None:
        self.assertEqual(
            _extract_container_command_images(
                'sudo -n podman run --rm --pull=always \\\n  -e "A=1" -v "${PWD}:/src:ro" \\\n  registry.fedoraproject.org/fedora:44 /bin/bash\n'
                'al_cid="$(docker create "$ACTIONLINT_IMAGE")"\n'
            ),
            ["registry.fedoraproject.org/fedora:44", "$ACTIONLINT_IMAGE"],
        )
        env_var_def_re = re.compile(r"^\s*([A-Z0-9_]+_IMAGE):\s*\S+", re.MULTILINE)
        image_var_ref_re = re.compile(r"^\$\{?([A-Z0-9_]+_IMAGE)\}?$")
        for wf_path in sorted((REPO_ROOT / ".github/workflows").glob("*.y*ml")):
            text = wf_path.read_text(encoding="utf-8")
            defined_vars = set(env_var_def_re.findall(text))
            for img_arg in _extract_container_command_images(text):
                self.assertTrue(
                    img_arg.startswith("$"),
                    f"{wf_path.name}: inline container image {img_arg!r} forbidden; bind via a Renovate-tracked *_IMAGE env var",
                )
                if var_match := image_var_ref_re.match(img_arg):
                    self.assertIn(
                        var_match.group(1),
                        defined_vars,
                        f"{wf_path.name}: container image variable {img_arg!r} is not declared in workflow env",
                    )

    def test_images_and_workflows_forbid_ad_hoc_github_release_downloads(self) -> None:
        self.assertIsNotNone(
            GITHUB_RELEASE_DOWNLOAD_RE.search("curl -fsSL https://github.com/rhysd/actionlint/releases/download/v1.7.12/a.tar.gz")
        )
        nix_tarball_re = re.compile(r"https?://releases\.nixos\.org/nix/nix-\S+", re.IGNORECASE)
        # Explicit manual checksum-pinned assets that Renovate cannot re-hash.
        manual_tarball_allowlist = frozenset({"images/infra-ci/Containerfile"})
        violations: list[str] = []
        for subdir in ("images", ".github/workflows"):
            for path in sorted((REPO_ROOT / subdir).rglob("*")):
                if not path.is_file():
                    continue
                rel = str(path.relative_to(REPO_ROOT))
                for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                    if GITHUB_RELEASE_DOWNLOAD_RE.search(line):
                        violations.append(f"{rel}:{line_no}: ad-hoc GitHub release download URL; use multi-stage image @sha256 instead")
                    if nix_tarball_re.search(line) and rel not in manual_tarball_allowlist:
                        violations.append(f"{rel}:{line_no}: unmanaged Nix tarball download URL outside manual allowlist")
        self.assertEqual(violations, [], "Ad-hoc release/tarball downloads found:\n" + "\n".join(violations))

    def test_home_path_allowlist_rejects_suffixed_usernames_without_echoing_matches(self) -> None:
        self.assertEqual(_scan_text_for_hygiene_violations("ok.txt", "/home/runner/run.sh /home/dev/work"), [])
        for bad_sample, forbidden_token in (
            ("/home/dev-build/src", "dev-build"),
            ("/home/runner.local/bin", "runner.local"),
            ("/home/alice/key", "alice"),
        ):
            findings = _scan_text_for_hygiene_violations("sample.txt", bad_sample)
            self.assertEqual(findings, ["sample.txt:1: matched Personal /home path"])
            self.assertNotIn(forbidden_token, findings[0])

    def test_no_private_ips_domains_paths_tokens_or_foreign_repo_urls(self) -> None:
        self_path = Path(__file__).resolve()
        violations: list[str] = []
        for path in _iter_repo_files():
            if path.resolve() == self_path:
                continue
            rel = str(path.relative_to(REPO_ROOT))
            violations.extend(_scan_text_for_hygiene_violations(rel, path.read_text(encoding="utf-8")))
        self.assertEqual(violations, [], "Public-repo hygiene violations:\n" + "\n".join(violations))

    def test_mihomo_desk_assets_uses_geodata_lock_as_single_source_of_truth(self) -> None:
        locked = json.loads((REPO_ROOT / "locks/mihomo/geodata.json").read_text(encoding="utf-8"))
        assets = json.loads((REPO_ROOT / "packages/mihomo-desk/assets.json").read_text(encoding="utf-8"))
        self.assertNotIn(
            "geodata",
            assets,
            "packages/mihomo-desk/assets.json must not duplicate locks/mihomo/geodata.json",
        )
        self.assertEqual(locked.get("file"), "Country.mmdb")
        self.assertTrue(isinstance(locked.get("url"), str) and locked["url"].startswith("https://"))
        self.assertRegex(str(locked.get("sha256", "")), r"^[0-9a-f]{64}$")
        webui = assets.get("webui")
        self.assertIsInstance(webui, dict)
        self.assertTrue(isinstance(webui.get("url"), str) and webui["url"].startswith("https://"))
        self.assertRegex(str(webui.get("sha256", "")), r"^[0-9a-f]{64}$")


if __name__ == "__main__":
    unittest.main()
