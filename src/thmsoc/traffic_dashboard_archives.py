"""Local-calendar plot archives that outlive the collected traffic data."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
import os
from pathlib import Path
import shutil
import tempfile
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .traffic_dashboard import DashboardConfig, Window, read_json, utc_text, write_json


@dataclass(frozen=True)
class Period:
    kind: str
    day: date
    tz: ZoneInfo

    @property
    def key(self) -> str:
        return self.day.isoformat()

    @property
    def start(self) -> float:
        return datetime.combine(self.day, time.min, self.tz).timestamp()

    @property
    def end(self) -> float:
        days = 1 if self.kind == "daily" else 7
        return datetime.combine(self.day + timedelta(days=days), time.min, self.tz).timestamp()

    def metadata(self, reference: float) -> dict:
        label = self.key if self.kind == "daily" else f"week of {self.key}"
        return {"kind": self.kind, "key": self.key, "label": label,
                "timezone": str(self.tz), "start_utc": utc_text(self.start),
                "end_utc": utc_text(self.end), "closed": reference >= self.end}


def calendar_timezone(name: str) -> ZoneInfo:
    """Load the server's actual DST rules, rather than a fixed current offset."""
    if name != "local":
        return ZoneInfo(name)
    configured = os.environ.get("TZ", "").removeprefix(":")
    if configured and not configured.startswith("/"):
        try:
            return ZoneInfo(configured)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise ValueError("TZ must be an IANA timezone name; alternatively set calendar_timezone explicitly") from exc
    path = Path(configured) if configured else Path("/etc/localtime")
    try:
        resolved = str(path.resolve())
        key = resolved.split("/zoneinfo/", 1)[-1] if "/zoneinfo/" in resolved else "local"
        with path.open("rb") as stream:
            return ZoneInfo.from_file(stream, key=key)
    except (OSError, ValueError) as exc:
        raise ValueError("cannot read the local timezone; set calendar_timezone to an IANA timezone name") from exc


def periods(timestamp: float, tz: ZoneInfo) -> tuple[Period, Period]:
    day = datetime.fromtimestamp(timestamp, tz).date()
    return Period("daily", day, tz), Period("weekly", day - timedelta(days=day.weekday()), tz)


def atomic_json(path: Path, value: dict) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".index-", delete=False) as temp:
        temporary = Path(temp.name)
    try:
        write_json(temporary, value)
        temporary.chmod(0o644)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def replace_link(root: Path, name: str, target: Path) -> None:
    temporary = root / f".link-{uuid4().hex}"
    try:
        temporary.symlink_to(target.relative_to(root), target_is_directory=True)
        temporary.replace(root / name)
    finally:
        temporary.unlink(missing_ok=True)


def archive_entries(root: Path, kind: str) -> list[dict]:
    entries = []
    for link in sorted((root / kind).glob("????-??-??"), reverse=True):
        if not link.is_symlink():
            continue
        status = read_json(link / "status.json")
        entries.append({**status["period"], "path": f"{kind}/{link.name}",
                        "latest_data_end_utc": status["latest_data_end_utc"]})
    return entries


def prune_archive(root: Path, kind: str, allowed: set[str]) -> None:
    parent = root / kind
    for link in parent.glob("????-??-??"):
        if link.is_symlink() and link.name not in allowed:
            link.unlink()
    referenced = {link.resolve() for link in parent.glob("????-??-??") if link.is_symlink()}
    for directory in (parent / "generations").glob("*"):
        if (not directory.is_dir() or directory.is_symlink() or directory.name.startswith(".")
                or directory.resolve() in referenced):
            continue
        status = directory / "status.json"
        if status.exists() and read_json(status).get("period", {}).get("kind") == kind:
            shutil.rmtree(directory)


