"""Run the matched-incident benchmark with a local JSON participant."""

import argparse
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if __package__ in (None, ""):
    sys.path.insert(0, str(ROOT))
from secondpass.matched import InvalidDecision, run

PACKS = [
    ROOT / p
    for p in (
        "benchmarks/matched/refunds.py",
        "benchmarks/matched/booking.py",
        "examples/inventory-eval/pack.py",
    )
]


def load_pack(path):
    name = f"matched_pack_{len(sys.modules)}"
    spec = importlib.util.spec_from_file_location(name, path.resolve())
    if spec is None or spec.loader is None:
        raise ValueError(f"Cannot load pack {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--pack",
        type=Path,
        action="append",
        help="Trusted local pack module (repeatable)",
    )
    parser.add_argument(
        "--participant", type=Path, help="Trusted stateless Python JSON participant"
    )
    parser.add_argument(
        "--policy",
        choices=("reference", "secondpass", "no-change", "always-patch"),
        default=None,
    )
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--arm", choices=("complaint", "trace", "both"), default="both")
    parser.add_argument(
        "--final-seed",
        type=int,
        help="Optional operator-selected seed for fresh final replays",
    )
    parser.add_argument(
        "--require-trace-families", type=int, help="Exit 1 if fewer trace families pass"
    )
    args = parser.parse_args()
    if args.require_trace_families is not None and (
        args.arm == "complaint" or args.require_trace_families < 0
    ):
        parser.error(
            "--require-trace-families requires the trace arm and a nonnegative count"
        )
    if args.participant and args.policy:
        parser.error("Select either --participant or --policy")
    participant = args.participant or ROOT / "scripts/matched_participant.py"
    if not participant.is_file():
        parser.error("Participant file is missing")
    command = [sys.executable, str(participant.resolve())]
    if not args.participant:
        command += ["--policy", args.policy or "secondpass"]

    def decide(request):
        try:
            result = subprocess.run(
                command,
                input=json.dumps(request),
                text=True,
                capture_output=True,
                timeout=15,
                check=True,
            )
            return json.loads(result.stdout)
        except subprocess.TimeoutExpired as exc:
            raise InvalidDecision("Participant timeout") from exc
        except (
            subprocess.CalledProcessError,
            UnicodeError,
            json.JSONDecodeError,
        ) as exc:
            raise InvalidDecision(
                "Participant failed or returned invalid JSON"
            ) from exc

    arms = ("complaint", "trace") if args.arm == "both" else (args.arm,)
    report = run(
        [load_pack(path) for path in args.pack or PACKS],
        decide,
        seed=args.seed,
        arms=arms,
        final_seed=args.final_seed,
    )
    report["participant"] = (
        participant.name if args.participant else (args.policy or "secondpass")
    )
    print(json.dumps(report, indent=2, allow_nan=False))
    if args.require_trace_families is not None:
        return int(
            report["arms"]["trace"]["families_passed"] < args.require_trace_families
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
