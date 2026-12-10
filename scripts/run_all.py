"""Run every scenario once, one after the other, then score them.

    python scripts/run_all.py --prefix w10           # runs/w10-<scenario>, then the report
    python scripts/run_all.py --prefix w10 --only spoof_pt201 normal

Same settings as the Week 9 baseline: seed 1, speed 20, 900 s.
"""

import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCENARIOS = ["normal", "spoof_pt201", "vendor_remote_access", "instrument_air_loss",
             "satellite_link_loss", "it_ransomware", "dcs_separation_offline"]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--prefix", required=True, help="run set name, e.g. w10 or w10-fix1")
    parser.add_argument("--only", nargs="+", choices=SCENARIOS, help="a subset of scenarios")
    parser.add_argument("--seed", default="1")
    parser.add_argument("--speed", default="20")
    parser.add_argument("--duration", default="900")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    args = parser.parse_args()

    run_dirs = []
    for scenario in args.only or SCENARIOS:
        run_id = f"{args.prefix}-{scenario}"
        print(f"=== {run_id}", flush=True)
        subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "run.py"), "--scenario", scenario,
             "--seed", args.seed, "--speed", args.speed, "--duration", args.duration,
             "--run-id", run_id],
            cwd=ROOT, check=True,
        )
        run_dirs.append(str(ROOT / "runs" / run_id))

    score = [sys.executable, "-m", "validation.validate", *run_dirs]
    if args.out:
        score += ["--out", str(args.out)]
    subprocess.run(score, cwd=ROOT, check=True)


if __name__ == "__main__":
    main()
