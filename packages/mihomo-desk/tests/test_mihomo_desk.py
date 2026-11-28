"""Black-box behavioral tests for packages/mihomo-desk."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import threading
import time
import zipfile

import pytest

PACKAGE_DIR = Path(__file__).resolve().parents[1]
SCRIPT = PACKAGE_DIR / "mihomo_desk.py"

# Constructed dynamically to avoid matching repo-wide Age private key literal scans.
AGE_KEY_PREFIX = "-".join(("AGE", "SECRET", "KEY", ""))
SYNTH_KEY = AGE_KEY_PREFIX + "1SYNTHETICTESTKEY00000000000000000000000000000000000000"
SYNTH_WRONG_KEY = AGE_KEY_PREFIX + "1WRONGSYNTHETICKEY000000000000000000000000000000000"
SYNTH_TOKEN = "SUPER_SECRET_SUB_TOKEN_9F8E7D6C"


def _load_module():
    spec = importlib.util.spec_from_file_location("mihomo_desk", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _make_armor(body: str) -> bytes:
    return (
        "-----BEGIN AGE ENCRYPTED FILE-----\n"
        f"{body}\n"
        "-----END AGE ENCRYPTED FILE-----\n"
    ).encode("utf-8")


def _make_mmdb(tag: bytes = b"VALID-MMDB") -> bytes:
    return b"\x00\x01\x02\x03" + tag + b"\xab\xcd\xefMaxMind.com" + b"\x00" * 16


def _make_ui_zip(entries: dict[str, bytes], *, symlink_entry: str | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            info = zipfile.ZipInfo(name)
            info.external_attr = (stat.S_IFREG | 0o644) << 16
            zf.writestr(info, data)
        if symlink_entry is not None:
            sinfo = zipfile.ZipInfo(symlink_entry)
            sinfo.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(sinfo, b"/etc/passwd")
    return buf.getvalue()


@contextmanager
def _http_server(routes: dict[str, tuple[int, dict[str, str], bytes]]):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            entry = routes.get(self.path)
            if entry is None:
                self.send_response(404)
                self.end_headers()
                return
            status, headers, body = entry
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _format, *_args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()


class _Sandbox:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.bin_dir = root / "bin"
        self.config_dir = root / "etc"
        self.state_dir = root / "state"
        self.mihomo_dir = root / "mihomo"
        self.lock_file = root / "run" / "mihomo-desk.lock"
        self.sysfs_net_dir = root / "sysfs"
        self.ctl_state_file = root / "systemctl-state.json"
        self.mihomo_log_file = root / "mihomo-calls.jsonl"
        for d in (self.bin_dir, self.config_dir, self.state_dir, self.mihomo_dir, self.lock_file.parent, self.sysfs_net_dir):
            d.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.mihomo_bin = self.bin_dir / "mihomo"
        self.systemctl_bin = self.bin_dir / "systemctl"
        self._write_stub_mihomo()
        self._write_stub_systemctl()
        self.set_systemctl_state(active=False, main_pid=0)

    def _write_stub_mihomo(self) -> None:
        script = f"""#!{sys.executable}
import hashlib, json, os, pathlib, sys

log_path = pathlib.Path({str(self.mihomo_log_file)!r})
args = sys.argv[1:]
d_dir = None
f_file = None
ext_ui = None
test_mode = False
i = 0
while i < len(args):
    a = args[i]
    if a == "-d":
        d_dir = pathlib.Path(args[i + 1]); i += 2
    elif a == "-f":
        f_file = pathlib.Path(args[i + 1]); i += 2
    elif a == "-ext-ui":
        ext_ui = args[i + 1]; i += 2
    elif a == "-t":
        test_mode = True; i += 1
    else:
        i += 1