def render_archives(config: DashboardConfig, window: Window) -> None:
    from .traffic_dashboard_plots import parse_utc, render_generation

    root = config.plot_dir
    tz = calendar_timezone(config.calendar_timezone)
    settings = root / "archive-settings.json"
    expected = {"calendar_timezone": config.calendar_timezone, "resolved_timezone": str(tz)}
    if settings.exists() and read_json(settings) != expected:
        raise ValueError("existing plot archives use a different calendar timezone; use a new plot_dir")
    if not settings.exists():
        atomic_json(settings, expected)
    index_path = root / "archives.json"
    previous = read_json(index_path) if index_path.exists() else {}
    # Historical backfills must not move 'today' or 'this week' backwards.
    reference = max(window.end, parse_utc(previous["data_end_utc"]) if previous else window.end)
    current = periods(reference, tz)
    oldest = {
        "daily": current[0].day - timedelta(days=config.daily_plot_retention_days - 1),
        "weekly": current[1].day - timedelta(weeks=config.weekly_plot_retention_weeks - 1),
    }
    candidates = {(period.kind, period.key): period for period in (*current, *periods(window.start, tz))}
    for kind in ("daily", "weekly"):
        (root / kind / "generations").mkdir(parents=True, exist_ok=True)
        # Finalize periods at a boundary, including after a skipped cron run.
        for entry in archive_entries(root, kind):
            period = Period(kind, date.fromisoformat(entry["key"]), tz)
            if not entry["closed"] and period.end <= reference:
                candidates[kind, period.key] = period
    for period in sorted(candidates.values(), key=lambda p: (p.kind, p.day)):
        if period.day < oldest[period.kind]:
            continue
        destination_root = root / period.kind
        data_end = min(reference, period.end)
        analysis_window = Window(int(data_end) - config.interval_minutes * 60, int(data_end))
        generation = render_generation(config, analysis_window, start=period.start, end=period.end,
                                       destination_root=destination_root, period=period.metadata(reference), tz=tz)
        old = destination_root / period.key / "status.json"
        if old.exists() and read_json(generation / "status.json")["sample_bins"] < read_json(old).get("sample_bins", 0):
            # Retained plots survive source-data deletion; never replace a more
            # complete period with a plot rebuilt from a reduced data set.
            shutil.rmtree(generation)
            status = read_json(old)
            shutil.copytree(old.parent.resolve(), generation)
            write_json(generation / "status.json", {**status, "period": period.metadata(reference)})
        replace_link(destination_root, period.key, generation)
    entries = {}
    for kind in ("daily", "weekly"):
        allowed = {entry["key"] for entry in archive_entries(root, kind)
                   if date.fromisoformat(entry["key"]) >= oldest[kind]}
        prune_archive(root, kind, allowed)
        entries[kind] = archive_entries(root, kind)
    index = {"schema_version": 1, "timezone": str(tz), "data_end_utc": utc_text(reference),
             "today": f"daily/{current[0].key}", "this_week": f"weekly/{current[1].key}", **entries}
    replace_link(root, "today", root / index["today"])
    replace_link(root, "this-week", root / index["this_week"])
    atomic_json(index_path, index)


def publish_archives(config: DashboardConfig) -> None:
    """Mirror retained plot sets without requiring their historical data."""
    if config.publish_dir is None:
        raise ValueError("publish_dir must be configured")
    index_path = config.plot_dir / "archives.json"
    if not index_path.exists():
        return  # Compatibility with an older rolling-only generation.
    index = read_json(index_path)
    root = config.publish_dir
    for kind in ("daily", "weekly"):
        parent = root / kind / "generations"
        parent.mkdir(parents=True, exist_ok=True)
        for entry in index[kind]:
            source = (config.plot_dir / entry["path"]).resolve(strict=True)
            if source.parent != (config.plot_dir / kind / "generations").resolve():
                raise ValueError("archive link does not point to a managed generation")
            destination = parent / source.name
            if not destination.exists():
                temporary = Path(tempfile.mkdtemp(prefix=".publish-", dir=parent))
                try:
                    shutil.copytree(source, temporary, dirs_exist_ok=True)
                    temporary.rename(destination)
                finally:
                    if temporary.exists():
                        shutil.rmtree(temporary)
            replace_link(root / kind, entry["key"], destination)
        prune_archive(root, kind, {entry["key"] for entry in index[kind]})
    replace_link(root, "today", root / index["today"])
    replace_link(root, "this-week", root / index["this_week"])
    atomic_json(root / "archives.json", index)
