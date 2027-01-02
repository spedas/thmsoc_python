Traffic dashboard pipeline
==========================

``traffic_dashboard`` collects fixed, nonoverlapping 10-minute intervals on
danaid, computes statistics from the small saved samples, and generates seven
PNG line plots. It produces data and plot assets for a future web interface;
it does not install cron or create an HTML page.

Configuration
-------------

Copy the ``[traffic_dashboard]`` and ``[traffic_dashboard.logs]`` sections from
``example_thmsoc_python_config.toml`` into your preferences file. Set
``data_dir`` and ``plot_dir`` to separate, non-nested directories. The optional
``publish_dir`` is a third separate directory accessible to the web server.
Raw logs are kept only under ``data_dir``. Published assets contain plots,
status metadata, and top-403 reports; those reports include IP addresses,
request URLs (including query strings), and user agents.

The configured organization membership is:

* CCMC: ``169.154.198.74`` and ``169.154.198.76``.
* SPDF: ``169.154.154.76``.

Exact addresses and CIDR ranges are accepted. CCMC and SPDF ranges must not
overlap. Configuration must supply at least one address/range for each group.
No network or DNS lookups are performed. Use a fresh ``data_dir`` when
changing the sampling interval, so differently sized bins cannot be mixed.

``interval_minutes`` defaults to 10 and must divide 1440. ``plot_hours``
defaults to 24. Raw samples are kept for ``sample_retention_days`` (default 7);
completed statistics and daily ASCII histories are retained indefinitely.
Plot and publication directories retain the current generation and two older
generations. Paths in the preferences are resolved relative to the invoking
process's working directory; absolute paths are recommended for cron.

Stages
------

After updating the editable installation (``python -m pip install -e .``), run
all stages with::

   traffic_dashboard run --config /absolute/path/to/thmsoc_python_config.toml

Without reinstalling, the equivalent source invocation is::

   python -m thmsoc.cli.traffic_dashboard run --config /absolute/path/to/preferences.toml

Stages may also be run individually::

   traffic_dashboard collect --config /absolute/path/to/preferences.toml
   traffic_dashboard analyze --config /absolute/path/to/preferences.toml
   traffic_dashboard plot --config /absolute/path/to/preferences.toml
   traffic_dashboard publish --config /absolute/path/to/preferences.toml

``collect`` binary-searches each sorted live Apache log and copies only the
requested time window, preserving original bytes. All four logs must be
readable; failure commits no partial sample set. ``analyze`` reads each saved
sample once, calculating all requested metrics in that pass using the same
Apache field and user-agent parsing rules as ``web_traffic_report``. There is
no repeated scanning of the large live logs.

``plot`` renders statistics from the ASCII histories using a headless
Matplotlib canvas. ``publish`` copies the complete generation to
``publish_dir``. ``run`` publishes only when ``publish_dir`` is configured.
Both rendering and publication replace a ``current`` symbolic link atomically;
a failed generation leaves the previous one available. Stable asset names are
``current/themis.png``, ``current/ccmc.png``, ``current/load.png``, etc.
The web server must permit serving these symbolic links, and directory parents
must be traversable by its account. The tool creates readable plot generations
but does not change existing parent permissions or web-server settings.

Windows, retries, and scheduling
-------------------------------

A normal run selects the latest complete UTC-aligned bin. At 12:21 UTC the
10-minute bin is [12:10, 12:20). Start is inclusive; end is exclusive, with
UTC offsets in the logs respected. Log timestamps must be sorted by UTC instant.

For a retry or backfill, give an aligned end time with an explicit timezone::

   traffic_dashboard run --config /absolute/path/to/preferences.toml --end-time 2026-11-10T12:20:00Z

Future windows are rejected. A POSIX file lock prevents overlapping commands.
Completed samples and statistics are reused. Reruns do not duplicate bins,
even if retained raw samples have already been removed. Daily ASCII histories
are regenerated atomically from the affected day's small, committed statistics;
a completion marker lets later runs repair interrupted history updates. This
also supports inserting older bins in chronological order. Changing organization
settings for a completed bin requires a fresh ``data_dir``; existing results
are not silently reclassified.

