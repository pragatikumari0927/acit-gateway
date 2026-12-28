"""Compare two source trees on one runner using paired offline benchmark runs."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from statistics import median
from typing import Any

PAIRS = 5
REQUIRED = 4
WORKERS = (32, 64)
OPERATIONS = ("checkout", "over_limit", "capture")
Report = dict[str, Any]

# Start each measurement in a clean interpreter, even with an editable installation.
_CHILD = """
import runpy, sys
from pathlib import Path

def offline(event, args):
    if event in ("socket.connect", "socket.getaddrinfo"):
        raise RuntimeError("unexpected network access")

sys.addaudithook(offline)
sys.path.insert(0, str(Path.cwd()))
import src
if Path(src.__file__).resolve() != Path.cwd() / "src" / "__init__.py":
    raise RuntimeError("wrong benchmark source tree")
runpy.run_module("src.benchmark", run_name="__main__")
"""


def measure(root: Path, output: Path) -> Report:
    env = {k: os.environ[k] for k in ("PATH", "TMPDIR", "SYSTEMROOT") if k in os.environ}
    env["PYTHON_DOTENV_DISABLED"] = "1"
    result = subprocess.run(
        [
            sys.executable,
            "-IB",
            "-c",
            _CHILD,
            "--requests",
            "100",
            "--concurrency",
            *map(str, WORKERS),
            "--burst",
            "64",
            "--json",
        ],
        cwd=root,
        env=env,
        timeout=180,
        stdout=subprocess.PIPE,
        check=True,
    )
    output.write_bytes(result.stdout)
    report: Report = json.loads(result.stdout)
    return report


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def validate(report: Report, environment: Report) -> None:
    """A failed stress check, mismatched workload or bad timing invalidates the run."""
    _require(
        report["schema_version"] == 1
        and isinstance(environment, dict)
        and report["environment"] == environment
        and all(environment.get(key) for key in ("python", "sqlite", "os", "machine"))
        and environment["provider"] == "simulated"
        and environment["transport"] == "in-process ASGI"
        and report["requests_per_workload"] == 100
        and report["warmup_per_workload"] == 1,
        "incompatible benchmark or environment",
    )
    stress = report["stress"]
    _require(
        stress["chain_ok"] is True and stress["burst_size"] == 64 and stress["audit_events"] == 131,
        "invalid stress result",
    )
    for scenario, reads in (("normal", 0), ("lost_reply", 2)):
        race = stress[scenario]
        _require(
            race["provider_posts"] == 1
            and race["provider_gets"] == reads
            and race["payment_status"] == "captured",
            "invalid provider or payment outcome",
        )
    profiles = report["profiles"]
    _require(tuple(p["concurrency"] for p in profiles) == WORKERS, "unexpected worker counts")
    for profile in profiles:
        _require(
            profile["chain_ok"] is True
            and profile["provider_posts"] == 101
            and profile["audit_events"] == 303
            and set(profile["metrics"]) == set(OPERATIONS),
            "invalid workload",
        )
        for metric in profile["metrics"].values():
            elapsed = metric["elapsed_ns"]
            samples = metric["samples_ns"]
            _require(
                metric["peak_in_flight"] == profile["concurrency"]
                and isinstance(elapsed, int)
                and not isinstance(elapsed, bool)
                and elapsed > 0
                and len(samples) == 100
                and all(
                    isinstance(t, int) and not isinstance(t, bool) and 0 < t <= elapsed
                    for t in samples
                ),
                "incomplete timings",
            )
            ordered = sorted(samples)
            _require(
                metric["rps"] == round(100 * 1e9 / elapsed, 3)
                and all(metric[f"p{p}_ms"] == round(ordered[p - 1] / 1e6, 3) for p in (50, 95, 99)),
                "reported metrics differ from raw samples",
            )


def compare(pairs: list[tuple[Report, Report]]) -> int:
    _require(len(pairs) == PAIRS, f"expected {PAIRS} complete pairs")
    for pair in pairs:
        for report in pair:
            validate(report, pairs[0][0]["environment"])

    print("## Offline performance comparison\n")
    print("Medians (base → candidate). Each count shows how many pairs crossed that threshold.\n")
    print("| Workers | Workload | p95 ms | p95 increases | Requests/s | Rate drops | Result |")
    print("| ---: | --- | ---: | ---: | ---: | ---: | --- |")
    failed = False
    for index, workers in enumerate(WORKERS):
        for operation in OPERATIONS:
            rows = [
                (
                    a["profiles"][index]["metrics"][operation],
                    b["profiles"][index]["metrics"][operation],
                )
                for a, b in pairs
            ]
            latency = sum(_slower_tail(a, b) for a, b in rows)
            # Fixed sample count. A 20% rate drop means at least 25% more time.
            rate = sum(b["elapsed_ns"] * 4 >= a["elapsed_ns"] * 5 for a, b in rows)
            slow = max(latency, rate) >= REQUIRED
            failed |= slow
            print(
                f"| {workers} | {operation} | {_medians(rows, 'p95_ms')} | {latency}/{PAIRS} "
                f"| {_medians(rows, 'rps')} | {rate}/{PAIRS} | {'FAIL' if slow else 'OK'} |"
            )
    print(
        f"\n{'FAIL' if failed else 'PASS'} across {PAIRS} pairs. "
        f"Fail at {REQUIRED}/{PAIRS} for either p95 up ≥30% and ≥50 ms, or rate down ≥20%."
    )
    return int(failed)


def _slower_tail(base: Report, candidate: Report) -> bool:
    # Use unrounded samples for decisions at the threshold.
    before: int = sorted(base["samples_ns"])[94]
    after: int = sorted(candidate["samples_ns"])[94]
    return after - before >= 50_000_000 and after * 10 >= before * 13


def _medians(rows: list[tuple[Report, Report]], key: str) -> str:
    return " → ".join(f"{median(row[i][key] for row in rows):.2f}" for i in (0, 1))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    roots = {"base": args.base.resolve(), "candidate": Path.cwd()}
    if roots["base"] == roots["candidate"]:
        parser.error("base must be a separate source tree")
    try:
        args.output.mkdir(parents=True, exist_ok=False)
        pairs = []
        for number in range(1, PAIRS + 1):
            order = ("base", "candidate") if number % 2 else ("candidate", "base")
            results = {}
            for name in order:
                print(f"Measuring {name} in pair {number}/{PAIRS}", file=sys.stderr, flush=True)
                results[name] = measure(roots[name], args.output / f"{name}-{number}.json")
            pairs.append((results["base"], results["candidate"]))
        return compare(pairs)
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError) as exc:
        print(f"ERROR — Performance comparison incomplete ({type(exc).__name__}).")
        print(exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
