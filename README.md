# NovelGrab

NovelGrab downloads multi-chapter text webnovels, visual novels, and manga/manhwa chapters from a single starting chapter URL, skips missing chapters, cleans up ads and clutter, and lets you read offline on **PC** and **Android**.

---

## Features

* **Single-link start:** Paste the URL of the first chapter and NovelGrab follows chapters automatically via Table of Contents (TOC) links, chapter lists, or Next-chapter links/scripts.
* **Missing-chapter & redirect handling:** Skips missing/404 pages, non-sequential ID gaps, and index/TOC redirects without stopping the download.
* **Smart character encoding & translation:** Automatically detects and decodes encodings including UTF-8, GB2312/GBK/GB18030, Big5, Shift-JIS, and EUC-KR before translating or saving, with optional post-decode Google Translate support.
* **Visual novel & manga support:** Extracts lazy-loaded images (`data-src`, `data-original`, `srcset`, etc.), reader containers, and script-embedded image lists (including base64-encoded arrays), filters ads/trackers/avatars, and optionally embeds images for offline reading.
* **Full download controls & exports:** Configurable page limit, parallel workers, delay between pages, Start/Pause/Resume/Stop controls, `index.html`, ZIP bundles, EPUB export (PC), and offline phone reading.

---

## Repository Structure

```text
.
├── novelgrab.py                # Standalone PC downloader (local web UI + optional .exe)
├── www/
│   └── index.html              # Capacitor web UI & built-in offline reader
├── native/
│   ├── BgPlugin.java           # Capacitor plugin for background downloads & notifications
│   ├── BgService.java          # Android foreground service with wake/Wi-Fi locks
│   └── MainActivity.java       # Capacitor MainActivity registering BgPlugin
├── .github/
│   └── workflows/
│       └── build.yml           # GitHub Actions workflow to build the Android APK
├── capacitor.config.json       # Capacitor project configuration
└── package.json                # Node/Capacitor dependencies
```

---

## PC Version (`novelgrab.py`)

### When to Use It
Use the PC version for fast batch downloads, desktop browser reading, optional `curl_cffi` browser impersonation for Cloudflare/protected sites, EPUB export, or building a standalone `.exe`.

### How to Run
1. Open a terminal in the repository folder and run:
   ```bash
   python novelgrab.py
   ```
   *(Optional, recommended for Cloudflare/protected sites: `pip install curl_cffi`)*
2. Your browser will open `http://127.0.0.1:8765`.
3. Paste the **First chapter / page URL**, adjust settings (page limit, parallel workers, delay, images, content/CSS mode, translation), and click **Start**.
4. Use **Pause**, **Continue**, or **Stop** at any time. When finished, click **Download ZIP**, **Download Single HTML (Phone)**, or **Download EPUB**.

### Optional: Build a Standalone Windows `.exe`
```bash
pip install pyinstaller
pyinstaller --onefile novelgrab.py
```
The compiled executable will be created in the `dist/` folder.

---

## Android Version (Capacitor App)

### When to Use It
Use the Android app to download and read chapters directly on your phone, keep downloads running in the background via an Android foreground notification service, and reopen saved novels from **My downloads** (`Documents/NovelGrab/`).

### How to Build the APK via GitHub Actions
1. Push your updates to `main` or `master` (or run **Build APK** manually from the **Actions** tab on GitHub).
2. The workflow installs Node and Java dependencies, adds/syncs the Capacitor Android project, patches `AndroidManifest.xml`, copies `native/*.java` into `android/app/src/main/java/com/novelgrab/app/`, and runs `./gradlew assembleDebug`.
3. Download `app-debug.apk` from the workflow **Artifacts** or GitHub **Releases** and install it on your Android device.

### How to Use on Android
1. Open **NovelGrab** on your phone and paste the first chapter URL.
2. Tap **Start**—the foreground service (`BgService`) keeps downloads alive while saving chapters to `Documents/NovelGrab/<folder>/`.
3. Tap any downloaded chapter row to read in the built-in viewer, or tap **My downloads** to reopen previously saved novels.

---

## Reading PC Downloads on Your Phone

If you download chapters on your PC and transfer the folder to your phone:

* **Use `000_FOLDER_READER.html`:** Android file managers open individual `.html` files via `content://` URIs, which blocks relative links between separate chapter files. Open the lightweight `000_FOLDER_READER.html` in Chrome/Edge/Firefox, tap **Select Chapter Files in This Folder**, select all chapter `.html` files in that folder, and read offline one chapter at a time with Prev/Next navigation.
* **Use EPUB:** Click **Download EPUB** on PC and open the `.epub` file in Apple Books (iOS) or ReadEra / Moon+ Reader / Lithium (Android).
* **Local HTTP Server (Android):** Alternatively, serve your transferred folder locally using an Android local HTTP server app (such as Simple HTTP Server or MiXplorer) and open `http://127.0.0.1:<port>/index.html` in your mobile browser.
