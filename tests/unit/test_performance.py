"""Exercise the paired performance check with deterministic benchmark output."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import check_performance as perf


def report(*, latency_ms=200, elapsed_ms=1000):
    return {
        "schema_version": 1,
        "environment": {
            "provider": "simulated",
            "transport": "in-process ASGI",
            "python": "3.13",
            "sqlite": "3.50",
            "os": "Linux",
            "machine": "x86_64",
        },
        "requests_per_workload": 100,
        "warmup_per_workload": 1,
        "profiles": [
            {
                "concurrency": workers,
                "chain_ok": True,
                "provider_posts": 101,
                "audit_events": 303,
                "metrics": {
                    operation: {
                        "samples_ns": [latency_ms * 1_000_000] * 100,
                        "elapsed_ns": elapsed_ms * 1_000_000,
                        "p50_ms": latency_ms,
                        "p95_ms": latency_ms,
                        "p99_ms": latency_ms,
                        "rps": round(100_000 / elapsed_ms, 3),
                        "peak_in_flight": workers,
                    }
                    for operation in ("checkout", "over_limit", "capture")
                },
            }
            for workers in (32, 64)
        ],
        "stress": {
            "chain_ok": True,
            "burst_size": 64,
            "audit_events": 131,
            "normal": {"provider_posts": 1, "provider_gets": 0, "payment_status": "captured"},
            "lost_reply": {"provider_posts": 1, "provider_gets": 2, "payment_status": "captured"},
        },
    }


def test_noise_and_small_absolute_changes_pass(capsys):
    pairs = [(report(), report(latency_ms=400, elapsed_ms=1600)) for _ in range(3)]
    pairs += [(report(latency_ms=100), report(latency_ms=149)) for _ in range(2)]
    assert perf.compare(pairs) == 0
    assert "PASS" in capsys.readouterr().out


def test_only_the_95th_sample_changes_at_the_absolute_threshold():
    pairs = [(report(), report()) for _ in range(5)]
    for pair in pairs:
        for result, tail in zip(pair, (150, 200), strict=True):
            metric = result["profiles"][0]["metrics"]["over_limit"]
            # The slowest five and the fastest 94 stay fixed. Input is unsorted.
            samples = [tail] + [400] * 5 + [100] * 94
            metric.update(
                samples_ns=[ms * 1_000_000 for ms in samples], p50_ms=100, p95_ms=tail, p99_ms=400
            )
    assert perf.compare(pairs) == 1


def test_missing_environment_cannot_look_like_a_regression():
    pairs = [(report(), report()) for _ in range(5)]
    pairs[0][0]["environment"] = None
    with pytest.raises(ValueError, match="environment"):
        perf.compare(pairs)


@pytest.mark.parametrize(("latency", "elapsed"), [(260, 1000), (200, 1250)])
def test_one_workload_at_one_worker_count_can_fail(latency, elapsed, capsys):
    pairs = [(report(), report()) for _ in range(5)]
    for _, candidate in pairs[:4]:
        slower = report(latency_ms=latency, elapsed_ms=elapsed)
        candidate["profiles"][1]["metrics"]["checkout"] = slower["profiles"][1]["metrics"][
            "checkout"
        ]
    assert perf.compare(pairs) == 1
    summary = capsys.readouterr().out
    assert "FAIL" in summary and "4/5" in summary and "64 | checkout" in summary


@pytest.mark.parametrize(
    "problem", ["missing", "samples", "rate", "tail", "env", "audit", "duplicate", "pairs"]
)
def test_incomplete_or_inconsistent_data_stops_comparison(problem):
    pairs = [(report(), report()) for _ in range(5)]
    bad = pairs[1][0]
    metric = bad["profiles"][0]["metrics"]["capture"]
    if problem == "missing":
        bad["profiles"].pop()
    elif problem == "samples":
        metric["samples_ns"].pop()
    elif problem == "rate":
        metric["elapsed_ns"] = 0
    elif problem == "tail":
        metric["p95_ms"] = float("nan")
    elif problem == "env":
        bad["environment"]["python"] = "3.11"
    elif problem == "duplicate":
        bad["stress"]["normal"]["provider_posts"] = 2
    elif problem == "audit":
        bad["stress"]["chain_ok"] = False
    else:
        pairs.pop()
    with pytest.raises(ValueError):
        perf.compare(pairs)


def test_cli_alternates_isolated_revisions_and_exits_nonzero(tmp_path):
    base = tmp_path / "base"
    candidate = tmp_path / "candidate"
    output = tmp_path / "output"
    for root, data in [(base, report()), (candidate, report(latency_ms=270))]:
        (root / "src").mkdir(parents=True)
        (root / "src/__init__.py").touch()
        (root / "src/benchmark.py").write_text(
            "import os, sys\n"
            "assert 'RAZORPAY_KEY_ID' not in os.environ\n"
            "assert sys.argv[1:] == ['--requests','100','--concurrency','32','64','--burst','64','--json']\n"
            f"print({json.dumps(data)!r})\n"
        )
    command = [
        sys.executable,
        str(Path(perf.__file__)),
        "--base",
        str(base),
        "--output",
        str(output),
    ]
    result = subprocess.run(command, cwd=candidate, capture_output=True, text=True)
    assert result.returncode == 1 and "FAIL" in result.stdout
    assert [
        line.split()[1] for line in result.stderr.splitlines() if line.startswith("Measuring")
    ] == [
        "base",
        "candidate",
        "candidate",
        "base",
        "base",
        "candidate",
        "candidate",
        "base",
        "base",
        "candidate",
    ]
    assert len(list(output.glob("*.json"))) == 10

    (base / "src/benchmark.py").write_text("import socket\nsocket.getaddrinfo('localhost', 80)\n")
    result = subprocess.run(
        [*command[:-1], str(tmp_path / "blocked")], cwd=candidate, capture_output=True, text=True
    )
    assert result.returncode == 2 and "unexpected network access" in result.stderr
    assert "PASS" not in result.stdout
