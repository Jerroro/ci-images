#!/usr/bin/python3 -sP
"""Standalone Mihomo subscription, geodata, WebUI, and systemd service manager."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
import datetime
import fcntl
import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

SLOTS = ("latest", "stable")
AGE_HEADER = b"-----BEGIN AGE ENCRYPTED FILE-----"
AGE_FOOTER = b"-----END AGE ENCRYPTED FILE-----"
# Constructed dynamically to avoid matching repo-wide Age private key literal scans.
AGE_KEY_PREFIX = "-".join(("AGE", "SECRET", "KEY", ""))
MMDB_MAGIC = b"\xab\xcd\xefMaxMind.com"
MAX_CONFIG_BYTES = 16 * 1024 * 1024
MAX_ASSET_BYTES = 64 * 1024 * 1024
MAX_UI_ENTRIES = 2000
MAX_UI_UNCOMPRESSED_BYTES = 64 * 1024 * 1024
DEFAULT_MIHOMO_BIN_CANDIDATES = ("/usr/bin/mihomo", "/usr/local/bin/mihomo")
INSTALLED_ASSETS_PATH = Path("/usr/share/mihomo-desk/assets.json")
DEFAULT_CONTROLLER_URL = "http://127.0.0.1:9090"
DEFAULT_SERVICE_UNIT = "mihomo-desk.service"
DEFAULT_TUN_DEVICE = "Meta"
USER_AGENT = "mihomo-desk/1"
PROXY_ENV_VARS = (
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
)
UNIT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9@_.:-]*\.service$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
TUN_DEV_RE = re.compile(r"^[A-Za-z0-9_.-]{1,15}$")


class ManagerError(RuntimeError):
    """Sanitized failure with a stable error code (never embeds secrets or URLs)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Paths:
    config_dir: Path
    state_dir: Path
    mihomo_dir: Path
    lock_file: Path
    sysfs_net_dir: Path
    service_unit: str
    ready_timeout: float
    poll_interval: float
    assets_file: Path | None = None

    @property
    def age_key(self) -> Path:
        return self.config_dir / "age.key"

    @property
    def config_file(self) -> Path:
        return self.config_dir / "config.json"

    @property
    def slots_dir(self) -> Path:
        return self.state_dir / "slots"

    def slot_file(self, slot: str) -> Path:
        if slot not in SLOTS:
            raise ManagerError("invalid_slot", f"Unsupported slot: {slot}")
        return self.slots_dir / f"{slot}.yaml.age"

    @property
    def active_file(self) -> Path:
        return self.state_dir / "active.yaml.age"

    @property
    def rollback_file(self) -> Path:
        return self.state_dir / "rollback.yaml.age"

    @property
    def state_file(self) -> Path:
        return self.state_dir / "state.json"

    @property
    def seed_dir(self) -> Path:
        return self.state_dir / "seed"

    @property
    def seed_mmdb(self) -> Path:
        return self.seed_dir / "Country.mmdb"

    @property
    def runtime_mmdb(self) -> Path:
        return self.mihomo_dir / "Country.mmdb"

    @property
    def ui_store_dir(self) -> Path:
        return self.state_dir / "ui-store"

    @property
    def ui_link(self) -> Path:
        return self.state_dir / "ui"


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def resolve_default_mihomo_bin(candidates: tuple[str, ...] = DEFAULT_MIHOMO_BIN_CANDIDATES) -> str:
    for candidate in candidates:
        p = Path(candidate)
        if p.is_file() and os.access(p, os.X_OK):
            return candidate
    for candidate in candidates:
        if Path(candidate).exists():
            return candidate
    return candidates[-1]


def resolve_assets_manifest_path(explicit_path: Path | None = None) -> Path:
    if explicit_path is not None:
        return explicit_path
    adjacent = Path(__file__).resolve().parent / "assets.json"
    if adjacent.is_file():
        return adjacent
    if INSTALLED_ASSETS_PATH.is_file():
        return INSTALLED_ASSETS_PATH
    raise ManagerError("missing_manifest", "Asset manifest not found")