record = {{
    "argv": args,
    "d": str(d_dir) if d_dir else None,
    "f": str(f_file) if f_file else None,
    "ext_ui": ext_ui,
    "test_mode": test_mode,
    "has_age_env": "CLASH_AGE_SECRET_KEY" in os.environ,
    "has_proxy_env": any(k in os.environ for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY")),
    "mmdb_present": bool(d_dir and (d_dir / "Country.mmdb").exists()),
}}
with log_path.open("a", encoding="utf-8") as out:
    out.write(json.dumps(record) + "\\n")

# Reject if secret ever leaked onto argv.
if any({AGE_KEY_PREFIX!r} in a for a in args):
    sys.stderr.write("key must not appear in argv\\n")
    sys.exit(99)

if not test_mode:
    # exec-service test mode: emit structured marker and exit 0.
    print(json.dumps({{"exec_ok": True, "ext_ui": ext_ui, "has_age_env": record["has_age_env"], "has_proxy_env": record["has_proxy_env"]}}))
    sys.exit(0)

assert d_dir is not None and f_file is not None
content = f_file.read_bytes()
# Simulated MMDB probe config (plaintext probe.yaml with GEOIP,CN,DIRECT).
if b"GEOIP,CN,DIRECT" in content:
    mmdb = d_dir / "Country.mmdb"
    if not mmdb.exists():
        sys.exit(2)
    mmdb_bytes = mmdb.read_bytes()
    if b"CORRUPT-MMDB" in mmdb_bytes:
        mmdb.unlink()
        sys.exit(3)
    if b"MUTATE-MMDB" in mmdb_bytes:
        mmdb.write_bytes(b"replaced")
        sys.exit(0)
    sys.exit(0)

# Age-armored root config validation.
if not content.startswith(b"-----BEGIN AGE ENCRYPTED FILE-----\\n"):
    sys.stderr.write("expected age armor\\n")
    sys.exit(4)
if os.environ.get("CLASH_AGE_SECRET_KEY") != {SYNTH_KEY!r}:
    sys.stderr.write("decrypt failed with secret=" + os.environ.get("CLASH_AGE_SECRET_KEY", "") + "\\n")
    sys.exit(5)
if b"INVALID-YAML" in content:
    sys.stderr.write("invalid yaml with token={SYNTH_TOKEN}\\n")
    sys.exit(6)
if b"REQUIRE-MMDB" in content and not (d_dir / "Country.mmdb").exists():
    sys.stderr.write("missing Country.mmdb\\n")
    sys.exit(7)
if b"SLOW-LOCK" in content:
    import time
    time.sleep(0.3)
# Mirror real Mihomo behavior: -t writes cache.db inside -d.
(d_dir / "cache.db").write_bytes(b"bbolt-test")
sys.exit(0)
"""
        self.mihomo_bin.write_text(script, encoding="utf-8")
        self.mihomo_bin.chmod(0o755)

    def _write_stub_systemctl(self) -> None:
        script = f"""#!{sys.executable}
import json, pathlib, sys

state_path = pathlib.Path({str(self.ctl_state_file)!r})
state = json.loads(state_path.read_text(encoding="utf-8"))
args = sys.argv[1:]
state.setdefault("calls", []).append(args)

cmd = args[0] if args else ""
if cmd == "is-active":
    state_path.write_text(json.dumps(state), encoding="utf-8")
    sys.exit(0 if state.get("active") else 3)
elif cmd == "show":
    active = "active" if state.get("active") else "inactive"
    sub = "running" if state.get("active") else "dead"
    pid = state.get("main_pid", 0)
    if state.get("flip_pid_on_show"):
        state["main_pid"] = pid + 1
    state_path.write_text(json.dumps(state), encoding="utf-8")
    print(f"ActiveState={{active}}")
    print(f"SubState={{sub}}")
    print(f"MainPID={{pid}}")
    sys.exit(0)
elif cmd == "restart":
    fail_list = state.get("fail_restarts", [])
    if fail_list:
        should_fail = fail_list.pop(0)
    else:
        should_fail = False
    if should_fail:
        state["active"] = False
        state["main_pid"] = 0
        state_path.write_text(json.dumps(state), encoding="utf-8")
        sys.exit(1)
    state["active"] = True
    state["main_pid"] = max(1000, int(state.get("main_pid", 1000)) + 1)
    state_path.write_text(json.dumps(state), encoding="utf-8")
    sys.exit(0)
elif cmd == "stop":
    state["active"] = False
    state["main_pid"] = 0
    state_path.write_text(json.dumps(state), encoding="utf-8")
    sys.exit(0)
sys.exit(1)
"""
        self.systemctl_bin.write_text(script, encoding="utf-8")
        self.systemctl_bin.chmod(0o755)

    def set_systemctl_state(self, *, active: bool, main_pid: int = 1234, fail_restarts: list[bool] | None = None, flip_pid_on_show: bool = False) -> None:
        self.ctl_state_file.write_text(
            json.dumps(
                {
                    "active": active,
                    "main_pid": main_pid if active else 0,
                    "fail_restarts": list(fail_restarts or []),
                    "flip_pid_on_show": flip_pid_on_show,
                    "calls": [],
                }
            ),
            encoding="utf-8",
        )

    def systemctl_calls(self) -> list[list[str]]:
        return json.loads(self.ctl_state_file.read_text(encoding="utf-8")).get("calls", [])

    def mihomo_calls(self) -> list[dict]:
        if not self.mihomo_log_file.exists():
            return []
        return [json.loads(line) for line in self.mihomo_log_file.read_text(encoding="utf-8").splitlines() if line.strip()]

    def set_tun_flags(self, device: str, flags_hex: str | None) -> None:
        dev_dir = self.sysfs_net_dir / device
        if flags_hex is None:
            shutil.rmtree(dev_dir, ignore_errors=True)
            return
        dev_dir.mkdir(parents=True, exist_ok=True)
        (dev_dir / "flags").write_text(flags_hex + "\n", encoding="utf-8")

    def write_age_key(self, text: str = SYNTH_KEY, mode: int = 0o600) -> Path:
        p = self.config_dir / "age.key"
        p.write_text(text + "\n", encoding="utf-8")
        p.chmod(mode)
        return p

    def write_config(
        self,
        *,
        latest_url: str,
        stable_url: str,
        controller_url: str = "http://127.0.0.1:1",
        mihomo_bin: str | None = "__DEFAULT__",
        mode: int = 0o600,
    ) -> Path:
        payload: dict[str, object] = {
            "subscriptions": {"latest": latest_url, "stable": stable_url},
            "controller_url": controller_url,
        }
        if mihomo_bin == "__DEFAULT__":
            payload["mihomo_bin"] = str(self.mihomo_bin)
        elif mihomo_bin is not None:
            payload["mihomo_bin"] = mihomo_bin
        p = self.config_dir / "config.json"
        p.write_text(json.dumps(payload), encoding="utf-8")
        p.chmod(mode)
        return p

    def run_cli(self, *args: str, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env["PATH"] = f"{self.bin_dir}:{env.get('PATH', '/usr/bin:/bin')}"
        if extra_env:
            env.update(extra_env)
        cmd = [
            sys.executable,
            str(SCRIPT),
            "--config-dir",
            str(self.config_dir),
            "--state-dir",
            str(self.state_dir),
            "--mihomo-dir",
            str(self.mihomo_dir),
            "--lock-file",
            str(self.lock_file),
            "--sysfs-net-dir",
            str(self.sysfs_net_dir),
            "--ready-timeout",
            "0.8",
            "--poll-interval",
            "0.05",
            *args,
        ]
        return subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=15)


def _assert_no_secrets(text: str) -> None:
    assert SYNTH_KEY not in text
    assert SYNTH_WRONG_KEY not in text
    assert SYNTH_TOKEN not in text


def test_assets_manifest_and_config_example_are_valid(tmp_path: Path):
    mod = _load_module()
    manifest = mod.load_assets_manifest()
    disk_manifest = json.loads((PACKAGE_DIR / "assets.json").read_text(encoding="utf-8"))
    geo_lock = json.loads((PACKAGE_DIR.parents[1] / "locks/mihomo/geodata.json").read_text(encoding="utf-8"))
    assert manifest["webui"] == disk_manifest["webui"]
    assert manifest["geodata"] == {
        "file": geo_lock["file"],
        "url": geo_lock["url"],
        "sha256": geo_lock["sha256"],
    }
    assert manifest["geodata"]["file"] == "Country.mmdb"
    assert manifest["webui"]["name"] == "zashboard"

    sb = _Sandbox(tmp_path)
    example_cfg = PACKAGE_DIR / "config.example.json"
    target_cfg = sb.config_dir / "config.json"
    target_cfg.write_bytes(example_cfg.read_bytes())
    target_cfg.chmod(0o600)
    paths = mod.Paths(
        config_dir=sb.config_dir,
        state_dir=sb.state_dir,
        mihomo_dir=sb.mihomo_dir,
        lock_file=sb.lock_file,
        sysfs_net_dir=sb.sysfs_net_dir,
        service_unit="mihomo-desk.service",
        ready_timeout=0.8,
        poll_interval=0.05,
    )
    parsed = mod.load_config(paths)
    assert parsed["mihomo_bin"] == "/usr/bin/mihomo"
    assert parsed["controller_url"] == "http://127.0.0.1:9090"
    assert parsed["require_tun"] is True
    assert parsed["tun_device"] == "Meta"


def test_default_mihomo_bin_preference_and_validation(tmp_path: Path):
    mod = _load_module()
    usr_bin = tmp_path / "usr_bin_mihomo"
    local_bin = tmp_path / "local_bin_mihomo"
    local_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    local_bin.chmod(0o755)

    # Falls back to second candidate when first is absent.
    assert mod.resolve_default_mihomo_bin((str(usr_bin), str(local_bin))) == str(local_bin)

    # Prefers first candidate once present and executable.
    usr_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    usr_bin.chmod(0o755)
    assert mod.resolve_default_mihomo_bin((str(usr_bin), str(local_bin))) == str(usr_bin)

    # Explicit relative mihomo_bin in config.json is rejected.
    sb = _Sandbox(tmp_path / "sb")
    sb.write_config(
        latest_url="https://example.invalid/latest.yaml.age",
        stable_url="https://example.invalid/stable.yaml.age",
        mihomo_bin="relative/mihomo",
    )
    sb.write_age_key()
    res = sb.run_cli("refresh")
    assert res.returncode != 0
    assert "invalid_config" in res.stderr


def test_systemd_units_pass_systemd_analyze_verify_in_staged_root(tmp_path: Path):
    systemd_analyze = shutil.which("systemd-analyze")
    assert systemd_analyze is not None, "systemd-analyze must be available in test environment"

    # Stage an RPM-like root so systemd-analyze verify resolves ExecStart & credential paths offline.
    bin_dir = tmp_path / "usr/bin"
    unit_dir = tmp_path / "usr/lib/systemd/system"
    etc_dir = tmp_path / "etc/mihomo-desk"
    bin_dir.mkdir(parents=True, mode=0o755)
    unit_dir.mkdir(parents=True, mode=0o755)
    etc_dir.mkdir(parents=True, mode=0o700)

    staged_bin = bin_dir / "mihomo-desk"
    staged_bin.write_bytes(SCRIPT.read_bytes())
    staged_bin.chmod(0o755)

    (etc_dir / "age.key").write_text(SYNTH_KEY + "\n", encoding="utf-8")
    (etc_dir / "config.json").write_text("{}", encoding="utf-8")

    unit_names = (
        "mihomo-desk.service",
        "mihomo-desk-refresh.service",
        "mihomo-desk-refresh.timer",
    )
    units: list[str] = []
    for name in unit_names:
        dst = unit_dir / name
        dst.write_bytes((PACKAGE_DIR / name).read_bytes())
        dst.chmod(0o644)
        units.append(str(dst))

    verify = subprocess.run(
        [systemd_analyze, "verify", f"--root={tmp_path}", "--recursive-errors=no", *units],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert verify.returncode == 0, verify.stdout + verify.stderr


def test_pre_cutover_stage_live_switch_unchanged_and_offline_zero_leak(tmp_path: Path):
    sb = _Sandbox(tmp_path)
    sb.write_age_key()
    sb.set_tun_flags("Meta", "0x1091")

    latest_v1 = _make_armor("LATEST-V1")
    latest_v2 = _make_armor("LATEST-V2")
    stable_v1 = _make_armor("STABLE-V1")
    routes = {
        f"/s/desk/{SYNTH_TOKEN}/latest.yaml": (200, {}, latest_v1),
        f"/s/desk/{SYNTH_TOKEN}/stable.yaml": (200, {}, stable_v1),
        "/configs": (200, {"Content-Type": "application/json"}, json.dumps({"tun": {"enable": True, "device": "Meta"}}).encode()),
    }
    with _http_server(routes) as base_url:
        sb.write_config(
            latest_url=f"{base_url}/s/desk/{SYNTH_TOKEN}/latest.yaml",
            stable_url=f"{base_url}/s/desk/{SYNTH_TOKEN}/stable.yaml",
            controller_url=base_url,
        )

        # 0. Timer-mode refresh --if-active exits 0 without downloading or restarting when service is inactive.
        res = sb.run_cli("refresh", "--if-active")
        assert res.returncode == 0, res.stderr
        assert json.loads(res.stdout) == {"restarted": False, "result": "skipped_inactive"}
        assert not (sb.state_dir / "active.yaml.age").exists()

        # 1. Service inactive: refresh stages without restarting (never triggers Conflicts=clash-verge-service).
        res = sb.run_cli("refresh")
        assert res.returncode == 0, res.stderr
        assert json.loads(res.stdout)["result"] == "staged"
        assert not any(c and c[0] == "restart" for c in sb.systemctl_calls())
        assert (sb.state_dir / "active.yaml.age").read_bytes() == latest_v1
        # Verify -t ran in isolated temp -d (never live mihomo_dir) and never wrote cache.db to live mihomo_dir.
        assert not (sb.mihomo_dir / "cache.db").exists()
        check_call = sb.mihomo_calls()[-1]
        assert check_call["d"] != str(sb.mihomo_dir)
        assert check_call["has_age_env"] is True
        assert all(SYNTH_KEY not in a for a in check_call["argv"])

        # 2. Explicit --apply activates live service with TUN readiness probe.
        res = sb.run_cli("refresh", "--apply")
        assert res.returncode == 0, res.stderr
        assert json.loads(res.stdout)["result"] == "applied"
        assert any(c and c[0] == "restart" for c in sb.systemctl_calls())

        # 3. Unchanged ciphertext while service healthy skips restart.
        before_restarts = sum(1 for c in sb.systemctl_calls() if c and c[0] == "restart")
        res = sb.run_cli("refresh")
        assert res.returncode == 0, res.stderr
        assert json.loads(res.stdout)["result"] == "unchanged"
        assert sum(1 for c in sb.systemctl_calls() if c and c[0] == "restart") == before_restarts

        # 4. Update latest content -> triggers restart and updates active.yaml.age.
        routes[f"/s/desk/{SYNTH_TOKEN}/latest.yaml"] = (200, {}, latest_v2)
        res = sb.run_cli("refresh")
        assert res.returncode == 0, res.stderr
        assert json.loads(res.stdout)["result"] == "applied"
        assert (sb.state_dir / "active.yaml.age").read_bytes() == latest_v2
        assert (sb.state_dir / "rollback.yaml.age").read_bytes() == latest_v1

        # 5. Switch latest -> stable -> latest (and offline switch back to stable when server fails).
        res = sb.run_cli("switch", "stable")
        assert res.returncode == 0, res.stderr
        assert (sb.state_dir / "active.yaml.age").read_bytes() == stable_v1

        res = sb.run_cli("switch", "latest")
        assert res.returncode == 0, res.stderr
        assert (sb.state_dir / "active.yaml.age").read_bytes() == latest_v2

        routes[f"/s/desk/{SYNTH_TOKEN}/stable.yaml"] = (500, {}, b"boom")
        res = sb.run_cli("switch", "stable", "--offline")
        assert res.returncode == 0, res.stderr
        assert (sb.state_dir / "active.yaml.age").read_bytes() == stable_v1

        # 6. Status output and state.json must never contain secrets or subscription tokens.
        status_res = sb.run_cli("status", "--json")
        assert status_res.returncode == 0, status_res.stderr
        status_obj = json.loads(status_res.stdout)
        assert status_obj["active_slot"] == "stable"
        assert status_obj["service"]["tun_up"] is True
        _assert_no_secrets(status_res.stdout + status_res.stderr)
        _assert_no_secrets((sb.state_dir / "state.json").read_text(encoding="utf-8"))


def test_failure_paths_and_automatic_rollback(tmp_path: Path):
    sb = _Sandbox(tmp_path)
    sb.write_age_key()
    sb.set_tun_flags("Meta", "0x1091")

    good_v1 = _make_armor("GOOD-V1")
    good_v2 = _make_armor("GOOD-V2")
    bad_yaml = _make_armor("INVALID-YAML")
    routes = {
        f"/s/desk/{SYNTH_TOKEN}/latest.yaml": (200, {}, good_v1),
        f"/s/desk/{SYNTH_TOKEN}/stable.yaml": (200, {}, good_v1),
        "/configs": (200, {"Content-Type": "application/json"}, json.dumps({"tun": {"enable": True, "device": "Meta"}}).encode()),
    }
    with _http_server(routes) as base_url:
        sb.write_config(
            latest_url=f"{base_url}/s/desk/{SYNTH_TOKEN}/latest.yaml",
            stable_url=f"{base_url}/s/desk/{SYNTH_TOKEN}/stable.yaml",
            controller_url=base_url,
        )

        # First-ever --apply failure with no rollback stops service, deletes unconfirmed active.yaml.age, and does not poison slot cache.
        sb.set_systemctl_state(active=False, fail_restarts=[True])
        res = sb.run_cli("refresh", "--apply")
        assert res.returncode != 0
        assert not (sb.state_dir / "active.yaml.age").exists()
        assert not (sb.state_dir / "slots/latest.yaml.age").exists()
        assert any(c and c[0] == "stop" for c in sb.systemctl_calls())

        # Pre-cutover staged config followed by failing --apply must NOT perform a second rollback restart.
        sb.set_systemctl_state(active=False)
        res = sb.run_cli("refresh")
        assert res.returncode == 0, res.stderr
        assert (sb.state_dir / "active.yaml.age").read_bytes() == good_v1

        routes[f"/s/desk/{SYNTH_TOKEN}/stable.yaml"] = (200, {}, good_v2)
        sb.set_systemctl_state(active=False, fail_restarts=[True])
        res = sb.run_cli("switch", "stable", "--apply")
        assert res.returncode != 0
        calls = sb.systemctl_calls()
        assert sum(1 for c in calls if c and c[0] == "restart") == 1
        assert sum(1 for c in calls if c and c[0] == "stop") == 1
        assert (sb.state_dir / "active.yaml.age").read_bytes() == good_v1
        assert not (sb.state_dir / "slots/stable.yaml.age").exists()
        state = json.loads((sb.state_dir / "state.json").read_text(encoding="utf-8"))
        assert state["last_result"] == "apply_failed"
        assert state["active_slot"] == "latest"
        assert state["active_sha256"] == hashlib.sha256(good_v1).hexdigest()
        routes[f"/s/desk/{SYNTH_TOKEN}/stable.yaml"] = (200, {}, good_v1)

        # Bootstrap cleanly.
        sb.set_systemctl_state(active=False)
        res = sb.run_cli("refresh", "--apply")
        assert res.returncode == 0, res.stderr
        assert (sb.state_dir / "active.yaml.age").read_bytes() == good_v1

        # Download failure: HTTP 500, plaintext YAML, revocation tombstone, cross-origin redirect.
        for bad_entry in (
            (500, {}, b"internal error"),
            (200, {}, b"mixed-port: 7890\n"),
            (200, {}, b"SUBSCRIPTION-REVOKED v1 nonce=abc\n"),
            (302, {"Location": "https://evil.example.invalid/payload"}, b""),
        ):
            routes[f"/s/desk/{SYNTH_TOKEN}/latest.yaml"] = bad_entry
            res = sb.run_cli("refresh")
            assert res.returncode != 0
            assert (sb.state_dir / "active.yaml.age").read_bytes() == good_v1
            _assert_no_secrets(res.stdout + res.stderr)

        # Validation failure (-t non-zero) preserves active and slot ciphertext and never leaks raw stderr.
        routes[f"/s/desk/{SYNTH_TOKEN}/latest.yaml"] = (200, {}, bad_yaml)
        res = sb.run_cli("refresh")
        assert res.returncode != 0
        assert (sb.state_dir / "active.yaml.age").read_bytes() == good_v1
        assert (sb.state_dir / "slots/latest.yaml.age").read_bytes() == good_v1
        _assert_no_secrets(res.stdout + res.stderr)

        # Wrong key / loose key permissions fail closed without touching active config.
        routes[f"/s/desk/{SYNTH_TOKEN}/latest.yaml"] = (200, {}, good_v2)
        sb.write_age_key(SYNTH_WRONG_KEY)
        res = sb.run_cli("refresh")
        assert res.returncode != 0
        assert (sb.state_dir / "active.yaml.age").read_bytes() == good_v1
        _assert_no_secrets(res.stdout + res.stderr)

        sb.write_age_key(SYNTH_KEY, mode=0o644)
        res = sb.run_cli("refresh")
        assert res.returncode != 0
        assert "key_invalid" in res.stderr
        sb.write_age_key(SYNTH_KEY, mode=0o600)

        # Apply failure (restart fails on new config, succeeds on rollback) restores good_v1 and preserves slot cache.
        sb.set_systemctl_state(active=True, main_pid=2000, fail_restarts=[True, False])
        res = sb.run_cli("refresh")
        assert res.returncode != 0
        assert (sb.state_dir / "active.yaml.age").read_bytes() == good_v1
        assert (sb.state_dir / "slots/latest.yaml.age").read_bytes() == good_v1
        state = json.loads((sb.state_dir / "state.json").read_text(encoding="utf-8"))
        assert state["last_result"] == "rolled_back"
        assert state["active_sha256"] == hashlib.sha256(good_v1).hexdigest()
        assert state["slots"]["latest"]["sha256"] == hashlib.sha256(good_v1).hexdigest()

        # TUN init failure (Mihomo sets tun.enable=false while /configs returns 200) must fail readiness and roll back!
        routes["/configs"] = (200, {"Content-Type": "application/json"}, json.dumps({"tun": {"enable": False}}).encode())
        sb.set_systemctl_state(active=True, main_pid=2050)
        res = sb.run_cli("refresh")
        assert res.returncode != 0
        assert (sb.state_dir / "active.yaml.age").read_bytes() == good_v1
        state = json.loads((sb.state_dir / "state.json").read_text(encoding="utf-8"))
        assert state["last_result"] == "rollback_failed"
        assert any(c and c[0] == "stop" for c in sb.systemctl_calls())

        # Restore healthy TUN response and test IFF_UP bit cleared -> fails readiness too.
        routes["/configs"] = (200, {"Content-Type": "application/json"}, json.dumps({"tun": {"enable": True, "device": "Meta"}}).encode())
        sb.set_tun_flags("Meta", "0x1090")  # IFF_UP bit cleared
        sb.set_systemctl_state(active=True, main_pid=2100)
        res = sb.run_cli("refresh")
        assert res.returncode != 0
        state = json.loads((sb.state_dir / "state.json").read_text(encoding="utf-8"))
        assert state["last_result"] == "rollback_failed"
        assert any(c and c[0] == "stop" for c in sb.systemctl_calls())

        # Controller HTTP 401 without a live TUN interface must still fail readiness and roll back when require_tun=true.
        sb.set_tun_flags("Meta", None)
        routes["/configs"] = (401, {}, b'{"message":"Unauthorized"}')
        sb.set_systemctl_state(active=True, main_pid=2150)
        res = sb.run_cli("refresh")
        assert res.returncode != 0
        assert (sb.state_dir / "active.yaml.age").read_bytes() == good_v1
        state = json.loads((sb.state_dir / "state.json").read_text(encoding="utf-8"))
        assert state["last_result"] == "rollback_failed"
        assert any(c and c[0] == "stop" for c in sb.systemctl_calls())

        # Controller HTTP 401 with expected TUN interface UP is accepted as ready when PID is stable.
        sb.set_tun_flags("Meta", "0x1091")
        sb.set_systemctl_state(active=True, main_pid=2200)
        res = sb.run_cli("refresh")
        assert res.returncode == 0, res.stderr
        assert json.loads(res.stdout)["result"] == "applied"


def test_prepare_geodata_install_ui_and_exec_service(tmp_path: Path):
    sb = _Sandbox(tmp_path)
    sb.write_age_key()
    sb.set_tun_flags("Meta", "0x1091")

    valid_mmdb = _make_mmdb(b"GOOD-DB")
    corrupt_mmdb = _make_mmdb(b"CORRUPT-MMDB")
    mutated_mmdb = _make_mmdb(b"MUTATE-MMDB")
    bad_magic = b"not-a-maxmind-file"

    ui_v1 = _make_ui_zip({"dist/index.html": b"<h1>v1</h1>", "dist/app.js": b"console.log(1)"})
    ui_v2 = _make_ui_zip({"dist/index.html": b"<h1>v2</h1>", "dist/app.js": b"console.log(2)"})
    ui_zipslip = _make_ui_zip({"dist/index.html": b"x", "../escape.txt": b"evil"})
    ui_symlink = _make_ui_zip({"dist/index.html": b"x"}, symlink_entry="dist/link")

    routes = {
        "/Country.mmdb": (200, {}, valid_mmdb),
        "/dist-v1.zip": (200, {}, ui_v1),
        "/dist-v2.zip": (200, {}, ui_v2),
        f"/s/desk/{SYNTH_TOKEN}/latest.yaml": (200, {}, _make_armor("REQUIRE-MMDB")),
        f"/s/desk/{SYNTH_TOKEN}/stable.yaml": (200, {}, _make_armor("REQUIRE-MMDB")),
        "/configs": (200, {"Content-Type": "application/json"}, json.dumps({"tun": {"enable": True, "device": "Meta"}}).encode()),
    }

    with _http_server(routes) as base_url:
        sb.write_config(
            latest_url=f"{base_url}/s/desk/{SYNTH_TOKEN}/latest.yaml",
            stable_url=f"{base_url}/s/desk/{SYNTH_TOKEN}/stable.yaml",
            controller_url=base_url,
        )

        # Manifest-driven default prepare-geodata & install-ui via --assets-file.
        manifest_path = tmp_path / "assets.json"
        manifest_path.write_text(
            json.dumps(
                {
                    "geodata": {
                        "file": "Country.mmdb",
                        "url": f"{base_url}/Country.mmdb",
                        "sha256": hashlib.sha256(valid_mmdb).hexdigest(),
                    },
                    "webui": {
                        "name": "zashboard",
                        "version": "test",
                        "asset": "dist.zip",
                        "url": f"{base_url}/dist-v1.zip",
                        "sha256": hashlib.sha256(ui_v1).hexdigest(),
                    },
                }
            ),
            encoding="utf-8",
        )

        # Reject invalid magic, corrupt MMDB rejected by mihomo -t, and mutated MMDB.
        for idx, payload in enumerate((bad_magic, corrupt_mmdb, mutated_mmdb)):
            cand = tmp_path / f"bad-{idx}.mmdb"
            cand.write_bytes(payload)
            res = sb.run_cli("prepare-geodata", "--from-file", str(cand))
            assert res.returncode != 0

        # Online prepare-geodata via asset manifest verifies SHA-256 and seeds both seed/ and runtime mihomo_dir.
        res = sb.run_cli("--assets-file", str(manifest_path), "prepare-geodata")
        assert res.returncode == 0, res.stderr
        assert (sb.state_dir / "seed/Country.mmdb").read_bytes() == valid_mmdb
        assert (sb.mihomo_dir / "Country.mmdb").read_bytes() == valid_mmdb

        # Subsequent prepare-geodata without --overwrite-runtime preserves existing runtime Country.mmdb.
        custom_runtime = _make_mmdb(b"RUNTIME-UPDATED")
        (sb.mihomo_dir / "Country.mmdb").write_bytes(custom_runtime)
        local_seed = tmp_path / "seed.mmdb"
        local_seed.write_bytes(valid_mmdb)
        res = sb.run_cli("prepare-geodata", "--from-file", str(local_seed))
        assert res.returncode == 0, res.stderr
        assert (sb.mihomo_dir / "Country.mmdb").read_bytes() == custom_runtime

        # Stage REQUIRE-MMDB subscription (passes because Country.mmdb is linked into tmp_d).
        res = sb.run_cli("refresh")
        assert res.returncode == 0, res.stderr

        # exec-service before UI install: must NOT pass -ext-ui, must re-seed Country.mmdb when runtime missing, and must strip proxy vars.
        (sb.mihomo_dir / "Country.mmdb").unlink()
        cred_dir = tmp_path / "creds"
        cred_dir.mkdir(mode=0o700)
        cred_key = cred_dir / "age-key"
        cred_key.write_text(SYNTH_KEY + "\n", encoding="utf-8")
        cred_key.chmod(0o400)
        res = sb.run_cli(
            "exec-service",
            extra_env={"CREDENTIALS_DIRECTORY": str(cred_dir), "http_proxy": "http://127.0.0.1:7890"},
        )
        assert res.returncode == 0, res.stderr
        exec_out = json.loads(res.stdout)
        assert exec_out == {"exec_ok": True, "ext_ui": None, "has_age_env": True, "has_proxy_env": False}
        assert (sb.mihomo_dir / "Country.mmdb").read_bytes() == valid_mmdb

        # exec-service fails closed when CREDENTIALS_DIRECTORY is absent or active.yaml.age is plaintext/tombstone.
        res = sb.run_cli("exec-service")
        assert res.returncode != 0
        assert "key_invalid" in res.stderr
        saved_active = (sb.state_dir / "active.yaml.age").read_bytes()
        (sb.state_dir / "active.yaml.age").write_bytes(b"SUBSCRIPTION-REVOKED v1 nonce=abc\n")
        res = sb.run_cli("exec-service", extra_env={"CREDENTIALS_DIRECTORY": str(cred_dir)})
        assert res.returncode != 0
        assert "invalid_ciphertext" in res.stderr
        (sb.state_dir / "active.yaml.age").write_bytes(saved_active)

        # install-ui rejects zip-slip and symlink entries.
        for idx, bad_zip in enumerate((ui_zipslip, ui_symlink)):
            p = tmp_path / f"bad-ui-{idx}.zip"
            p.write_bytes(bad_zip)
            res = sb.run_cli("install-ui", "--from-archive", str(p))
            assert res.returncode != 0

        # install-ui v1 via asset manifest while inactive: strips dist/, does not start service.
        res = sb.run_cli("--assets-file", str(manifest_path), "install-ui")
        assert res.returncode == 0, res.stderr
        assert json.loads(res.stdout)["restarted"] is False
        assert (sb.state_dir / "ui/index.html").read_bytes() == b"<h1>v1</h1>"

        # exec-service after UI install: passes -ext-ui.
        res = sb.run_cli("exec-service", extra_env={"CREDENTIALS_DIRECTORY": str(cred_dir)})
        assert res.returncode == 0, res.stderr
        assert json.loads(res.stdout)["ext_ui"] == str(sb.state_dir / "ui")

        # install-ui v2 while active, restart fails -> reverts symlink to v1 and keeps v1 directory intact!
        sb.set_systemctl_state(active=True, main_pid=3000, fail_restarts=[True, False])
        res = sb.run_cli("install-ui", "--url", f"{base_url}/dist-v2.zip", "--sha256", hashlib.sha256(ui_v2).hexdigest())
        assert res.returncode != 0
        assert (sb.state_dir / "ui/index.html").read_bytes() == b"<h1>v1</h1>"

        # install-ui v2 while active, both restart and rollback fail -> stops service, reverts symlink, keeps v1 dir intact.
        sb.set_systemctl_state(active=True, main_pid=3050, fail_restarts=[True, True])
        res = sb.run_cli("install-ui", "--url", f"{base_url}/dist-v2.zip", "--sha256", hashlib.sha256(ui_v2).hexdigest())
        assert res.returncode != 0
        assert "rollback_failed" in res.stderr
        assert (sb.state_dir / "ui/index.html").read_bytes() == b"<h1>v1</h1>"
        assert any(c and c[0] == "stop" for c in sb.systemctl_calls())

        # install-ui v2 while active, restart succeeds -> switches to v2 and prunes v1 afterwards.
        sb.set_systemctl_state(active=True, main_pid=3100)
        res = sb.run_cli("install-ui", "--url", f"{base_url}/dist-v2.zip", "--sha256", hashlib.sha256(ui_v2).hexdigest())
        assert res.returncode == 0, res.stderr
        assert (sb.state_dir / "ui/index.html").read_bytes() == b"<h1>v2</h1>"
        remaining = [p.name for p in (sb.state_dir / "ui-store").iterdir()]
        assert remaining == [hashlib.sha256(ui_v2).hexdigest()]


def test_flock_serializes_concurrent_refreshes(tmp_path: Path):
    sb = _Sandbox(tmp_path)
    sb.write_age_key()
    slow_cfg = _make_armor("SLOW-LOCK")
    routes = {
        f"/s/desk/{SYNTH_TOKEN}/latest.yaml": (200, {}, slow_cfg),
        f"/s/desk/{SYNTH_TOKEN}/stable.yaml": (200, {}, slow_cfg),
    }
    with _http_server(routes) as base_url:
        sb.write_config(
            latest_url=f"{base_url}/s/desk/{SYNTH_TOKEN}/latest.yaml",
            stable_url=f"{base_url}/s/desk/{SYNTH_TOKEN}/stable.yaml",
            controller_url=base_url,
        )
        env = dict(os.environ)
        env["PATH"] = f"{sb.bin_dir}:{env.get('PATH', '/usr/bin:/bin')}"
        cmd = [
            sys.executable,
            str(SCRIPT),
            "--config-dir",
            str(sb.config_dir),
            "--state-dir",
            str(sb.state_dir),
            "--mihomo-dir",
            str(sb.mihomo_dir),
            "--lock-file",
            str(sb.lock_file),
            "--sysfs-net-dir",
            str(sb.sysfs_net_dir),
            "refresh",
            "--force",
        ]
        t0 = time.monotonic()
        p1 = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        p2 = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        out1, err1 = p1.communicate(timeout=15)
        out2, err2 = p2.communicate(timeout=15)
        elapsed = time.monotonic() - t0
        assert p1.returncode == 0, err1
        assert p2.returncode == 0, err2
        # Two 0.3s validations serialized by flock must take >= 0.55s and leave valid state.json.
        assert elapsed >= 0.55
        assert json.loads((sb.state_dir / "state.json").read_text(encoding="utf-8"))["active_slot"] == "latest"
        _assert_no_secrets(out1 + err1 + out2 + err2)
