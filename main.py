"""CPU Scheduler — Decky plugin backend (runs as root).

Model
-----
* System settings: scheduler ("none" = kernel EEVDF, "lavd" = scx_lavd) and
  LAVD profile. Persist across reboots and are re-applied on boot.
* Per-game settings: scheduler and LAVD profile, each either "system"
  (inherit the system value) or an explicit value. A game with both set to
  "system" has no entry.
* While a game with settings is running (detected via Steam's `reaper`
  process, so it also works for non-Steam shortcuts and survives Decky
  restarts), its settings win. If several such games run, the most recently
  started one wins. After it exits, the system settings come back.
* A watchdog re-asserts the wanted state every 2 s, so other tools changing
  the scheduler behind our back get corrected.
"""

import asyncio
import json
import os
import re
import time

import decky

SETTINGS_PATH = os.path.join(decky.DECKY_PLUGIN_SETTINGS_DIR, "settings.json")
DROPIN_DIR = "/etc/systemd/system/scx.service.d"
DROPIN_PATH = os.path.join(DROPIN_DIR, "50-decky-cpu-scheduler.conf")
SCX_DEFAULTS = "/etc/default/scx"
SCHED_EXT_STATE = "/sys/kernel/sched_ext/state"
SCHED_EXT_OPS = "/sys/kernel/sched_ext/root/ops"

BUS_NAME = "com.steampowered.SteamOSManager1"
BUS_PATH = "/com/steampowered/SteamOSManager1"
BUS_IFACE = "com.steampowered.SteamOSManager1.RootManager"

SYSTEM = "system"
MODES = ("none", "lavd")
VALVE_FLAGS_FALLBACK = "--pinned-slice-us 500 --dd-max-wait-us 0"
# Extra flags appended to Valve's defaults for each LAVD profile.
PROFILES = {
    "valve": "",
    "smooth": "--no-slice-boost --slice-max-us 2000",
    "performance": "--performance --no-slice-boost --slice-max-us 2000",
}

POLL_SEC = 2.0
FAIL_BACKOFF_SEC = 30.0

log = decky.logger


