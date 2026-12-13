"""CPU Scheduler — Decky plugin backend (runs as root).

Model
-----
* System settings: scheduler ("none" = kernel EEVDF, "lavd" = scx_lavd) and
  LAVD profile. Persist across reboots and are re-applied on boot.
* Per-game settings: scheduler and LAVD profile, each either "system"
  (inherit the system value) or an explicit value, plus an `enabled` toggle.
  A game with both set to "system" has no entry.
* While a game with an enabled profile is running (detected via Steam's
  `reaper` process, so it also works for non-Steam shortcuts and survives
  Decky restarts), its settings win. If several such games run, the most
  recently started one wins. After it exits, the system settings come back.
* A watchdog re-asserts the wanted state every 2 s, so other tools changing
  the scheduler behind our back get corrected.
"""

import asyncio
import json
import os
import shlex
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


def clean_subprocess_env():
    """Strip PyInstaller's LD_LIBRARY_PATH so host systemd/busctl binaries use system libs."""
    env = {k: v for k, v in os.environ.items() if k != "LD_LIBRARY_PATH"}
    if "LD_LIBRARY_PATH_ORIG" in os.environ:
        env["LD_LIBRARY_PATH"] = os.environ["LD_LIBRARY_PATH_ORIG"]
    env["LC_ALL"] = "C"
    return env


async def run(*cmd, timeout=20):
    """Run a command, return (rc, combined output)."""
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=clean_subprocess_env(),
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return 1, f"timeout: {' '.join(cmd)}"
        return proc.returncode, out.decode(errors="replace").strip()
    except asyncio.CancelledError:
        if proc is not None and proc.returncode is None:
            proc.kill()
            await proc.wait()
        raise
    except Exception as e:  # noqa: BLE001
        return 1, str(e)


