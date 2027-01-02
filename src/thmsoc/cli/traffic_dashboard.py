"""Command-line stages and cron runner for the traffic dashboard."""

import argparse
from datetime import datetime
import sys

from thmsoc.traffic_dashboard import DashboardConfig, analyze, collect, dashboard_lock, update
from thmsoc.traffic_dashboard_plots import publish, render


def utc_timestamp(value: str) -> float:
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if result.tzinfo is None:
            raise ValueError("timezone required")
        return result.timestamp()
    except (ValueError, OverflowError, OSError) as exc:
        raise argparse.ArgumentTypeError("expected an ISO 8601 timestamp with a UTC offset or Z") from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Collect, analyze and plot fixed-window Apache traffic on danaid.")
    parser.add_argument("stage", choices=("collect", "analyze", "plot", "publish", "run"),
                        help="run executes collection, analysis, plots and optional publication")
    parser.add_argument("--config", help="TOML preferences file (default: repository preferences)")
    parser.add_argument("--end-time", type=utc_timestamp, metavar="TIME",
                        help="exclusive UTC-aligned window end for retry/backfill; default: latest complete bin")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        config = DashboardConfig.read(args.config)
        window = config.window(args.end_time)
        with dashboard_lock(config):
            if args.stage == "collect":
                result = collect(config, window)
            elif args.stage == "analyze":
                result = analyze(config, window)
            elif args.stage == "plot":
                result = render(config, window)
            elif args.stage == "publish":
                result = publish(config)
            else:
                update(config, window)
                result = render(config, window)
                if config.publish_dir is not None:
                    result = publish(config)
        print(result)
        return 0
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
        print(f"traffic_dashboard: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
