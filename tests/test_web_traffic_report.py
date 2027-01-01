"""Test report filters against Apache log fixtures."""

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from thmsoc.cli import web_traffic_report
from thmsoc.web_traffic_report import count_requests, iter_time_range, seek_log_start


class WebTrafficReportTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.log = Path(tmp.name) / "access.log"
        entries = (
            ("09/Nov/2026:23:58:59 +0000", "/older", 200),
            ("09/Nov/2026:15:59:00 -0800", "/start", 404),
            ("10/Nov/2026:00:00:59 +0000", "/inside", 503),
            ("10/Nov/2026:00:01:00 +0000", "/end", 404),
        )
        self.log.write_text("".join(
            f'192.0.2.{i} - - [{stamp}] "GET {url} HTTP/1.1" {status} 0\n'
            for i, (stamp, url, status) in enumerate(entries, start=1)
        ), encoding="utf-8")

    def run_report(self, *args, save_sections=True, expected=0, explicit_log=True):
        now = datetime(2026, 11, 10, 0, 1, 37, tzinfo=timezone.utc).timestamp()
        argv = ["web_traffic_report"]
        if explicit_log:
            argv += ["--log", str(self.log)]
        argv += args
        if save_sections:
            argv += ["--save_urls", str(self.log.parent / "urls.txt"),
                     "--save_ips", str(self.log.parent / "ips.txt")]
        out = StringIO()
        with patch("sys.argv", argv), patch.object(
            web_traffic_report.time, "time", return_value=now
        ), redirect_stdout(out):
            self.assertEqual(web_traffic_report.main(), expected)
        return out.getvalue()

    def test_host_selects_expected_log_and_defaults_to_themis(self):
        log_text = self.log.read_text(encoding="utf-8")
        cases = (
            ((), "/var/log/httpd/ssl_access_log"),
            (("--host", "themis"), "/var/log/httpd/ssl_access_log"),
            (("--host", "artemis"), "/var/log/httpd/artemis-host.ssl_access_log"),
            (("--host", "artemisbeta"), "/var/log/httpd/artemisbeta-host.ssl_access_log"),
            (("--host", "themisbeta"), "/var/log/httpd/themisbeta-host.ssl_access_log"),
        )
        for args, expected in cases:
            with self.subTest(args=args), patch.object(
                Path, "open", autospec=True, return_value=StringIO(log_text),
            ) as opened:
                report = self.run_report(*args, explicit_log=False, save_sections=False)
                self.assertIn("\nMatches: 4\n", report)
                opened.assert_called_once_with(
                    Path(expected), encoding="utf-8", errors="surrogateescape", newline="",
                )

    def test_explicit_log_overrides_host_in_either_argument_order(self):
        for host in ("themis", "artemis", "artemisbeta", "themisbeta"):
            for args in (
                ("--host", host, "--log", str(self.log)),
                ("--log", str(self.log), "--host", host),
            ):
                with self.subTest(args=args):
                    report = self.run_report(*args, explicit_log=False, save_sections=False)
                    self.assertIn("\nMatches: 4\n", report)

    def test_default_reads_entire_file(self):
        report = self.run_report()
        self.assertIn("1 /older\n", report)
        self.assertIn("1 /end\n", report)
        self.assertIn("\nMatches: 4\n", report)

    def test_latest_excludes_current_minute_and_crosses_midnight(self):
        report = self.run_report("--latest", "2")
        self.assertIn("1 /start\n", report)
        self.assertIn("1 /inside\n", report)
        self.assertNotIn("/older", report)
        self.assertNotIn("/end", report)
        self.assertIn("\nMatches: 2\n", report)
        self.assertTrue(report.startswith("Requests: 2\nMatches: 2\nNon-matches: 0\n"))

    def test_explicit_bounds_use_offsets_and_combine_with_status(self):
        report = self.run_report(
            "--start_time", "2026-11-09T15:59:00-08:00",
            "--end_time", "2026-11-10T00:01:00Z",
            "--response", "200",
        )
        self.assertIn("Matches: 0\n", report)
        self.assertTrue(report.startswith("Requests: 2\nMatches: 0\nNon-matches: 2\n"))
        report = self.run_report(
            "--start_time", "2026-11-09T23:59:00Z",
            "--end_time", "2026-11-10T00:01:00Z",
            "--response", "[45]??",
        )
        self.assertIn("1 /start\n", report)
        self.assertIn("1 /inside\n", report)
        self.assertNotIn("/end", report)

    def test_ip_substring_and_whole_address_glob(self):
        substring = self.run_report("--ip", "0.2.2")
        self.assertIn("1 192.0.2.2\n", substring)
        self.assertIn("\nMatches: 1\n", substring)

        glob = self.run_report("--ip", "192.0.*.*")
        self.assertIn("\nMatches: 4\n", glob)
        unanchored = self.run_report("--ip", "0.2.*")
        self.assertIn("\nMatches: 0\n", unanchored)

    def test_ip_filters_are_anded_with_each_other_status_and_time(self):
        report = self.run_report(
            "--ip", "192.0.2.*", "--ip", "0.2.2", "--latest", "2",
            "--response", "[45]??",
        )
        self.assertIn("1 /start\n", report)
        self.assertNotIn("/inside", report)
        self.assertIn("\nMatches: 1\n", report)
        self.assertIn("\nMatches: 0\n", self.run_report(
            "--ip", "192.0.2.4", "--latest", "2", "--response", "[45]??",
        ))
        self.assertIn("\nMatches: 0\n", self.run_report(
            "--ip", "192.0.2.2", "--latest", "2", "--response", "200",
        ))

    def test_url_and_user_agent_regexes_combine_with_other_filters(self):
        entries = (
            ('/api/v2/search?q=test', 503, r'Mozilla \"Quoted\" Browser/123'),
            ('/api/v2/health', 503, 'Mozilla Browser/123'),
            ('/api/v3/search', 503, 'Mozilla Bot Browser/123'),
            ('/api/v3/search', 200, 'Mozilla Browser/123'),
            ('/static/search', 503, 'Mozilla Browser/123'),
        )
        self.log.write_text("".join(
            f'192.0.2.{i} - - [10/Nov/2026:00:00:59 +0000] '
            f'"GET {url} HTTP/1.1" {code} 0 "https://example.test/Bot" "{agent}"\n'
            for i, (url, code, agent) in enumerate(entries, start=1)
        ), encoding="utf-8")
        report = self.run_report(
            "--url", r"api/v\d+", "--url", r"q=test|search|health",
            "--not_url", "health$", "--user_agent", r'Quoted\\" Browser/\d+|Browser/\d+',
            "--user_agent", "Mozilla", "--not_user_agent", "(?i)bot",
            "--ip", "192.0.2.*", "--latest", "1", "--response", "[45]??",
        )
        self.assertIn("1 /api/v2/search?q=test\n", report)
        self.assertIn("\nMatches: 1\n", report)
        quoted = self.run_report("--user_agent", r'Quoted\\" Browser/\d+')
        self.assertIn("\nMatches: 1\n", quoted)

    def test_user_agent_filter_with_common_log(self):
        included = self.run_report("--user_agent", ".")
        self.assertIn("\nMatches: 0\n", included)
        excluded = self.run_report("--not_user_agent", ".")
        self.assertIn("\nMatches: 4\n", excluded)

    def test_default_console_and_raw_matches(self):
        base = self.log.read_bytes().splitlines()
        selected = base[1] + b"\r\n" + base[2] + b' "-" "Agent \xff"'
        self.log.write_bytes(base[0] + b"\ninvalid line\n" + selected)
        expected = "Requests: 4\nMatches: 2\nNon-matches: 2\nTotal volume: 0.0 MB\n"
        self.assertEqual(
            self.run_report("--response", "[45]??", save_sections=False), expected,
        )
        destination = self.log.parent / "matches.log"
        self.assertEqual(self.run_report(
            "--response", "[45]??", "--save_matches", str(destination), save_sections=False,
        ), expected)
        self.assertEqual(destination.read_bytes(), selected)

    def test_volume_sums_only_matching_response_bytes(self):
        rows = self.log.read_text(encoding="utf-8").splitlines()
        sizes = ("9000000", "650000", "610000", "-")
        lines = [f"{row.rsplit(' ', 1)[0]} {size}" for row, size in zip(rows, sizes)]
        lines[2] += ' "-" "Example Agent"'
        self.log.write_text("\n".join(lines) + "\n", encoding="utf-8")
        report = self.run_report("--response", "[45]??", save_sections=False)
        self.assertEqual(
            report, "Requests: 4\nMatches: 3\nNon-matches: 1\nTotal volume: 1.3 MB\n",
        )

    def test_ranked_outputs_save_all_rows_and_preview_only_25(self):
        rows = [
            f'192.0.2.{i} - - [10/Nov/2026:00:00:59 +0000] '
            f'"GET /{i:02d} HTTP/1.1" {199 + i} 0 "https://example.test/{i:02d}" "Example Agent {i:02d}"\n'
            for i in range(1, 28)
        ]
        self.log.write_text("".join(rows) + rows[0] + rows[0], encoding="utf-8")
        destinations = {name: self.log.parent / f"{name}.txt"
                        for name in ("ips", "user_agents", "urls", "referer", "responses")}
        args = [arg for name, path in destinations.items()
                for arg in (f"--save_{name}", str(path))]
        report = self.run_report(*args, save_sections=False).splitlines()
        self.assertEqual(report[:3], ["Requests: 29", "Matches: 29", "Non-matches: 0"])
        for name, first in (
            ("ips", "3 192.0.2.1"), ("user_agents", "3 Example Agent 01"), ("urls", "3 /01"),
            ("referer", "3 https://example.test/01"), ("responses", "3 200"),
        ):
            with self.subTest(name=name):
                saved = destinations[name].read_text(encoding="utf-8").splitlines()
                self.assertEqual(len(saved), 27)
                self.assertEqual(saved[0], first)
                self.assertTrue(all(row.startswith("1 ") for row in saved[1:]))
                self.assertEqual(saved[1:], sorted(saved[1:], reverse=True))
                label = "REFERERS" if name == "referer" else name.replace("_", " ").upper()
                start = report.index(f"TOP {label}")
                end = report.index(f"UNIQUE {label}")
                self.assertEqual(report[start + 1:end], saved[:25])
                self.assertEqual(report[end + 1], "27")

    def test_unrequested_sections_are_omitted(self):
        destination = self.log.parent / "agents.txt"
        report = self.run_report(
            "--save_user_agents", str(destination), save_sections=False,
        )
        self.assertEqual(
            report, "Requests: 4\nMatches: 4\nNon-matches: 0\nTotal volume: 0.0 MB\n"
            "TOP USER AGENTS\n4 -\nUNIQUE USER AGENTS\n1\n",
        )
        self.assertEqual(destination.read_text(encoding="utf-8"), "4 -\n")

    def test_referer_regexes_compose_and_handle_missing_values(self):
        lines = self.log.read_text(encoding="utf-8").splitlines()
        escaped = r'https://example.test/\"news\"'
        suffixes = (f' "{escaped}" "Reader"', ' "https://example.test/admin/" "Reader"',
                    ' "-" "Reader"', '')
        self.log.write_text("".join(
            f"{line}{suffix}\n" for line, suffix in zip(lines, suffixes)
        ), encoding="utf-8")
        destination = self.log.parent / "referers.txt"
        report = self.run_report(
            "--referer", r"example\.test", "--not_referer", "/admin/",
            "--user_agent", "Reader", "--save_referer", str(destination),
            save_sections=False,
        )
        self.assertIn("\nMatches: 1\n", report)
        self.assertEqual(destination.read_text(encoding="utf-8"), f"1 {escaped}\n")
        self.assertTrue(report.endswith(f"TOP REFERERS\n1 {escaped}\nUNIQUE REFERERS\n1\n"))
        report = self.run_report(
            "--not_referer", r"example\.test", "--save_referer", str(destination),
            save_sections=False,
        )
        self.assertIn("\nMatches: 2\n", report)
        self.assertEqual(destination.read_text(encoding="utf-8"), "2 -\n")

    def test_literal_dash_referer_inclusion_and_exclusion(self):
        lines = self.log.read_text(encoding="utf-8").splitlines()
        suffixes = (' "-" "Reader"', ' "https://example.test/with-hyphen" "Reader"',
                    ' "https://example.test/normal" "Reader"', '')
        rows = [f"{line}{suffix}\n" for line, suffix in zip(lines, suffixes)]
        self.log.write_text("".join(rows), encoding="utf-8")
        destination = self.log.parent / "matches.log"
        referers = self.log.parent / "referers.txt"
        for option, expected in (("--referer", rows[:1]), ("--not_referer", rows[1:])):
            with self.subTest(option=option):
                report = self.run_report(
                    option, "^-$", "--save_matches", str(destination),
                    "--save_referer", str(referers), save_sections=False,
                )
                self.assertIn(f"\nMatches: {len(expected)}\n", report)
                self.assertEqual(destination.read_text(encoding="utf-8"), "".join(expected))
                if option == "--referer":
                    self.assertEqual(referers.read_text(encoding="utf-8"), "1 -\n")

    def test_response_filters_distinguish_403_and_404_and_compose(self):
        rows = self.log.read_text(encoding="utf-8").splitlines(keepends=True)
        rows.insert(2, '192.0.2.5 - - [10/Nov/2026:00:00:45 +0000] "GET /blocked HTTP/1.1" 403 0\n')
        self.log.write_text("".join(rows), encoding="utf-8")
        destination = self.log.parent / "responses.txt"
        report = self.run_report(
            "--response", "4??", "--not_response", "404", "--latest", "2",
            "--save_responses", str(destination), save_sections=False,
        )
        self.assertIn("\nMatches: 1\n", report)
        self.assertTrue(report.endswith("TOP RESPONSES\n1 403\nUNIQUE RESPONSES\n1\n"))
        self.assertEqual(destination.read_text(encoding="utf-8"), "1 403\n")
        report = self.run_report(
            "--response", "4??", "--response", "40[34]", "--not_response", "403",
            "--save_responses", str(destination), save_sections=False,
        )
        self.assertIn("\nMatches: 2\n", report)
        self.assertEqual(destination.read_text(encoding="utf-8"), "2 404\n")
        for patterns in (("4",), ("4??", "503")):
            with self.subTest(patterns=patterns):
                args = [arg for pattern in patterns for arg in ("--response", pattern)]
                report = self.run_report(*args, save_sections=False)
                self.assertIn("\nMatches: 0\n", report)

    def test_time_window_preserves_raw_matches_and_skips_bad_timestamps(self):
        rows = self.log.read_bytes().splitlines()
        selected = rows[1] + b' "-" "Agent \xc3\xa9\xff"\r\n' + rows[2]
        self.log.write_bytes(rows[0] + b"\ninvalid line\n" + selected)
        destination = self.log.parent / "matches.log"
        report = self.run_report(
            "--latest", "2", "--save_matches", str(destination), save_sections=False,
        )
        self.assertEqual(report, "Requests: 2\nMatches: 2\nNon-matches: 0\nTotal volume: 0.0 MB\n")
        self.assertEqual(destination.read_bytes(), selected)

    def test_window_counts_timestamped_malformed_records_before_other_filters(self):
        with self.log.open("rb") as source:
            lines = list(iter_time_range(source, (
                datetime(2026, 11, 9, 23, 59, tzinfo=timezone.utc).timestamp(),
                datetime(2026, 11, 10, 0, 1, tzinfo=timezone.utc).timestamp(),
            )))
        lines += [
            "bad line\n",
            '192.0.2.1 - - [10/Nov/2026:00:00:30 +0000] malformed\n',
            '192.0.2.1 - - [10/Bad/2026:00:00:30 +0000] malformed\n',
        ]
        window = (
            datetime(2026, 11, 9, 23, 59, tzinfo=timezone.utc).timestamp(),
            datetime(2026, 11, 10, 0, 1, tzinfo=timezone.utc).timestamp(),
        )
        # The generic counter also handles unsorted iterables without seeking.
        counts = count_requests(reversed(lines), time_range=window, ip_filters=("no match",))
        self.assertEqual((counts.requests, counts.matches), (3, 0))

    def test_output_cannot_overwrite_input_via_hard_link(self):
        original = self.log.read_bytes()
        alias = self.log.parent / "alias.log"
        alias.hardlink_to(self.log)
        with redirect_stderr(StringIO()) as err:
            self.run_report(
                "--save_matches", str(alias), save_sections=False, expected=1,
            )
        self.assertIn("files must be distinct", err.getvalue())
        self.assertEqual(self.log.read_bytes(), original)

    def test_invalid_options_exit_with_usage_error(self):
        for args in (
            ("--host", "unknown"),
            ("--latest", "0"),
            ("-s", "successful"),
            ("--not_url", "["),
            ("--latest", "2", "--start_time", "2026-11-09"),
            ("--end_time", "2026-11-10"),
            ("--start_time", "2026-11-10", "--end_time", "2026-11-09"),
            ("--start_time", "invalid", "--end_time", "2026-11-10"),
        ):
            with self.subTest(args=args), patch(
                "sys.argv", ["web_traffic_report", *args]
            ), redirect_stderr(StringIO()), self.assertRaises(SystemExit) as exc:
                web_traffic_report.main()
            self.assertEqual(exc.exception.code, 2)


