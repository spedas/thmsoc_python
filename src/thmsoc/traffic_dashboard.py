"""Collect reproducible traffic samples and maintain ASCII dashboard histories."""

from __future__ import annotations

from collections import Counter
from contextlib import contextmanager, ExitStack
import csv
from dataclasses import dataclass
from datetime import datetime, timezone
from ipaddress import ip_address, ip_network
import json
import math
import os
from pathlib import Path
import shutil
import tempfile
import time
from typing import Iterator

from .config import load_config
from .cli.web_traffic_report import HOST_LOGS
from .web_traffic_report import COMBINED_TAIL, iter_time_range

HOSTS = ("themis", "themisbeta", "artemis", "artemisbeta")
GROUPS = ("ccmc", "spdf")
TABLES = {
    "hosts": ("start_utc", "end_utc", "host", "200", "403", "404", "other"),
    "organizations": ("start_utc", "end_utc", "organization", "200", "403", "other"),
    "organization_ips": ("start_utc", "end_utc", "organization", "ip", "200", "403", "other"),
    "load": ("start_utc", "end_utc", "sampled_at_utc", "load1", "load5", "load15"),
    "top403": ("start_utc", "end_utc", "host", "field", "rank", "count", "value"),
    "quality": ("start_utc", "end_utc", "host", "sample_lines", "parsed_requests", "malformed_lines"),
}


