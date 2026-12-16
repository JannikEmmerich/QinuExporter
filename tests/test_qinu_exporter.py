import io
import json
import socket
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from prometheus_client import CollectorRegistry, generate_latest, start_http_server
from prometheus_client.parser import text_string_to_metric_families

import qinu_exporter
from qinu_exporter import (
    QinuCollector,
    Target,
    main,
    parse_target,
    parse_thermometers,
    run_once,
)

OLD_READING = {"MC": {"T": 1.0}}
LATEST_READING = {
    "100K": {"T": 95.2},
    "20K": {"T": 18.7},
    "4K": {"T": 3.91},
    "Still": {"T": 0.812},
    "MC": {"T": 0.0123},
    "MC_2": {"T": 0.0125},
}
LATEST_READING_T = {k: v["T"] for k, v in LATEST_READING.items()}


class FakeGHS:
    """Minimal stand-in for the gas handling system web server."""

    def __init__(self, status=200, body=None):
        self.status = status
        self.body = json.dumps([OLD_READING, LATEST_READING]) if body is None else body
        self.paths = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                fake.paths.append(self.path)
                payload = fake.body.encode()
                self.send_response(fake.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def address(self):
        return "127.0.0.1:%d" % self.server.server_address[1]

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def scrape(collector):
    registry = CollectorRegistry()
    registry.register(collector)
    samples = {}
    text = generate_latest(registry).decode()
    for family in text_string_to_metric_families(text):
        for sample in family.samples:
            samples[(sample.name, tuple(sorted(sample.labels.items())))] = sample.value
    return samples


# --- parse_target -----------------------------------------------------------


@pytest.mark.parametrize(
    "spec, expected",
    [
        ("192.168.1.10", Target("192.168.1.10", "http://192.168.1.10/")),
        ("192.168.1.10:8080", Target("192.168.1.10:8080", "http://192.168.1.10:8080/")),
        ("fridge1=192.168.1.10", Target("fridge1", "http://192.168.1.10/")),
        (" fridge1 = ghs.lab ", Target("fridge1", "http://ghs.lab/")),
        ("https://ghs.lab/api/", Target("ghs.lab", "https://ghs.lab/api/")),
        ("f=http://ghs.lab/api", Target("f", "http://ghs.lab/api/")),
    ],
)
def test_parse_target(spec, expected):
    assert parse_target(spec) == expected


@pytest.mark.parametrize("spec", ["", "fridge1=", "http://"])
def test_parse_target_invalid(spec):
    with pytest.raises(ValueError):
        parse_target(spec)


# --- parse_thermometers -----------------------------------------------------


def test_parse_uses_latest_reading():
    assert parse_thermometers([OLD_READING, LATEST_READING]) == LATEST_READING_T



def test_parse_accepts_single_reading():
    assert parse_thermometers({"MC": {"T": "0.01"}}) == {"MC": 0.01}


def test_parse_skips_invalid_values_and_other_fields():
    reading = {
        "time": 1700000000,
        "MC": {"T": 0.01, "R": 12345.0},
        "Still": {"T": None},
        "4K": {"T": "n/a"},
        "20K": {"T": float("nan")},
        "100K": {"T": True},
        "extra": {"R": 5.0},
    }
    assert parse_thermometers([reading]) == {"MC": 0.01}


@pytest.mark.parametrize("data", [[], "error", None, {"time": 1}, [{"MC": 0.1}]])
def test_parse_rejects_unexpected_format(data):
    with pytest.raises(ValueError):
        parse_thermometers(data)


# --- collector --------------------------------------------------------------


def test_collector_exports_temperatures():
    with FakeGHS() as ghs:
        samples = scrape(QinuCollector([Target("fridge1", "http://%s/" % ghs.address)]))
        assert ghs.paths == ["/thermometers"]

    for sensor, value in LATEST_READING_T.items():
        key = ("qinu_temperature_kelvin", (("cryostat", "fridge1"), ("sensor", sensor)))
        assert samples[key] == pytest.approx(value)
    assert samples[("qinu_up", (("cryostat", "fridge1"),))] == 1.0
    assert samples[("qinu_query_duration_seconds", (("cryostat", "fridge1"),))] >= 0


@pytest.mark.parametrize("status, body", [(500, "[]"), (200, "<html>not json</html>")])
def test_collector_reports_bad_response_as_down(status, body):
    with FakeGHS(status=status, body=body) as ghs:
        samples = scrape(QinuCollector([Target("fridge1", "http://%s/" % ghs.address)]))
    assert samples[("qinu_up", (("cryostat", "fridge1"),))] == 0.0
    assert not [k for k in samples if k[0] == "qinu_temperature_kelvin"]


def test_collector_with_one_target_down():
    with FakeGHS() as ghs:
        collector = QinuCollector(
            [
                Target("ok", "http://%s/" % ghs.address),
                Target("down", "http://127.0.0.1:%d/" % free_port()),
            ],
            timeout=2,
        )
        samples = scrape(collector)
    assert samples[("qinu_up", (("cryostat", "ok"),))] == 1.0
    assert samples[("qinu_up", (("cryostat", "down"),))] == 0.0
    sensors = {dict(k[1])["cryostat"] for k in samples if k[0] == "qinu_temperature_kelvin"}
    assert sensors == {"ok"}


def test_registering_does_not_query_the_cryostat():
    with FakeGHS() as ghs:
        registry = CollectorRegistry(auto_describe=True)
        registry.register(QinuCollector([Target("f", "http://%s/" % ghs.address)]))
        assert ghs.paths == []


# --- command line -----------------------------------------------------------


def test_once_prints_temperatures():
    with FakeGHS() as ghs:
        out = io.StringIO()
        collector = QinuCollector([Target("fridge1", "http://%s/" % ghs.address)])
        assert run_once(collector, out) == 0
    text = out.getvalue()
    assert "fridge1" in text and "MC_2" in text and "0.0123 K" in text


def test_main_once_fails_for_unreachable_target(capsys):
    assert main(["--target", "127.0.0.1:%d" % free_port(), "--timeout", "2", "--once"]) == 1
    assert "ERROR" in capsys.readouterr().out


def test_main_requires_target(monkeypatch):
    monkeypatch.delenv("QINU_TARGETS", raising=False)
    with pytest.raises(SystemExit) as exc:
        main([])
    assert exc.value.code == 2


def test_main_rejects_duplicate_names():
    with pytest.raises(SystemExit):
        main(["-t", "a=1.2.3.4", "-t", "a=1.2.3.5", "--once"])


def test_targets_from_environment(monkeypatch, capsys):
    with FakeGHS() as ghs:
        monkeypatch.setenv("QINU_TARGETS", "one=%s, two=%s" % (ghs.address, ghs.address))
        assert main(["--once"]) == 0
    out = capsys.readouterr().out
    assert "one (" in out and "two (" in out


def test_http_endpoint_serves_metrics(monkeypatch):
    """Run main() as a server and scrape /metrics over HTTP, as Prometheus would."""
    registry = CollectorRegistry()
    monkeypatch.setattr(qinu_exporter, "REGISTRY", registry)

    def start(port, addr):
        start_http_server(port, addr=addr, registry=registry)

    monkeypatch.setattr(qinu_exporter, "start_http_server", start)
    stop = threading.Event()
    real_sleep = time.sleep

    def sleep(_):
        if stop.is_set():
            raise KeyboardInterrupt
        real_sleep(0.05)

    monkeypatch.setattr(qinu_exporter.time, "sleep", sleep)
    port = free_port()
    with FakeGHS() as ghs:
        result = {}
        runner = threading.Thread(
            target=lambda: result.update(
                code=main(["-t", "f=" + ghs.address, "--listen-address", "127.0.0.1", "-p", str(port)])
            )
        )
        runner.start()
        try:
            for _ in range(100):
                try:
                    with urllib.request.urlopen("http://127.0.0.1:%d/metrics" % port) as resp:
                        body = resp.read().decode()
                    break
                except OSError:
                    real_sleep(0.05)
            else:
                pytest.fail("exporter did not start")
        finally:
            stop.set()
            runner.join(5)
    assert result["code"] == 0
    assert 'qinu_temperature_kelvin{cryostat="f",sensor="MC"} 0.0123' in body
    assert 'qinu_up{cryostat="f"} 1.0' in body
