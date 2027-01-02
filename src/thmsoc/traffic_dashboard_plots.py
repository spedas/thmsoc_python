"""Render dashboard histories and publish complete, atomic plot generations."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import math
from pathlib import Path
import shutil
import tempfile
import time
from uuid import uuid4

from .traffic_dashboard import (
    DashboardConfig, GROUPS, HOSTS, Window, read_table, rebuild_day, utc_text, write_json, write_table,
)

COLORS = {"200": "#238b45", "403": "#d73027", "404": "#df8b16", "other": "#756bb1"}


def parse_utc(value: str) -> float:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def history_rows(config: DashboardConfig, name: str, start: float, end: float) -> list[dict]:
    rows = []
    for path in sorted((config.data_dir / "history").glob(f"*-{name}.tsv")):
        day = datetime.strptime(path.name[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()
        if day > end or day + 86400 <= start:
            continue
        for row in read_table(path):
            if start <= parse_utc(row["end_utc"]) <= end:
                rows.append(row)
    return rows


def switch_current(root: Path, generation: Path) -> None:
    """Readers see either the previous complete generation or the new one."""
    link = root / f".current-{uuid4().hex}"
    try:
        link.symlink_to(generation.relative_to(root), target_is_directory=True)
        link.replace(root / "current")
    finally:
        link.unlink(missing_ok=True)


def prune_generations(root: Path, keep: int = 3) -> None:
    current = (root / "current").resolve()
    others = sorted((p for p in (root / "generations").iterdir()
                     if p.is_dir() and not p.is_symlink() and p != current and not p.name.startswith(".")),
                    key=lambda p: p.stat().st_mtime, reverse=True)
    for directory in others[keep - 1:]:
        shutil.rmtree(directory)


def render_generation(config: DashboardConfig, window: Window, *, start: float | None = None,
                      end: float | None = None, destination_root: Path | None = None,
                      period: dict | None = None, tz=timezone.utc) -> Path:
    """Produce seven PNG line plots and latest top-403 tables; no HTML yet."""
    # Explicit Agg canvas works headlessly in cron without changing global backend.
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.dates import AutoDateLocator, ConciseDateFormatter
    from matplotlib.figure import Figure

    earliest = window.end - config.plot_hours * 3600 if start is None else start
    display_end = window.end if end is None else end
    data_end = min(window.end, display_end)
    # A previous process may have stopped between committing window statistics
    # and updating the daily ASCII views. Repair those views before plotting.
    day = datetime.fromtimestamp(earliest, timezone.utc).date()
    last_day = datetime.fromtimestamp(data_end, timezone.utc).date()
    while day <= last_day:
        rebuild_day(config, day.isoformat())
        day += timedelta(days=1)
    names = ("hosts", "organizations", "load", "quality") + (() if period else ("top403",))
    rows = {name: history_rows(config, name, earliest, data_end) for name in names}
    if period:
        # A point at midnight is the end of the preceding interval/day.
        rows = {name: [row for row in values if parse_utc(row["end_utc"]) > earliest]
                for name, values in rows.items()}
    if not rows["hosts"] and not period:
        raise ValueError("no dashboard history in the requested plot window; run collection and analysis first")
    latest = max((row["end_utc"] for row in rows["hosts"]), default=None)
    output_root = config.plot_dir if destination_root is None else destination_root
    parent = output_root / "generations"
    parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=".render-", dir=parent))
    generation = parent / f"{window.key}-{uuid4().hex[:8]}"
    seconds = config.interval_minutes * 60
    # Keep all seven axes aligned, with one sampling interval of room beyond
    # both the traffic endpoint and the actual load observation time.
    plot_end = max([display_end, *(parse_utc(row["sampled_at_utc"]) for row in rows["load"])]) + seconds
    first = (math.floor(earliest / seconds) + 1) * seconds if period else math.ceil(earliest / seconds) * seconds
    bins = list(range(first, int(display_end) + 1, seconds))
    dates = [datetime.fromtimestamp(value, tz) for value in bins]

    def figure(title, ylabel="Requests per interval"):
        fig = Figure(figsize=(11, 3.8), dpi=130, layout="constrained")
        FigureCanvasAgg(fig)
        axis = fig.subplots()
        if period:
            title += f" — {period['label']}"
        axis.set_title(title, loc="left", fontweight="bold")
        axis.set_ylabel(ylabel)
        axis.set_xlabel(f"{period['timezone'] if period else 'UTC'} (traffic points mark the exclusive window end)")
        axis.grid(alpha=0.22)
        locator = AutoDateLocator(minticks=4, maxticks=9, tz=tz)
        axis.xaxis.set_major_locator(locator)
        axis.xaxis.set_major_formatter(ConciseDateFormatter(locator, tz=tz))
        axis.set_xlim(datetime.fromtimestamp(earliest, tz),
                      datetime.fromtimestamp(plot_end, tz))
        return fig, axis

    def response_plot(name, title, table, field, value, statuses):
        selected = {parse_utc(row["end_utc"]): row for row in rows[table] if row[field] == value}
        fig, axis = figure(title + f" — {config.interval_minutes}-minute counts")
        for status in statuses:
            # A missing cron bin is a visible gap, not a zero or interpolation.
            counts = [int(selected[point][status]) if point in selected else math.nan for point in bins]
            axis.plot(dates, counts, label=status, color=COLORS[status], linewidth=1.8,
                      marker=".", markersize=3)
        axis.legend(ncols=len(statuses), loc="upper left")
        axis.set_ylim(bottom=0)
        if not latest:
            axis.text(0.5, 0.5, "No samples yet", transform=axis.transAxes, ha="center")
        fig.savefig(temporary / name)
        fig.clear()

    try:
        for group in GROUPS:
            response_plot(f"{group}.png", f"{group.upper()} traffic to THEMIS", "organizations",
                          "organization", group, ("200", "403", "other"))
        for host in HOSTS:
            response_plot(f"{host}.png", f"{host} excluding CCMC and SPDF", "hosts",
                          "host", host, ("200", "403", "404", "other"))
        fig, axis = figure("danaid load average", "Load average")
        axis.set_xlabel(f"{period['timezone'] if period else 'UTC'} (actual load sampling time)")
        load_rows = sorted(rows["load"], key=lambda row: row["sampled_at_utc"])
        if load_rows:
            # Use window bins for gaps, but keep real observation times: a retry
            # or historical extraction must never manufacture historical load.
            by_end = {parse_utc(row["end_utc"]): row for row in load_rows}
            observed = [parse_utc(by_end[point]["sampled_at_utc"]) if point in by_end else point for point in bins]
            xvalues = [datetime.fromtimestamp(point, tz) for point in observed]
            for label, key, color in (("1 minute", "load1", "#1b6ca8"), ("5 minutes", "load5", "#e08214"),
                                      ("15 minutes", "load15", "#7b3294")):
                axis.plot(xvalues, [float(by_end[point][key]) if point in by_end else math.nan for point in bins],
                          label=label, color=color, linewidth=1.8, marker=".", markersize=3)
            axis.legend(ncols=3, loc="upper left")
        else:
            axis.text(0.5, 0.5, "Load average unavailable", transform=axis.transAxes, ha="center")
        axis.set_ylim(bottom=0)
        fig.savefig(temporary / "load.png")
        fig.clear()
        # Header-only tables explicitly represent no 403s in the latest bin.
        for host in (() if period else HOSTS):
            for field in ("ips", "urls", "user_agents"):
                selected = [tuple(row[column] for column in (
                    "start_utc", "end_utc", "host", "field", "rank", "count", "value"))
                    for row in rows["top403"]
                    if row["end_utc"] == latest and row["host"] == host and row["field"] == field]
                write_table(temporary / f"top403-{host}-{field}.tsv", "top403", selected)
        write_json(temporary / "status.json", {
            "schema_version": 1, "generated_at_utc": utc_text(time.time()),
            "plot_start_utc": utc_text(earliest), "plot_end_utc": utc_text(plot_end),
            "data_window_end_utc": utc_text(data_end),
            "latest_data_end_utc": latest, "interval_minutes": config.interval_minutes,
            "sample_bins": len({row["end_utc"] for row in rows["hosts"]}),
            "top403_include_organizations": config.top403_include_organizations,
            "organizations": config.signature,
            "latest_quality": [row for row in rows["quality"] if row["end_utc"] == latest],
            "plots": [f"{name}.png" for name in (*GROUPS, *HOSTS, "load")],
            **({"period": period} if period else {}),
        })
        temporary.chmod(0o755)
        temporary.rename(generation)
        if period:
            return generation
        switch_current(output_root, generation)
        prune_generations(output_root)
        return output_root / "current"
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)


def render(config: DashboardConfig, window: Window) -> Path:
    from .traffic_dashboard_archives import render_archives

    result = render_generation(config, window)
    render_archives(config, window)
    return result


def publish(config: DashboardConfig) -> Path:
    """Copy a complete generation to a web-readable directory, then switch it."""
    if config.publish_dir is None:
        raise ValueError("traffic_dashboard.publish_dir must be configured to publish")
    current = config.plot_dir / "current"
    source = current.resolve(strict=True)
    if source.parent != config.plot_dir / "generations":
        raise ValueError("plot current link does not point to a managed generation")
    parent = config.publish_dir / "generations"
    parent.mkdir(parents=True, exist_ok=True)
    destination = parent / source.name
    if not destination.exists():
        temporary = Path(tempfile.mkdtemp(prefix=".publish-", dir=parent))
        try:
            shutil.copytree(source, temporary, dirs_exist_ok=True)
            temporary.rename(destination)
        finally:
            if temporary.exists():
                shutil.rmtree(temporary)
    from .traffic_dashboard_archives import publish_archives
    publish_archives(config)
    switch_current(config.publish_dir, destination)
    prune_generations(config.publish_dir)
    return config.publish_dir / "current"