class LogSeekingTests(unittest.TestCase):
    base = datetime(2026, 11, 10, tzinfo=timezone.utc)

    def row(self, second, suffix=b"", newline=b"\n"):
        stamp = (self.base + timedelta(seconds=second)).strftime("%d/%b/%Y:%H:%M:%S %z")
        return (f'192.0.2.1 - - [{stamp}] "GET /{second} HTTP/1.1" 200 1'.encode()
                + suffix + newline)

    def test_search_matches_linear_lower_bound(self):
        # Vary line lengths and include duplicates, invalid timestamps, CRLF,
        # invalid UTF-8, long lines, and a final line without a newline.
        for seconds in ([], [2], [2, 2, 2], [0, 1, 1, 2, 4, 4, 9]):
            rows = [self.row(second, b"x" * (i * 137) + b"\xff", b"\r\n")
                    for i, second in enumerate(seconds)]
            for bad in (b"", b"invalid\n", self.row(0).replace(b"Nov", b"Bad")):
                chunks = [bad]
                offsets = []
                for row in rows:
                    offsets.append(sum(map(len, chunks)))
                    chunks += [row, bad]
                data = b"".join(chunks)
                if rows and not bad:
                    data = data.rstrip(b"\r\n")
                for target in range(-1, 12):
                    with self.subTest(seconds=seconds, bad=bad, target=target):
                        expected = next((offset for second, offset in zip(seconds, offsets)
                                         if second >= target), len(data))
                        source = BytesIO(data)
                        found = seek_log_start(source, self.base.timestamp() + target)
                        self.assertEqual(found, expected)
                        self.assertEqual(source.tell(), expected)

    def test_window_includes_all_duplicate_starts_and_excludes_all_ends(self):
        seconds = [0, 1, 1, 1, 2, 3, 3, 4]
        rows = [self.row(second) for second in seconds]
        for start, end in ((1, 3), (-2, 0), (5, 6), (-1, 6), (2, 3)):
            with self.subTest(start=start, end=end):
                selected = list(iter_time_range(BytesIO(b"".join(rows)), (
                    self.base.timestamp() + start, self.base.timestamp() + end,
                )))
                self.assertEqual(selected, [row.decode() for second, row in zip(seconds, rows)
                                            if start <= second < end])

    def test_nonseekable_stream(self):
        class Stream(BytesIO):
            def seekable(self):
                return False

            def seek(self, *args):
                raise AssertionError("nonseekable stream must not be sought")

        source = Stream(b"bad\n" + b"".join(self.row(i) for i in range(5)))
        selected = list(iter_time_range(source, (self.base.timestamp() + 1,
                                                 self.base.timestamp() + 3)))
        self.assertEqual(selected, [self.row(i).decode() for i in (1, 2)])

    def test_large_log_reads_only_small_fraction_and_stops_at_end(self):
        class MeteredLog(BytesIO):
            bytes_read = 0

            def read(self, *args):
                data = super().read(*args)
                self.bytes_read += len(data)
                return data

            def readline(self, *args):
                data = super().readline(*args)
                self.bytes_read += len(data)
                return data

        rows = [self.row(i) for i in range(100_000)]
        source = MeteredLog(b"".join(rows))
        selected = list(iter_time_range(source, (self.base.timestamp() + 99_000,
                                                 self.base.timestamp() + 99_010)))
        self.assertEqual(selected, [row.decode() for row in rows[99_000:99_010]])
        self.assertLess(source.bytes_read, len(source.getvalue()) // 100)
        self.assertEqual(source.tell(), sum(map(len, rows[:99_011])))
