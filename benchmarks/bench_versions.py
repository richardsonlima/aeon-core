"""Cost of one gate decision in earlier releases and in this checkout, side by side.

The source of each release is taken from its git tag, so nothing is installed. Every
version runs the same loop (one axiom that always passes, enforce mode, no monitor) in a
process of its own, with no audit log and with one that stores nothing, and the versions
take turns in every round. Read the ratios: they hold on a slow or busy machine, where
the absolute times do not.
"""

from __future__ import annotations

import argparse
import io
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from statistics import median

from _common import write

ROOT = Path(__file__).resolve().parents[1]
CHECKOUT = "checkout"

LOOP = """
import sys, time
sys.path.insert(0, sys.argv[1])
from aeon.axioms import Action, AxiomSpec, Gate, Level
class Null:
    def emit(self, kind, data): pass
audit = Null() if sys.argv[2] == "null" else None
gate = Gate([AxiomSpec("pass", lambda a: True, Level.BLOCK)], mode="enforce", audit=audit)
action, clock, n, xs = Action("noop", {}), time.perf_counter_ns, int(sys.argv[3]), []
for _ in range(n // 10):
    gate.decide(action)
for _ in range(n):
    t0 = clock()
    gate.decide(action)
    xs.append(clock() - t0)
print(sorted(xs)[n // 2] / 1e3)
"""


def source(tag: str, into: Path) -> Path:
    """Unpack ``src`` of ``tag`` under ``into`` and return its path."""
    tar = subprocess.run(
        ["git", "archive", tag, "src"], cwd=ROOT, check=True, capture_output=True
    ).stdout
    target = into / tag
    target.mkdir()
    with tarfile.open(fileobj=io.BytesIO(tar)) as archive:
        archive.extractall(target)  # our own tree, from our own repository
    return target / "src"


def p50(src: Path, audit: str, samples: int) -> float:
    argv = [sys.executable, "-c", LOOP, str(src), audit, str(samples)]
    return float(subprocess.run(argv, check=True, capture_output=True, text=True).stdout)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--tags", nargs="+", default=["v0.7.2", "v0.8.0"], help="first is the base")
    ap.add_argument("--rounds", type=int, default=5)
    ap.add_argument("--samples", type=int, default=15_000)
    a = ap.parse_args()
    times: dict[tuple[str, str], list[float]] = {}
    with tempfile.TemporaryDirectory() as tmp:
        trees = {tag: source(tag, Path(tmp)) for tag in a.tags}
        trees[CHECKOUT] = ROOT / "src"
        for _ in range(a.rounds):
            for audit in ("none", "null"):
                for name, src in trees.items():
                    times.setdefault((name, audit), []).append(p50(src, audit, a.samples))
    rows = []
    for (name, audit), xs in times.items():
        ratio = median(xs) / median(times[a.tags[0], audit])
        rows.append(
            {"version": name, "audit": audit, "p50_us": xs, "median_us": median(xs), "ratio": ratio}
        )
        print(f"{name:<9} audit={audit:<5} p50={median(xs):6.1f}us  x{ratio:.2f} of {a.tags[0]}")
    path = write(
        "gate_versions",
        {
            "description": "p50 of one Gate.decide per version, side by side; read the ratios.",
            "parameters": {"base": a.tags[0], "rounds": a.rounds, "samples": a.samples},
            "rows": rows,
        },
    )
    print(f"wrote {path}")


if __name__ == "__main__":
    main()
