# test2 update site (Vercel)

Static update server สำหรับแอป `com.example.test2` — ใช้แทน/เสริม LAN server
ทำให้มือถืออัปเดตได้ทุกที่ผ่าน HTTPS โดยไม่ต้องรู้ IP ของ PC

## Deployment จริง

| รายการ | ค่า |
|---|---|
| Production URL | https://test2updatesite.vercel.app |
| GitHub repo | https://github.com/Purity64/Server_mobile |
| Vercel project | `puritys-projects-4b21fcb2/test2_update_site` |
| Auto-deploy | push ขึ้น `main` → Vercel deploy อัตโนมัติ |

ไฟล์ `.gitattributes` (`* -text`) ถูกใส่ไว้เพื่อไม่ให้ git แปลง line endings
ทำให้ขนาด/sha256 ของไฟล์ที่ Vercel เสิร์ฟตรงกับที่ระบุใน `patch.json` เป๊ะ

## โครงสร้าง

```text
public/
  app-release.apk        APK signed (latest)
  version.json           { latestVersionCode, apkUrl }
  patch.json             { assetVersion, files:[{fileName,url,size,sha256}] }
  patch/files/**         ไฟล์ทรัพยากรที่แอปดาวน์โหลด
scripts/
  publish.py             สร้าง public/ + commit + push
vercel.json              outputDirectory=public, Cache-Control: no-store
```

## แหล่งข้อมูล (single source of truth)

| ข้อมูล | ที่มา |
|---|---|
| APK | `C:\Users\purity\AndroidStudioProjects\test2\app\build\outputs\apk\release\app-release.apk` |
| patch files | `C:\Users\purity\Desktop\py\server_update_app\patch\files` |
| assetVersion | `...\server_update_app\patch\version.txt` (publish script bump เอง) |

## ใช้งาน

```powershell
# build อย่างเดียวก่อน (ตรวจ public/)
python scripts\publish.py --no-push

# build + commit + push -> Vercel auto-deploy
python scripts\publish.py
```

ตัวเลือก:

```text
--apk PATH               ระบุ APK เอง
--patch-dir PATH         ระบุโฟลเดอร์ patch
--version-code N         ระบุ versionCode (ถ้าไม่มี output-metadata.json)
--base-url https://...   สร้าง absolute URL (ปกติปล่อย relative)
--force-bump             บังคับเพิ่ม assetVersion
--no-push                ไม่ commit/push
```

## ขั้นตอน publish APK เวอร์ชันใหม่ (เช่น v10)

1. เปิด `C:\Users\purity\AndroidStudioProjects\test2` ใน Android Studio
2. `Build` → `Generate Signed App Bundle / APK` → `APK` → keystore `D:\andorind\key\my_key.jks`
   (ต้อง keystore เดิมเท่านั้น ไม่งั้นติดตั้งทับเครื่องเดิมไม่ได้)
3. ให้ไฟล์ signed ออกมาที่ `app\build\outputs\apk\release\app-release.apk`
   (ถ้าออกที่อื่น ใช้ `--apk "path\app-release.apk"`)
4. รัน `python scripts\publish.py` — อ่าน versionCode, bump assetVersion (ถ้าไฟล์เปลี่ยน),
   commit, push → Vercel deploy อัตโนมัติ

> สคริปต์จะเตือนถ้า versionCode ต่ำกว่าที่เคย publish (กันเผลอส่ง APK เก่า)

## ตั้งค่า Vercel (ครั้งเดียว)

1. สร้าง GitHub repo ส่วนตัว (บัญชีส่วนตัว ไม่ใช่ organization)
2. Vercel → Add New → Project → Import Git Repository
3. ตั้งค่า:
   - Framework Preset: **Other**
   - Build Command: เว้นว่าง
   - **Output Directory: `public`**
4. Deploy → ได้ URL `https://<project>.vercel.app`

## ตั้งค่าในแอป (ครั้งเดียว)

เปิดแอป → ช่อง **URL เซิร์ฟเวอร์** → ใส่ `https://<project>.vercel.app`
→ กด **บันทึก + ทดสอบ**

ลำดับการหาเซิร์ฟเวอร์ของแอป:

```text
1. URL ที่กรอก (Vercel / Tailscale)
2. URL ที่เคยเชื่อมต่อสำเร็จ
3. UDP discovery ในวง LAN (พอร์ต 8001)
4. http://10.0.2.2:8000 (Emulator)
```

## ทดสอบ local

```powershell
python -m http.server 8090 --directory public
```

แล้วเปิด:

```text
http://127.0.0.1:8090/version.json
http://127.0.0.1:8090/patch.json
```

## หมายเหตุ

- ต้องเป็น APK ที่เซ็นด้วย keystore เดิม (`my_key.jks`) เท่านั้น
- ไฟล์บน Vercel เป็น public — ใครมี URL ก็โหลดได้
- ทุกครั้งที่ publish repo จะโตประมาณขนาด APK (~0.9 MB)
