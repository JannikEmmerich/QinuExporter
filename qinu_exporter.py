#!/usr/bin/env python3
"""Prometheus exporter for Qinu cryostat temperatures.

On every Prometheus scrape the exporter queries the ``/thermometers`` endpoint
of the Qinu gas handling system (GHS) web server and exposes the most recent
reading of every thermometer.

Exposed metrics (``cryostat`` is the configured target name):

* ``qinu_temperature_kelvin{cryostat, sensor}`` - latest temperature per sensor
* ``qinu_up{cryostat}`` - 1 if the cryostat could be queried, otherwise 0
* ``qinu_query_duration_seconds{cryostat}`` - time taken by the query

Usage::

    qinu-exporter --target 192.168.1.10
    qinu-exporter --target fridge1=192.168.1.10 --target fridge2=192.168.1.11
    qinu-exporter --target 192.168.1.10 --once      # print values and exit

Runs on Linux and Windows (Python 3.8+); it needs only ``requests`` and
``prometheus_client``.
"""

from __future__ import annotations

import argparse
import logging
import math
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, Iterator, List, NamedTuple, Optional, Sequence
from urllib.parse import urlsplit

import requests
from prometheus_client import start_http_server
from prometheus_client.core import REGISTRY, GaugeMetricFamily

__version__ = "0.1.0"

log = logging.getLogger("qinu_exporter")

DEFAULT_PORT = 9877
DEFAULT_LISTEN_ADDRESS = "0.0.0.0"
DEFAULT_TIMEOUT = 5.0
THERMOMETERS_ENDPOINT = "thermometers"


class Target(NamedTuple):
    """A cryostat to query: a display name and the base URL of its GHS."""

    name: str
    url: str


class QueryResult(NamedTuple):
    target: Target
    temperatures: Optional[Dict[str, float]]  # None if the query failed
    duration: float
    error: Optional[str]


def parse_target(spec: str) -> Target:
    """Parse a target given as ``[name=]host[:port]`` or ``[name=]http://host/...``.

    Without a name, the host (and port, if given) is used as the name.
    """
    spec = spec.strip()
    name, sep, address = spec.partition("=")
    if not sep:
        name, address = "", spec
    name, address = name.strip(), address.strip()
    if not address:
        raise ValueError("no address given in target %r" % spec)
    if "://" not in address:
        address = "http://" + address
    if not urlsplit(address).netloc:
        raise ValueError("invalid address in target %r" % spec)
    url = address.rstrip("/") + "/"
    return Target(name or urlsplit(url).netloc, url)


def parse_thermometers(data: Any) -> Dict[str, float]:
    """Extract ``{sensor: temperature}`` from a ``/thermometers`` response.

    The GHS returns a list of readings; the last one is the most recent. Each
    reading maps a sensor name (e.g. ``"MC"``) to a dict holding the
    temperature under ``"T"``. Sensors whose value is missing, not a number or
    not finite are left out. Raises ``ValueError`` if the response does not
    have this shape.
    """
    if isinstance(data, list):
        if not data:
            raise ValueError("thermometer list is empty")
        data = data[-1]
    if not isinstance(data, dict):
        raise ValueError("unexpected response format: %s" % type(data).__name__)

    temperatures: Dict[str, float] = {}
    sensors_seen = 0
    for sensor, reading in data.items():
        if not isinstance(reading, dict) or "T" not in reading:
            continue  # not a thermometer entry (e.g. a timestamp field)
        sensors_seen += 1
        value = reading["T"]
        if isinstance(value, bool):
            continue
        try:
            value = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(value):
            temperatures[str(sensor)] = value

    if sensors_seen == 0:
        raise ValueError("response contains no thermometer readings")
    return temperatures


def fetch_temperatures(target: Target, timeout: float = DEFAULT_TIMEOUT) -> Dict[str, float]:
    """Query a cryostat and return its latest temperatures in kelvin."""
    response = requests.get(target.url + THERMOMETERS_ENDPOINT, timeout=timeout)
    response.raise_for_status()
    return parse_thermometers(response.json())


class QinuCollector:
    """Prometheus collector that queries all targets on every scrape."""

    def __init__(self, targets: Sequence[Target], timeout: float = DEFAULT_TIMEOUT) -> None:
        if not targets:
            raise ValueError("at least one target is required")
        self.targets = list(targets)
        self.timeout = timeout
        self._pool = ThreadPoolExecutor(
            max_workers=min(len(self.targets), 8), thread_name_prefix="qinu-query"
        )
        self._lock = threading.Lock()
        self._was_up: Dict[str, Optional[bool]] = {t.name: None for t in self.targets}

    def query(self, target: Target) -> QueryResult:
        start = time.perf_counter()
        try:
            temperatures: Optional[Dict[str, float]] = fetch_temperatures(target, self.timeout)
            error = None
        except (requests.RequestException, ValueError) as exc:
            # requests' JSONDecodeError is a subclass of ValueError
            temperatures, error = None, "%s: %s" % (type(exc).__name__, exc)
        duration = time.perf_counter() - start
        self._log_state(target, error)
        return QueryResult(target, temperatures, duration, error)

    def _log_state(self, target: Target, error: Optional[str]) -> None:
        """Log only when a target changes between up and down, to keep logs short."""
        is_up = error is None
        with self._lock:
            was_up = self._was_up[target.name]
            self._was_up[target.name] = is_up
        if not is_up and was_up is not False:
            log.warning("Cannot query cryostat %s (%s): %s", target.name, target.url, error)
        elif not is_up:
            log.debug("Cryostat %s still unreachable: %s", target.name, error)
        elif was_up is False:
            log.info("Cryostat %s is reachable again", target.name)

    def query_all(self) -> List[QueryResult]:
        """Query all targets in parallel, so one slow cryostat does not delay the others."""
        return list(self._pool.map(self.query, self.targets))

    @staticmethod
    def _families() -> List[GaugeMetricFamily]:
        return [
            GaugeMetricFamily(
                "qinu_temperature_kelvin",
                "Latest temperature reading of a cryostat thermometer in kelvin.",
                labels=["cryostat", "sensor"],
            ),
            GaugeMetricFamily(
                "qinu_up",
                "Whether the cryostat could be queried (1) or not (0).",
                labels=["cryostat"],
            ),
            GaugeMetricFamily(
                "qinu_query_duration_seconds",
                "Time taken to query the cryostat's thermometers.",
                labels=["cryostat"],
            ),
        ]

    def describe(self) -> List[GaugeMetricFamily]:
        # Lets the registry learn the metric names without querying the cryostats.
        return self._families()

    def collect(self) -> Iterator[GaugeMetricFamily]:
        temperature, up, duration = self._families()
        for result in self.query_all():
            name = result.target.name
            up.add_metric([name], 0.0 if result.temperatures is None else 1.0)
            duration.add_metric([name], result.duration)
            for sensor, value in sorted((result.temperatures or {}).items()):
                temperature.add_metric([name, sensor], value)
        yield temperature
        yield up
        yield duration


