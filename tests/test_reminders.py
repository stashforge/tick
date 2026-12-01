import argparse
import os
import subprocess
import runpy
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo


tick = runpy.run_path(str(Path(__file__).resolve().parents[1] / "tick"))
UTC = timezone.utc
NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)


class ReminderTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        store = tick["reminder_store"]
        with patch.dict(store.__globals__, DATA_DIR=Path(temporary.name)):
            self.db = store()
        self.addCleanup(self.db.close)

    def save(self, **fields):
        values = {"name": "water", "at": "09:00", "days": tick["reminder_days"]("all"),
                  "zone": "UTC", "id": "water-id", **fields}
        row = tuple(values.get(field) for field in tick["REMINDER_FIELDS"])
        columns = ", ".join(values)
        placeholders = ", ".join("?" for _ in values)
        with self.db:
            self.db.execute(f"INSERT INTO reminders ({columns}) VALUES ({placeholders})",
                            tuple(values.values()))
        return row

    def test_cli_value_errors_are_concise_and_on_stderr(self):
        executable = Path(__file__).resolve().parents[1] / "tick"
        cases = (
            (["--date", "2027-02-29", "--at", "9am"], "February 2027 has 28 days"),
            (["--at", "9am", "--from", "2027-04-31"], "April 2027 has 30 days"),
            (["--at", "9am", "--until", "31/12/2027"], "Expected YYYY-MM-DD"),
            (["--at", "25:00"], "Hours in 24-hour time"),
            (["--every", "45m", "--between", "8am-25:00"],
             "End time: hours in 24-hour time must be between 00 and 23"),
            (["--at", "9am", "--timezone", "Bad/Zone"], "Unknown time zone"),
            (["--at", "9am", "--action", "silent"], "Choose from notify, alarm"),
        )
        for flags, reason in cases:
            with self.subTest(flags=flags):
                result = subprocess.run(
                    [str(executable), "remind", "add", "water", *flags],
                    capture_output=True, text=True,
                    env={**os.environ, "NO_COLOR": "1"},
                )
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertTrue(result.stderr.startswith("error: invalid value for "))
                self.assertIn(reason, result.stderr)
                self.assertEqual(len(result.stderr.splitlines()), 1)

        result = subprocess.run(
            [str(executable), "remind", "add", "water", "--at", "9am", "--in", "1h"],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("usage:", result.stderr)

    def test_explicit_date_aliases_and_boundaries(self):
        for value in ("2028-02-29", "2028/02/29", "29 Feb 2028", "FEBRUARY 29 2028"):
            with self.subTest(value=value):
                self.assertEqual(tick["reminder_date"](value), "2028-02-29")
                self.assertEqual(tick["reminder_boundary"](f"{value} 2pm"), "2028-02-29 14:00")
        for value in ("29/02/2028", "29 feb", "29 Feb 2027"):
            with self.subTest(value=value), self.assertRaises(argparse.ArgumentTypeError):
                tick["reminder_date"](value)

    def test_date_shortcuts_use_reminder_zone_and_time(self):
        resolve = tick["resolve_reminder_date"]
        now = NOW.replace(hour=22)
        zone = ZoneInfo("Asia/Kolkata")
        self.assertEqual(resolve("Today", "09:00", zone, now), "2026-12-02")
        self.assertEqual(resolve("tomorrow", "09:00", zone, now), "2026-12-03")
        self.assertEqual(resolve("Wednesday", "09:00", zone, now), "2026-12-02")
        self.assertEqual(resolve("weds", "02:00", zone, now), "2026-12-09")

    def test_bulk_removal_ids_and_completion(self):
        executable = Path(__file__).resolve().parents[1] / "tick"
        with tempfile.TemporaryDirectory() as data:
            def run(*args, check=True):
                return subprocess.run([str(executable), *args], capture_output=True, text=True,
                                      check=check, env={**os.environ, "XDG_DATA_HOME": data})

            run("remind", "add", "Drink water", "--at", "9am")
            run("remind", "add", "12", "--at", "10am")
            db_path = next(Path(data).rglob("reminders.sqlite3"))
            with tick["closing"](tick["sqlite3"].connect(db_path)) as db, db:
                db.execute("""INSERT INTO reminder_history
                              SELECT id, name, ?, ?, ?, 'notify', 'dispatched', ''
                              FROM reminders WHERE name = 'Drink water'""",
                           (NOW.isoformat(), NOW.isoformat(), NOW.isoformat()))
            listing = run("remind", "list").stdout
            self.assertIn("1   Drink water\n    Scheduled · ", listing)
            self.assertNotIn(":1  Drink water", listing)
            self.assertIn("Drink water", run("remind", "show", ":1").stdout)
            self.assertEqual(run("completion", "_candidates", "--", ":", "remind", "rm", ":1").stdout,
                             ":2\n")
            self.assertEqual(run("completion", "_candidates", "--", "", "remind", "rm", ":1").stdout,
                             "12\n")
            self.assertEqual(run("remind", "rm", ":1", "missing", check=False).returncode, 1)
            self.assertIn("Drink water", run("remind", "list").stdout)
            removed = run("remind", "rm", ":1", "12", "Drink water").stdout
            self.assertEqual(removed.splitlines(), ["Removed Drink water", "Removed 12"])
            self.assertIn("Drink water", run("remind", "log", ":1").stdout)
            run("remind", "add", "New item", "--at", "9am")
            self.assertIn("3   New item", run("remind", "list").stdout)

    def test_calendar_pause_duration_and_legacy_month_alias(self):
        now = datetime(2027, 1, 31, 12, tzinfo=UTC)
        expiry = tick["pause_expiry"]
        for value in ("1M", "1mo"):
            self.assertEqual(expiry(argparse.Namespace(duration=value), UTC, now),
                             datetime(2027, 2, 28, 12, tzinfo=UTC))
        self.assertEqual(expiry(argparse.Namespace(duration="1y5M2w4d2h50m40s"), UTC, now),
                         datetime(2028, 7, 18, 14, 50, 40, tzinfo=UTC))
        self.assertEqual(expiry(argparse.Namespace(duration="1:30"), UTC, now),
                         now + timedelta(seconds=90))

    def test_calendar_days_and_elapsed_hours_across_daylight_saving(self):
        zone = ZoneInfo("America/New_York")
        now = datetime(2027, 3, 13, 17, tzinfo=UTC)
        deadline = tick["relative_deadline"]
        self.assertEqual(deadline({"d": 1}, zone, now), now + timedelta(hours=23))
        self.assertEqual(deadline({"h": 24}, zone, now), now + timedelta(hours=24))

    def test_overnight_window_uses_opening_weekday(self):
        rule = self.save(days="mon", every_sec=3600, opens="22:00", closes="02:00")
        monday = datetime(2026, 11, 30, 22, tzinfo=UTC)
        upcoming = list(tick["upcoming_reminders"](rule, UTC, monday, 4))
        self.assertEqual(upcoming, [monday + timedelta(hours=hour) for hour in range(1, 5)])

    def test_missed_one_time_reminders_catch_up_once_after_restart(self):
        self.save(on_date="2026-12-01")
        self.save(name="relative", id="relative-id", at="",
                  due_at=(NOW - timedelta(hours=1)).isoformat())
        self.save(name="recurring", id="recurring-id")
        dispatch = tick["dispatch_due_reminders"]
        launch = Mock()
        with patch.dict(dispatch.__globals__, launch_reminder=launch):
            dispatch(self.db, (UTC, "UTC"), NOW, NOW, {})
            dispatch(self.db, (UTC, "UTC"), NOW, NOW, {})
        self.assertCountEqual([call.args[0] for call in launch.call_args_list],
                              ["water", "relative"])

    def test_existing_delivery_history_prevents_dated_reminder_replay(self):
        row = self.save(on_date="2026-12-01")
        due, wall = tick["one_time_occurrence"](row, UTC)
        with self.db:
            self.db.execute(
                "INSERT INTO reminder_history VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                ("water-id", "water", wall, due.isoformat(), due.isoformat(),
                 "notify", "dispatched", ""),
            )
        self.assertEqual(tick["one_time_status"](self.db, row, due, wall, NOW),
                         ("Delivered", None))


if __name__ == "__main__":
    unittest.main()