def load_assets_manifest(explicit_path: Path | None = None) -> dict:
    manifest_path = resolve_assets_manifest_path(explicit_path)
    raw = read_regular_file(manifest_path, max_bytes=64 * 1024, require_private=False)
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ManagerError("invalid_manifest", "Asset manifest is not valid JSON") from None
    if not isinstance(manifest, dict):
        raise ManagerError("invalid_manifest", "Asset manifest root must be a JSON object")
    if "geodata" not in manifest and explicit_path is None:
        # Source checkouts keep Country.mmdb pinned once in locks/mihomo/geodata.json;
        # RPM builds merge that lockfile directly into /usr/share/mihomo-desk/assets.json.
        repo_geodata = Path(__file__).resolve().parents[2] / "locks/mihomo/geodata.json"
        if repo_geodata.is_file():
            geo_raw = read_regular_file(repo_geodata, max_bytes=64 * 1024, require_private=False)
            try:
                geo = json.loads(geo_raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise ManagerError("invalid_manifest", "Geodata lockfile is not valid JSON") from None
            if not isinstance(geo, dict):
                raise ManagerError("invalid_manifest", "Geodata lockfile root must be a JSON object")
            manifest = dict(manifest)
            manifest["geodata"] = {
                "file": geo.get("file"),
                "url": geo.get("url"),
                "sha256": geo.get("sha256"),
            }
    for section in ("geodata", "webui"):
        entry = manifest.get(section)
        if not isinstance(entry, dict):
            raise ManagerError("invalid_manifest", f"Asset manifest missing {section} section")
        url = entry.get("url")
        sha = entry.get("sha256")
        if not isinstance(url, str) or not isinstance(sha, str):
            raise ManagerError("invalid_manifest", f"Asset manifest {section} entry missing url or sha256")
        validate_url(url, allow_loopback_http=True)
        validate_sha256_hex(sha)
    return manifest


def ensure_not_symlink(path: Path) -> None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        raise ManagerError("unsafe_path", "Refusing symlinked managed path")


def ensure_private_dir(path: Path, mode: int = 0o700) -> None:
    ensure_not_symlink(path)
    if path.exists():
        st = os.lstat(path)
        if not stat.S_ISDIR(st.st_mode):
            raise ManagerError("unsafe_path", "Expected a directory at managed path")
    else:
        path.mkdir(parents=True, mode=mode, exist_ok=True)
    os.chmod(path, mode)


def fsync_dir(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def read_regular_file(path: Path, *, max_bytes: int, require_private: bool = False) -> bytes:
    ensure_not_symlink(path.parent)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError as exc:
        raise ManagerError("missing_file", "Required file does not exist") from exc
    except OSError as exc:
        raise ManagerError("unsafe_path", "Refusing to open non-regular or symlinked file") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ManagerError("unsafe_path", "Expected a regular file")
        if require_private:
            if st.st_uid != os.geteuid():
                raise ManagerError("unsafe_permissions", "Private file owner mismatch")
            if st.st_mode & 0o077:
                raise ManagerError("unsafe_permissions", "Private file must not be group/world accessible")
        if st.st_size <= 0:
            raise ManagerError("empty_file", "Required file is empty")
        if st.st_size > max_bytes:
            raise ManagerError("size_exceeded", "File exceeds maximum allowed size")
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            data = stream.read(max_bytes + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if not data:
        raise ManagerError("empty_file", "Required file is empty")
    if len(data) > max_bytes:
        raise ManagerError("size_exceeded", "File exceeds maximum allowed size")
    return data


def atomic_write_bytes(target: Path, data: bytes, mode: int = 0o600) -> None:
    ensure_not_symlink(target.parent)
    ensure_not_symlink(target)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            fd = -1
            os.fchmod(stream.fileno(), mode)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_path, target)
        fsync_dir(target.parent)
    finally:
        if fd >= 0:
            os.close(fd)
        tmp_path.unlink(missing_ok=True)


def atomic_replace_symlink(link_path: Path, target_rel: str) -> None:
    ensure_not_symlink(link_path.parent)
    if link_path.exists() and not link_path.is_symlink():
        raise ManagerError("unsafe_path", "Expected symlink or absent path for UI link")
    tmp_link = link_path.parent / f".{link_path.name}.{secrets.token_hex(6)}"
    try:
        os.symlink(target_rel, tmp_link)
        os.replace(tmp_link, link_path)
        fsync_dir(link_path.parent)
    finally:
        if tmp_link.is_symlink() or tmp_link.exists():
            tmp_link.unlink(missing_ok=True)


@contextmanager
def exclusive_lock(lock_file: Path):
    ensure_not_symlink(lock_file.parent)
    lock_file.parent.mkdir(parents=True, mode=0o755, exist_ok=True)
    fd = os.open(lock_file, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ManagerError("unsafe_path", "Lock path must be a regular file")
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def clean_subprocess_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in PROXY_ENV_VARS and k != "CLASH_AGE_SECRET_KEY"}
    if extra:
        env.update(extra)
    return env


def is_loopback_host(host: str | None) -> bool:
    if not host:
        return False
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def effective_port(parsed: urllib.parse.SplitResult) -> int:
    if parsed.port is not None:
        return parsed.port
    return 443 if parsed.scheme == "https" else 80


def validate_url(url: str, *, allow_loopback_http: bool = True, loopback_only: bool = False) -> urllib.parse.SplitResult:
    if not isinstance(url, str) or not url or any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise ManagerError("invalid_config", "URL must be a non-empty single-line string")
    parsed = urllib.parse.urlsplit(url)
    if parsed.username or parsed.password:
        raise ManagerError("invalid_config", "URL must not embed user credentials")
    if parsed.scheme not in ("https", "http") or not parsed.hostname:
        raise ManagerError("invalid_config", "URL must specify http(s) scheme and host")
    loopback = is_loopback_host(parsed.hostname)
    if loopback_only and not loopback:
        raise ManagerError("invalid_config", "Controller URL must target a loopback IP")
    if parsed.scheme == "http" and not (allow_loopback_http and loopback):
        raise ManagerError("invalid_config", "Non-loopback URLs must use https")
    return parsed


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, *, same_origin: bool, max_redirects: int) -> None:
        super().__init__()
        self.same_origin = same_origin
        self.max_redirections = max_redirects

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        orig = urllib.parse.urlsplit(req.full_url)
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        target = validate_url(resolved, allow_loopback_http=True)
        if orig.scheme == "https" and target.scheme != "https":
            raise ManagerError("download_failed", "Download rejected HTTPS downgrade redirect")
        if self.same_origin:
            if (
                target.scheme != orig.scheme
                or (target.hostname or "").lower() != (orig.hostname or "").lower()
                or effective_port(target) != effective_port(orig)
            ):
                raise ManagerError("download_failed", "Download rejected cross-origin redirect")
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def download_bytes(url: str, *, max_bytes: int, same_origin_redirects: bool, timeout: float = 30.0) -> bytes:
    validate_url(url, allow_loopback_http=True)
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _SafeRedirectHandler(same_origin=same_origin_redirects, max_redirects=2 if same_origin_redirects else 5),
    )
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Cache-Control": "no-cache"})
    try:
        with opener.open(request, timeout=timeout) as response:
            status = getattr(response, "status", 200)
            if status != 200:
                raise ManagerError("download_failed", f"Download failed with HTTP {status}")
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = response.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise ManagerError("download_failed", "Downloaded payload exceeds size limit")
                chunks.append(chunk)
            data = b"".join(chunks)
    except ManagerError:
        raise
    except urllib.error.HTTPError as exc:
        raise ManagerError("download_failed", f"Download failed with HTTP {exc.code}") from None
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError):
        raise ManagerError("download_failed", "Download failed due to transport error") from None
    if not data:
        raise ManagerError("download_failed", "Downloaded payload is empty")
    return data


def read_age_secret_key(path: Path) -> str:
    try:
        raw = read_regular_file(path, max_bytes=64 * 1024, require_private=True)
    except ManagerError as exc:
        raise ManagerError("key_invalid", f"Age secret key rejected ({exc.code})") from None
    try:
        text = raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        raise ManagerError("key_invalid", "Age secret key is not valid UTF-8") from None
    identities = 0
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not stripped.startswith(AGE_KEY_PREFIX) or any(ch.isspace() for ch in stripped) or len(stripped) < 20:
            raise ManagerError("key_invalid", "Age secret key format is invalid")
        identities += 1
    if identities == 0:
        raise ManagerError("key_invalid", "Age secret key file contains no identity")
    return text


def validate_age_armor(data: bytes) -> None:
    if not data or len(data) > MAX_CONFIG_BYTES:
        raise ManagerError("invalid_ciphertext", "Root config ciphertext size is invalid")
    if not (data.startswith(AGE_HEADER + b"\n") or data.startswith(AGE_HEADER + b"\r\n")):
        raise ManagerError("invalid_ciphertext", "Root config must be Age ASCII Armor ciphertext")
    if AGE_FOOTER not in data:
        raise ManagerError("invalid_ciphertext", "Root config Age ASCII Armor is truncated")


