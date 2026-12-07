"""Time `analyze` on a chain of views, one fresh process per depth (issue 79).

Each view joins the one below it to the base table:
`SELECT a.id, a.v FROM t{i-1} AS a LEFT JOIN t0 AS b ON b.id = a.v`, and the
last asserts `UNIQUE(id)`, which must prove. Prints elapsed seconds and peak
RSS for each depth, so a regression in time or memory shows:

    .venv/bin/python scripts/benchmark_view_chain_analysis.py 50 100 200
"""

import argparse
import json
import resource
import subprocess
import sys
import time


def chain_sql(depth: int) -> str:
    lines = ["CREATE TABLE t0 (id INTEGER PRIMARY KEY, v INTEGER);"]
    for i in range(1, depth + 1):
        marker = " /**ASSERT UNIQUE(id)**/" if i == depth else ""
        lines.append(
            f"CREATE VIEW t{i} AS SELECT a.id, a.v FROM t{i - 1} AS a "
            f"LEFT JOIN t0 AS b ON b.id = a.v{marker};"
        )
    return "\n".join(lines)


def measure(depth: int) -> dict:
    """Run in the child: analyze one chain and report time, memory and the outcome."""
    from sqlassert import analyze

    sql = chain_sql(depth)
    start = time.perf_counter()
    report = analyze(sql, dialect="duckdb")
    elapsed = time.perf_counter() - start
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    peak_mib = peak / 2**20 if sys.platform == "darwin" else peak / 2**10
    return {"depth": depth, "seconds": round(elapsed, 2), "peak_mib": round(peak_mib), "proved": report.proved}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("depths", nargs="*", type=int, default=[50, 100, 200])
    parser.add_argument("--child", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.child is not None:
        print(json.dumps(measure(args.child)))
        return
    print(f"{'views':>6} {'seconds':>8} {'peak MiB':>9}  proved")
    for depth in args.depths:
        run = subprocess.run(
            [sys.executable, __file__, "--child", str(depth)], capture_output=True, text=True
        )
        if run.returncode:
            error = run.stderr.strip().splitlines()[-1] if run.stderr.strip() else "no output"
            print(f"{depth:>6} failed: {error}")
            continue
        row = json.loads(run.stdout)
        print(f"{depth:>6} {row['seconds']:>8} {row['peak_mib']:>9}  {row['proved']}")


if __name__ == "__main__":
    main()
