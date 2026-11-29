# ADB File Transfer

<img src="assets/icon-dark.png" alt="" width="96">

A small Windows app for moving files between your PC and an Android phone over USB or Wi-Fi, using `adb`.

**Smarter transfers.**

- Files already on the phone (same size and date) are skipped, so sending the same folder again is quick.
- Before a big transfer the app warns if the phone is nearly full or the battery is low.
- Backups are incremental: each phone has its own folder and only new files are copied. When a phone connects, the app offers to back it up (you can turn this off in the Back up window).
- Phones you paired over Wi-Fi reconnect on their own when they are on the same network.
- Photos show a thumbnail in the file lists.
- The installer can add **Send to phone** to the Explorer right-click menu and the Send to menu. Several files at once land in one window.
- Tools also has **Send text or link**, **Notifications** (phone notifications on the PC) and **History** (open the saved folder or send the same files again).

**Tools.** The Tools button at the bottom opens:

- **Back up phone**: one click copies Camera, Pictures, WhatsApp, Downloads, Documents and Music to a dated folder on the PC.
- **Apps**: list the apps you installed, search them, uninstall them or save their APK files.
- **Mirror screen**: show and control the phone on the PC. Uses scrcpy, downloaded the first time.
- **Phone files over FTP**: browse a phone that runs an FTP server app and download or upload files without a cable.
- **Share a PC folder over Wi-Fi**: a built-in FTP server, so the phone can fetch from or drop files into a PC folder. Windows may ask to allow it through the firewall.
- **Screenshot** (saved to Pictures\ADB Screenshots) and **Phone info** (model, Android version, battery, storage).

**Updates.** The installed app checks GitHub for a newer build when it starts. If there is one, it offers **Update now**, downloads the new installer, closes, updates and opens again. The portable .exe only offers to open the download page.

## Download

Get `ADBFileTransfer-Setup.exe` from the [latest release](../../releases/tag/latest) and run it. It installs the app for your user (no admin needed), adds Start menu and optional desktop shortcuts, and appears in Windows Apps and features so you can uninstall it. `ADBFileTransfer.exe` is the same app as a single portable file (it opens a little slower, because it unpacks itself on each start). Both are rebuilt on every push to `main`.

You can also open the **Actions** tab, pick the newest "Build Windows exe" run, and download the `ADBFileTransfer` artifact. Pushing a tag like `v1.0.0` publishes the exe to a numbered release.

## What you can do

**To phone.** Add files or whole folders (or drop them on the window), pick a folder on the phone, and press **Send to phone**. You see live progress, speed and a tick or error for every item.

**From phone.** Browse the phone's storage, click files or folders to select them, choose a folder on the PC, and press **Save to PC**. Double-click a folder, or click its arrow, to open it.

**Install apps.** Add `.apk` files or a folder of them and press **Install on phone**. Bundles (`.apks`, `.xapk`, `.apkm`) are unpacked and installed as split APKs, and `.xapk` game data is copied to the phone. Options:

- Replace if already installed (on by default)
- Grant all permissions
- Allow older versions
- Allow test builds
- Combine into one app, for split APKs added together

If an install fails, the reason is shown on that app's row, with what to change.

**Connect.** Use a USB cable, or go wireless:

- **Scan QR**: on the phone open Settings > Developer options > Wireless debugging > *Pair device with QR code* and scan the code. The app pairs and connects. Phone and PC must be on the same Wi-Fi.
- **Pair with code**: use this if the QR code isn't found. Enter the pairing address and code shown on the phone.
- **Wi-Fi address**: connect straight to an `ip:port` you've already paired.

## Set up

1. `adb` is found automatically (on PATH, next to the exe, or in a `platform-tools` folder next to it). If it is missing, the app offers to download Google's platform-tools for you, or you can use **Locate** to pick your own `adb.exe`.
2. On the phone, turn on Developer options and USB debugging, then accept the prompt when you plug in.

If the phone isn't found, check the USB cable (it must carry data), set the USB mode to File transfer, and press **Refresh**. If adb behaves oddly, run `adb kill-server` and then `adb start-server`.

## Run from source

```
pip install -r requirements.txt
python adb_transfer.py
```

Needs Python 3.8+ with tkinter. `qrcode` enables QR pairing and `windnd` enables drag and drop on Windows. The .exe already includes both.

## Build the .exe yourself

Double-click `build_exe.bat`, or run:

```
pip install --upgrade pyinstaller qrcode windnd
python -m PyInstaller --onefile --noconsole --icon assets/icon-dark.ico --name ADBFileTransfer adb_transfer.py
```

The result is `dist/ADBFileTransfer.exe`.

## Icons

`assets/make_icons.py` draws the app icon (needs Pillow).