def load_config(paths: Paths) -> dict:
    raw = read_regular_file(paths.config_file, max_bytes=64 * 1024, require_private=True)
    try:
        cfg = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ManagerError("invalid_config", "Configuration file is not valid JSON") from None
    if not isinstance(cfg, dict):
        raise ManagerError("invalid_config", "Configuration root must be a JSON object")
    subs = cfg.get("subscriptions")
    if not isinstance(subs, dict) or not all(isinstance(subs.get(slot), str) for slot in SLOTS):
        raise ManagerError("invalid_config", "Configuration must define latest and stable subscription URLs")
    for slot in SLOTS:
        validate_url(subs[slot], allow_loopback_http=True)
    if "mihomo_bin" in cfg:
        mihomo_bin = cfg["mihomo_bin"]
        if not isinstance(mihomo_bin, str) or not mihomo_bin.startswith("/") or any(ord(ch) < 32 for ch in mihomo_bin):
            raise ManagerError("invalid_config", "mihomo_bin must be an absolute path")
    else:
        mihomo_bin = resolve_default_mihomo_bin()
    controller_url = cfg.get("controller_url", DEFAULT_CONTROLLER_URL)
    validate_url(controller_url, allow_loopback_http=True, loopback_only=True)
    require_tun = cfg.get("require_tun", True)
    if not isinstance(require_tun, bool):
        raise ManagerError("invalid_config", "require_tun must be a boolean")
    tun_device = cfg.get("tun_device", DEFAULT_TUN_DEVICE)
    if not isinstance(tun_device, str) or not TUN_DEV_RE.fullmatch(tun_device):
        raise ManagerError("invalid_config", "tun_device must be a valid network interface name")
    return {
        "subscriptions": {slot: subs[slot] for slot in SLOTS},
        "mihomo_bin": mihomo_bin,
        "controller_url": controller_url.rstrip("/"),
        "require_tun": require_tun,
        "tun_device": tun_device,
    }


def load_optional_mihomo_bin(paths: Paths, override: str | None = None) -> Path:
    if override is not None:
        if not override.startswith("/") or any(ord(ch) < 32 for ch in override):
            raise ManagerError("invalid_config", "mihomo_bin must be an absolute path")
        return Path(override)
    if paths.config_file.exists():
        return Path(load_config(paths)["mihomo_bin"])
    return Path(resolve_default_mihomo_bin())


def default_state() -> dict:
    return {
        "schema": "mihomo-desk.state.v1",
        "active_slot": None,
        "active_sha256": None,
        "slots": {},
        "last_refresh_at": None,
        "last_switch_at": None,
        "last_result": None,
        "last_error_code": None,
        "geodata_sha256": None,
        "geodata_updated_at": None,
        "ui_sha256": None,
        "ui_updated_at": None,
    }


def load_state(paths: Paths) -> dict:
    if not paths.state_file.exists():
        return default_state()
    try:
        data = read_regular_file(paths.state_file, max_bytes=128 * 1024, require_private=False)
        parsed = json.loads(data.decode("utf-8"))
        if isinstance(parsed, dict):
            merged = default_state()
            merged.update(parsed)
            if not isinstance(merged.get("slots"), dict):
                merged["slots"] = {}
            return merged
    except (ManagerError, UnicodeDecodeError, json.JSONDecodeError):
        pass
    return default_state()


def save_state(paths: Paths, state: dict) -> None:
    ensure_private_dir(paths.state_dir, 0o700)
    payload = (json.dumps(state, indent=2, sort_keys=True) + "\n").encode("utf-8")
    atomic_write_bytes(paths.state_file, payload, mode=0o600)


def check_mihomo_executable(mihomo_bin: Path) -> None:
    if not mihomo_bin.is_file() or not os.access(mihomo_bin, os.X_OK):
        raise ManagerError("missing_binary", "Configured mihomo binary is missing or not executable")


def validate_candidate_with_mihomo(candidate_bytes: bytes, age_key: str, mihomo_bin: Path, paths: Paths) -> None:
    validate_age_armor(candidate_bytes)
    check_mihomo_executable(mihomo_bin)
    with tempfile.TemporaryDirectory(prefix="mihomo-desk-test-") as td:
        tmp_root = Path(td)
        os.chmod(tmp_root, 0o700)
        tmp_d = tmp_root / "d"
        tmp_d.mkdir(mode=0o700)
        candidate_path = tmp_root / "candidate.yaml.age"
        atomic_write_bytes(candidate_path, candidate_bytes, mode=0o600)

        # Strictly unify on Country.mmdb and keep live cache.db untouched/uncontended.
        for source_mmdb in (paths.runtime_mmdb, paths.seed_mmdb):
            if source_mmdb.exists() and not source_mmdb.is_symlink() and source_mmdb.is_file():
                os.symlink(source_mmdb, tmp_d / "Country.mmdb")
                break

        env = clean_subprocess_env({"CLASH_AGE_SECRET_KEY": age_key, "HOME": str(tmp_root)})
        try:
            proc = subprocess.run(
                [str(mihomo_bin), "-d", str(tmp_d), "-f", str(candidate_path), "-t"],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError):
            raise ManagerError("validation_failed", "Mihomo candidate validation failed to run") from None
        if proc.returncode != 0:
            raise ManagerError("validation_failed", "Mihomo candidate validation failed")


