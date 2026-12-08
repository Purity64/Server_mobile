import hashlib
import http.server
import json
import os
import shutil
import socket
import socketserver
import threading
import time
import zipfile
from functools import partial
from urllib.parse import quote, unquote

# --- ตั้งค่าเซิร์ฟเวอร์ ---
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("PORT", "8000"))

# พอร์ต UDP ที่ให้แอป Android ค้นหาเซิร์ฟเวอร์เองในวง LAN
DISCOVERY_PORT = int(os.environ.get("DISCOVERY_PORT", "8001"))
DISCOVERY_MAGIC = b"TEST2_DISCOVER_V1"
DISCOVERY_SERVICE = "test2-update"

# ใช้เป็นค่าตั้งต้น/fallback ถ้าอ่าน versionCode จากไฟล์ build ไม่ได้
LATEST_VERSION_CODE = 8
APK_FILENAME = "app-release.apk"
APK_PATH = os.path.join(BASE_DIR, APK_FILENAME)
ARCHIVE_DIR = os.path.join(BASE_DIR, "apk")

# --- ไฟล์ทรัพยากร (patch) ที่แอปโหลดผ่าน CheckUpdateFile() ---
# patch/files/**        -> ไฟล์จริงที่แอปจะดาวน์โหลดไปเก็บใน filesDir
# patch/version.txt     -> (ไม่บังคับ) ใส่เลขเอง เช่น "3" เพื่อคุม assetVersion
# patch/state.json      -> เก็บ assetVersion อัตโนมัติเมื่อไม่มี version.txt
PATCH_DIR = os.path.join(BASE_DIR, "patch")
PATCH_FILES_DIR = os.path.join(PATCH_DIR, "files")
PATCH_VERSION_FILE = os.path.join(PATCH_DIR, "version.txt")
PATCH_STATE_FILE = os.path.join(PATCH_DIR, "state.json")

# path ที่ Android Studio สร้าง APK ไว้
# ถ้าโปรเจกต์ย้ายที่ ให้แก้ตรงนี้ หรือตั้ง environment variable ชื่อ SOURCE_APK
SOURCE_APK_CANDIDATES = [
    r"C:\Users\purity\AndroidStudioProjects\test2\app\build\outputs\apk\release\app-release.apk",
]
if os.environ.get("SOURCE_APK"):
    SOURCE_APK_CANDIDATES.insert(0, os.environ["SOURCE_APK"])

latest_version_code = LATEST_VERSION_CODE
_sync_lock = threading.Lock()


def get_lan_ips():
    """คืนค่า IP ในวงแลนของเครื่องนี้ (ตัด loopback ออก)"""
    ips = []

    # IP ของการ์ดที่ใช้เชื่อมต่ออินเทอร์เน็ตจริง (มักเป็น Wi-Fi)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            primary = s.getsockname()[0]
            if primary and not primary.startswith("127."):
                ips.append(primary)
    except OSError:
        pass

    # เผื่อมีหลายการ์ด (เช่น VirtualBox) จะได้เห็นครบ
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127.") and not ip.startswith("169.254.") and ip not in ips:
                ips.append(ip)
    except OSError:
        pass

    return ips


