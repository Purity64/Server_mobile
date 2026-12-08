#!/usr/bin/env python3
"""
สร้าง static update site (สำหรับ Vercel) จาก APK + patch files

ใช้งาน:
    python scripts/publish.py                 # build + commit + push
    python scripts/publish.py --no-push       # build only (ไม่ commit/push)
    python scripts/publish.py --apk PATH      # ระบุ APK เอง
    python scripts/publish.py --version-code 10
    python scripts/publish.py --base-url https://xxx.vercel.app

ค่าเริ่มต้น:
    APK        = AndroidStudioProjects/test2/app/build/outputs/apk/release/app-release.apk
    Patch dir  = Desktop/py/server_update_app/patch   (files/ + version.txt)

โครงสร้างที่ได้:
    public/
      app-release.apk
      version.json
      patch.json
      patch/files/**
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import zipfile
from datetime import datetime, timezone
from urllib.parse import quote

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PUBLIC_DIR = os.path.join(REPO_DIR, "public")
PATCH_OUT_DIR = os.path.join(PUBLIC_DIR, "patch", "files")
APK_OUT_PATH = os.path.join(PUBLIC_DIR, "app-release.apk")
VERSION_OUT_PATH = os.path.join(PUBLIC_DIR, "version.json")
PATCH_OUT_PATH = os.path.join(PUBLIC_DIR, "patch.json")

DEFAULT_APK = (
    r"C:\Users\purity\AndroidStudioProjects\test2"
    r"\app\build\outputs\apk\release\app-release.apk"
)
DEFAULT_PATCH_DIR = r"C:\Users\purity\Desktop\py\server_update_app\patch"

SKIP_NAMES = {".DS_Store", "Thumbs.db", "desktop.ini"}
SKIP_SUFFIXES = (".tmp", ".part", ".crdownload", ".swp")


def log(message: str) -> None:
    print(message)


def file_sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def is_apk_signed(path: str) -> bool:
    try:
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
        if any(
            name.startswith("META-INF/") and name.endswith((".RSA", ".DSA", ".EC"))
            for name in names
        ):
            return True

        with open(path, "rb") as f:
            return b"APK Sig Block 42" in f.read()
    except (OSError, zipfile.BadZipFile):
        return False


def read_version_code(apk_path: str) -> int | None:
    metadata_path = os.path.join(os.path.dirname(apk_path), "output-metadata.json")
    try:
        with open(metadata_path, "r", encoding="utf-8") as f:
            metadata = json.load(f)
        return int(metadata["elements"][0]["versionCode"])
    except (OSError, ValueError, KeyError, IndexError, TypeError):
        return None


def read_json(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def write_json(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=4)
        f.write("\n")


def iter_patch_files(files_dir: str):
    if not os.path.isdir(files_dir):
        return

    for root, dirs, names in os.walk(files_dir):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in sorted(names):
            if name.startswith(".") or name in SKIP_NAMES:
                continue
            if name.startswith("~$") or name.endswith(SKIP_SUFFIXES):
                continue

            full = os.path.join(root, name)
            if not os.path.isfile(full):
                continue

            rel = os.path.relpath(full, files_dir).replace(os.sep, "/")
            yield rel, full


def read_current_asset_version(patch_dir: str) -> int:
    version_path = os.path.join(patch_dir, "version.txt")
    try:
        with open(version_path, "r", encoding="utf-8") as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        pass

    state = read_json(os.path.join(patch_dir, "state.json"))
    try:
        return int(state.get("assetVersion", 0))
    except (TypeError, ValueError):
        return 0


def build_patch_entries(files_dir: str, base_url: str) -> list[dict]:
    prefix = base_url.rstrip("/")
    entries = []
    for rel, full in iter_patch_files(files_dir):
        entries.append(
            {
                "fileName": rel,
                "url": f"{prefix}/patch/files/{quote(rel)}",
                "size": os.path.getsize(full),
                "sha256": file_sha256(full),
            }
        )
    return entries


def run_git(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", REPO_DIR, *args],
        check=check,
        capture_output=True,
        text=True,
    )


def has_git_repo() -> bool:
    return os.path.isdir(os.path.join(REPO_DIR, ".git"))


def has_remote() -> bool:
    if not has_git_repo():
        return False
    result = run_git("remote", check=False)
    return bool(result.stdout.strip())


def commit_and_push(version_code: int, asset_version: int) -> None:
    if not has_git_repo():
        log("ℹ️  ยังไม่ได้ git init — ข้าม commit/push")
        return

    run_git("add", "-A")

    diff = subprocess.run(
        ["git", "-C", REPO_DIR, "diff", "--cached", "--quiet"],
        capture_output=True,
    )
    if diff.returncode == 0:
        log("ℹ️  ไม่มีการเปลี่ยนแปลง — ไม่มี commit ใหม่")
    else:
        message = f"publish v{version_code} (asset {asset_version})"
        run_git("commit", "-m", message)
        log(f"✅ commit: {message}")

    if not has_remote():
        log("⚠️  ยังไม่มี git remote — ข้าม push")
        log("   ตั้งค่า: git remote add origin https://github.com/<user>/<repo>.git")
        return

    branch = run_git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    result = run_git("push", "-u", "origin", branch, check=False)
    if result.returncode == 0:
        log(f"🚀 push ขึ้น origin/{branch} แล้ว — Vercel จะ deploy อัตโนมัติ")
    else:
        log("⚠️  push ไม่สำเร็จ:")
        log((result.stderr or result.stdout).strip())


def main() -> int:
    parser = argparse.ArgumentParser(description="Build/deploy update site")
    parser.add_argument("--apk", default=DEFAULT_APK, help="path ของ APK ที่จะเผยแพร่")
    parser.add_argument("--patch-dir", default=DEFAULT_PATCH_DIR, help="โฟลเดอร์ patch (files/ + version.txt)")
    parser.add_argument("--version-code", type=int, default=None, help="กำหนด versionCode เอง")
    parser.add_argument("--base-url", default="", help="ใส่ base URL ถ้าต้องการ absolute URL")
    parser.add_argument("--force-bump", action="store_true", help="บังคับเพิ่ม assetVersion")
    parser.add_argument("--no-push", action="store_true", help="build อย่างเดียว ไม่ commit/push")
    args = parser.parse_args()

    apk_path = os.path.abspath(args.apk)
    patch_dir = os.path.abspath(args.patch_dir)
    files_dir = os.path.join(patch_dir, "files")

    log("=" * 56)
    log("📦 Update site builder")
    log(f"   APK   : {apk_path}")
    log(f"   Patch : {patch_dir}")
    log("=" * 56)

    # 1) ตรวจ APK
    if not os.path.isfile(apk_path):
        log(f"❌ ไม่พบ APK: {apk_path}")
        return 1
    if not is_apk_signed(apk_path):
        log("❌ APK ยังไม่ถูกเซ็นชื่อ — มือถือจะติดตั้งทับไม่ได้")
        log("   ให้ build signed APK จาก Android Studio ก่อน")
        return 1

    version_code = args.version_code or read_version_code(apk_path)
    if version_code is None:
        log("❌ อ่าน versionCode ไม่ได้ (ไม่พบ output-metadata.json)")
        log("   ใช้ --version-code <เลข> ระบุเอง")
        return 1

    # กันเผลอ publish APK เก่า (เช่น build signed ใหม่แล้วไฟล์ไปอยู่ path อื่น)
    published_code = 0
    try:
        published_code = int(read_json(VERSION_OUT_PATH).get("latestVersionCode", 0) or 0)
    except (TypeError, ValueError):
        published_code = 0
    apk_explicit = any(arg == "--apk" or arg.startswith("--apk=") for arg in sys.argv[1:])
    if published_code and version_code < published_code and not apk_explicit:
        log(
            f"⚠️  APK นี้ versionCode {version_code} ต่ำกว่าที่เคย publish "
            f"({published_code}) — ถ้าเพิ่ง build เวอร์ชันใหม่ ให้ตรวจ path หรือใช้ --apk"
        )

    # 2) patch + assetVersion
    if not os.path.isdir(files_dir):
        log(f"❌ ไม่พบโฟลเดอร์ patch: {files_dir}")
        return 1

    entries = build_patch_entries(files_dir, args.base_url)
    current_asset = read_current_asset_version(patch_dir)

    existing = read_json(PATCH_OUT_PATH)
    try:
        published_asset = int(existing.get("assetVersion", 0))
    except (TypeError, ValueError):
        published_asset = 0

    existing_files = existing.get("files")
    existing_signature = (
        [(item.get("fileName"), item.get("sha256")) for item in existing_files]
        if isinstance(existing_files, list)
        else None
    )
    new_signature = [(item["fileName"], item["sha256"]) for item in entries]

    content_changed = (
        existing_signature != new_signature
        or published_asset != current_asset
        or args.force_bump
    )

    if content_changed:
        asset_version = max(current_asset, published_asset) + 1
    else:
        asset_version = current_asset

    # เขียน version.txt กลับ (LAN server ใช้เลขเดียวกัน)
    os.makedirs(patch_dir, exist_ok=True)
    with open(os.path.join(patch_dir, "version.txt"), "w", encoding="utf-8") as f:
        f.write(f"{asset_version}\n")

    # 3) copy APK
    os.makedirs(PUBLIC_DIR, exist_ok=True)
    shutil.copy2(apk_path, APK_OUT_PATH)
    apk_hash = file_sha256(APK_OUT_PATH)

    # 4) sync patch/files
    if os.path.isdir(PATCH_OUT_DIR):
        shutil.rmtree(PATCH_OUT_DIR)
    os.makedirs(PATCH_OUT_DIR, exist_ok=True)

    for rel, full in iter_patch_files(files_dir):
        target = os.path.join(PATCH_OUT_DIR, rel.replace("/", os.sep))
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.copy2(full, target)

    # 5) generate JSON
    generated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")

    version_data = {
        "latestVersionCode": version_code,
        "apkUrl": f"{args.base_url.rstrip('/')}/app-release.apk"
        if args.base_url
        else "/app-release.apk",
        "assetVersion": asset_version,
        "apkSha256": apk_hash,
        "generatedAt": generated_at,
    }
    write_json(VERSION_OUT_PATH, version_data)

    patch_data = {
        "assetVersion": asset_version,
        "generatedAt": generated_at,
        "files": entries,
    }
    write_json(PATCH_OUT_PATH, patch_data)

    log(f"✅ APK versionCode : {version_code}")
    log(f"✅ APK sha256      : {apk_hash}")
    log(f"✅ assetVersion    : {asset_version} ({'เปลี่ยน' if content_changed else 'ไม่เปลี่ยน'})")
    log(f"✅ patch files     : {len(entries)} ไฟล์")
    for entry in entries:
        log(f"   - {entry['fileName']} ({entry['size']} bytes)")

    # 6) commit + push
    if args.no_push:
        log("ℹ️  --no-push: ไม่ commit/push")
    else:
        commit_and_push(version_code, asset_version)

    log("")
    log("🌐 เปิดในเครื่อง: python -m http.server 8090 --directory public")
    log("   http://127.0.0.1:8090/version.json")
    log("   http://127.0.0.1:8090/patch.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