def utc_text(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class Window:
    start: int
    end: int

    @property
    def key(self) -> str:
        return datetime.fromtimestamp(self.end, timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    @property
    def day(self) -> str:
        return utc_text(self.end)[:10]

    @property
    def labels(self) -> tuple[str, str]:
        return utc_text(self.start), utc_text(self.end)


@dataclass(frozen=True)
class DashboardConfig:
    data_dir: Path
    plot_dir: Path
    publish_dir: Path | None
    logs: dict[str, Path]
    organizations: dict[str, tuple]
    interval_minutes: int = 10
    plot_hours: float = 24
    sample_retention_days: int = 7
    top403_include_organizations: bool = True
    calendar_timezone: str = "local"
    daily_plot_retention_days: int = 7
    weekly_plot_retention_weeks: int = 52

    @classmethod
    def read(cls, path: str | Path | None = None) -> DashboardConfig:
        values = load_config(path).get("traffic_dashboard", {})
        for required in ("data_dir", "plot_dir"):
            if not values.get(required):
                raise ValueError(f"traffic_dashboard.{required} must be configured")
        interval = values.get("interval_minutes", 10)
        retention = values.get("sample_retention_days", 7)
        hours = values.get("plot_hours", 24)
        if type(interval) is not int or interval < 1 or 1440 % interval:
            raise ValueError("interval_minutes must be a positive integer divisor of 1440")
        if type(retention) is not int or retention < 1:
            raise ValueError("sample_retention_days must be a positive integer")
        if isinstance(hours, bool) or not isinstance(hours, (int, float)) or not math.isfinite(hours) or hours <= 0:
            raise ValueError("plot_hours must be a positive finite number")
        calendar = values.get("calendar_timezone", "local")
        if not isinstance(calendar, str) or not calendar:
            raise ValueError("calendar_timezone must be 'local' or an IANA timezone name")
        if calendar != "local":
            from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
            try:
                ZoneInfo(calendar)
            except (ValueError, ZoneInfoNotFoundError) as exc:
                raise ValueError(f"unknown calendar_timezone: {calendar}") from exc
        daily = values.get("daily_plot_retention_days", 7)
        weekly = values.get("weekly_plot_retention_weeks", 52)
        for label, count in (("daily_plot_retention_days", daily), ("weekly_plot_retention_weeks", weekly)):
            if type(count) is not int or count < 1:
                raise ValueError(f"{label} must be a positive integer")
        include = values.get("top403_include_organizations", True)
        if type(include) is not bool:
            raise ValueError("top403_include_organizations must be a boolean")
        networks = {}
        for group in GROUPS:
            addresses = values.get(group + "_ips", [])
            if not isinstance(addresses, list) or not addresses or not all(isinstance(x, str) for x in addresses):
                raise ValueError(f"{group}_ips must contain at least one IP address or CIDR range")
            networks[group] = tuple(ip_network(address, strict=False) for address in addresses)
        if any(a.version == b.version and a.overlaps(b)
               for a in networks["ccmc"] for b in networks["spdf"]):
            raise ValueError("CCMC and SPDF IP ranges must not overlap")
        supplied_logs = values.get("logs", {})
        unknown = set(supplied_logs) - set(HOSTS)
        if unknown:
            raise ValueError(f"unknown log hosts: {', '.join(sorted(unknown))}")
        logs = {host: Path(supplied_logs.get(host, HOST_LOGS[host])).expanduser().resolve()
                for host in HOSTS}
        data = Path(values["data_dir"]).expanduser().resolve()
        plots = Path(values["plot_dir"]).expanduser().resolve()
        publish = Path(values["publish_dir"]).expanduser().resolve() if values.get("publish_dir") else None
        roots = [data, plots] + ([publish] if publish else [])
        for index, root in enumerate(roots):
            for other in roots[:index]:
                if root == other or root in other.parents or other in root.parents:
                    raise ValueError("data_dir, plot_dir and publish_dir must be separate, non-nested directories")
        if any(root == log or root in log.parents for root in roots for log in logs.values()):
            raise ValueError("dashboard output directories must not contain input logs")
        return cls(data, plots, publish, logs, networks, interval, float(hours), retention, include,
                   calendar, daily, weekly)

    def window(self, end: float | None = None, *, now: float | None = None) -> Window:
        seconds = self.interval_minutes * 60
        current = int((time.time() if now is None else now) // seconds) * seconds
        if end is None:
            end = current
        if end > current:
            raise ValueError("end time must not be in the future")
        if not math.isfinite(end) or end != int(end) or int(end) % seconds:
            raise ValueError(f"end time must align to a {self.interval_minutes}-minute UTC boundary")
        return Window(int(end) - seconds, int(end))

    def organization(self, address: str) -> str | None:
        try:
            value = ip_address(address)
        except ValueError:
            return None
        return next((group for group, networks in self.organizations.items()
                     if any(value in network for network in networks)), None)

    @property
    def signature(self) -> dict:
        return {"interval_minutes": self.interval_minutes,
                "ccmc_ips": [str(n) for n in self.organizations["ccmc"]],
                "spdf_ips": [str(n) for n in self.organizations["spdf"]],
                "top403_include_organizations": self.top403_include_organizations}


@contextmanager
def dashboard_lock(config: DashboardConfig) -> Iterator[None]:
    """Serialize all commands, including publication, across cron invocations."""
    import fcntl  # The collector runs on a POSIX host (danaid).

    config.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (config.data_dir / ".dashboard.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("another traffic_dashboard command is running") from exc
        try:
            settings = config.data_dir / "settings.json"
            expected = {"schema_version": 1, "interval_minutes": config.interval_minutes}
            if settings.exists():
                if read_json(settings) != expected:
                    raise ValueError("data_dir uses a different sampling interval or schema; use a new data_dir")
            else:
                temporary = config.data_dir / ".settings.tmp"
                write_json(temporary, expected)
                temporary.replace(settings)
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def write_json(path: Path, value: dict) -> None:
    path.write_text(json.dumps(value, indent=2, ensure_ascii=True) + "\n", encoding="ascii")


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="ascii"))


def write_table(path: Path, name: str, rows) -> None:
    # JSON escapes preserve tabs, control characters and non-ASCII log bytes
    # in string values while keeping these files readable ASCII TSV.
    with path.open("w", encoding="ascii", newline="") as stream:
        writer = csv.writer(stream, delimiter="\t", lineterminator="\n")
        writer.writerow(TABLES[name])
        writer.writerows(rows)


def read_table(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="ascii", newline="") as stream:
        return list(csv.DictReader(stream, delimiter="\t"))


def collect(config: DashboardConfig, window: Window) -> Path:
    """Read each live log once; commit all four samples together or none."""
    parent = config.data_dir / "samples"
    parent.mkdir(parents=True, exist_ok=True)
    destination = parent / window.key
    if destination.exists():
        manifest = read_json(destination / "manifest.json")
        if manifest["logs"] != {host: str(path) for host, path in config.logs.items()}:
            raise ValueError("existing sample uses different log paths; use a new data_dir")
        return destination
    temporary = Path(tempfile.mkdtemp(prefix=".collect-", dir=parent))
    try:
        sampled_at = time.time()
        try:
            load = list(os.getloadavg()) if window.end <= sampled_at < window.end + config.interval_minutes * 60 else None
        except (OSError, AttributeError):
            load = None
        metadata = {}
        with ExitStack() as stack:
            # Open all four before reading so a missing host fails the batch.
            sources = {host: stack.enter_context(path.open("rb")) for host, path in config.logs.items()}
            for host, source in sources.items():
                info = os.fstat(source.fileno())
                metadata[host] = {"device": info.st_dev, "inode": info.st_ino, "size": info.st_size}
                with (temporary / f"{host}.log").open("wb") as output:
                    for line in iter_time_range(source, (window.start, window.end)):
                        output.write(line.encode("utf-8", errors="surrogateescape"))
        write_json(temporary / "manifest.json", {
            "schema_version": 1, "start": window.start, "end": window.end,
            "sampled_at": sampled_at, "load": load,
            "logs": {host: str(path) for host, path in config.logs.items()},
            "sources": metadata,
        })
        temporary.rename(destination)
        return destination
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)


def analyze_samples(config: DashboardConfig, window: Window, samples: Path, output: Path) -> None:
    """Aggregate each small sample in one pass using the report's field rules."""
    manifest = read_json(samples / "manifest.json")
    if (manifest["start"], manifest["end"]) != (window.start, window.end):
        raise ValueError("sample window does not match requested analysis window")
    host_rows, org_rows, ip_rows, top_rows, quality_rows = [], [], [], [], []
    organizations = {group: Counter() for group in GROUPS}
    addresses = {group: {} for group in GROUPS}
    for group, networks in config.organizations.items():
        for network in networks:
            if network.num_addresses == 1:
                addresses[group][str(network.network_address)] = Counter()
    for host in HOSTS:
        counts = Counter()
        rankings = {field: Counter() for field in ("ips", "urls", "user_agents")}
        total, parsed = 0, 0
        with (samples / f"{host}.log").open(encoding="utf-8", errors="surrogateescape", newline="") as source:
            for line in source:
                total += 1
                fields = line.split(maxsplit=9)
                if len(fields) < 10 or not fields[3].startswith("["):
                    continue
                status = fields[8]
                if len(status) != 3 or not status.isascii() or not status.isdigit():
                    continue
                parsed += 1
                address, url = fields[0], fields[6]
                organization = config.organization(address)
                if organization:
                    if host == "themis":
                        bucket = status if status in ("200", "403") else "other"
                        organizations[organization][bucket] += 1
                        addresses[organization].setdefault(address, Counter())[bucket] += 1
                else:
                    counts[status if status in ("200", "403", "404") else "other"] += 1
                if status == "403" and (config.top403_include_organizations or not organization):
                    rankings["ips"][address] += 1
                    rankings["urls"][url] += 1
                    tail = COMBINED_TAIL.match(fields[9])
                    agent = tail["agent"] if tail else "-"
                    rankings["user_agents"][agent] += 1
        host_rows.append((*window.labels, host, *(counts[key] for key in ("200", "403", "404", "other"))))
        quality_rows.append((*window.labels, host, total, parsed, total - parsed))
        for field, values in rankings.items():
            ranked = sorted(values.items(), key=lambda item: (-item[1], item[0]))[:20]
            for rank, (value, count) in enumerate(ranked, 1):
                top_rows.append((*window.labels, host, field, rank, count, json.dumps(value, ensure_ascii=True)))
    for group in GROUPS:
        org_rows.append((*window.labels, group, *(organizations[group][key] for key in ("200", "403", "other"))))
        for address, counts in sorted(addresses[group].items()):
            ip_rows.append((*window.labels, group, address, *(counts[key] for key in ("200", "403", "other"))))
    load_rows = []
    if manifest["load"] is not None:
        load_rows.append((*window.labels, utc_text(manifest["sampled_at"]), *manifest["load"]))
    for name, rows in (("hosts", host_rows), ("organizations", org_rows), ("organization_ips", ip_rows),
                       ("top403", top_rows), ("quality", quality_rows), ("load", load_rows)):
        write_table(output / f"{name}.tsv", name, rows)
    write_json(output / "manifest.json", {
        "schema_version": 1, "start": window.start, "end": window.end,
        "configuration": config.signature,
    })


def rebuild_day(config: DashboardConfig, day: str) -> None:
    """Repairable daily ASCII histories: reruns replace a bin, never duplicate it.

    Only the affected UTC day's tiny statistics are read; live logs and raw
    samples are never reread for this step. Completed windows are authoritative.
    """
    history = config.data_dir / "history"
    history.mkdir(parents=True, exist_ok=True)
    windows = sorted((config.data_dir / "windows").glob(day.replace("-", "") + "T*"))
    marker = history / f"{day}-complete.json"
    completed = {"windows": [directory.name for directory in windows]}
    if (marker.exists() and read_json(marker) == completed
            and all((history / f"{day}-{name}.tsv").exists() for name in TABLES)):
        return
    for name in TABLES:
        destination = history / f"{day}-{name}.tsv"
        with tempfile.NamedTemporaryFile(dir=history, prefix=".history-", delete=False) as temp:
            temporary = Path(temp.name)
        try:
            rows = []
            for directory in windows:
                rows.extend(tuple(row[column] for column in TABLES[name])
                            for row in read_table(directory / f"{name}.tsv"))
            write_table(temporary, name, rows)
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)
    with tempfile.NamedTemporaryFile(dir=history, prefix=".complete-", delete=False) as temp:
        temporary = Path(temp.name)
    try:
        write_json(temporary, completed)
        temporary.replace(marker)
    finally:
        temporary.unlink(missing_ok=True)