def read_text(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ""


def atomic_write(path, text):
    """Atomically write text via a hidden dot-tmp file + fsync + replace."""
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    tmp = os.path.join(directory, f".{os.path.basename(path)}.tmp")
    with open(tmp, "w") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def actual_scheduler():
    """'lavd' if scx_lavd is attached, 'none' if kernel EEVDF, else 'other'."""
    if read_text(SCHED_EXT_STATE) != "enabled":
        return "none"
    return "lavd" if read_text(SCHED_EXT_OPS).startswith("lavd") else "other"


def valve_flags():
    """Parse SCX_FLAGS from /etc/default/scx matching systemd EnvironmentFile semantics."""
    try:
        with open(SCX_DEFAULTS) as f:
            raw = f.read()
    except OSError:
        return VALVE_FLAGS_FALLBACK
    found = None
    for line in raw.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("export ") or s.startswith("export\t"):
            s = s[6:].lstrip()
        if not s.startswith("SCX_FLAGS="):
            continue
        rhs = s[len("SCX_FLAGS="):]
        try:
            parts = shlex.split(rhs, comments=True)
        except ValueError:
            parts = [rhs.strip().strip("'\"")]
        found = " ".join(" ".join(parts).split())
    return found if found is not None else ""


def _proc_starttime(pid):
    """Return immutable boot-clock starttime ticks for a live (non-zombie) PID, or None."""
    raw = read_text(f"/proc/{pid}/stat")
    if not raw:
        return None
    parts = raw.rsplit(")", 1)
    if len(parts) != 2:
        return None
    fields = parts[1].split()
    if len(fields) < 20 or fields[0] in ("Z", "X"):
        return None
    try:
        return int(fields[19])
    except ValueError:
        return None


def scan_procs():
    """One pass over /proc.

    Returns ({appid: start_ticks} of games launched through Steam's reaper,
             argv of the newest live scx_lavd process or None).
    """
    games = {}
    lavd, lavd_started = None, -1
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        comm = read_text(f"/proc/{pid}/comm")
        if comm not in ("reaper", "scx_lavd"):
            continue
        started = _proc_starttime(pid)
        if started is None:
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                args = [a.decode(errors="replace") for a in f.read().split(b"\0") if a]
        except OSError:
            continue
        if not args:
            continue
        if comm == "scx_lavd":
            if started >= lavd_started:
                lavd = args[1:]
                lavd_started = started
            continue
        # Steam reaper invocation: reaper SteamLaunch AppId=<id> -- <command...>
        header = []
        for a in args[1:]:
            if a == "--":
                break
            header.append(a)
        if "SteamLaunch" not in header:
            continue
        for a in header:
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
    def __init__(self):
        self._init_fields()

    def _init_fields(self):
        self.settings = {"global": "lavd", "lavd_profile": "valve", "games": {}}
        self.running = {}
        self.applied = None  # (mode, profile_or_None) confirmed running
        self.applied_appid = None
        self.fallback_for = None  # (mode, profile) currently resting on Valve fallback
        self.fail_want = None  # (mode, profile_or_None) currently in failure backoff
        self.fail_until = 0.0
        self.last_error = ""
        self.user_kicked = False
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
        if not isinstance(data, dict):
            data = {}
        s = self.settings
        if data.get("global") in MODES:
            s["global"] = data["global"]
        if data.get("lavd_profile") in PROFILES:
            s["lavd_profile"] = data["lavd_profile"]
        # "rules" = v1.0/1.1 format, "games" = current format
        rules = data.get("rules") if isinstance(data.get("rules"), dict) else {}
        games = data.get("games") if isinstance(data.get("games"), dict) else {}
        for k, v in {**rules, **games}.items():
            g = clean_game(v, k)
            if g:
                s["games"][str(k)] = g

    def _save(self):
        atomic_write(SETTINGS_PATH, json.dumps(self.settings, ensure_ascii=False, indent=2))

    def _notify_user_change(self):
        self.last_error = ""
        self.fallback_for = None
        self.fail_want = None
        self.fail_until = 0.0
        self.user_kicked = True
        self.kick.set()

    # ---------- resolution ----------
    def _resolve(self, game):
        mode = game["mode"] if game and game["mode"] != SYSTEM else self.settings["global"]
        prof = game["profile"] if game and game["profile"] != SYSTEM else self.settings["lavd_profile"]
        return mode, prof

    def _effective(self, running=None):
        """(mode, profile, appid whose settings are in force or None)."""
        active_games = self.running if running is None else running
        best = None
        for appid, started in active_games.items():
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
            try:
                os.remove(DROPIN_PATH)
            except FileNotFoundError:
                return False
        else:
            atomic_write(DROPIN_PATH, want)
        await run("systemctl", "daemon-reload")
        return True

    # ---------- switching ----------
    async def _sync_steamos_manager(self, mode):
        """Best-effort sync of SteamOSManager1's cached CpuScheduler property.

        Note: SteamOSManager1 treats set-property as a no-op (rc=0) whenever its
        cached property already matches `mode`, even if scx.service is out of
        sync (e.g. after a direct systemctl restart or StartLimitBurst hit).
        Always pair this with explicit systemctl start/restart/stop on scx.service.
        """
        rc, out = await run(
            "busctl", "--system", "set-property", BUS_NAME, BUS_PATH, BUS_IFACE,
            "CpuScheduler", "s", mode, timeout=5,
        )
        if rc != 0:
            log.debug(f"SteamOSManager1 sync {mode} returned rc={rc}: {out}")

    async def _wait_stopped(self, seconds=8.0):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if actual_scheduler() == "none" and scan_procs()[1] is None:
                return True
            await asyncio.sleep(0.25)
        return actual_scheduler() == "none" and scan_procs()[1] is None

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
        if args != want:
            # Always reset-failed first so scx.service's StartLimitBurst=2/30s
            # never blocks rapid user switches.
            await run("systemctl", "reset-failed", "scx.service")
            action = "restart" if args is not None else "start"
            await run("systemctl", action, "scx.service")
        await self._sync_steamos_manager("lavd")

    async def _stop_lavd(self):
        await self._sync_steamos_manager("none")
        await run("systemctl", "stop", "scx.service")
        await run("systemctl", "reset-failed", "scx.service")
        if await self._wait_stopped(8.0):
            return True
        # Fallback in case an orphan scx_lavd was launched outside scx.service.
        log.warning("scx_lavd still active after systemctl stop, terminating stray process")
        await run("systemctl", "stop", "scx.service")
        await run("pkill", "-TERM", "-x", "scx_lavd")
        return await self._wait_stopped(7.0)

    async def _apply(self, mode, profile):
        """Apply (mode, profile). Returns (ok, applied_profile_or_None)."""
        self.last_error = ""
        if mode == "lavd":
            await self._sync_dropin(profile)
            await self._start_lavd(profile)
            ok = await self._wait_lavd(profile)
            if not ok:
                log.warning(f"LAVD '{profile}' not up yet, retrying once")
                await run("systemctl", "reset-failed", "scx.service")
                await run("systemctl", "restart", "scx.service")
                await self._sync_steamos_manager("lavd")
                ok = await self._wait_lavd(profile)
            if ok:
                return True, profile
            if PROFILES.get(profile):
                log.error(f"LAVD failed to start with profile '{profile}', falling back to Valve flags")
                await self._sync_dropin("valve")
                await self._start_lavd("valve")
                fb_ok = await self._wait_lavd("valve")
                if fb_ok:
                    self.fallback_for = ("lavd", profile)
                    self.last_error = "Профиль LAVD не запустился — работают настройки Valve"
                    return True, "valve"
            self.last_error = "Не удалось включить LAVD"
            return False, None

        if actual_scheduler() != "none" or scan_procs()[1] is not None:
            ok = await self._stop_lavd()
        else:
            await self._sync_steamos_manager("none")
            ok = True
        if not ok:
            self.last_error = "Не удалось включить EEVDF"
            return False, None
        return True, None

    async def _maybe_emit_toast(self, boot, user_kicked, prev_appid, appid, prev_applied, new_applied, mode, prof):
        if boot or user_kicked or appid == prev_appid or prev_applied == new_applied:
            return
        if prev_applied is None:
            return
        name = self.settings["games"].get(str(appid), {}).get("name") if appid else None
        await decky.emit("scheduler_changed", mode, prof, name)

    async def _reconcile(self, force=False, boot=False):
        async with self.lock:
            user_kicked = self.user_kicked
            self.user_kicked = False
            self.running, lavd_args = scan_procs()
            mode, profile, appid = self._effective()
            want = (mode, profile if mode == "lavd" else None)
            actual = actual_scheduler()
            want_flags = expected_flags(profile) if mode == "lavd" else None
            in_sync = actual == mode and (mode != "lavd" or lavd_args == want_flags)

            if in_sync and not force:
                # Clear any stale timeout error if a slow BPF load finished attaching late.
                self.last_error = ""
                self.fallback_for = None
                self.fail_want = None
                self.fail_until = 0.0
                prev_applied, prev_appid = self.applied, self.applied_appid
                self.applied = want
                self.applied_appid = appid
                await self._maybe_emit_toast(boot, user_kicked, prev_appid, appid, prev_applied, want, mode, profile)
                return

            if not force and want == self.fallback_for and actual == "lavd" and lavd_args == expected_flags("valve"):
                self.applied = ("lavd", "valve")
                self.applied_appid = appid
                return

            if not force and want == self.fail_want and time.monotonic() < self.fail_until:
                return

            self.fallback_for = None
            prev_applied, prev_appid = self.applied, self.applied_appid
            before = (actual, prev_applied)
            ok, applied_prof = await self._apply(mode, profile)
            source = "boot" if boot else ("user" if user_kicked else "auto")
            log.info(f"apply {want} source={source} game={appid} before={before} now={actual_scheduler()} ok={ok}")
            if ok:
                new_applied = (mode, applied_prof if mode == "lavd" else None)
                self.applied = new_applied
                self.fail_want = None
                self.fail_until = 0.0
                await self._maybe_emit_toast(
                    boot, user_kicked, prev_appid, appid, prev_applied, new_applied, mode, applied_prof or profile
                )
                self.applied_appid = appid
            else:
                self.fail_want = want
                self.fail_until = time.monotonic() + FAIL_BACKOFF_SEC

    async def _loop(self):
        # First pass runs as boot reconciliation; subsequent passes coalesce
        # rapid user taps into a single switch to the latest choice.
        boot = True
        while True:
            try:
                await self._reconcile(force=boot, boot=boot)
            except Exception as e:  # noqa: BLE001
                log.exception(f"reconcile failed: {e}")
            boot = False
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
        self.task = asyncio.create_task(self._loop())

    async def _unload(self):
        # Keep it instant: Decky kills plugins that take >5 s, and a plugin
        # reload/update would otherwise flap the scheduler. The next start
        # re-applies the right state anyway.
        task, self.task = self.task, None
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def _uninstall(self):
        # Leave the system on Valve's stock LAVD flags.
        try:
            os.remove(DROPIN_PATH)
        except FileNotFoundError:
            return
        await run("systemctl", "daemon-reload")
        if actual_scheduler() == "lavd":
            await run("systemctl", "restart", "scx.service")

    # ---------- API for the frontend ----------
    async def get_state(self):
        running, lavd_args = scan_procs()
        self.running = running
        mode, profile, appid = self._effective(running)
        active = actual_scheduler()
        active_prof = profile_of(lavd_args) if active == "lavd" else None
        want = (mode, profile if mode == "lavd" else None)
        in_sync = active == mode and (mode != "lavd" or lavd_args == expected_flags(profile))
        in_fallback = want == self.fallback_for and active == "lavd" and lavd_args == expected_flags("valve")
        in_backoff = want == self.fail_want and time.monotonic() < self.fail_until
        switching = self.lock.locked() or (not in_sync and not in_fallback and not in_backoff)
        return {
            "global": self.settings["global"],
            "lavd_profile": self.settings["lavd_profile"],
            "games": self.settings["games"],
            "running": sorted(running, key=lambda a: running[a]),
            "active": active,
            "active_profile": active_prof,
            "effective": mode,
            "effective_profile": profile,
            "source_appid": appid,
            "switching": switching,
            "error": self.last_error,
        }

    async def set_system(self, mode, profile):
        if mode in MODES:
            self.settings["global"] = mode
        if profile in PROFILES:
            self.settings["lavd_profile"] = profile
        self._save()
        self._notify_user_change()
        return await self.get_state()

    async def set_game(self, appid, name, mode, profile):
        """Save a game's own settings (and turn its profile on)."""
        key = str(int(appid))
        g = clean_game({"name": name or key, "mode": mode, "profile": profile, "enabled": True}, key)
        if g:
            self.settings["games"][key] = g
        else:
            self.settings["games"].pop(key, None)
        self._save()
        self._notify_user_change()
        return await self.get_state()

    async def set_game_enabled(self, appid, name, enabled, mode, profile):
        """Turn a game's profile on/off. Off keeps the saved choice; on
        restores it, or starts from the given values the first time."""
        key = str(int(appid))
        g = self.settings["games"].get(key)
        if g:
            if name:
                g["name"] = str(name)
            g["enabled"] = bool(enabled)
        elif enabled:
            g = clean_game({"name": name or key, "mode": mode, "profile": profile, "enabled": True}, key)
            if g:
                self.settings["games"][key] = g
        self._save()
        self._notify_user_change()
        return await self.get_state()
