"""Site timer arm: the backup slot, and the guard against a second chain.

Run: python3 -m unittest discover -s tests
"""
import datetime as dt
import importlib.util
import re
import unittest
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import yaml

ROOT = Path(__file__).resolve().parents[1]
ARM = ROOT / ".github" / "workflows" / "timer-arm.yml"
TIMER_PY = ROOT / ".github" / "timer.py"

ACTIVE = ("queued", "in_progress", "waiting", "requested", "pending")


def load_workflow(path):
    """GitHub Actions is YAML 1.2: `on` is a key, and `true`/`false` are booleans."""

    class Loader(yaml.SafeLoader):
        pass

    Loader.yaml_implicit_resolvers = {
        key: [item for item in vals if item[0] != "tag:yaml.org,2002:bool"]
        for key, vals in yaml.SafeLoader.yaml_implicit_resolvers.items()
    }
    Loader.add_implicit_resolver(
        "tag:yaml.org,2002:bool",
        re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"),
        list("tTfF"),
    )
    return yaml.load(path.read_text(), Loader=Loader)


def load_timer():
    spec = importlib.util.spec_from_file_location("auspex_timer", TIMER_PY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


timer = load_timer()


class Schedule(unittest.TestCase):
    def setUp(self):
        self.doc = load_workflow(ARM)

    def test_existing_slots_stay_and_backup_is_1607_edmonton(self):
        crons = self.doc["on"]["schedule"]
        self.assertEqual(
            crons,
            [
                {"cron": "20 13,14 * * *"},
                {"cron": "50 13,14 * * *"},
                {"cron": "7 15,19,23 * * *"},
                {"cron": "7 16 * * *", "timezone": "America/Edmonton"},
            ],
        )

    def test_arm_still_calls_timer_py(self):
        step = self.doc["jobs"]["arm"]["steps"][-1]
        self.assertEqual(step["run"].strip(), "python3 .github/timer.py arm")
        self.assertEqual(step["env"]["TIMER_CMD"], "arm")

    def test_arm_checks_are_serialized_apart_from_the_long_timer(self):
        self.assertEqual(
            self.doc["concurrency"],
            {"group": "auspex-timer-arm", "cancel-in-progress": False},
        )
        timer_yml = load_workflow(ROOT / ".github" / "workflows" / "timer.yml")
        self.assertEqual(timer_yml["concurrency"]["group"], "auspex-timer")

    def test_1607_edmonton_is_one_utc_hour_per_offset(self):
        zone = ZoneInfo("America/Edmonton")

        def utc_hm(year, month, day):
            local = dt.datetime(year, month, day, 16, 7, tzinfo=zone)
            utc = local.astimezone(dt.timezone.utc)
            return utc.strftime("%H:%M"), local.utcoffset()

        # Winter MST and summer MDT, before Edmonton stayed on UTC-6.
        self.assertEqual(utc_hm(2025, 1, 15), ("23:07", dt.timedelta(hours=-7)))
        self.assertEqual(utc_hm(2025, 7, 15), ("22:07", dt.timedelta(hours=-6)))
        # 2026-11-30. tzdata 2026c and later keep this day at UTC-6.
        hm, offset = utc_hm(2026, 11, 30)
        if offset == dt.timedelta(hours=-6):
            self.assertEqual(hm, "22:07")
        else:
            self.assertEqual(offset, dt.timedelta(hours=-7))
            self.assertEqual(hm, "23:07")


class DuplicateGuard(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(
            "os.environ",
            {
                "GH_TOKEN": "token",
                "GITHUB_REPOSITORY": "callumjsholes/auspex-site",
                "GITHUB_RUN_ID": "1",
                "NHL_MODEL_DISPATCH_TOKEN": "dispatch-token",
                "AUSPEX_TIMER": "public",
            },
        )
        self.env.start()

    def tearDown(self):
        self.env.stop()

    def _runs(self, status):
        return {
            "workflow_runs": [
                {"id": 5, "status": "completed"},
                {"id": 9, "status": status},
            ]
        }

    def test_active_or_queued_timer_blocks_dispatch(self):
        for status in ACTIVE:
            with self.subTest(status=status):
                calls = []

                def api(method, url, token, body=None, status=status):
                    self.assertIn("/workflows/timer.yml/runs", url)
                    return 200, self._runs(status)

                with patch.object(timer, "_api", api), patch.object(
                    timer, "dispatch", lambda *args: calls.append(args) or True
                ), patch.object(
                    timer, "read_wake", lambda *args, **kwargs: {"auspex_timer": "public"}
                ):
                    self.assertEqual(timer.arm(), 0)
                self.assertEqual(calls, [])

    def test_idle_timer_dispatches_once(self):
        calls = []

        def api(method, url, token, body=None):
            return 200, {"workflow_runs": [{"id": 5, "status": "completed"}]}

        def dispatch(repo, workflow, token, inputs=None):
            calls.append((repo, workflow, inputs))
            return True

        with patch.object(timer, "_api", api), patch.object(
            timer, "dispatch", dispatch
        ), patch.object(
            timer, "read_wake", lambda *args, **kwargs: {"auspex_timer": "public"}
        ):
            self.assertEqual(timer.arm(), 0)
        self.assertEqual(
            calls,
            [
                (
                    "callumjsholes/auspex-site",
                    "timer.yml",
                    {"auspex_timer": "public"},
                )
            ],
        )

    def test_this_run_id_does_not_count_as_busy(self):
        def api(method, url, token, body=None):
            return 200, {"workflow_runs": [{"id": 1, "status": "in_progress"}]}

        with patch.object(timer, "_api", api):
            self.assertFalse(timer.timer_busy("o/r", "t", "1"))

    def test_private_timer_does_not_dispatch(self):
        calls = []
        with patch.dict("os.environ", {"AUSPEX_TIMER": "private"}), patch.object(
            timer, "dispatch", lambda *args: calls.append(args) or True
        ), patch.object(
            timer, "read_wake", lambda *args, **kwargs: {"auspex_timer": "private"}
        ), patch.object(timer, "_api") as api:
            self.assertEqual(timer.arm(), 0)
        self.assertEqual(calls, [])
        api.assert_not_called()

    def test_missing_dispatch_token_does_not_dispatch(self):
        calls = []
        with patch.dict("os.environ", {"NHL_MODEL_DISPATCH_TOKEN": "  "}), patch.object(
            timer, "dispatch", lambda *args: calls.append(args) or True
        ), patch.object(timer, "_api") as api:
            self.assertEqual(timer.arm(), 0)
        self.assertEqual(calls, [])
        api.assert_not_called()


if __name__ == "__main__":
    unittest.main()
