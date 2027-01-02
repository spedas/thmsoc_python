"""Dashboard integration tests with synthetic, sorted Apache logs."""

import argparse
from dataclasses import replace
from datetime import datetime, timezone
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from thmsoc import traffic_dashboard as dashboard
from thmsoc.cli import traffic_dashboard as cli
from thmsoc.traffic_dashboard import DashboardConfig, HOSTS, Window, read_table
from thmsoc.traffic_dashboard_plots import history_rows, publish, render


class DashboardTests(unittest.TestCase):
    end = int(datetime(2026, 11, 10, 0, 10, tzinfo=timezone.utc).timestamp())

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.preferences = self.root / "preferences.toml"
        self.preferences.write_text(
            '[traffic_dashboard]\n'
            f'data_dir = "{self.root / "data"}"\n'
            f'plot_dir = "{self.root / "plots"}"\n'
            f'publish_dir = "{self.root / "public"}"\n'
            'ccmc_ips = ["169.154.198.74", "169.154.198.76"]\n'
            'spdf_ips = ["169.154.154.76"]\n'
            'plot_hours = 1\n'
            '[traffic_dashboard.logs]\n' + ''.join(
                f'{host} = "{self.root / (host + ".log")}"\n' for host in HOSTS), encoding="ascii")
        self.config = DashboardConfig.read(self.preferences)
        self.window = Window(self.end - 600, self.end)
        self.now = patch.object(dashboard.time, "time", return_value=self.end + 20)
        self.now.start()
        self.addCleanup(self.now.stop)
        self.loads = patch.object(dashboard.os, "getloadavg", return_value=(0.25, 0.5, 0.75))
        self.loads.start()
        self.addCleanup(self.loads.stop)
        self.rows = [
            self.row("203.0.113.1", "200", minute=-1),
            self.row("169.154.198.74", "200"),
            self.row("169.154.198.74", "403"),
            self.row("169.154.198.76", "404"),
            self.row("169.154.154.76", "403"),
            self.row("169.154.154.76", "503"),
            self.row("203.0.113.1", "200"),
            self.row("203.0.113.1", "403", url="/blocked", agent='Bot\\"Agent'),
            self.row("203.0.113.2", "403", url="/blocked"),
            self.row("203.0.113.2", "404"),
            self.row("203.0.113.2", "302"),
            self.row("203.0.113.2", "403", minute=10),
        ]
        for path in self.config.logs.values():
            path.write_bytes(b"".join(self.rows))

    def row(self, ip, status, *, minute=1, url="/x", agent="Reader"):
        timestamp = dashboard.utc_text(self.end - 600 + minute * 60)
        stamp = datetime.fromisoformat(timestamp.replace("Z", "+00:00")).strftime("%d/%b/%Y:%H:%M:%S %z")
        return (f'{ip} - - [{stamp}] "GET {url} HTTP/1.1" {status} 10 "-" "{agent}"\n').encode()

    def update(self):
        with dashboard.dashboard_lock(self.config):
            return dashboard.update(self.config, self.window)

    def table(self, name):
        return read_table(self.config.data_dir / "history" / f"{self.window.day}-{name}.tsv")

    def test_counts_exclusions_ip_totals_rankings_and_load(self):
        self.update()
        hosts = self.table("hosts")
        self.assertEqual([row["host"] for row in hosts], list(HOSTS))
        for row in hosts:
            self.assertEqual([int(row[key]) for key in ("200", "403", "404", "other")], [1, 2, 1, 1])
        organizations = self.table("organizations")
        self.assertEqual([int(organizations[0][key]) for key in ("200", "403", "other")], [1, 1, 1])
        self.assertEqual([int(organizations[1][key]) for key in ("200", "403", "other")], [0, 1, 1])
        self.assertEqual(len(self.table("organization_ips")), 3)
        tops = self.table("top403")
        urls = [row for row in tops if row["host"] == "themis" and row["field"] == "urls"]
        self.assertEqual([(json.loads(row["value"]), int(row["count"])) for row in urls], [("/blocked", 2), ("/x", 2)])
        agents = [json.loads(row["value"]) for row in tops if row["host"] == "themis" and row["field"] == "user_agents"]
        self.assertIn('Bot\\"Agent', agents)
        load = self.table("load")[0]
        self.assertEqual(load["sampled_at_utc"], dashboard.utc_text(self.end + 20))
        self.assertEqual(float(load["load15"]), 0.75)
        self.assertEqual(self.table("quality")[0]["sample_lines"], "10")

    def test_collector_reads_each_live_file_once_and_reuses_saved_samples(self):
        original = Path.open
        opens = []

        def opened(path, *args, **kwargs):
            if path in self.config.logs.values():
                opens.append(path)
            return original(path, *args, **kwargs)

        with patch.object(Path, "open", new=opened):
            directory = dashboard.collect(self.config, self.window)
            dashboard.collect(self.config, self.window)
            dashboard.analyze(self.config, self.window)
        self.assertEqual(sorted(opens), sorted(self.config.logs.values()))
        self.assertEqual((directory / "themis.log").read_bytes(), b"".join(self.rows[1:-1]))

    def test_retries_are_idempotent_and_work_after_raw_sample_cleanup(self):
        self.update()
        original = {name: (self.config.data_dir / "history" / f"{self.window.day}-{name}.tsv").read_bytes()
                    for name in dashboard.TABLES}
        import shutil
        shutil.rmtree(self.config.data_dir / "samples")
        for path in self.config.logs.values():
            path.unlink()
        self.update()
        self.assertEqual(original, {name: (self.config.data_dir / "history" / f"{self.window.day}-{name}.tsv").read_bytes()
                                    for name in dashboard.TABLES})

    def test_failure_to_read_host_commits_no_partial_window(self):
        self.config.logs["artemisbeta"].unlink()
        with self.assertRaises(FileNotFoundError):
            dashboard.collect(self.config, self.window)
        self.assertEqual(list((self.config.data_dir / "samples").iterdir()), [])
        self.assertFalse((self.config.data_dir / "windows" / self.window.key).exists())

    def test_empty_logs_are_zeros_and_literal_ips_are_retained(self):
        for path in self.config.logs.values():
            path.write_bytes(b"")
        self.update()
        self.assertEqual(len(self.table("organization_ips")), 3)
        self.assertTrue(all(row["200"] == row["403"] == row["other"] == "0"
                            for row in self.table("organizations")))
        self.assertEqual(self.table("top403"), [])

    def test_ascii_output_and_invalid_request_quality(self):
        raw = self.row("203.0.113.9", "403", url="/caf\u00e9", agent="odd\tUA").replace(b"odd", b"\xff")
        malformed = self.row("203.0.113.9", "bad")
        for path in self.config.logs.values():
            path.write_bytes(b"invalid timestamp\n" + raw + malformed)
        self.update()
        row = self.table("quality")[0]
        self.assertEqual((row["sample_lines"], row["parsed_requests"], row["malformed_lines"]), ("2", "1", "1"))
        for path in (self.config.data_dir / "history").glob("*.tsv"):
            path.read_bytes().decode("ascii")
        tops = self.table("top403")
        agent = next(row for row in tops if row["field"] == "user_agents")
        self.assertEqual(json.loads(agent["value"]), "\udcff\tUA")

    def test_top20_and_optional_organization_exclusion(self):
        rows = [self.row(f"203.0.113.{index}", "403", url=f"/{index}", agent=f"Agent {index}")
                for index in range(1, 26)] + [self.row("169.154.198.74", "403")] * 30
        for path in self.config.logs.values():
            path.write_bytes(b"".join(rows))
        self.config = replace(self.config, top403_include_organizations=False)
        self.update()
        tops = self.table("top403")
        for host in HOSTS:
            for field in ("ips", "urls", "user_agents"):
                selected = [row for row in tops if row["host"] == host and row["field"] == field]
                self.assertEqual(len(selected), 20)
                self.assertEqual([int(row["rank"]) for row in selected], list(range(1, 21)))
                self.assertTrue(all(int(row["count"]) == 1 for row in selected))

    def test_repair_histories_and_out_of_order_backfill(self):
        self.update()
        earlier = Window(self.window.start - 600, self.window.start)
        for path in self.config.logs.values():
            path.write_bytes(self.row("203.0.113.1", "200", minute=-5))
        dashboard.update(self.config, earlier)
        rows = self.table("hosts")
        self.assertEqual(len(rows), 8)
        self.assertEqual([row["end_utc"] for row in rows], sorted(row["end_utc"] for row in rows))
        target = self.config.data_dir / "history" / f"{self.window.day}-hosts.tsv"
        target.unlink()
        dashboard.rebuild_day(self.config, self.window.day)
        self.assertEqual(len(self.table("hosts")), 8)

    def test_load_unavailable_and_backfill_does_not_invent_old_load(self):
        self.loads.stop()
        with patch.object(dashboard.os, "getloadavg", side_effect=OSError("unsupported")):
            self.update()
        self.assertEqual(self.table("load"), [])
        earlier = Window(self.window.start - 600, self.window.start)
        dashboard.update(self.config, earlier)
        self.assertEqual(self.table("load"), [])

    def test_prune_only_old_samples_with_completed_statistics(self):
        self.update()
        samples = self.config.data_dir / "samples" / self.window.key
        dashboard.prune_samples(self.config, now=self.end + 8 * 86400)
        self.assertFalse(samples.exists())
        self.assertTrue((self.config.data_dir / "windows" / self.window.key).exists())

    def test_configuration_and_fixed_windows(self):
        self.assertEqual(self.config.window(now=self.end + 599), self.window)
        for value in (self.end + 1, self.end + 600):
            with self.assertRaises(ValueError):
                self.config.window(value, now=self.end + 20)
        original = self.preferences.read_text()
        for before, after in (
            ('169.154.154.76', '169.154.198.74'),
            ('plot_hours = 1', 'plot_hours = -1'),
            ('plot_hours = 1', 'daily_plot_retention_days = 0'),
            ('plot_hours = 1', 'weekly_plot_retention_weeks = true'),
            ('plot_hours = 1', 'calendar_timezone = "Invalid/Zone"'),
            ('plot_hours = 1', 'interval_minutes = 7'),
            ('spdf_ips = ["169.154.154.76"]', 'spdf_ips = []'),
            (str(self.root / 'plots'), str(self.root / 'data' / 'public')),
        ):
            with self.subTest(after=after):
                self.preferences.write_text(original.replace(before, after))
                with self.assertRaises(ValueError):
                    DashboardConfig.read(self.preferences)
        self.preferences.write_text(original.replace('"169.154.198.74", "169.154.198.76"', '"169.154.198.0/24"'))
        config = DashboardConfig.read(self.preferences)
        self.assertEqual(config.organization("169.154.198.99"), "ccmc")
        self.assertIsNone(config.organization("169.154.199.1"))

    def test_lock_prevents_overlapping_commands(self):
        with dashboard.dashboard_lock(self.config):
            with self.assertRaisesRegex(RuntimeError, "another"):
                with dashboard.dashboard_lock(self.config):
                    pass

    def test_sampling_interval_cannot_mix_with_existing_histories(self):
        self.update()
        changed = replace(self.config, interval_minutes=20)
        with self.assertRaisesRegex(ValueError, "different sampling interval"):
            with dashboard.dashboard_lock(changed):
                pass

    def test_changed_classification_cannot_silently_reuse_statistics(self):
        self.update()
        changed = replace(self.config, top403_include_organizations=False)
        with self.assertRaisesRegex(ValueError, "different organization"):
            dashboard.analyze(changed, self.window)

    def test_render_publish_and_failure_preserve_previous_generation(self):
        self.update()
        # Deliberately lose a daily view: render repairs it from window stats.
        (self.config.data_dir / "history" / f"{self.window.day}-organizations.tsv").unlink()
        from matplotlib.axes import Axes
        original_plot = Axes.plot
        series = []

        def capture(axis, xvalues, yvalues, *args, **kwargs):
            series.append(list(yvalues))
            return original_plot(axis, xvalues, yvalues, *args, **kwargs)

        from matplotlib.figure import Figure
        original_save = Figure.savefig
        saved = 0

        def save(figure, *args, **kwargs):
            nonlocal saved
            saved += 1
            for axis in figure.axes:
                values = [float(value) for line in axis.lines for value in line.get_ydata()
                          if math.isfinite(value)]
                if values:
                    self.assertGreaterEqual(axis.get_ylim()[1], max(values))
                    self.assertEqual(axis.get_ylim()[0], 0)
                    from matplotlib.dates import date2num
                    right = date2num(datetime.fromtimestamp(self.end + 20 + 600, timezone.utc))
                    if saved <= 7:  # The rolling set; archives use calendar ranges.
                        self.assertAlmostEqual(axis.get_xlim()[1], right)
                    last_point = max(float(value) for line in axis.lines for value in line.get_xdata(orig=False)
                                     if math.isfinite(value))
                    self.assertGreater(axis.get_xlim()[1], last_point)
            return original_save(figure, *args, **kwargs)

        with patch.object(Axes, "plot", new=capture), patch.object(Figure, "savefig", new=save):
            plots = render(self.config, self.window)
        self.assertEqual(series[0][-1], 1)  # CCMC 200 total.
        self.assertTrue(all(math.isnan(value) for value in series[0][:-1]))
        original = plots.resolve()
        self.assertEqual(len(list(plots.glob("*.png"))), 7)
        self.assertTrue(all(path.read_bytes().startswith(b"\x89PNG") for path in plots.glob("*.png")))
        self.assertEqual(len(list(plots.glob("top403-*.tsv"))), 12)
        status = json.loads((plots / "status.json").read_text())
        self.assertEqual(status["latest_data_end_utc"], self.window.labels[1])
        self.assertEqual(status["data_window_end_utc"], self.window.labels[1])
        self.assertEqual(status["plot_end_utc"], dashboard.utc_text(self.end + 20 + 600))
        published = publish(self.config)
        self.assertEqual((published / "themis.png").read_bytes(), (plots / "themis.png").read_bytes())
        self.assertEqual(published.resolve().stat().st_mode & 0o777, 0o755)
        from matplotlib.figure import Figure
        with patch.object(Figure, "savefig", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                render(self.config, self.window)
        self.assertEqual(plots.resolve(), original)
        self.assertEqual(list((self.config.plot_dir / "generations").glob(".render-*")), [])
        public_original = published.resolve()
        # A failed copy of a new generation leaves the published link intact.
        alternate = self.config.plot_dir / "generations" / "alternate"
        import shutil
        shutil.copytree(original, alternate)
        from thmsoc.traffic_dashboard_plots import switch_current
        switch_current(self.config.plot_dir, alternate)
        with patch("thmsoc.traffic_dashboard_plots.shutil.copytree", side_effect=OSError("copy failed")):
            with self.assertRaises(OSError):
                publish(self.config)
        self.assertEqual(published.resolve(), public_original)
        # A missing sample bin stays absent in the history; plotting inserts NaNs.
        found = history_rows(self.config, "hosts", self.end - 3600, self.end)
        self.assertEqual(len(found), 4)

    def test_master_cli_and_retry(self):
        argv = ["traffic_dashboard", "run", "--config", str(self.preferences),
                "--end-time", self.window.labels[1]]
        with patch("sys.argv", argv), patch.object(cli, "render", return_value=self.root / "plots") as plotted, \
                patch.object(cli, "publish", return_value=self.root / "public") as published:
            self.assertEqual(cli.main(), 0)
            self.assertEqual(cli.main(), 0)
        self.assertEqual(plotted.call_count, 2)
        self.assertEqual(published.call_count, 2)
        self.assertEqual(len(self.table("hosts")), 4)
        with self.assertRaises(argparse.ArgumentTypeError):
            cli.utc_timestamp("2026-11-10T00:10:00")
