"""Offline eval runner for the NL-to-AST pipeline (`python scripts/run_nl_eval.py [--limit N] [--threshold 0.98]`)."""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Optional

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from core.ast_render import render_strategy  # noqa: E402
from core.backtester import Backtester  # noqa: E402
from core.capability_registry import _synthetic_ohlcv, get_registry  # noqa: E402
from core.nl_pipeline import generate_strategy, is_configured  # noqa: E402

EVAL_DIR = _ROOT / "evals" / "nl_ast"
EQUIVALENCE_SERIES = 20  # per the plan: >= 20 synthetic series


def trade_signature(rule_ast: dict, settings: Optional[dict], seed: int) -> list:
    config = {"rulesets": rule_ast["rulesets"], "settings": dict(settings or {})}
    return Backtester(config, _synthetic_ohlcv(180, seed=seed)).run(
        executor="vectorized").trade_log


def execution_equivalent(ast_a: dict, set_a: dict, ast_b: dict, set_b: dict) -> bool:
    return all(
        trade_signature(ast_a, set_a, seed) == trade_signature(ast_b, set_b, seed)
        for seed in range(EQUIVALENCE_SERIES)
    )


def evaluate_pair(pair: dict) -> dict:
    text = pair["text"]
    outcome = generate_strategy(text)
    result = {
        "id": pair["id"],
        "status": outcome.status,
        "ast_exact_match": False,
        "execution_equivalent": False,
        "round_trip_equivalent": None,
        "assumptions": outcome.assumptions,
    }
    if outcome.status == "proposed":
        result["ast_exact_match"] = (
            outcome.rule_ast == pair["rule_ast"]
            and (outcome.settings or {}) == (pair.get("settings") or {}))
        result["execution_equivalent"] = execution_equivalent(
            outcome.rule_ast, outcome.settings,
            pair["rule_ast"], pair.get("settings"))

        # AST -> NL -> AST round-trip: render the GOLDEN ast to prose and
        # re-compile it; the pipeline should land on an equivalent strategy.
        rendered = render_strategy(pair["rule_ast"], pair.get("settings"))
        retry = generate_strategy(rendered)
        if retry.status == "proposed":
            result["round_trip_equivalent"] = execution_equivalent(
                retry.rule_ast, retry.settings,
                pair["rule_ast"], pair.get("settings"))
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=None,
                        help="evaluate only the first N pairs")
    parser.add_argument("--threshold", type=float, default=0.98,
                        help="minimum execution-equivalence rate to pass")
    args = parser.parse_args()

    if not is_configured():
        print("DEEPSEEK_BACKTEST_API_KEY is not set — the eval makes real model calls.",
              file=sys.stderr)
        return 2

    golden = json.loads((EVAL_DIR / "golden.json").read_text(encoding="utf-8"))
    pairs = golden["pairs"][:args.limit] if args.limit else golden["pairs"]

    results = []
    started = time.time()
    for i, pair in enumerate(pairs, 1):
        result = evaluate_pair(pair)
        results.append(result)
        mark = ("EQUIV" if result["execution_equivalent"]
                else ("propose-only" if result["status"] == "proposed" else result["status"]))
        print(f"[{i:>2}/{len(pairs)}] {pair['id']:<28} {result['status']:<9} "
              f"exact={result['ast_exact_match']!s:<5} equiv={mark} "
              f"rt={result['round_trip_equivalent']}", flush=True)

    proposed = sum(1 for r in results if r["status"] == "proposed")
    equivalent = sum(1 for r in results if r["execution_equivalent"])
    exact = sum(1 for r in results if r["ast_exact_match"])
    rt = [r["round_trip_equivalent"] for r in results
          if r["round_trip_equivalent"] is not None]
    n = len(results)
    report = {
        "evalset_version": golden["evalset_version"],
        "equivalence_series": EQUIVALENCE_SERIES,
        "elapsed_sec": round(time.time() - started, 1),
        "kpis": {
            "proposed_rate": round(proposed / n, 4),
            "ast_exact_match_rate": round(exact / n, 4),
            "execution_equivalence_rate": round(equivalent / n, 4),
            "round_trip_equivalence_rate": round(sum(rt) / len(rt), 4) if rt else None,
        },
        "registry_version": get_registry()["version"],
        "results": results,
    }

    out_dir = EVAL_DIR / "reports"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"report-{int(time.time())}.json"
    out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

    print(f"\nKPIs: {json.dumps(report['kpis'])}")
    print(f"report: {out_path}")
    rate = report["kpis"]["execution_equivalence_rate"]
    if rate < args.threshold:
        print(f"FAIL: execution equivalence {rate:.2%} < threshold {args.threshold:.2%}",
              file=sys.stderr)
        return 1
    print(f"PASS: execution equivalence {rate:.2%} >= {args.threshold:.2%}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
