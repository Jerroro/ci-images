#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
repo_root="$(cd -- "${script_dir}/../.." && pwd -P)"
spec_file="${script_dir}/mihomo-desk.spec"
geodata_lock="${repo_root}/locks/mihomo/geodata.json"
out_dir="${1:-${PWD}/dist/mihomo-desk}"
pkg_rel="${2:-${PKG_REL:-}}"

if [[ ! -f "$spec_file" ]]; then
  echo "ERROR: spec file not found: ${spec_file}" >&2
  exit 1
fi
if [[ ! -f "$geodata_lock" ]]; then
  echo "ERROR: geodata lockfile not found: ${geodata_lock}" >&2
  exit 1
fi

if [[ -z "$pkg_rel" ]]; then
  if ! command -v git >/dev/null 2>&1 || ! git -C "$repo_root" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    echo "ERROR: full git history is unavailable; pass PKG_REL or second argument explicitly" >&2
    exit 1
  fi
  if [[ "$(git -C "$repo_root" rev-parse --is-shallow-repository)" != "false" ]]; then
    echo "ERROR: shallow git clone cannot compute monotonic release; fetch full history or pass PKG_REL explicitly" >&2
    exit 1
  fi
  pkg_rel="$(git -C "$repo_root" rev-list --count HEAD -- packages/mihomo-desk locks/mihomo/geodata.json)"
fi

if [[ ! "$pkg_rel" =~ ^[1-9][0-9]*$ ]]; then
  echo "ERROR: invalid pkg_rel (expected positive integer): ${pkg_rel}" >&2
  exit 1
fi

name="$(rpmspec -q --srpm --define "pkg_rel ${pkg_rel}" --qf '%{NAME}\n' "$spec_file" | head -n 1)"
version="$(rpmspec -q --srpm --define "pkg_rel ${pkg_rel}" --qf '%{VERSION}\n' "$spec_file" | head -n 1)"
if [[ -z "$name" || -z "$version" ]]; then
  echo "ERROR: failed to read Name/Version from ${spec_file}" >&2
  exit 1
fi

work_dir="$(mktemp -d)"
trap 'rm -rf "$work_dir"' EXIT

topdir="${work_dir}/rpmbuild"
stage_dir="${work_dir}/${name}-${version}"
mkdir -p "${topdir}"/{BUILD,BUILDROOT,RPMS,SOURCES,SPECS,SRPMS} "$stage_dir"

payload_files=(
  "mihomo_desk.py"
  "config.example.json"
  "mihomo-desk.repo"
  "mihomo-desk.service"
  "mihomo-desk-refresh.service"
  "mihomo-desk-refresh.timer"
)
for f in "${payload_files[@]}"; do
  cp -p "${script_dir}/${f}" "${stage_dir}/${f}"
done

# Generate RPM assets.json from single-source locks/mihomo/geodata.json + package webui manifest.
python3 - "${script_dir}/assets.json" "$geodata_lock" "${stage_dir}/assets.json" <<'PY'
import json
from pathlib import Path
import sys

pkg_assets = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
geo_lock = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
merged = {
    "geodata": {
        "file": geo_lock["file"],
        "url": geo_lock["url"],
        "sha256": geo_lock["sha256"],
    },
    "webui": pkg_assets["webui"],
}
Path(sys.argv[3]).write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
PY

tar -C "$work_dir" -czf "${topdir}/SOURCES/${name}-${version}.tar.gz" "${name}-${version}"
cp -p "$spec_file" "${topdir}/SPECS/${name}.spec"

rpmbuild -ba \
  --define "_topdir ${topdir}" \
  --define "pkg_rel ${pkg_rel}" \
  "${topdir}/SPECS/${name}.spec"

mkdir -p "$out_dir"
noarch_rpms=("${topdir}"/RPMS/noarch/*.noarch.rpm)
src_rpms=("${topdir}"/SRPMS/*.src.rpm)

if [[ ${#noarch_rpms[@]} -ne 1 || ! -f "${noarch_rpms[0]}" ]]; then
  echo "ERROR: expected exactly one noarch RPM" >&2
  exit 1
fi
if [[ ${#src_rpms[@]} -ne 1 || ! -f "${src_rpms[0]}" ]]; then
  echo "ERROR: expected exactly one SRPM" >&2
  exit 1
fi

noarch_name="$(basename -- "${noarch_rpms[0]}")"
src_name="$(basename -- "${src_rpms[0]}")"

cp -f "${noarch_rpms[0]}" "${out_dir}/${noarch_name}"
cp -f "${src_rpms[0]}" "${out_dir}/${src_name}"

(
  cd "$out_dir"
  sha256sum "$noarch_name" > "${noarch_name}.sha256"
  sha256sum "$src_name" > "${src_name}.sha256"
)

echo "Built RPM artifacts (pkg_rel=${pkg_rel}) in ${out_dir}:"
ls -la "$out_dir"
