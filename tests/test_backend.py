"""Unit tests for the CPU Scheduler Decky plugin backend (main.py)."""

import asyncio
import json
import logging
import os
import sys
import tempfile
import types
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def _install_fake_decky(settings_dir):
    mod = types.ModuleType("decky")
    mod.DECKY_PLUGIN_SETTINGS_DIR = settings_dir
    mod.logger = logging.getLogger("cpu-scheduler-test")
    mod.events = []

    async def emit(event, *args):
        mod.events.append((event, *args))

    mod.emit = emit
    sys.modules["decky"] = mod
    return mod


class BackendTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.decky = _install_fake_decky(self.tmpdir.name)
        sys.modules.pop("main", None)
        import main

        self.main = main
        self.main.SETTINGS_PATH = os.path.join(self.tmpdir.name, "settings.json")

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_clean_subprocess_env_strips_pyinstaller_ld_path(self):
        old_ld = os.environ.get("LD_LIBRARY_PATH")
        old_orig = os.environ.get("LD_LIBRARY_PATH_ORIG")
        try:
            os.environ["LD_LIBRARY_PATH"] = "/tmp/_MEI99999"
            os.environ["LD_LIBRARY_PATH_ORIG"] = "/usr/lib"
            env = self.main.clean_subprocess_env()
            self.assertEqual(env.get("LD_LIBRARY_PATH"), "/usr/lib")
            self.assertEqual(env.get("LC_ALL"), "C")

            del os.environ["LD_LIBRARY_PATH_ORIG"]
            env2 = self.main.clean_subprocess_env()
            self.assertNotIn("LD_LIBRARY_PATH", env2)
        finally:
            for k, v in [("LD_LIBRARY_PATH", old_ld), ("LD_LIBRARY_PATH_ORIG", old_orig)]:
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_valve_flags_parsing(self):
        scx_file = os.path.join(self.tmpdir.name, "scx")
        self.main.SCX_DEFAULTS = scx_file + ".missing"
        self.assertEqual(self.main.valve_flags(), self.main.VALVE_FLAGS_FALLBACK)

        self.main.SCX_DEFAULTS = scx_file
        cases = [
            ("SCX_SCHEDULER=scx_lavd\n#SCX_FLAGS='--foo'\n", ""),
            ("SCX_FLAGS='--pinned-slice-us 500 --dd-max-wait-us 0'\n", "--pinned-slice-us 500 --dd-max-wait-us 0"),
            ('  export SCX_FLAGS="--foo 1   --bar 2" # comment\n', "--foo 1 --bar 2"),
            ("SCX_FLAGS=--old 1\nSCX_FLAGS=--new 2 # trailing\n", "--new 2"),
        ]
        for content, expected in cases:
            with open(scx_file, "w") as f:
                f.write(content)
            self.assertEqual(self.main.valve_flags(), expected)

    def test_malformed_settings_resilience(self):
        for payload in ["null", "[1, 2]", "42", '{"games": [1], "rules": "invalid"}']:
            with open(self.main.SETTINGS_PATH, "w") as f:
                f.write(payload)
            plugin = self.main.Plugin()
            plugin._load()
            self.assertEqual(plugin.settings, {"global": "lavd", "lavd_profile": "valve", "games": {}})

    def test_game_profiles_toasts_fallback_and_recovery(self):
        with open(self.main.SETTINGS_PATH, "w") as f:
            json.dump(
                {
                    "global": "lavd",
                    "lavd_profile": "valve",
                    "rules": {"3764200": {"name": "RE9", "mode": "lavd", "profile": "performance"}},
                },
                f,
            )

        state = {"sched": "lavd", "flags": "valve"}
        running = {}
        ctl = {"fail": False, "fallback": False}

        self.main.valve_flags = lambda: "--pinned-slice-us 500 --dd-max-wait-us 0"
        self.main.actual_scheduler = lambda: state["sched"]
        self.main.scan_procs = lambda: (
            dict(running),
            self.main.expected_flags(state["flags"]) if state["sched"] == "lavd" else None,
        )

        async def fake_apply(plugin_self, mode, prof):
            plugin_self.last_error = ""
            if ctl["fail"]:
                plugin_self.last_error = f"Не удалось включить {'LAVD' if mode == 'lavd' else 'EEVDF'}"
                return False, None
            if ctl["fallback"] and mode == "lavd" and prof != "valve":
                state["sched"] = "lavd"
                state["flags"] = "valve"
                plugin_self.fallback_for = ("lavd", prof)
                plugin_self.last_error = "Профиль LAVD не запустился — работают настройки Valve"
                return True, "valve"
            state["sched"] = mode
            if mode == "lavd":
                state["flags"] = prof
            return True, (prof if mode == "lavd" else None)

        self.main.Plugin._apply = fake_apply

        async def scenario():
            p = self.main.Plugin()
            p._load()
            await p._reconcile(force=True, boot=True)
            self.assertEqual(self.decky.events, [])

            # Game launch switches to saved profile and emits toast
            running[3764200] = 100
            await p._reconcile()
            self.assertEqual(state, {"sched": "lavd", "flags": "performance"})
            self.assertEqual(self.decky.events[-1], ("scheduler_changed", "lavd", "performance", "RE9"))

            # Manual user change switches immediately without emitting auto-game toast
            before_cnt = len(self.decky.events)
            st_pending = await p.set_game(3764200, "RE9", "lavd", "smooth")
            self.assertTrue(st_pending["switching"])
            await p._reconcile()
            self.assertEqual(state["flags"], "smooth")
            self.assertEqual(len(self.decky.events), before_cnt)

            # Toggle off keeps saved profile while reverting active scheduler to system default
            await p.set_game_enabled(3764200, "RE9", False, "lavd", "valve")
            await p._reconcile()
            st = await p.get_state()
            self.assertEqual(state["flags"], "valve")
            self.assertEqual(st["games"]["3764200"]["profile"], "smooth")
            self.assertFalse(st["games"]["3764200"]["enabled"])

            # Toggle on restores saved profile
            await p.set_game_enabled(3764200, "RE9", True, "lavd", "valve")
            await p._reconcile()
            self.assertEqual(state["flags"], "smooth")

            # Game exit restores system default and emits toast
            del running[3764200]
            await p._reconcile()
            self.assertEqual(state["flags"], "valve")
            self.assertEqual(self.decky.events[-1], ("scheduler_changed", "lavd", "valve", None))

            # Custom profile failure falls back to Valve flags without spin-retrying
            ctl["fallback"] = True
            await p.set_system("lavd", "smooth")
            await p._reconcile()
            st = await p.get_state()
            self.assertEqual(st["active_profile"], "valve")
            self.assertIn("работают настройки Valve", st["error"])
            self.assertFalse(st["switching"])
            ctl["fallback"] = False

            # Timeout error clears automatically once late BPF load finishes attaching
            ctl["fail"] = True
            await p.set_system("lavd", "performance")
            await p._reconcile()
            self.assertIn("Не удалось", (await p.get_state())["error"])
            ctl["fail"] = False
            state["sched"] = "lavd"
            state["flags"] = "performance"
            await p._reconcile()
            self.assertEqual((await p.get_state())["error"], "")

            # Instant _main / _unload cancellation
            p2 = self.main.Plugin()
            await p2._main()
            await p2._unload()
            self.assertIsNone(p2.task)

        asyncio.run(scenario())

    def test_systemctl_always_runs_even_when_steamos_manager_returns_zero(self):
        """Regression test: SteamOSManager1 returns rc=0 as a no-op when its
        cached CpuScheduler property is out of sync with scx.service."""
        calls = []
        state = {"sched": "lavd", "lavd_args": ["--pinned-slice-us", "500", "--dd-max-wait-us", "0"]}

        self.main.valve_flags = lambda: "--pinned-slice-us 500 --dd-max-wait-us 0"
        self.main.actual_scheduler = lambda: state["sched"]
        self.main.scan_procs = lambda: ({}, state["lavd_args"])

        async def fake_run(*cmd, timeout=20):
            calls.append(cmd)
            if cmd[:3] == ("systemctl", "stop", "scx.service"):
                state["sched"] = "none"
                state["lavd_args"] = None
            elif cmd[:2] == ("systemctl", "start") or cmd[:2] == ("systemctl", "restart"):
                state["sched"] = "lavd"
                state["lavd_args"] = self.main.expected_flags("valve")
            # busctl returns rc=0 WITHOUT changing state (simulating desynced SteamOSManager1)
            return 0, ""

        self.main.run = fake_run

        async def scenario():
            p = self.main.Plugin()
            # Stop LAVD -> EEVDF must call systemctl stop scx.service even though busctl returned 0
            ok = await p._stop_lavd()
            self.assertTrue(ok)
            self.assertEqual(state["sched"], "none")
            self.assertIn(("systemctl", "stop", "scx.service"), calls)

            # Start LAVD must reset-failed + systemctl start + sync busctl
            calls.clear()
            await p._start_lavd("valve")
            self.assertIn(("systemctl", "reset-failed", "scx.service"), calls)
            self.assertIn(("systemctl", "start", "scx.service"), calls)
            self.assertTrue(any(c[0] == "busctl" and c[-1] == "lavd" for c in calls))

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
