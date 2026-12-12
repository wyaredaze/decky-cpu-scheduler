# CPU Scheduler for Steam Deck

English · [Русский](README.ru.md)

**CPU Scheduler** (`Планировщик`) is a [Decky Loader](https://github.com/SteamDeckHomebrew/decky-loader) plugin for SteamOS Gaming Mode that switches the Linux kernel CPU scheduler between **EEVDF** and **LAVD** (`sched_ext` / `scx_lavd`) globally across reboots and automatically per game, with three **LAVD tuning profiles**.

<p align="center">
  <img src="docs/images/qam-panel.png" width="320" alt="CPU Scheduler plugin in the Steam Deck Quick Access Menu" />
</p>

## Features

- **Two schedulers, zero clutter** — switch between the stock Linux kernel scheduler (**EEVDF**) and Valve's gaming `sched_ext` scheduler (**LAVD** / `scx_lavd`).
- **Three LAVD tuning profiles**:
  | Profile | UI Label | Extra `scx_lavd` Flags | Purpose |
  | :--- | :--- | :--- | :--- |
  | **Valve** | `Valve` *(баланс)* | *(stock `/etc/default/scx`)* | Default Valve core compaction and battery savings. |
  | **Smooth** | `Плавный` *(без лагов)* | `--no-slice-boost --slice-max-us 2000` | Shorter 2 ms max time slices without slice boost — prevents audio crackles and micro-stutters under heavy CPU/shader load. |
  | **Maximum** | `Максимум` *(все ядра)* | `--performance --no-slice-boost --slice-max-us 2000` | Same short slices + keeps all CPU cores active in performance mode (higher battery usage). |
- **Boot persistence** — system-wide default scheduler and LAVD profile persist across reboots and SteamOS updates.
- **Per-game profiles (like SteamOS Performance settings)** — while a game is running (including non-Steam shortcuts), flip **Профиль игры** on to bind a custom scheduler and LAVD profile to that AppID. Toggling it off restores system defaults without erasing the game's saved choice; exiting or crashing the game automatically restores system defaults with a toast notification.
- **Single-screen QAM layout** — fits cleanly inside the Steam Deck Quick Access Menu without scrolling or truncated labels, and pauses frontend polling whenever the QAM drawer is closed.

## Install on Steam Deck

1. Make sure [Decky Loader](https://github.com/SteamDeckHomebrew/decky-loader) (`v3.x+`) is installed on SteamOS `3.6+` / `3.9+` (kernel with `sched_ext` and `scx_lavd`).
2. Download `decky-cpu-scheduler-5.1.0.zip` from [GitHub Releases](https://github.com/wyaredaze/decky-cpu-scheduler/releases).
3. In Gaming Mode press **`…` → Decky → Settings (gear icon) → Developer → Install Plugin from ZIP** and select the downloaded archive *(enable Developer Mode in Decky settings if the tab is hidden)*.
4. Confirm the root permission prompt — the backend runs as `root` via Decky's official `"flags": ["root"]` mechanism to manage `SteamOSManager1` and `/etc/systemd/system/scx.service.d/`.

> **Note on LAVD profile switching (~10 seconds):** `scx_lavd` loads its BPF scheduler into the kernel at startup and cannot reload CLI flags in-place. Switching between LAVD profiles restarts `scx.service`, which takes ~8–10 seconds of BPF verification while the kernel seamlessly runs on **EEVDF** in the meantime.

## How It Works

- **Scheduler switching:** Calls `com.steampowered.SteamOSManager1.RootManager` (`CpuScheduler` property: `"none"` or `"lavd"`) on the system D-Bus, with automatic fallback to `systemctl start/stop scx.service`.
- **LAVD flag overrides:** Manages `/etc/systemd/system/scx.service.d/50-decky-cpu-scheduler.conf` (`SCX_FLAGS_OVERRIDE`), preserving base flags from `/etc/default/scx`. If custom flags ever fail to attach, the plugin automatically falls back to stock Valve flags. Uninstalling the plugin removes the drop-in cleanly.
- **Game detection:** Scans `/proc` for active Steam `reaper SteamLaunch AppId=<id> -- ...` processes using immutable kernel `starttime` ticks from `/proc/<pid>/stat`, so both Steam games and non-Steam shortcuts work reliably and survive Decky restarts.

## For Developers

Build the frontend bundle and run backend unit tests from the repository root:

```bash
npm install
npx tsc --noEmit
npm run build
python3 tests/test_backend.py
```

Package an installable Decky ZIP archive:

```bash
python3 - <<'PY'
from zipfile import ZipFile, ZIP_DEFLATED

files = ["LICENSE", "plugin.json", "package.json", "main.py", "dist/index.js"]
with ZipFile("decky-cpu-scheduler-dev.zip", "w", ZIP_DEFLATED) as zf:
    for f in files:
        zf.write(f, f"CPU Scheduler/{f}")
PY
```

## License

[BSD 3-Clause License](LICENSE)
