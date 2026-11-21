# LightLink Media Worker

Windows desktop worker and companion Android selector for local media production.

## Repository contents

- `windows_media_worker/`: Python application, vendored Douyin downloader source, dependency manifest, and PowerShell build/install scripts.
- `android_selector/`: Android selector source and its current release APK.
- `源码包说明.txt`: Chinese build overview.

## Build the Windows application

Requirements: 64-bit Python 3.11+, Microsoft Edge, and network access for Python dependencies.

```powershell
cd windows_media_worker
Set-ExecutionPolicy -Scope Process Bypass
.\build.ps1
```

The script creates a local virtual environment, installs packages from `requirements.txt` and PyInstaller, and builds the Windows app. To install the build to a chosen directory:

```powershell
.\install.ps1 -InstallDirectory 'D:\Apps\LightLinkMediaWorker'
```

The Android selector source is under `android_selector/`. Rebuilding it requires Android Studio and the Android SDK.

## Local configuration and data

Copy `windows_media_worker/config.example.json` to `config.json` for local use. Do not commit cookies, credentials, Odoo tokens, personal databases, logs, virtual environments, or build output. These are excluded by `.gitignore`.

Only download media you own or are authorized to use. Platform access controls and verification may affect availability.
