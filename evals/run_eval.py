"""Evaluation harness with a pass/fail gate.

Retrieval eval (default): deterministic, no LLM, free. Answers "does the right
documentation come back for this ticket?" with hit rate and MRR.
    python -m evals.run_eval

End-to-end eval (--llm): runs the full pipeline with the configured model and
checks structure and grounding: valid JSON schema, citations point at retrieved
chunks, docs_gap detected on out-of-scope tickets, category matches.
    python -m evals.run_eval --llm --prompt v1

Every run appends a row to evals/history.csv (trend over time) and exits with
code 1 if a metric is below evals/thresholds.yaml. That exit code is the CI gate.
"""

import argparse
import csv
import json
import sys
from datetime import datetime
from pathlib import Path

import yaml

from app import config
from app.llm import LLMError
from app.pipeline import TriageError, TriagePipeline
from app.prompts import load_prompt
from app.retrieval import build_retriever, load_chunks
from app.schemas import Ticket

EVALS = Path(__file__).parent
GOLDEN = EVALS / "golden.jsonl"
THRESHOLDS = EVALS / "thresholds.yaml"
HISTORY = EVALS / "history.csv"


HISTORY_COLUMNS = ["timestamp", "kind", "label", "cases", "hit_rate_at_k", "mrr",
                   "schema_valid_rate", "citation_valid_rate", "docs_gap_accuracy", "category_accuracy"]


def load_golden(path: Path = GOLDEN) -> list[dict]:
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]


def is_hit(case: dict, chunk) -> bool:
    """A retrieved chunk is right if its id or its source file is listed as expected.

    expected_sources (file paths) survives re-ingestion; chunk ids do not.
    """
    return chunk.chunk_id in case.get("expected_chunks", []) or chunk.source in case.get("expected_sources", [])


def retrieval_eval(retriever, k: int, golden: list[dict]) -> dict:
    """hit_rate@k and MRR over tickets that have a known answer chunk."""
    hits, rr, n = 0, 0.0, 0
    for case in golden:
        if not (case.get("expected_chunks") or case.get("expected_sources")):
            continue  # docs-gap cases have no right page to find
        n += 1
        results = retriever.search(f"{case['subject']}\n{case['body']}", k=k)
        first = next((i for i, (c, _) in enumerate(results) if is_hit(case, c)), None)
        if first is not None:
            hits += 1
            rr += 1.0 / (first + 1)
    return {"hit_rate_at_k": hits / n, "mrr": rr / n, "cases": n}


def end_to_end_eval(pipeline: TriagePipeline, cases: list[dict]) -> dict:
    valid = cites_ok = cites_total = gap_ok = cat_ok = 0
    failures = []
    for i, case in enumerate(cases, 1):
        print(f"  [{i}/{len(cases)}] {case['id']} {case['subject'][:50]}", flush=True)
        try:
            resp = pipeline.run(Ticket(subject=case["subject"], body=case["body"], ticket_id=case["id"]))
        except (TriageError, LLMError) as exc:
            failures.append((case["id"], str(exc)))
            continue
        valid += 1
        cites_total += len(resp.analysis.citations) + len(resp.meta.dropped_citations)
        cites_ok += len(resp.analysis.citations)
        gap_ok += resp.analysis.docs_gap == case["docs_gap"]
        cat_ok += resp.analysis.category.value == case["category"]
    n = len(cases)
    return {
        "schema_valid_rate": valid / n,
        "citation_valid_rate": (cites_ok / cites_total) if cites_total else 1.0,
        "docs_gap_accuracy": gap_ok / n,
        "category_accuracy": cat_ok / n,
        "cases": n,
        "failures": failures,
    }


def check_gate(scores: dict, section: str, thresholds: Path = THRESHOLDS) -> list[str]:
    limits = yaml.safe_load(thresholds.read_text(encoding="utf-8"))[section]
    return [
        f"{name}: {scores[name]:.2f} < {minimum:.2f}"
        for name, minimum in limits.items()
        if scores[name] < minimum
    ]


def append_history(kind: str, label: str, scores: dict) -> None:
    row = {"timestamp": datetime.now().isoformat(timespec="seconds"), "kind": kind, "label": label}
    row.update({k: round(v, 3) for k, v in scores.items() if isinstance(v, float)})
    row["cases"] = scores.get("cases")
    new = not HISTORY.exists()
    with open(HISTORY, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=HISTORY_COLUMNS, extrasaction="ignore")
        if new or f.tell() == 0:
            writer.writeheader()
        writer.writerow(row)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--llm", action="store_true", help="also run the end-to-end eval (needs a model)")
    ap.add_argument("--prompt", default=config.PROMPT_VERSION)
    ap.add_argument("--golden", type=Path, default=GOLDEN, help="golden set (jsonl)")
    ap.add_argument("--thresholds", type=Path, default=THRESHOLDS, help="thresholds yaml")
    ap.add_argument("--limit", type=int, default=None, help="only the first N cases of the end-to-end eval")
    ap.add_argument("--no-history", action="store_true")
    args = ap.parse_args()

    retriever = build_retriever(load_chunks(config.KB_PATH), config.RETRIEVER, config.EMBEDDING_MODEL)
    golden = load_golden(args.golden)
    label = f"{config.RETRIEVER}|k={config.TOP_K}|{args.golden.stem}"
    failed: list[str] = []

    scores = retrieval_eval(retriever, config.TOP_K, golden)
    print(f"Retrieval ({label}, {scores['cases']} cases): "
          f"hit_rate@{config.TOP_K}={scores['hit_rate_at_k']:.2f}  MRR={scores['mrr']:.2f}")
    failed += check_gate(scores, "retrieval", args.thresholds)
    if not args.no_history:
        append_history("retrieval", label, scores)

    if args.llm:
        from app.llm import LiteLLMClient

        pipeline = TriagePipeline(
            retriever,
            LiteLLMClient(config.LLM_MODEL, config.LLM_TEMPERATURE),
            load_prompt(version=args.prompt),
            top_k=config.TOP_K,
        )
        e2e = end_to_end_eval(pipeline, golden[: args.limit])
        print(f"End-to-end ({config.LLM_MODEL}, prompt {args.prompt}): "
              + "  ".join(f"{k}={v:.2f}" for k, v in e2e.items() if isinstance(v, float)))
        for case_id, err in e2e["failures"]:
            print(f"  FAILED {case_id}: {err}")
        failed += check_gate(e2e, "end_to_end", args.thresholds)
        if not args.no_history:
            append_history("end_to_end", f"{config.LLM_MODEL}|{args.prompt}", e2e)

    if failed:
        print("\nEVAL GATE FAILED:\n  " + "\n  ".join(failed))
        return 1
    print("\nEval gate passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())