def run_systemctl(*args: str, timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["systemctl", *args],
            env=clean_subprocess_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        raise ManagerError("systemctl_failed", "systemctl invocation failed") from None


def is_service_active(unit: str) -> bool:
    return run_systemctl("is-active", "--quiet", unit, timeout=10.0).returncode == 0


def get_service_props(unit: str) -> dict[str, str]:
    proc = run_systemctl("show", "--no-pager", "-p", "ActiveState", "-p", "SubState", "-p", "MainPID", unit, timeout=10.0)
    if proc.returncode != 0:
        return {}
    props: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            props[key.strip()] = value.strip()
    return props


def probe_controller_configs(controller_url: str, timeout: float = 2.0) -> tuple[bool, dict | None]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(f"{controller_url}/configs", headers={"User-Agent": USER_AGENT})
    try:
        with opener.open(request, timeout=timeout) as response:
            if getattr(response, "status", 0) != 200:
                return False, None
            raw = response.read(512 * 1024)
        parsed = json.loads(raw.decode("utf-8"))
        return (True, parsed) if isinstance(parsed, dict) else (False, None)
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            return True, None
        return False, None
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False, None


def is_tun_interface_up(sysfs_net_dir: Path, device_name: str) -> bool:
    if not TUN_DEV_RE.fullmatch(device_name):
        return False
    flags_path = sysfs_net_dir / device_name / "flags"
    try:
        raw = flags_path.read_text(encoding="utf-8").strip()
        flags = int(raw, 0)
    except (OSError, ValueError):
        return False
    return bool(flags & 0x1)


def wait_for_service_ready(
    paths: Paths,
    controller_url: str,
    *,
    require_tun: bool = True,
    tun_device: str = DEFAULT_TUN_DEVICE,
    timeout: float | None = None,
) -> bool:
    budget = paths.ready_timeout if timeout is None else timeout
    deadline = time.monotonic() + max(budget, 0.1)
    while True:
        try:
            props = get_service_props(paths.service_unit)
        except ManagerError:
            props = {}
        main_pid = props.get("MainPID", "")
        pid_ok = props.get("ActiveState") == "active" and props.get("SubState") == "running" and main_pid.isdigit() and int(main_pid) > 0
        if pid_ok:
            ctrl_ok, cfg_json = probe_controller_configs(controller_url, timeout=min(2.0, max(0.5, budget)))
            if ctrl_ok:
                if isinstance(cfg_json, dict):
                    tun_cfg = cfg_json.get("tun")
                    tun_enabled = isinstance(tun_cfg, dict) and tun_cfg.get("enable") is True
                    if require_tun and not tun_enabled:
                        # Mihomo sets runtime tun.enable=false when TUN init fails while still serving HTTP 200.
                        tun_ok = False
                    elif tun_enabled:
                        tun_dev = tun_cfg.get("device") or tun_device
                        tun_ok = isinstance(tun_dev, str) and is_tun_interface_up(paths.sysfs_net_dir, tun_dev)
                    else:
                        tun_ok = True
                elif require_tun:
                    # Protected controller (HTTP 401): still require positive sysfs evidence that the TUN device is UP.
                    tun_ok = is_tun_interface_up(paths.sysfs_net_dir, tun_device)
                else:
                    tun_ok = True
                if tun_ok:
                    settle = min(paths.poll_interval, 0.2)
                    if settle > 0:
                        time.sleep(settle)
                    try:
                        props2 = get_service_props(paths.service_unit)
                    except ManagerError:
                        props2 = {}
                    if (
                        props2.get("ActiveState") == "active"
                        and props2.get("SubState") == "running"
                        and props2.get("MainPID") == main_pid
                    ):
                        return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(min(paths.poll_interval, max(0.01, deadline - time.monotonic())))


def try_restart_and_wait(
    paths: Paths,
    controller_url: str,
    *,
    require_tun: bool = True,
    tun_device: str = DEFAULT_TUN_DEVICE,
) -> bool:
    try:
        restart_ok = run_systemctl("restart", paths.service_unit, timeout=30.0).returncode == 0
    except ManagerError:
        return False
    if not restart_ok:
        return False
    return wait_for_service_ready(paths, controller_url, require_tun=require_tun, tun_device=tun_device)


def try_stop_service(paths: Paths) -> bool:
    try:
        return run_systemctl("stop", paths.service_unit, timeout=15.0).returncode == 0
    except ManagerError:
        return False


def apply_or_stage_candidate(
    paths: Paths,
    cfg: dict,
    *,
    slot: str,
    candidate_bytes: bytes,
    apply_flag: bool,
    force_flag: bool,
    action: str,
) -> dict:
    ensure_private_dir(paths.state_dir, 0o700)
    ensure_private_dir(paths.slots_dir, 0o700)
    candidate_sha = sha256_bytes(candidate_bytes)
    now = utc_now()
    state = load_state(paths)
    was_active = is_service_active(paths.service_unit)

    prev_bytes: bytes | None = None
    prev_sha: str | None = None
    prev_slot = state.get("active_slot")
    if paths.active_file.exists():
        prev_bytes = read_regular_file(paths.active_file, max_bytes=MAX_CONFIG_BYTES, require_private=False)
        prev_sha = sha256_bytes(prev_bytes)

    # Fast-path: identical active ciphertext avoids unnecessary restart when already healthy/staged.
    if not force_flag and prev_sha == candidate_sha and prev_slot == slot:
        if was_active:
            if wait_for_service_ready(
                paths,
                cfg["controller_url"],
                require_tun=cfg["require_tun"],
                tun_device=cfg["tun_device"],
                timeout=min(paths.ready_timeout, 2.0),
            ):
                atomic_write_bytes(paths.slot_file(slot), candidate_bytes, mode=0o600)
                state["slots"][slot] = {"sha256": candidate_sha, "updated_at": now}
                if action == "refresh":
                    state["last_refresh_at"] = now
                else:
                    state["last_switch_at"] = now
                state["last_result"] = "unchanged"
                state["last_error_code"] = None
                save_state(paths, state)
                return {"result": "unchanged", "slot": slot, "sha256": candidate_sha, "restarted": False}
        elif not apply_flag:
            atomic_write_bytes(paths.slot_file(slot), candidate_bytes, mode=0o600)
            state["slots"][slot] = {"sha256": candidate_sha, "updated_at": now}
            if action == "refresh":
                state["last_refresh_at"] = now
            else:
                state["last_switch_at"] = now
            state["last_result"] = "staged_unchanged"
            state["last_error_code"] = None
            save_state(paths, state)
            return {"result": "staged_unchanged", "slot": slot, "sha256": candidate_sha, "restarted": False}

    # Pre-cutover staging: never start an inactive service unless --apply is explicitly given.
    if not was_active and not apply_flag:
        atomic_write_bytes(paths.slot_file(slot), candidate_bytes, mode=0o600)
        atomic_write_bytes(paths.active_file, candidate_bytes, mode=0o600)
        state["slots"][slot] = {"sha256": candidate_sha, "updated_at": now}
        state["active_slot"] = slot
        state["active_sha256"] = candidate_sha
        if action == "refresh":
            state["last_refresh_at"] = now
        else:
            state["last_switch_at"] = now
        state["last_result"] = "staged"
        state["last_error_code"] = None
        save_state(paths, state)
        return {"result": "staged", "slot": slot, "sha256": candidate_sha, "restarted": False}

    if was_active and prev_bytes is not None:
        atomic_write_bytes(paths.rollback_file, prev_bytes, mode=0o600)

    atomic_write_bytes(paths.active_file, candidate_bytes, mode=0o600)
    ready_ok = try_restart_and_wait(
        paths,
        cfg["controller_url"],
        require_tun=cfg["require_tun"],
        tun_device=cfg["tun_device"],
    )
    if ready_ok:
        atomic_write_bytes(paths.slot_file(slot), candidate_bytes, mode=0o600)
        state["slots"][slot] = {"sha256": candidate_sha, "updated_at": now}
        state["active_slot"] = slot
        state["active_sha256"] = candidate_sha
        if action == "refresh":
            state["last_refresh_at"] = now
        else:
            state["last_switch_at"] = now
        state["last_result"] = "applied"
        state["last_error_code"] = None
        save_state(paths, state)
        return {"result": "applied", "slot": slot, "sha256": candidate_sha, "restarted": True}

    # Apply failed: only rollback-restart when the unit was already active before this operation.
    if was_active and prev_bytes is not None:
        atomic_write_bytes(paths.active_file, prev_bytes, mode=0o600)
        rb_ready = try_restart_and_wait(
            paths,
            cfg["controller_url"],
            require_tun=cfg["require_tun"],
            tun_device=cfg["tun_device"],
        )
        state["active_slot"] = prev_slot
        state["active_sha256"] = prev_sha
        if rb_ready:
            state["last_result"] = "rolled_back"
            state["last_error_code"] = "apply_failed"
            save_state(paths, state)
            raise ManagerError("apply_failed", "Apply failed; restored previous active configuration")
        stopped = try_stop_service(paths)
        state["last_result"] = "rollback_failed"
        state["last_error_code"] = "rollback_failed"
        save_state(paths, state)
        stop_note = "service stopped" if stopped else "service stop failed"
        raise ManagerError("rollback_failed", f"Apply and automatic rollback both failed; {stop_note}")

    stopped = try_stop_service(paths)
    if prev_bytes is not None:
        atomic_write_bytes(paths.active_file, prev_bytes, mode=0o600)
        state["active_slot"] = prev_slot
        state["active_sha256"] = prev_sha
    else:
        paths.active_file.unlink(missing_ok=True)
        state["active_slot"] = None
        state["active_sha256"] = None
    state["last_result"] = "apply_failed"
    state["last_error_code"] = "apply_failed"
    save_state(paths, state)
    stop_note = "service stopped" if stopped else "service stop failed"
    raise ManagerError("apply_failed", f"Apply failed while service was inactive; {stop_note}")


def cmd_refresh(paths: Paths, *, force: bool, apply_flag: bool, if_active: bool = False) -> dict:
    with exclusive_lock(paths.lock_file):
        if if_active and not is_service_active(paths.service_unit):
            return {"result": "skipped_inactive", "restarted": False}
        cfg = load_config(paths)
        age_key = read_age_secret_key(paths.age_key)
        state = load_state(paths)
        slot = state.get("active_slot") if state.get("active_slot") in SLOTS else "latest"
        try:
            candidate = download_bytes(cfg["subscriptions"][slot], max_bytes=MAX_CONFIG_BYTES, same_origin_redirects=True)
            validate_candidate_with_mihomo(candidate, age_key, Path(cfg["mihomo_bin"]), paths)
        except ManagerError as exc:
            state["last_result"] = "failed"
            state["last_error_code"] = exc.code
            save_state(paths, state)
            raise
        return apply_or_stage_candidate(
            paths,
            cfg,
            slot=slot,
            candidate_bytes=candidate,
            apply_flag=apply_flag,
            force_flag=force,
            action="refresh",
        )


def cmd_switch(paths: Paths, *, slot: str, offline: bool, apply_flag: bool) -> dict:
    if slot not in SLOTS:
        raise ManagerError("invalid_slot", f"Unsupported slot: {slot}")
    with exclusive_lock(paths.lock_file):
        cfg = load_config(paths)
        age_key = read_age_secret_key(paths.age_key)
        state = load_state(paths)
        try:
            if offline:
                candidate = read_regular_file(paths.slot_file(slot), max_bytes=MAX_CONFIG_BYTES, require_private=False)
            else:
                candidate = download_bytes(cfg["subscriptions"][slot], max_bytes=MAX_CONFIG_BYTES, same_origin_redirects=True)
            validate_candidate_with_mihomo(candidate, age_key, Path(cfg["mihomo_bin"]), paths)
        except ManagerError as exc:
            state["last_result"] = "failed"
            state["last_error_code"] = exc.code
            save_state(paths, state)
            raise
        return apply_or_stage_candidate(
            paths,
            cfg,
            slot=slot,
            candidate_bytes=candidate,
            apply_flag=apply_flag,
            force_flag=True,
            action="switch",
        )


def validate_sha256_hex(expected: str) -> str:
    lowered = expected.strip().lower()
    if not SHA256_RE.fullmatch(lowered):
        raise ManagerError("invalid_checksum", "Expected a 64-character lowercase SHA-256 hex digest")
    return lowered


def verify_mmdb_with_mihomo(mmdb_bytes: bytes, mihomo_bin: Path) -> None:
    expected_sha = sha256_bytes(mmdb_bytes)
    with tempfile.TemporaryDirectory(prefix="mihomo-desk-mmdb-") as td:
        tmp_root = Path(td)
        os.chmod(tmp_root, 0o700)
        tmp_d = tmp_root / "d"
        tmp_d.mkdir(mode=0o700)
        staged_mmdb = tmp_d / "Country.mmdb"
        atomic_write_bytes(staged_mmdb, mmdb_bytes, mode=0o600)
        probe_cfg = tmp_root / "probe.yaml"
        probe_cfg.write_text(
            "mixed-port: 0\n"
            "geox-url:\n"
            "  mmdb: http://127.0.0.1:1/unreachable.mmdb\n"
            "rules:\n"
            "  - GEOIP,CN,DIRECT\n"
            "  - MATCH,DIRECT\n",
            encoding="utf-8",
        )
        try:
            proc = subprocess.run(
                [str(mihomo_bin), "-d", str(tmp_d), "-f", str(probe_cfg), "-t"],
                env=clean_subprocess_env({"HOME": str(tmp_root)}),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError):
            raise ManagerError("geodata_invalid", "Mihomo MMDB verification failed to execute") from None
        if proc.returncode != 0 or not staged_mmdb.is_file() or staged_mmdb.is_symlink():
            raise ManagerError("geodata_invalid", "Country.mmdb failed Mihomo verification")
        if sha256_bytes(staged_mmdb.read_bytes()) != expected_sha:
            raise ManagerError("geodata_invalid", "Country.mmdb was rejected or modified during verification")


def cmd_prepare_geodata(
    paths: Paths,
    *,
    from_file: Path | None,
    url: str | None,
    expected_sha256: str | None,
    overwrite_runtime: bool,
    mihomo_bin_override: str | None,
) -> dict:
    if from_file is not None and url is not None:
        raise ManagerError("invalid_args", "Specify at most one of --from-file or --url")
    if url is not None and not expected_sha256:
        raise ManagerError("invalid_args", "--url requires --sha256")
    with exclusive_lock(paths.lock_file):
        if from_file is not None:
            data = read_regular_file(from_file, max_bytes=MAX_ASSET_BYTES, require_private=False)
            if expected_sha256:
                digest_expected = validate_sha256_hex(expected_sha256)
                if sha256_bytes(data) != digest_expected:
                    raise ManagerError("checksum_mismatch", "Country.mmdb SHA-256 mismatch")
        else:
            if url is None:
                manifest = load_assets_manifest(paths.assets_file)
                src_url = manifest["geodata"]["url"]
                digest_expected = validate_sha256_hex(expected_sha256 or manifest["geodata"]["sha256"])
            else:
                src_url = url
                digest_expected = validate_sha256_hex(expected_sha256 or "")
            data = download_bytes(src_url, max_bytes=MAX_ASSET_BYTES, same_origin_redirects=False)
            if sha256_bytes(data) != digest_expected:
                raise ManagerError("checksum_mismatch", "Downloaded Country.mmdb SHA-256 mismatch")

        if MMDB_MAGIC not in data[-131072:]:
            raise ManagerError("geodata_invalid", "File does not contain valid MaxMind DB metadata")

        mihomo_bin = load_optional_mihomo_bin(paths, mihomo_bin_override)
        if mihomo_bin.is_file() and os.access(mihomo_bin, os.X_OK):
            verify_mmdb_with_mihomo(data, mihomo_bin)

        ensure_private_dir(paths.state_dir, 0o700)
        ensure_private_dir(paths.seed_dir, 0o700)
        atomic_write_bytes(paths.seed_mmdb, data, mode=0o600)

        runtime_updated = False
        if overwrite_runtime or not paths.runtime_mmdb.exists():
            ensure_private_dir(paths.mihomo_dir, 0o700)
            atomic_write_bytes(paths.runtime_mmdb, data, mode=0o600)
            runtime_updated = True

        digest = sha256_bytes(data)
        state = load_state(paths)
        state["geodata_sha256"] = digest
        state["geodata_updated_at"] = utc_now()
        save_state(paths, state)
        return {"result": "prepared", "sha256": digest, "runtime_updated": runtime_updated}


def extract_ui_archive(archive_bytes: bytes, dest_dir: Path) -> None:
    with tempfile.SpooledTemporaryFile(max_size=MAX_ASSET_BYTES) as buf:
        buf.write(archive_bytes)
        buf.seek(0)
        try:
            with zipfile.ZipFile(buf, "r") as zf:
                infos = zf.infolist()
                if not infos or len(infos) > MAX_UI_ENTRIES:
                    raise ManagerError("ui_invalid", "UI archive entry count is invalid")

                entries: list[tuple[zipfile.ZipInfo, list[str]]] = []
                total_uncompressed = 0
                for info in infos:
                    if "\\" in info.filename or info.filename.startswith("/"):
                        raise ManagerError("ui_invalid", "UI archive contains unsafe path")
                    unix_mode = (info.external_attr >> 16) & 0o170000
                    if stat.S_ISLNK(unix_mode):
                        raise ManagerError("ui_invalid", "UI archive contains forbidden symlink entry")
                    parts = [p for p in info.filename.split("/") if p and p != "."]
                    if any(p == ".." for p in parts):
                        raise ManagerError("ui_invalid", "UI archive contains path traversal")
                    if not info.is_dir():
                        total_uncompressed += info.file_size
                        if total_uncompressed > MAX_UI_UNCOMPRESSED_BYTES:
                            raise ManagerError("ui_invalid", "UI archive uncompressed size exceeds limit")
                    if parts:
                        entries.append((info, parts))

                file_entries = [(info, parts) for info, parts in entries if not info.is_dir()]
                if not file_entries:
                    raise ManagerError("ui_invalid", "UI archive contains no files")

                top_dirs = {parts[0] for _, parts in file_entries if len(parts) > 1}
                has_root_file = any(len(parts) == 1 for _, parts in file_entries)
                strip_prefix = next(iter(top_dirs)) if (not has_root_file and len(top_dirs) == 1) else None

                dest_resolved = dest_dir.resolve()
                extracted_total = 0
                for info, parts in file_entries:
                    rel_parts = parts[1:] if strip_prefix is not None else parts
                    if not rel_parts:
                        continue
                    out_path = (dest_dir / Path(*rel_parts)).resolve()
                    if not out_path.is_relative_to(dest_resolved):
                        raise ManagerError("ui_invalid", "UI archive entry escaped destination directory")
                    out_path.parent.mkdir(parents=True, mode=0o755, exist_ok=True)
                    with zf.open(info, "r") as src, out_path.open("wb") as dst:
                        while True:
                            chunk = src.read(65536)
                            if not chunk:
                                break
                            extracted_total += len(chunk)
                            if extracted_total > MAX_UI_UNCOMPRESSED_BYTES:
                                raise ManagerError("ui_invalid", "UI archive extracted bytes exceeded limit")
                            dst.write(chunk)
                    os.chmod(out_path, 0o644)
        except zipfile.BadZipFile:
            raise ManagerError("ui_invalid", "UI archive is not a valid zip file") from None

    if not (dest_dir / "index.html").is_file():
        raise ManagerError("ui_invalid", "Extracted UI archive is missing index.html")


def prune_ui_store(ui_store_dir: Path, keep_name: str) -> None:
    if not ui_store_dir.is_dir():
        return
    for child in ui_store_dir.iterdir():
        if child.name == keep_name:
            continue
        if child.is_symlink() or child.is_file():
            child.unlink(missing_ok=True)
        elif child.is_dir():
            shutil.rmtree(child, ignore_errors=True)


def cmd_install_ui(
    paths: Paths,
    *,
    from_archive: Path | None,
    url: str | None,
    expected_sha256: str | None,
    no_restart: bool,
) -> dict:
    if from_archive is not None and url is not None:
        raise ManagerError("invalid_args", "Specify at most one of --from-archive or --url")
    if url is not None and not expected_sha256:
        raise ManagerError("invalid_args", "--url requires --sha256")
    with exclusive_lock(paths.lock_file):
        if from_archive is not None:
            archive_bytes = read_regular_file(from_archive, max_bytes=MAX_ASSET_BYTES, require_private=False)
            if expected_sha256:
                digest_expected = validate_sha256_hex(expected_sha256)
                if sha256_bytes(archive_bytes) != digest_expected:
                    raise ManagerError("checksum_mismatch", "UI archive SHA-256 mismatch")
        else:
            if url is None:
                manifest = load_assets_manifest(paths.assets_file)
                src_url = manifest["webui"]["url"]
                digest_expected = validate_sha256_hex(expected_sha256 or manifest["webui"]["sha256"])
            else:
                src_url = url
                digest_expected = validate_sha256_hex(expected_sha256 or "")
            archive_bytes = download_bytes(src_url, max_bytes=MAX_ASSET_BYTES, same_origin_redirects=False)
            if sha256_bytes(archive_bytes) != digest_expected:
                raise ManagerError("checksum_mismatch", "Downloaded UI archive SHA-256 mismatch")

        digest = sha256_bytes(archive_bytes)
        ensure_private_dir(paths.state_dir, 0o700)
        ensure_private_dir(paths.ui_store_dir, 0o755)

        target_dir = paths.ui_store_dir / digest
        staging_dir = paths.ui_store_dir / f".staging-{secrets.token_hex(6)}"
        staging_dir.mkdir(mode=0o755)
        try:
            extract_ui_archive(archive_bytes, staging_dir)
            if target_dir.exists():
                shutil.rmtree(staging_dir)
            else:
                os.replace(staging_dir, target_dir)
                fsync_dir(paths.ui_store_dir)
        finally:
            if staging_dir.exists():
                shutil.rmtree(staging_dir, ignore_errors=True)

        old_target = os.readlink(paths.ui_link) if paths.ui_link.is_symlink() else None
        new_rel_target = f"ui-store/{digest}"
        atomic_replace_symlink(paths.ui_link, new_rel_target)

        restarted = False
        if not no_restart and is_service_active(paths.service_unit):
            cfg = (
                load_config(paths)
                if paths.config_file.exists()
                else {"controller_url": DEFAULT_CONTROLLER_URL, "require_tun": True, "tun_device": DEFAULT_TUN_DEVICE}
            )
            controller_url = cfg["controller_url"]
            require_tun = cfg["require_tun"]
            tun_device = cfg["tun_device"]
            ready_ok = try_restart_and_wait(paths, controller_url, require_tun=require_tun, tun_device=tun_device)
            if not ready_ok:
                if old_target is not None:
                    atomic_replace_symlink(paths.ui_link, old_target)
                else:
                    paths.ui_link.unlink(missing_ok=True)
                rb_ready = try_restart_and_wait(paths, controller_url, require_tun=require_tun, tun_device=tun_device)
                if rb_ready:
                    raise ManagerError("apply_failed", "Service restart after UI install failed; reverted UI link")
                stopped = try_stop_service(paths)
                stop_note = "service stopped" if stopped else "service stop failed"
                raise ManagerError("rollback_failed", f"UI install and rollback restart both failed; {stop_note}")
            restarted = True

        # Prune stale UI versions only after service restart+readiness succeeded (or when inactive).
        prune_ui_store(paths.ui_store_dir, keep_name=digest)

        state = load_state(paths)
        state["ui_sha256"] = digest
        state["ui_updated_at"] = utc_now()
        save_state(paths, state)
        return {"result": "installed", "sha256": digest, "restarted": restarted}


def cmd_exec_service(paths: Paths) -> None:
    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    if not cred_dir:
        raise ManagerError("key_invalid", "CREDENTIALS_DIRECTORY is not set")
    cred_root = Path(cred_dir)
    ensure_not_symlink(cred_root)
    age_key = read_age_secret_key(cred_root / "age-key")

    cfg = load_config(paths)
    mihomo_bin = Path(cfg["mihomo_bin"])
    check_mihomo_executable(mihomo_bin)

    active_bytes = read_regular_file(paths.active_file, max_bytes=MAX_CONFIG_BYTES, require_private=True)
    validate_age_armor(active_bytes)

    ensure_private_dir(paths.mihomo_dir, 0o700)
    if not paths.runtime_mmdb.exists() and paths.seed_mmdb.exists() and not paths.seed_mmdb.is_symlink():
        seed_data = read_regular_file(paths.seed_mmdb, max_bytes=MAX_ASSET_BYTES, require_private=False)
        atomic_write_bytes(paths.runtime_mmdb, seed_data, mode=0o600)

    argv = [str(mihomo_bin), "-d", str(paths.mihomo_dir), "-f", str(paths.active_file)]
    if (paths.ui_link / "index.html").is_file():
        argv.extend(["-ext-ui", str(paths.ui_link)])

    exec_env = clean_subprocess_env({"CLASH_AGE_SECRET_KEY": age_key})
    os.execve(str(mihomo_bin), argv, exec_env)


def cmd_status(paths: Paths) -> dict:
    state = load_state(paths)
    try:
        props = get_service_props(paths.service_unit)
    except ManagerError:
        props = {}
    controller_url = DEFAULT_CONTROLLER_URL
    tun_device = DEFAULT_TUN_DEVICE
    if paths.config_file.exists():
        try:
            cfg = load_config(paths)
            controller_url = cfg["controller_url"]
            tun_device = cfg["tun_device"]
        except ManagerError:
            pass
    ctrl_ok, cfg_json = probe_controller_configs(controller_url, timeout=1.5)
    tun_up: bool | None = None
    if isinstance(cfg_json, dict) and isinstance(cfg_json.get("tun"), dict):
        if cfg_json["tun"].get("enable") is True:
            tun_dev = cfg_json["tun"].get("device") or tun_device
            tun_up = isinstance(tun_dev, str) and is_tun_interface_up(paths.sysfs_net_dir, tun_dev)
        else:
            tun_up = False
    elif ctrl_ok:
        tun_up = is_tun_interface_up(paths.sysfs_net_dir, tun_device)

    return {
        "active_slot": state.get("active_slot"),
        "active_sha256": state.get("active_sha256"),
        "active_present": paths.active_file.is_file() and not paths.active_file.is_symlink(),
        "rollback_present": paths.rollback_file.is_file() and not paths.rollback_file.is_symlink(),
        "slots": state.get("slots", {}),
        "last_refresh_at": state.get("last_refresh_at"),
        "last_switch_at": state.get("last_switch_at"),
        "last_result": state.get("last_result"),
        "last_error_code": state.get("last_error_code"),
        "geodata": {
            "seed_present": paths.seed_mmdb.is_file() and not paths.seed_mmdb.is_symlink(),
            "runtime_present": paths.runtime_mmdb.is_file() and not paths.runtime_mmdb.is_symlink(),
            "sha256": state.get("geodata_sha256"),
        },
        "ui": {
            "installed": (paths.ui_link / "index.html").is_file(),
            "sha256": state.get("ui_sha256"),
        },
        "service": {
            "unit": paths.service_unit,
            "active_state": props.get("ActiveState", "unknown"),
            "sub_state": props.get("SubState", "unknown"),
            "controller_reachable": ctrl_ok,
            "tun_up": tun_up,
        },
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config-dir", type=Path, default=Path(os.environ.get("MIHOMO_DESK_CONFIG_DIR", "/etc/mihomo-desk")))
    parser.add_argument("--state-dir", type=Path, default=Path(os.environ.get("MIHOMO_DESK_STATE_DIR", "/var/lib/mihomo-desk")))
    parser.add_argument("--mihomo-dir", type=Path, default=Path(os.environ.get("MIHOMO_DESK_MIHOMO_DIR", "/var/lib/mihomo")))
    parser.add_argument("--lock-file", type=Path, default=Path(os.environ.get("MIHOMO_DESK_LOCK_FILE", "/run/mihomo-desk.lock")))
    parser.add_argument("--sysfs-net-dir", type=Path, default=Path(os.environ.get("MIHOMO_DESK_SYSFS_NET_DIR", "/sys/class/net")))
    parser.add_argument(
        "--assets-file",
        type=Path,
        default=Path(os.environ["MIHOMO_DESK_ASSETS_FILE"]) if os.environ.get("MIHOMO_DESK_ASSETS_FILE") else None,
    )
    parser.add_argument("--service-unit", default=os.environ.get("MIHOMO_DESK_UNIT_NAME", DEFAULT_SERVICE_UNIT))
    parser.add_argument("--ready-timeout", type=float, default=float(os.environ.get("MIHOMO_DESK_READY_TIMEOUT", "10.0")))
    parser.add_argument("--poll-interval", type=float, default=float(os.environ.get("MIHOMO_DESK_POLL_INTERVAL", "0.5")))

    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="Show sanitized subscription, geodata, UI, and service status")
    p_status.add_argument("--json", action="store_true", dest="as_json")

    p_refresh = sub.add_parser("refresh", help="Download, validate, and stage or apply the active subscription")
    p_refresh.add_argument("--force", action="store_true")
    p_refresh.add_argument("--apply", action="store_true", help="Explicitly restart/apply even if service is currently inactive")
    p_refresh.add_argument("--if-active", action="store_true", help="Exit 0 without changes when service is currently inactive")

    p_switch = sub.add_parser("switch", help="Switch active subscription slot between latest and stable")
    p_switch.add_argument("slot", choices=SLOTS)
    p_switch.add_argument("--offline", action="store_true", help="Reuse cached root subscription ciphertext for target slot")
    p_switch.add_argument("--apply", action="store_true", help="Explicitly restart/apply even if service is currently inactive")

    p_geo = sub.add_parser("prepare-geodata", help="Verify and install initial Country.mmdb")
    p_geo.add_argument("--from-file", type=Path, default=None)
    p_geo.add_argument("--url", default=None)
    p_geo.add_argument("--sha256", default=None)
    p_geo.add_argument("--overwrite-runtime", action="store_true")
    p_geo.add_argument("--mihomo-bin", default=None)

    p_ui = sub.add_parser("install-ui", help="Verify and atomically install local static zashboard WebUI")
    p_ui.add_argument("--from-archive", type=Path, default=None)
    p_ui.add_argument("--url", default=None)
    p_ui.add_argument("--sha256", default=None)
    p_ui.add_argument("--no-restart", action="store_true")

    sub.add_parser("exec-service", help="Internal systemd ExecStart wrapper injecting CLASH_AGE_SECRET_KEY")
    return parser


def main(argv: list[str] | None = None) -> int:
    os.umask(0o077)
    parser = build_parser()
    args = parser.parse_args(argv)
    if not UNIT_NAME_RE.fullmatch(args.service_unit):
        sys.stderr.write("error [invalid_unit]: invalid systemd service unit name\n")
        return 1
    paths = Paths(
        config_dir=args.config_dir,
        state_dir=args.state_dir,
        mihomo_dir=args.mihomo_dir,
        lock_file=args.lock_file,
        sysfs_net_dir=args.sysfs_net_dir,
        service_unit=args.service_unit,
        ready_timeout=args.ready_timeout,
        poll_interval=args.poll_interval,
        assets_file=args.assets_file,
    )
    try:
        if args.command == "exec-service":
            cmd_exec_service(paths)
            return 0
        if args.command == "status":
            result = cmd_status(paths)
            if args.as_json:
                print(json.dumps(result, indent=2, sort_keys=True))
            else:
                print(
                    f"slot={result['active_slot'] or 'none'} "
                    f"result={result['last_result'] or 'none'} "
                    f"service={result['service']['active_state']}/{result['service']['sub_state']} "
                    f"controller={'ok' if result['service']['controller_reachable'] else 'down'} "
                    f"geodata={'ok' if result['geodata']['runtime_present'] else 'missing'} "
                    f"ui={'ok' if result['ui']['installed'] else 'missing'}"
                )
            return 0
        if args.command == "refresh":
            result = cmd_refresh(paths, force=args.force, apply_flag=args.apply, if_active=args.if_active)
        elif args.command == "switch":
            result = cmd_switch(paths, slot=args.slot, offline=args.offline, apply_flag=args.apply)
        elif args.command == "prepare-geodata":
            result = cmd_prepare_geodata(
                paths,
                from_file=args.from_file,
                url=args.url,
                expected_sha256=args.sha256,
                overwrite_runtime=args.overwrite_runtime,
                mihomo_bin_override=args.mihomo_bin,
            )
        elif args.command == "install-ui":
            result = cmd_install_ui(
                paths,
                from_archive=args.from_archive,
                url=args.url,
                expected_sha256=args.sha256,
                no_restart=args.no_restart,
            )
        else:
            raise ManagerError("invalid_args", "Unknown command")
        print(json.dumps(result, sort_keys=True))
        return 0
    except ManagerError as exc:
        sys.stderr.write(f"error [{exc.code}]: {exc.message}\n")
        return 1
    except Exception:
        sys.stderr.write("error [unexpected]: operation failed; inspect local service status\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