def _env(name: str, default: Any) -> Any:
    value = os.environ.get(name)
    return default if value in (None, "") else value


def build_arg_parser() -> argparse.ArgumentParser:
    env_targets = [t for t in _env("QINU_TARGETS", "").split(",") if t.strip()]
    parser = argparse.ArgumentParser(
        prog="qinu-exporter",
        description="Prometheus exporter for the temperatures of Qinu cryostats.",
        epilog=(
            "Defaults can also be set with the environment variables QINU_TARGETS "
            "(comma-separated), QINU_EXPORTER_LISTEN_ADDRESS, QINU_EXPORTER_PORT, "
            "QINU_TIMEOUT and QINU_LOG_LEVEL."
        ),
    )
    parser.add_argument(
        "-t",
        "--target",
        dest="targets",
        action="append",
        metavar="[NAME=]HOST",
        help=(
            "IP address or host name of the cryostat's gas handling system, "
            "optionally with a name used as the 'cryostat' label, e.g. "
            "'fridge1=192.168.1.10'. Can be given several times."
        ),
    )
    parser.add_argument(
        "--listen-address",
        default=_env("QINU_EXPORTER_LISTEN_ADDRESS", DEFAULT_LISTEN_ADDRESS),
        help="address to serve metrics on (default: %(default)s, all interfaces)",
    )
    parser.add_argument(
        "-p",
        "--port",
        type=int,
        default=_env("QINU_EXPORTER_PORT", str(DEFAULT_PORT)),
        help="port to serve metrics on (default: %(default)s)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=_env("QINU_TIMEOUT", str(DEFAULT_TIMEOUT)),
        help="timeout in seconds for a query to the cryostat (default: %(default)s)",
    )
    parser.add_argument(
        "--log-level",
        type=str.upper,
        default=_env("QINU_LOG_LEVEL", "INFO"),
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="log level (default: %(default)s)",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="query every target once, print the temperatures and exit "
        "(exit code 1 if a target failed); useful to test the connection",
    )
    parser.add_argument("--version", action="version", version="%(prog)s " + __version__)
    parser.set_defaults(env_targets=env_targets)
    return parser


def run_once(collector: QinuCollector, out=None) -> int:
    out = out or sys.stdout
    failed = False
    for result in collector.query_all():
        target = result.target
        if result.temperatures is None:
            failed = True
            print("%s (%s): ERROR %s" % (target.name, target.url, result.error), file=out)
            continue
        print("%s (%s): %.3f s" % (target.name, target.url, result.duration), file=out)
        if not result.temperatures:
            print("  (no valid temperature readings)", file=out)
        for sensor, value in result.temperatures.items():
            print("  %-10s %.6g K" % (sensor, value), file=out)
    return 1 if failed else 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    if args.log_level not in ("DEBUG", "INFO", "WARNING", "ERROR"):
        parser.error("invalid log level %r" % args.log_level)  # e.g. from QINU_LOG_LEVEL

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(message)s",
    )

    try:
        targets = [parse_target(t) for t in (args.targets or args.env_targets)]
    except ValueError as exc:
        parser.error(str(exc))
    if not targets:
        parser.error("no cryostat given: use --target HOST or set QINU_TARGETS")
    names = [t.name for t in targets]
    duplicates = sorted({n for n in names if names.count(n) > 1})
    if duplicates:
        parser.error("duplicate target name(s): %s" % ", ".join(duplicates))
    if args.timeout <= 0:
        parser.error("--timeout must be positive")

    collector = QinuCollector(targets, timeout=args.timeout)
    if args.once:
        # run_once prints errors itself; don't repeat them as log warnings
        log.setLevel(max(log.getEffectiveLevel(), logging.ERROR))
        return run_once(collector)

    REGISTRY.register(collector)
    try:
        start_http_server(args.port, addr=args.listen_address)
    except OSError as exc:
        log.error("Cannot listen on %s:%d: %s", args.listen_address, args.port, exc)
        return 1
    log.info(
        "qinu-exporter %s serving metrics on http://%s:%d/metrics for %s",
        __version__,
        args.listen_address,
        args.port,
        ", ".join("%s (%s)" % (t.name, t.url) for t in targets),
    )

    try:
        while True:
            time.sleep(1)  # short sleeps keep Ctrl+C responsive on Windows
    except KeyboardInterrupt:
        log.info("Stopping")
    return 0


if __name__ == "__main__":
    sys.exit(main())
