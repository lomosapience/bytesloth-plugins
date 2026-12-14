#!/usr/bin/env python3
"""Validate ByteSloth plugins, build deterministic dist/<id>-<version>.zip archives, and write registry.json."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGINS_DIR = REPO_ROOT / "plugins"
DIST_DIR = REPO_ROOT / "dist"
REGISTRY_PATH = REPO_ROOT / "registry.json"

DEFAULT_OWNER = "lomosapience"
DEFAULT_REPO = "bytesloth-plugins"
DEFAULT_BRANCH = "main"

SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")
FIXED_ZIP_TIME = (2026, 1, 1, 0, 0, 0)
EXCLUDED_PARTS = {"__pycache__", ".DS_Store", ".pytest_cache"}


def _validate_plugin_dir(plugin_dir: Path) -> tuple[dict[str, Any], str]:
    yaml_path = plugin_dir / "plugin.yaml"
    provider_path = plugin_dir / "provider.py"
    if not yaml_path.exists():
        raise ValueError(f"{plugin_dir.name}: missing plugin.yaml")
    if not provider_path.exists():
        raise ValueError(f"{plugin_dir.name}: missing provider.py")

    manifest = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise ValueError(f"{plugin_dir.name}: plugin.yaml must be a YAML mapping")

    pid = str(manifest.get("id", "")).strip()
    if not pid or pid != plugin_dir.name:
        raise ValueError(f"{plugin_dir.name}: manifest id {pid!r} must match directory name")
    if not pid.replace("_", "").isalnum():
        raise ValueError(f"{pid}: invalid plugin id characters")

    name = str(manifest.get("name", "")).strip()
    if not name:
        raise ValueError(f"{pid}: missing name")

    version = str(manifest.get("version", "")).strip()
    if not SEMVER_RE.match(version):
        raise ValueError(f"{pid}: version {version!r} must follow SemVer MAJOR.MINOR.PATCH")

    min_core = str(manifest.get("min_core_version", "2.0.0")).strip()
    if not SEMVER_RE.match(min_core):
        raise ValueError(
            f"{pid}: min_core_version {min_core!r} must follow SemVer MAJOR.MINOR.PATCH"
        )

    priority = int(manifest.get("priority", 50))
    if not (1 <= priority <= 100):
        raise ValueError(f"{pid}: priority {priority} must be between 1 and 100")

    sprites = manifest.get("sprites")
    if not isinstance(sprites, dict) or not sprites:
        raise ValueError(f"{pid}: plugin.yaml must declare at least one sprite emotion")

    sprites_dir = plugin_dir / "sprites"
    preview_rel = ""
    for emotion in sprites:
        anim_dir = sprites_dir / emotion
        single = sprites_dir / f"{emotion}.png"
        frames: list[Path] = []
        if anim_dir.is_dir():
            frames = sorted(
                p for p in anim_dir.glob("*.png") if not p.name.startswith("_")
            )
        elif single.exists():
            frames = [single]
        if not frames:
            raise ValueError(f"{pid}: missing sprite PNGs for emotion {emotion!r}")
        for frame_path in frames:
            with Image.open(frame_path) as img:
                if img.mode != "1":
                    raise ValueError(
                        f"{pid}: sprite {frame_path.relative_to(plugin_dir)} must be 1-bit (mode='1'), got {img.mode!r}"
                    )
        if not preview_rel:
            preview_rel = frames[0].relative_to(REPO_ROOT).as_posix()

    return manifest, preview_rel


def _package_plugin(plugin_dir: Path, pid: str, version: str) -> tuple[Path, str, int]:
    DIST_DIR.mkdir(parents=True, exist_ok=True)
    zip_path = DIST_DIR / f"{pid}-{version}.zip"

    files: list[Path] = []
    for path in sorted(plugin_dir.rglob("*")):
        if path.is_dir():
            continue
        if any(part in EXCLUDED_PARTS for part in path.parts) or path.suffix in {".pyc", ".pyo"}:
            continue
        files.append(path)

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for file_path in files:
            arcname = f"{pid}/{file_path.relative_to(plugin_dir).as_posix()}"
            info = zipfile.ZipInfo(filename=arcname, date_time=FIXED_ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, file_path.read_bytes())

    data = zip_path.read_bytes()
    sha256 = hashlib.sha256(data).hexdigest()
    return zip_path, sha256, len(data)


def main() -> int:
    env_repo = os.environ.get("GITHUB_REPOSITORY", "")
    default_owner = DEFAULT_OWNER
    default_repo = DEFAULT_REPO
    if "/" in env_repo:
        default_owner, default_repo = env_repo.split("/", 1)

    parser = argparse.ArgumentParser(description="Validate & build ByteSloth plugin registry.")
    parser.add_argument("--owner", default=default_owner)
    parser.add_argument("--repo", default=default_repo)
    parser.add_argument("--branch", default=DEFAULT_BRANCH)
    args = parser.parse_args()

    raw_base = f"https://raw.githubusercontent.com/{args.owner}/{args.repo}/{args.branch}"
    if not PLUGINS_DIR.exists():
        print("ERROR: plugins/ directory not found.", file=sys.stderr)
        return 1

    DIST_DIR.mkdir(parents=True, exist_ok=True)
    active_zips: set[str] = set()
    entries: list[dict[str, Any]] = []

    for child in sorted(PLUGINS_DIR.iterdir()):
        if not child.is_dir() or child.name.startswith((".", "_")):
            continue
        manifest, preview_rel = _validate_plugin_dir(child)
        pid = str(manifest["id"]).strip()
        version = str(manifest["version"]).strip()
        min_core = str(manifest.get("min_core_version", "2.0.0")).strip()

        zip_path, sha256, size_bytes = _package_plugin(child, pid, version)
        active_zips.add(zip_path.name)

        entries.append(
            {
                "id": pid,
                "name": str(manifest["name"]).strip(),
                "version": version,
                "min_core_version": min_core,
                "description": str(manifest.get("description", "")).strip(),
                "priority": int(manifest.get("priority", 50)),
                "author": str(manifest.get("author", args.owner)).strip(),
                "changelog": str(
                    manifest.get("changelog", f"Release v{version} for ByteSloth v2.0+.")
                ).strip(),
                "download_url": f"{raw_base}/dist/{zip_path.name}",
                "sha256": sha256,
                "size_bytes": size_bytes,
                "preview_sprite_url": f"{raw_base}/{preview_rel}",
                "sprites": list(manifest.get("sprites", {}).keys()),
            }
        )
        print(f"[OK] {pid} v{version} -> dist/{zip_path.name} ({size_bytes} B, sha256={sha256[:12]}...)")

    # Remove stale zip archives no longer matching current plugin versions
    for existing_zip in sorted(DIST_DIR.glob("*.zip")):
        if existing_zip.name not in active_zips:
            existing_zip.unlink()
            print(f"[PRUNE] Removed stale archive dist/{existing_zip.name}")

    entries.sort(key=lambda item: (-item["priority"], item["id"]))

    registry_payload = {
        "schema_version": 1,
        "repository": f"{args.owner}/{args.repo}",
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "plugins": entries,
    }
    REGISTRY_PATH.write_text(
        json.dumps(registry_payload, indent=2, ensure_ascii=True) + "\n",
        encoding="utf-8",
    )
    print(f"[DONE] Wrote registry.json with {len(entries)} plugin(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