def analyze(config: DashboardConfig, window: Window) -> Path:
    parent = config.data_dir / "windows"
    parent.mkdir(parents=True, exist_ok=True)
    destination = parent / window.key
    if destination.exists():
        if read_json(destination / "manifest.json")["configuration"] != config.signature:
            raise ValueError("existing statistics use different organization settings; use a new data_dir")
    else:
        samples = config.data_dir / "samples" / window.key
        temporary = Path(tempfile.mkdtemp(prefix=".analyze-", dir=parent))
        try:
            analyze_samples(config, window, samples, temporary)
            temporary.rename(destination)
        finally:
            if temporary.exists():
                shutil.rmtree(temporary)
    rebuild_day(config, window.day)
    return destination


def prune_samples(config: DashboardConfig, *, now: float | None = None) -> None:
    cutoff = (time.time() if now is None else now) - config.sample_retention_days * 86400
    for directory in (config.data_dir / "samples").glob("*T*Z"):
        manifest = read_json(directory / "manifest.json")
        if manifest["end"] < cutoff and (config.data_dir / "windows" / directory.name).is_dir():
            shutil.rmtree(directory)


def update(config: DashboardConfig, window: Window) -> Path:
    """Retry completed bins without needing their raw samples or live logs."""
    if not (config.data_dir / "windows" / window.key).exists():
        collect(config, window)
    result = analyze(config, window)
    prune_samples(config)
    return result