async def run(*cmd, timeout=20):
    """Run a command, return (rc, combined output)."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env={**os.environ, "LC_ALL": "C"},
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError:
            proc.kill()
            return 1, f"timeout: {' '.join(cmd)}"
        return proc.returncode, out.decode(errors="replace").strip()
    except Exception as e:  # noqa: BLE001
        return 1, str(e)


def read_text(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ""


def actual_scheduler():
    """'lavd' if scx_lavd is attached, 'none' if kernel EEVDF, else 'other'."""
    if read_text(SCHED_EXT_STATE) != "enabled":
        return "none"
    return "lavd" if read_text(SCHED_EXT_OPS).startswith("lavd") else "other"


def valve_flags():
    m = re.search(r"^SCX_FLAGS=['\"]?(.*?)['\"]?\s*$", read_text(SCX_DEFAULTS), re.M)
    return m.group(1).strip() if m else VALVE_FLAGS_FALLBACK


def scan_procs():
    """One pass over /proc.

    Returns ({appid: start_time} of games launched through Steam's reaper,
             argv of the running scx_lavd or None).
    """
    games, lavd = {}, None
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        comm = read_text(f"/proc/{pid}/comm")
        if comm not in ("reaper", "scx_lavd"):
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                args = [a.decode(errors="replace") for a in f.read().split(b"\0") if a]
            started = os.stat(f"/proc/{pid}").st_mtime
        except OSError:
            continue
        if comm == "scx_lavd":
            lavd = args[1:]
            continue
        for a in args:
            if a.startswith("AppId="):
                try:
                    appid = int(a[6:])
                except ValueError:
                    break
                if appid > 0:
                    games[appid] = min(started, games.get(appid, started))
                break
    return games, lavd


def expected_flags(profile):
    return f"{valve_flags()} {PROFILES.get(profile, '')}".split()


def clean_game(v, key):
    """Normalise a stored game entry; None if it carries nothing."""
    if not isinstance(v, dict):
        return None
    mode = v.get("mode") if v.get("mode") in MODES else SYSTEM
    prof = v.get("profile") if v.get("profile") in PROFILES else SYSTEM
    if mode == SYSTEM and prof == SYSTEM:
        return None
    return {
        "name": str(v.get("name") or key),
        "mode": mode,
        "profile": prof,
        "enabled": bool(v.get("enabled", True)),
    }


def profile_of(args):
    """Which profile a running scx_lavd argv corresponds to (or None)."""
    if args is None:
        return None
    for p in PROFILES:
        if args == expected_flags(p):
            return p
    return None


class Plugin:
    def _init_fields(self):
        self.settings = {"global": "lavd", "lavd_profile": "valve", "games": {}}
        self.running = {}
        self.applied = None  # (mode, profile) we last applied
        self.target_flags = None  # scx_lavd argv we expect to be running
        self.last_error = ""
        self.fail_until = 0.0
        self.lock = asyncio.Lock()
        self.kick = asyncio.Event()
        self.task = None

    # ---------- settings ----------
    def _load(self):
        try:
            with open(SETTINGS_PATH) as f:
                data = json.load(f)
        except (OSError, ValueError):
            data = {}
        s = self.settings
        if data.get("global") in MODES:
            s["global"] = data["global"]
        if data.get("lavd_profile") in PROFILES:
            s["lavd_profile"] = data["lavd_profile"]
        # "rules" = v1.0/1.1 format, "games" = current format
        for k, v in {**(data.get("rules") or {}), **(data.get("games") or {})}.items():
            g = clean_game(v, k)
            if g:
                s["games"][str(k)] = g

    def _save(self):
        os.makedirs(os.path.dirname(SETTINGS_PATH), exist_ok=True)
        tmp = SETTINGS_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.settings, f, ensure_ascii=False, indent=2)
        os.replace(tmp, SETTINGS_PATH)

    # ---------- resolution ----------
    def _resolve(self, game):
        mode = game["mode"] if game and game["mode"] != SYSTEM else self.settings["global"]
        prof = game["profile"] if game and game["profile"] != SYSTEM else self.settings["lavd_profile"]
        return mode, prof

    def _effective(self):
        """(mode, profile, appid whose settings are in force or None)."""
        best = None
        for appid, started in self.running.items():
            game = self.settings["games"].get(str(appid))
            if game and game["enabled"] and (best is None or started > best[1]):
                best = (appid, started)
        if best:
            mode, prof = self._resolve(self.settings["games"][str(best[0])])
            return mode, prof, best[0]
        mode, prof = self._resolve(None)
        return mode, prof, None

    # ---------- LAVD flags drop-in ----------
    async def _sync_dropin(self, profile):
        """Write/remove the scx.service drop-in. Returns True if it changed."""
        extra = PROFILES.get(profile, "")
        want = None
        if extra:
            flags = f"{valve_flags()} {extra}".strip()
            want = (
                "# Managed by Decky plugin 'CPU Scheduler'. Do not edit.\n"
                "[Service]\n"
                f'Environment="SCX_FLAGS_OVERRIDE={flags}"\n'
            )
        have = (read_text(DROPIN_PATH) + "\n") if os.path.exists(DROPIN_PATH) else None
        if have == want:
            return False
        if want is None:
            os.remove(DROPIN_PATH)
        else:
            os.makedirs(DROPIN_DIR, exist_ok=True)
            with open(DROPIN_PATH, "w") as f:
                f.write(want)
        await run("systemctl", "daemon-reload")
        return True

    # ---------- switching ----------
    async def _set_scheduler(self, mode):
        rc, out = await run(
            "busctl", "--system", "set-property", BUS_NAME, BUS_PATH, BUS_IFACE,
            "CpuScheduler", "s", mode, timeout=10,
        )
        if rc != 0:
            log.warning(f"SteamOSManager set {mode} failed ({out}); using systemctl")
            rc, out = await run("systemctl", "start" if mode == "lavd" else "stop", "scx.service")
        return rc, out

    async def _wait_for(self, mode, seconds=8.0):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if actual_scheduler() == mode:
                return True
            await asyncio.sleep(0.25)
        return actual_scheduler() == mode

    async def _wait_lavd(self, profile, seconds=40.0):
        """Wait until scx_lavd with the profile's flags is attached.

        Loading the BPF scheduler can take 10+ s while a heavy game runs, so
        be patient as long as the right process exists; give up early only
        if it is missing or has the wrong flags for a while.
        """
        want = expected_flags(profile)
        end = time.monotonic() + seconds
        bad_since = None
        while time.monotonic() < end:
            args = scan_procs()[1]
            if args == want:
                if actual_scheduler() == "lavd":
                    return True
                bad_since = None
            else:
                bad_since = bad_since or time.monotonic()
                if time.monotonic() - bad_since > 5:
                    return False
            await asyncio.sleep(0.3)
        return False

    async def _start_lavd(self, profile):
        want = expected_flags(profile)
        args = scan_procs()[1]
        if args == want:
            return  # already running or still loading with the right flags
        if args is not None:
            await run("systemctl", "restart", "scx.service")
        else:
            await run("systemctl", "reset-failed", "scx.service")
            await self._set_scheduler("lavd")

    async def _apply(self, mode, profile):
        if mode == "lavd":
            self.target_flags = expected_flags(profile)
            await self._sync_dropin(profile)
            await self._start_lavd(profile)
            ok = await self._wait_lavd(profile)
            if not ok:
                log.warning(f"LAVD '{profile}' not up yet, retrying once")
                await run("systemctl", "reset-failed", "scx.service")
                await run("systemctl", "restart", "scx.service")
                ok = await self._wait_lavd(profile)
            if not ok and PROFILES.get(profile):
                log.error(f"LAVD failed to start with profile '{profile}', falling back to Valve flags")
                await self._sync_dropin("valve")
                self.target_flags = expected_flags("valve")
                await self._start_lavd("valve")
                ok = await self._wait_lavd("valve")
                self.last_error = (
                    "Профиль LAVD не запустился — работают настройки Valve" if ok else "Не удалось включить LAVD"
                )
                return ok
        else:
            if actual_scheduler() != "none" or scan_procs()[1] is not None:
                await self._set_scheduler("none")
            ok = await self._wait_for("none", 15.0)
        self.last_error = "" if ok else f"Не удалось включить {'LAVD' if mode == 'lavd' else 'EEVDF'}"
        return ok

    async def _reconcile(self, force=False, source="auto"):
        async with self.lock:
            prev_running = set(self.running)
            self.running, lavd_args = scan_procs()
            mode, profile, appid = self._effective()
            want = (mode, profile if mode == "lavd" else None)
            in_sync = (
                want == self.applied
                and actual_scheduler() == mode
                and (mode != "lavd" or lavd_args == self.target_flags)
            )
            if in_sync and not force:
                return
            if not force and want == self.applied and time.monotonic() < self.fail_until:
                return
            before = (actual_scheduler(), self.applied)
            ok = await self._apply(mode, profile)
            self.applied = want
            self.fail_until = 0.0 if ok else time.monotonic() + FAIL_BACKOFF_SEC
            log.info(f"apply {want} source={source} game={appid} before={before} now={actual_scheduler()} ok={ok}")
            game_event = set(self.running) != prev_running
            if source == "auto" and game_event and before[1] != want:
                name = self.settings["games"].get(str(appid), {}).get("name") if appid else None
                await decky.emit("scheduler_changed", mode, profile, name)

    async def _loop(self):
        # User changes only save settings and kick this loop, so rapid taps
        # coalesce into one switch to the latest choice.
        while True:
            try:
                await self._reconcile()
            except Exception as e:  # noqa: BLE001
                log.exception(f"reconcile failed: {e}")
            try:
                await asyncio.wait_for(self.kick.wait(), POLL_SEC)
            except asyncio.TimeoutError:
                pass
            self.kick.clear()

    # ---------- lifecycle ----------
    async def _main(self):
        self._init_fields()
        self._load()
        log.info(f"CPU Scheduler started, settings={self.settings}")
        try:
            await self._reconcile(force=True, source="boot")
        except Exception as e:  # noqa: BLE001
            log.exception(f"initial apply failed: {e}")
        self.task = asyncio.get_event_loop().create_task(self._loop())

    async def _unload(self):
        # Keep it instant: Decky kills plugins that take >5 s, and a plugin
        # reload/update would otherwise flap the scheduler. The next start
        # re-applies the right state anyway.
        if self.task:
            self.task.cancel()
            self.task = None

    async def _uninstall(self):
        # Leave the system on Valve's stock LAVD flags.
        if os.path.exists(DROPIN_PATH):
            os.remove(DROPIN_PATH)
            await run("systemctl", "daemon-reload")
            if actual_scheduler() == "lavd":
                await run("systemctl", "restart", "scx.service")

    # ---------- API for the frontend ----------
    async def get_state(self):
        mode, profile, appid = self._effective()
        active = actual_scheduler()
        return {
            "global": self.settings["global"],
            "lavd_profile": self.settings["lavd_profile"],
            "games": self.settings["games"],
            "running": sorted(self.running, key=lambda a: self.running[a]),
            "active": active,
            "active_profile": profile_of(scan_procs()[1]) if active == "lavd" else None,
            "effective": mode,
            "effective_profile": profile,
            "source_appid": appid,
            "switching": self.lock.locked() or self.applied != (mode, profile if mode == "lavd" else None),
            "error": self.last_error,
        }

    async def set_system(self, mode, profile):
        if mode in MODES:
            self.settings["global"] = mode
        if profile in PROFILES:
            self.settings["lavd_profile"] = profile
        self._save()
        self.kick.set()
        return await self.get_state()

    async def set_game(self, appid, name, mode, profile):
        """Save a game's own settings (and turn its profile on)."""
        key = str(int(appid))
        g = clean_game({"name": name or key, "mode": mode, "profile": profile, "enabled": True}, key)
        if g:
            self.settings["games"][key] = g
        self._save()
        self.kick.set()
        return await self.get_state()

    async def set_game_enabled(self, appid, name, enabled, mode, profile):
        """Turn a game's profile on/off. Off keeps the saved choice; on
        restores it, or starts from the given values the first time."""
        key = str(int(appid))
        g = self.settings["games"].get(key)
        if g:
            g["enabled"] = bool(enabled)
        elif enabled:
            g = clean_game({"name": name or key, "mode": mode, "profile": profile, "enabled": True}, key)
            if g:
                self.settings["games"][key] = g
        self._save()
        self.kick.set()
        return await self.get_state()

    async def forget_game(self, appid):
        self.settings["games"].pop(str(int(appid)), None)
        self._save()
        self.kick.set()
        return await self.get_state()
