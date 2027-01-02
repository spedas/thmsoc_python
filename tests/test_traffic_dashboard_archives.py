"""Calendar boundaries, retention and publication of standalone PNG archives."""

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4
from zoneinfo import ZoneInfo

from thmsoc.traffic_dashboard import DashboardConfig, Window, read_json, utc_text, write_json
from thmsoc import traffic_dashboard_archives as archives
from thmsoc import traffic_dashboard_plots as plots


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = DashboardConfig(self.root / "data", self.root / "plots", self.root / "public", {}, {"ccmc": (), "spdf": ()},
                                      calendar_timezone="America/Los_Angeles")
        self.config.plot_dir.mkdir()
        self.config.publish_dir.mkdir()
        self.count = 1
        self.calls = []
        self.renderer_patch = patch.object(plots, "render_generation", side_effect=self.fake_render)
        self.renderer_patch.start()
        self.addCleanup(self.renderer_patch.stop)

    def fake_render(self, config, window, **kwargs):
        self.calls.append((window, kwargs))
        generation = kwargs["destination_root"] / "generations" / uuid4().hex
        generation.mkdir(parents=True)
        for name in ("ccmc", "spdf", "themis", "themisbeta", "artemis", "artemisbeta", "load"):
            (generation / f"{name}.png").write_bytes(b"synthetic PNG " + str(self.count).encode())
        write_json(generation / "status.json", {
            "schema_version": 1, "period": kwargs["period"], "sample_bins": self.count,
            "latest_data_end_utc": utc_text(window.end) if self.count else None,
        })
        return generation

    def window(self, day, hour=12, minute=10):
        instant = datetime.combine(day, datetime.min.time(), ZoneInfo("America/Los_Angeles"))
        end = int(instant.replace(hour=hour, minute=minute).timestamp())
        return Window(end - 600, end)

    def index(self, root=None):
        return read_json((root or self.config.plot_dir) / "archives.json")

    def test_local_timezone_uses_dst_rules_and_monday_weeks(self):
        with patch.dict("os.environ", {"TZ": "America/Los_Angeles"}):
            tz = archives.calendar_timezone("local")
        spring = archives.Period("daily", date(2027, 3, 14), tz)
        fall = archives.Period("daily", date(2027, 11, 7), tz)
        self.assertEqual(spring.end - spring.start, 23 * 3600)
        self.assertEqual(fall.end - fall.start, 25 * 3600)
        self.assertEqual(archives.Period("weekly", date(2027, 3, 8), tz).end
                         - archives.Period("weekly", date(2027, 3, 8), tz).start, 167 * 3600)
        self.assertEqual(archives.periods(spring.start + 3600, tz)[1].day, date(2027, 3, 8))

    def test_stable_today_week_links_and_in_place_period_updates(self):
        window = self.window(date(2027, 1, 5))
        archives.render_archives(self.config, window)
        root = self.config.plot_dir
        self.assertEqual((root / "today").readlink(), Path("daily/2027-01-05"))
        self.assertEqual((root / "this-week").readlink(), Path("weekly/2027-01-04"))
        self.assertEqual(len(list((root / "today").glob("*.png"))), 7)
        self.assertEqual(len(self.index()["daily"]), 1)
        self.count = 2
        archives.render_archives(self.config, Window(window.start + 600, window.end + 600))
        self.assertEqual(len(self.index()["daily"]), 1)
        self.assertEqual(len(list((root / "daily" / "generations").iterdir())), 1)
        self.assertEqual(read_json(root / "today" / "status.json")["sample_bins"], 2)

    def test_rollover_finalizes_previous_day_and_week_in_local_calendar(self):
        archives.render_archives(self.config, self.window(date(2027, 1, 3), 23, 50))
        archives.render_archives(self.config, self.window(date(2027, 1, 4), 0, 0))
        index = self.index()
        self.assertEqual(index["today"], "daily/2027-01-04")
        self.assertEqual(index["this_week"], "weekly/2027-01-04")
        self.assertTrue(next(entry for entry in index["daily"] if entry["key"] == "2027-01-03")["closed"])
        self.assertTrue(next(entry for entry in index["weekly"] if entry["key"] == "2026-12-28")["closed"])
        self.assertFalse(index["daily"][0]["closed"])

    def test_daily_retention_uses_calendar_age_and_keeps_seven_sets(self):
        for offset in range(10):
            archives.render_archives(self.config, self.window(date(2027, 1, 1) + timedelta(days=offset)))
        index = self.index()
        self.assertEqual(len(index["daily"]), 7)
        self.assertEqual(index["daily"][-1]["key"], "2027-01-04")
        self.assertFalse((self.config.plot_dir / "daily" / "2027-01-03").exists())
        self.assertEqual(len(list((self.config.plot_dir / "daily" / "generations").iterdir())), 7)

    def test_weekly_retention_keeps_52_and_does_not_keep_stale_daily_sets(self):
        for offset in range(54):
            archives.render_archives(self.config, self.window(date(2026, 1, 5) + timedelta(weeks=offset)))
        index = self.index()
        self.assertEqual(len(index["weekly"]), 52)
        self.assertEqual(index["weekly"][-1]["key"], "2026-01-19")
        self.assertEqual(len(index["daily"]), 1)
        self.assertEqual(len(list((self.config.plot_dir / "weekly" / "generations").iterdir())), 52)

    def test_retained_pngs_survive_source_data_removal(self):
        archives.render_archives(self.config, self.window(date(2027, 1, 3), 23, 50))
        before = (self.config.plot_dir / "today" / "themis.png").read_bytes()
        self.config.data_dir.mkdir()
        shutil.rmtree(self.config.data_dir)
        self.count = 0
        archives.render_archives(self.config, self.window(date(2027, 1, 4), 0, 0))
        retained = self.config.plot_dir / "daily" / "2027-01-03"
        self.assertEqual((retained / "themis.png").read_bytes(), before)
        self.assertTrue(read_json(retained / "status.json")["period"]["closed"])
        archives.publish_archives(self.config)
        self.assertEqual((self.config.publish_dir / "daily" / "2027-01-03" / "themis.png").read_bytes(), before)

    def test_publication_mirrors_archive_retention_and_stable_links(self):
        config = replace(self.config, daily_plot_retention_days=2, weekly_plot_retention_weeks=1)
        for offset in range(3):
            archives.render_archives(config, self.window(date(2027, 1, 3) + timedelta(days=offset)))
            archives.publish_archives(config)
        index = self.index(config.publish_dir)
        self.assertEqual(index, self.index())
        self.assertEqual(len(index["daily"]), 2)
        self.assertEqual(len(index["weekly"]), 1)
        self.assertFalse((config.publish_dir / "daily" / "2027-01-03").exists())
        self.assertEqual((config.publish_dir / "today").readlink(), Path(index["today"]))
        self.assertEqual((config.publish_dir / "this-week").readlink(), Path(index["this_week"]))

    def test_failed_publication_preserves_existing_index_and_aliases(self):
        archives.render_archives(self.config, self.window(date(2027, 1, 3)))
        archives.publish_archives(self.config)
        old_index = self.index(self.config.publish_dir)
        old_today = (self.config.publish_dir / "today").readlink()
        archives.render_archives(self.config, self.window(date(2027, 1, 4)))
        with patch.object(archives.shutil, "copytree", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                archives.publish_archives(self.config)
        self.assertEqual(self.index(self.config.publish_dir), old_index)
        self.assertEqual((self.config.publish_dir / "today").readlink(), old_today)
        self.assertEqual((self.config.publish_dir / "archives.json").stat().st_mode & 0o777, 0o644)

    def test_backfill_does_not_move_today_or_week_backwards(self):
        latest = self.window(date(2027, 1, 5))
        archives.render_archives(self.config, latest)
        archives.render_archives(self.config, self.window(date(2027, 1, 2)))
        index = self.index()
        self.assertEqual(index["today"], "daily/2027-01-05")
        self.assertEqual(index["this_week"], "weekly/2027-01-04")
        self.assertEqual(index["data_end_utc"], utc_text(latest.end))

    def test_timezone_change_requires_new_archive_directory(self):
        archives.render_archives(self.config, self.window(date(2027, 1, 5)))
        with self.assertRaisesRegex(ValueError, "different calendar timezone"):
            archives.render_archives(replace(self.config, calendar_timezone="UTC"), self.window(date(2027, 1, 5)))

    def test_archive_renderer_excludes_midnight_point_from_new_period(self):
        # Exercise the real renderer, bypassing disk input and expensive PNG encoding.
        self.renderer_patch.stop()
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = replace(self.config, plot_dir=root / "plots", data_dir=root / "data")
            start = int(datetime(2027, 1, 5, tzinfo=timezone.utc).timestamp())
            end = start + 86400
            period = archives.Period("daily", date(2027, 1, 5), ZoneInfo("UTC"))
            rows = [{"end_utc": utc_text(stamp), "host": "themis", "200": str(count), "403": "0", "404": "0", "other": "0"}
                    for stamp, count in ((start, 99), (start + 600, 2), (end, 3))]
            from matplotlib.figure import Figure
            with patch.object(plots, "rebuild_day"), patch.object(plots, "history_rows", side_effect=lambda cfg, name, a, b: rows if name == "hosts" else []), \
                    patch.object(Figure, "savefig", side_effect=lambda path: Path(path).write_bytes(b"PNG")):
                output = plots.render_generation(config, Window(end - 600, end), start=start, end=end,
                                                 destination_root=config.plot_dir / "daily", period=period.metadata(end), tz=ZoneInfo("UTC"))
            status = read_json(output / "status.json")
            self.assertEqual(status["sample_bins"], 2)
            self.assertEqual(status["latest_data_end_utc"], utc_text(end))
            self.assertEqual(len(list(output.glob("*.png"))), 7)
            self.assertEqual(list(output.glob("*.tsv")), [])