After verifying paths, log permissions, and generated assets on danaid, a cron
entry such as the following runs one minute after each ten-minute boundary,
allowing a little time for log writes to settle::

   1-59/10 * * * * /absolute/path/to/venv/bin/traffic_dashboard run --config /absolute/path/to/preferences.toml >> /absolute/path/to/traffic-dashboard-cron.log 2>&1

The executable and config paths must be absolute. No cron job is installed by
the tool. If plotting libraries need a writable cache in the cron environment,
set ``MPLCONFIGDIR`` to a writable directory.

Each run processes one interval. Missed cron intervals are visible gaps in the
plots, and can be backfilled explicitly while the original records remain in
the configured live logs. The initial implementation does not merge rotated
logs or recover already-rotated records. Coordinate log rotation with collection;
a live file that lacks part of the requested interval cannot provide those
records. Source inode/size metadata is retained with each sample for diagnosis.
Late writes to a completed interval are not added automatically on a retry.
An empty readable log produces zero traffic; an unreadable log fails the batch.
Records with invalid timestamps cannot be assigned to a bin and are omitted.

Metrics and ASCII layout
------------------------

Organization counts are for the THEMIS site only. Each organization plot has
three series: exact status 200, exact status 403, and all other statuses
(including 404). Separate per-IP counts are retained. Configured literal IP
addresses get zero-valued rows in quiet bins; CIDR ranges produce per-IP rows
for addresses actually observed in that bin.

Each of the four host plots has exact status 200, exact status 403, exact
status 404, and all other statuses, excluding every request from CCMC or SPDF
addresses on that host.

By default, top-403 tables include all traffic, including CCMC/SPDF, for each
host and each of IPs, URLs, and user agents. Set
``top403_include_organizations = false`` to exclude those groups from these
tables too. Counts rank descending; ties sort lexically ascending, with at most
20 entries per field per host. Missing combined-log user agents are ``-``.

Load average is danaid's actual local 1-, 5-, and 15-minute load average at
collection time. These are observations, not interval averages. The actual
observation time is stored and plotted. Historical backfills do not manufacture
historical load; unavailable observations are omitted.

Under ``data_dir``:

* ``samples/END_UTC/`` holds four small raw ``HOST.log`` samples and a manifest.
* ``windows/END_UTC/`` holds the committed ASCII statistics and analysis manifest.
* ``history/YYYY-MM-DD-NAME.tsv`` holds chronological daily data, partitioned by
  the UTC date of the exclusive interval end. These files grow as bins arrive.

Each TSV has a header and ``start_utc`` / ``end_utc`` columns. Names are:

* ``hosts``: host, 200, 403, 404, other.
* ``organizations``: organization, 200, 403, other.
* ``organization_ips``: organization, IP, 200, 403, other.
* ``load``: actual sampling time, load1, load5, load15.
* ``top403``: host, field, rank, count, value.
* ``quality``: host, sampled lines, parsed requests, malformed lines.

``top403.value`` is a JSON string inside a TSV field, preserving tabs, unusual
characters, Apache escapes, and undecodable log bytes without introducing
non-ASCII bytes. Read with a TSV reader first, then apply ``json.loads`` to the
``value`` field. Raw saved samples retain their original byte encoding.
Quality counts concern timestamped lines in the samples; lines discarded for
invalid timestamps in the live file are not counted.

The plot generation contains seven PNGs, 12 latest-bin top-403 TSVs named
``top403-HOST-FIELD.tsv``, and ``status.json``. The status file gives generation
time, plot range, latest data end, organization settings, and latest parsing
quality. Header-only top tables mean no 403s for that field in the latest bin.
Missing bins and unavailable load observations are gaps rather than zeros.

.. argparse::
   :module: thmsoc.cli.traffic_dashboard
   :func: build_parser
   :prog: traffic_dashboard