def start_discovery_responder():
    """
    ตอบ UDP broadcast ให้แอป Android หาเซิร์ฟเวอร์เจอเอง
    แม้ IP ของเครื่อง PC จะเปลี่ยนไปก็ตาม
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("", DISCOVERY_PORT))
    except OSError as exc:
        sock.close()
        print(f"⚠️ [Discovery] เปิดพอร์ต UDP {DISCOVERY_PORT} ไม่ได้: {exc}")
        return False

    def serve():
        while True:
            try:
                data, addr = sock.recvfrom(1024)
            except OSError:
                break

            if data.strip() != DISCOVERY_MAGIC:
                continue

            reply = json.dumps(
                {
                    "service": DISCOVERY_SERVICE,
                    "port": PORT,
                    "latestVersionCode": latest_version_code,
                    "assetVersion": get_patch_asset_version(),
                }
            ).encode("utf-8")

            try:
                sock.sendto(reply, addr)
                print(f"[Discovery] ตอบ {addr[0]}:{addr[1]} -> ใช้พอร์ต {PORT}")
            except OSError:
                pass

    threading.Thread(target=serve, daemon=True, name="discovery").start()
    print(f"🛰️  [Discovery] เปิด UDP {DISCOVERY_PORT} ให้แอปค้นหาเซิร์ฟเวอร์อัตโนมัติ")
    return True


def file_sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


# ---------------- ระบบไฟล์ทรัพยากร (patch) ----------------

# ไฟล์ที่ไม่ต้องส่งให้แอป
PATCH_SKIP_NAMES = {".DS_Store", "Thumbs.db", "desktop.ini"}
PATCH_SKIP_SUFFIXES = (".tmp", ".part", ".crdownload", ".swp")

_patch_lock = threading.Lock()


def list_patch_files():
    """คืนรายการไฟล์ใต้ patch/files แบบ (path relative, path เต็ม)"""
    if not os.path.isdir(PATCH_FILES_DIR):
        return []

    found = []
    for root, dirs, names in os.walk(PATCH_FILES_DIR):
        # ข้ามโฟลเดอร์ซ่อน/ชั่วคราว
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in sorted(names):
            if name.startswith(".") or name in PATCH_SKIP_NAMES:
                continue
            if name.startswith("~$") or name.endswith(PATCH_SKIP_SUFFIXES):
                continue

            full = os.path.join(root, name)
            if not os.path.isfile(full):
                continue

            rel = os.path.relpath(full, PATCH_FILES_DIR).replace(os.sep, "/")
            found.append((rel, full))
    return found


def patch_fingerprint():
    """ลายนิ้วมือของไฟล์ patch ทั้งชุด ใช้ตัดสินว่า assetVersion ต้องเพิ่มไหม"""
    digest = hashlib.sha256()
    for rel, full in list_patch_files():
        try:
            size = os.path.getsize(full)
            content_hash = file_sha256(full)
        except OSError:
            continue
        digest.update(f"{rel}\0{size}\0{content_hash}\n".encode("utf-8"))
    return digest.hexdigest()


def read_manual_patch_version():
    """อ่าน patch/version.txt ถ้ามี (คืน None ถ้าไม่มี/อ่านไม่ได้)"""
    try:
        with open(PATCH_VERSION_FILE, "r", encoding="utf-8") as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None


def get_patch_asset_version():
    """
    assetVersion ที่ส่งให้แอป
    - ถ้ามี patch/version.txt -> ใช้ค่าที่ตั้งเอง
    - ถ้าไม่มี -> เพิ่มอัตโนมัติเมื่อเนื้อหาไฟล์เปลี่ยน (จำค่าไว้ใน patch/state.json)
    """
    manual = read_manual_patch_version()
    if manual is not None:
        return manual

    with _patch_lock:
        fingerprint = patch_fingerprint()
        state = {}
        try:
            with open(PATCH_STATE_FILE, "r", encoding="utf-8") as f:
                state = json.load(f)
        except (OSError, ValueError, TypeError):
            state = {}

        try:
            version = int(state.get("assetVersion", 0))
        except (TypeError, ValueError):
            version = 0

        if state.get("fingerprint") != fingerprint:
            version = max(version + 1, 1)
            try:
                os.makedirs(PATCH_DIR, exist_ok=True)
                with open(PATCH_STATE_FILE, "w", encoding="utf-8") as f:
                    json.dump(
                        {"assetVersion": version, "fingerprint": fingerprint},
                        f,
                        indent=4,
                    )
                print(f"[Patch] เนื้อหาเปลี่ยน -> assetVersion = {version}")
            except OSError as exc:
                print(f"[Patch] เขียน state.json ไม่สำเร็จ: {exc}")
        return version


def build_patch_payload(host):
    """สร้าง JSON ตามสัญญาที่ CheckUpdateFile() ฝั่งแอปต้องการ"""
    files = []
    for rel, full in list_patch_files():
        try:
            size = os.path.getsize(full)
            content_hash = file_sha256(full)
        except OSError:
            continue

        files.append(
            {
                "fileName": rel,
                "url": f"http://{host}/patch/files/{quote(rel)}",
                "size": size,
                "sha256": content_hash,
            }
        )

    return {"assetVersion": get_patch_asset_version(), "files": files}


def resolve_patch_file(rel_path):
    """แปลง path ที่ขอมาเป็นไฟล์จริงใต้ patch/files (กัน path traversal)"""
    rel_path = unquote(rel_path).replace("\\", "/")
    if not rel_path or rel_path.startswith("/") or "\0" in rel_path:
        return None

    root = os.path.realpath(PATCH_FILES_DIR)
    target = os.path.realpath(os.path.join(root, rel_path))
    try:
        if os.path.commonpath([root, target]) != root:
            return None
    except ValueError:
        return None

    return target if os.path.isfile(target) else None


def ensure_patch_dir():
    """สร้างโฟลเดอร์ patch/files และไฟล์ตัวอย่างถ้ายังว่าง"""
    os.makedirs(PATCH_FILES_DIR, exist_ok=True)
    if list_patch_files():
        return

    sample_path = os.path.join(PATCH_FILES_DIR, "config.json")
    sample = {
        "message": "ไฟล์ตัวอย่างจาก update server",
        "note": "เพิ่ม/แก้ไฟล์ใน patch/files แล้ว assetVersion จะเพิ่มให้อัตโนมัติ",
        "sampleValue": 1,
    }
    try:
        with open(sample_path, "w", encoding="utf-8") as f:
            json.dump(sample, f, ensure_ascii=False, indent=4)
        print(f"[Patch] สร้างไฟล์ตัวอย่าง {os.path.relpath(sample_path, BASE_DIR)}")
    except OSError as exc:
        print(f"[Patch] สร้างไฟล์ตัวอย่างไม่สำเร็จ: {exc}")


def read_version_code(apk_path):
    """อ่าน versionCode จาก output-metadata.json ที่อยู่ข้าง ๆ APK"""
    metadata_path = os.path.join(os.path.dirname(apk_path), "output-metadata.json")
    try:
        with open(metadata_path, "r", encoding="utf-8") as f:
            metadata = json.load(f)
        return int(metadata["elements"][0]["versionCode"])
    except (OSError, ValueError, KeyError, IndexError, TypeError):
        return None


def is_apk_signed(path):
    """เช็กคร่าว ๆ ว่า APK ถูกเซ็นชื่อแล้วหรือยัง"""
    try:
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
        if any(
            name.startswith("META-INF/") and name.endswith((".RSA", ".DSA", ".EC"))
            for name in names
        ):
            return True

        # APK ที่เซ็นด้วย v2/v3 จะมี signing block นี้
        with open(path, "rb") as f:
            return b"APK Sig Block 42" in f.read()
    except (OSError, zipfile.BadZipFile):
        return False


def find_source_apk():
    """หา APK ที่ build ใหม่ที่สุดจาก path ที่กำหนด"""
    best = None
    for index, path in enumerate(SOURCE_APK_CANDIDATES):
        if not os.path.isfile(path):
            continue
        try:
            stat = os.stat(path)
        except OSError:
            continue

        # ข้ามไฟล์ที่ยัง build ไม่เสร็จ/ว่าง
        if stat.st_size == 0 or time.time() - stat.st_mtime < 1:
            continue

        version_code = read_version_code(path) or 0
        # APK ที่เซ็นแล้วต้องมาก่อนเสมอ (unsigned ติดตั้งไม่ได้)
        # ถ้าเซ็นแล้วทั้งคู่ ค่อยเทียบ version ใหม่กว่า / ไฟล์ใหม่กว่า
        candidate = (is_apk_signed(path), version_code, stat.st_mtime, -index, path)
        if best is None or candidate > best:
            best = candidate

    return best[4] if best else None


def archive_apk(apk_path, version_code, apk_hash=None):
    """เก็บสำเนา APK ลง folder apk/ แบบไม่เขียนทับไฟล์เดิม"""
    os.makedirs(ARCHIVE_DIR, exist_ok=True)
    apk_hash = apk_hash or file_sha256(apk_path)

    primary = os.path.join(ARCHIVE_DIR, f"v{version_code}.apk")
    if not os.path.exists(primary):
        target = primary
    elif file_sha256(primary) == apk_hash:
        return primary
    else:
        # rebuild เวอร์ชันเดิมแต่ไฟล์ต่างกัน -> ใช้ชื่อต่อท้ายด้วย hash
        target = os.path.join(ARCHIVE_DIR, f"v{version_code}_{apk_hash[:8]}.apk")
        if os.path.exists(target):
            return target

    shutil.copy2(apk_path, target)
    print(f"[Archive] เก็บ APK ไว้ที่ {os.path.relpath(target, BASE_DIR)}")
    return target


def sync_latest_apk():
    """คัดลอก APK จาก path ของโปรเจกต์มาไว้ที่เซิร์ฟเวอร์ + folder apk/"""
    global latest_version_code

    with _sync_lock:
        source = find_source_apk()
        if not source:
            return latest_version_code

        version_code = read_version_code(source)
        if version_code is None:
            version_code = latest_version_code

        # กันไม่ให้ย้อนเวอร์ชันจากไฟล์เก่าที่ค้างอยู่ใน path
        if version_code < latest_version_code:
            return latest_version_code

        try:
            source_hash = file_sha256(source)
            served_hash = file_sha256(APK_PATH) if os.path.exists(APK_PATH) else None

            if source_hash != served_hash:
                # เก็บ APK ที่กำลังให้บริการอยู่ก่อนถูกทับ
                if os.path.exists(APK_PATH):
                    old_version = read_version_code(APK_PATH) or latest_version_code
                    archive_apk(APK_PATH, old_version)

                shutil.copy2(source, APK_PATH)
                print(f"[Sync] คัดลอก APK v{version_code} จาก {source} -> {APK_FILENAME}")

            # เก็บ metadata ไว้ข้าง APK เพื่อให้รู้ versionCode หลังรีสตาร์ท
            source_metadata = os.path.join(
                os.path.dirname(source), "output-metadata.json"
            )
            if os.path.isfile(source_metadata):
                target_metadata = os.path.join(BASE_DIR, "output-metadata.json")
                if (
                    not os.path.isfile(target_metadata)
                    or file_sha256(source_metadata) != file_sha256(target_metadata)
                ):
                    shutil.copy2(source_metadata, target_metadata)

            latest_version_code = version_code
            archive_apk(APK_PATH, version_code, source_hash)
            return latest_version_code
        except OSError as exc:
            print(f"[Sync] คัดลอก APK ไม่สำเร็จ: {exc}")
            return latest_version_code


LAN_IPS = get_lan_ips()

# ถ้าเคย sync ไว้แล้ว ให้ใช้ versionCode จาก metadata ที่เก็บไว้
served_version = read_version_code(APK_PATH)
if served_version is not None:
    latest_version_code = max(latest_version_code, served_version)

# sync ตั้งแต่เปิดเซิร์ฟเวอร์ (ถ้ามี APK ใหม่ใน path)
sync_latest_apk()

# เตรียมโฟลเดอร์ patch + คำนวณ assetVersion ตั้งแต่เริ่ม
ensure_patch_dir()
patch_asset_version = get_patch_asset_version()

# เขียนไฟล์ไว้ให้ดูเฉย ๆ (ตัวที่แอปโหลดจริงสร้างสดตาม Host ของ request)
version_data = {
    "latestVersionCode": latest_version_code,
    "apkUrl": f"http://{LAN_IPS[0] if LAN_IPS else '127.0.0.1'}:{PORT}/{APK_FILENAME}",
}

with open(os.path.join(BASE_DIR, "version.json"), "w", encoding="utf-8") as f:
    json.dump(version_data, f, indent=4)


class UpdateRequestHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        # แสดง Log เมื่อแอป Android ยิงเข้ามาขอข้อมูลหรือโหลดไฟล์
        print(f"[Android Request] {self.address_string()} -> {args[0]}")

    def _request_host(self):
        """Host ที่แอปใช้เรียกเข้ามา (Emulator = 10.0.2.2, มือถือ = 192.168.x.x)"""
        return self.headers.get("Host") or (
            f"{LAN_IPS[0] if LAN_IPS else '127.0.0.1'}:{PORT}"
        )

    def _send_json(self, body):
        payload = json.dumps(body, indent=4, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def _send_patch_file(self, rel_path):
        target = resolve_patch_file(rel_path)
        if target is None:
            print(f"[Patch] ไม่พบไฟล์ที่ขอ: {rel_path}")
            self.send_error(404, "Patch file not found")
            return

        try:
            size = os.path.getsize(target)
            with open(target, "rb") as f:
                self.send_response(200)
                self.send_header("Content-Type", self.guess_type(target))
                self.send_header("Content-Length", str(size))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                shutil.copyfileobj(f, self.wfile)
        except OSError:
            pass

    def do_GET(self):
        path = self.path.split("?", 1)[0]

        # ทุกครั้งที่มีการเช็กอัปเดตหรือดาวน์โหลด APK
        # ให้ sync APK จาก path ของโปรเจกต์ก่อน
        if path in ("/version.json", f"/{APK_FILENAME}"):
            sync_latest_apk()

        # JSON ตามสัญญาของ CheckUpdateFile() ฝั่งแอป
        if path in ("/patch.json", "/CheckUpdateFile"):
            self._send_json(build_patch_payload(self._request_host()))
            return

        # ไฟล์ทรัพยากรจริง (จำกัดอยู่ใต้ patch/files เท่านั้น)
        if path.startswith("/patch/files/"):
            self._send_patch_file(path[len("/patch/files/") :])
            return

        # ตอบ version.json แบบไดนามิก: ใช้ Host ที่แอปเรียกเข้ามา
        # เพื่อให้ apkUrl ตรงกับ IP ที่เครื่องนั้นเข้าถึงได้จริง
        # (Emulator เรียก 10.0.2.2 / มือถือเรียก 192.168.x.x)
        if path in ("/version.json", "/health"):
            host = self._request_host()
            if path == "/health":
                body = {
                    "status": "ok",
                    "latestVersionCode": latest_version_code,
                    "apk": APK_FILENAME,
                    "assetVersion": get_patch_asset_version(),
                    "patchFiles": len(list_patch_files()),
                }
            else:
                body = {
                    "latestVersionCode": latest_version_code,
                    "apkUrl": f"http://{host}/{APK_FILENAME}",
                }

            self._send_json(body)
            return

        super().do_GET()


# อนุญาตให้รันพอร์ตเดิมซ้ำได้ทันทีโดยไม่ติด Error "Address already in use"
socketserver.TCPServer.allow_reuse_address = True

handler = partial(UpdateRequestHandler, directory=BASE_DIR)
with http.server.ThreadingHTTPServer(("", PORT), handler) as httpd:
    print("=" * 50)
    print(f"🚀 Localhost Update Server กำลังทำงานที่พอร์ต {PORT}")
    print(f"📄 version.json จะตอบตาม Host ที่แอปเรียกเข้ามา (Version Code: {latest_version_code})")

    print("-" * 50)
    print("🔎 Source APK ที่จะ sync:")
    found_source = False
    for path in SOURCE_APK_CANDIDATES:
        exists = os.path.isfile(path)
        found_source = found_source or exists
        print(f"   {'✅' if exists else '❌'} {path}")
    if not found_source:
        print("   ⚠️ ไม่พบไฟล์ต้นทาง จะใช้ app-release.apk ที่มีอยู่แทน")

    if os.path.exists(APK_PATH):
        size_mb = os.path.getsize(APK_PATH) / (1024 * 1024)
        print(f"📦 พบไฟล์ติดตั้ง: {APK_FILENAME} ({size_mb:.2f} MB)")
    else:
        print(f"⚠️ คำเตือน: ยังไม่พบไฟล์ '{APK_FILENAME}' ในโฟลเดอร์นี้!")

    print("-" * 50)
    print("🔗 APK update:")
    print(f"   Emulator (AVD): http://10.0.2.2:{PORT}/version.json")
    if LAN_IPS:
        for ip in LAN_IPS:
            print(f"   มือถือในวงแลนเดียวกัน: http://{ip}:{PORT}/version.json")
    else:
        print("   ⚠️ ไม่พบ IP ในวงแลน (ตรวจสอบการเชื่อมต่อ Wi-Fi)")

    print("-" * 50)
    print(
        f"🧩 Patch (CheckUpdateFile): {len(list_patch_files())} ไฟล์, "
        f"assetVersion = {patch_asset_version}"
    )
    print(f"   Emulator (AVD): http://10.0.2.2:{PORT}/patch.json")
    if LAN_IPS:
        print(f"   มือถือในวงแลนเดียวกัน: http://{LAN_IPS[0]}:{PORT}/patch.json")
    if os.path.isfile(PATCH_VERSION_FILE):
        print("   assetVersion มาจาก patch/version.txt (ตั้งเอง)")
    else:
        print("   assetVersion เพิ่มอัตโนมัติเมื่อไฟล์ใน patch/files เปลี่ยน")
    print(f"   ไฟล์จริงอยู่ที่: {os.path.relpath(PATCH_FILES_DIR, BASE_DIR)}")
    print("=" * 50)

    # เปิด UDP discovery หลัง bind HTTP port สำเร็จแล้ว
    start_discovery_responder()

    print("กด Ctrl + C เพื่อปิดเซิร์ฟเวอร์\n")

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n🛑 ปิดเซิร์ฟเวอร์เรียบร้อยแล้ว")
