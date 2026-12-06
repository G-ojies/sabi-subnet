"""Audit a validator from its log: re-score every answer, then check every weight it set.

    python -m sabi.rescore logs/validator-A.jsonl
    python -m sabi.rescore logs/validator-A.jsonl --compare logs/validator-B.jsonl

Scoring is deterministic (except the optional answer judge, off by default), so anyone with
the pinned corpus can recompute each logged score from the hidden target and the miner's raw
answer. The audit then replays the validator's moving averages from those recomputed scores
and checks that every set of weights it logged is exactly what the averages imply.

That catches the two ways a validator can cheat without lying about a single score:

* favouritism: querying honestly but setting weights that boost a chosen miner;
* weight copying: setting weights (for example copied from another validator) that its own
  queries do not support, or setting weights with no queries behind them at all.

With proofs in the log (``sabi.proof``), it also checks that each hidden section matches the
commitment sent before the miners answered, and that each answer carries the miner's hotkey
signature over that exact query. An answer without a valid signature counts as 0, the rule the
validator itself applies, so fabricated answers can't move the averages. Rows from older logs
without proofs are re-scored but reported as unproven.

``--compare`` puts two validators' recomputed per-miner averages side by side and reports
their rank agreement (Spearman). Honest validators asking different random questions of the
same miners should agree closely.

Each log file is one validator run; the moving averages start from zero at the top of it.
Exit code 1 if any score or weight fails the audit.
"""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from dataclasses import dataclass, field

from .corpus import Corpus, CorpusSet
from .proof import commitment, verify_answer
from .protocol import Answer, Citation
from .scoring import score

TIMEOUT_S = 12.0
ALPHA = 0.1
TOL = 1e-6


def to_weights(ema: dict[int, float]) -> tuple[list[int], list[float]]:
    """Normalised averages, with the lowest-ranked quarter of miners set to zero.
    (The validator imports this, so both sides use the same rule.)"""
    if not ema:
        return [], []
    ranked = sorted(ema, key=lambda u: ema[u])
    kept = dict(ema)
    for u in ranked[: len(ranked) // 4]:
        kept[u] = 0.0
    total = sum(kept.values())
    if total <= 0:
        return [], []
    uids = sorted(kept)
    return uids, [kept[u] / total for u in uids]


@dataclass
class Audit:
    answers: int = 0
    score_mismatches: list[str] = field(default_factory=list)
    weight_sets: int = 0
    weight_mismatches: list[str] = field(default_factory=list)
    proof_failures: list[str] = field(default_factory=list)
    proven: int = 0
    unproven: int = 0
    means: dict[int, float] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.score_mismatches and not self.weight_mismatches and not self.proof_failures


def audit(rows: list[dict], corpus: Corpus | CorpusSet) -> Audit:
    """``corpus`` may be a CorpusSet: each row is then re-scored against the version its query named."""
    corpora = corpus if isinstance(corpus, CorpusSet) else None
    default = corpora.latest if corpora else corpus
    out = Audit()
    ema: dict[int, float] = {}
    per_uid: dict[int, list[float]] = defaultdict(list)
    for row in rows:
        if row.get("kind") == "weights":
            out.weight_sets += 1
            want_uids, want = to_weights(ema)
            got = dict(zip(row["uids"], row["weights"]))
            expected = dict(zip(want_uids, want))
            if not expected:
                out.weight_mismatches.append(f"step {row['step']}: set weights with no scored queries behind them")
                continue
            for uid in sorted(set(got) | set(expected)):
                g, e = got.get(uid, 0.0), expected.get(uid, 0.0)
                if abs(g - e) > TOL:
                    out.weight_mismatches.append(f"step {row['step']} uid {uid}: set {g:.4f}, its own scores imply {e:.4f}")
            continue
        out.answers += 1
        a = row["answer"]
        ans = Answer([Citation(**c) for c in a["citations"]], a.get("answer", ""), a.get("signature", "")) if a else None
        where = f"step {row['step']} uid {row['uid']}"
        corpus = default
        named = json.loads(row["query"]).get("corpus_sha256", "") if "query" in row else ""
        if named:
            corpus = corpora.get(named) if corpora else (default if named == default.sha256 else None)
            if corpus is None:
                out.proof_failures.append(f"{where}: query names corpus {named[:12]}, which is not in the manifest")
                corpus = default
        total = score(corpus, row["target"], ans, row["latency_s"], TIMEOUT_S).total
        if "query" in row:
            query = row["query"].encode()
            sent = json.loads(query).get("target_commitment", "")
            if sent != commitment(row["target"], row.get("salt", "")):
                out.proof_failures.append(f"{where}: hidden section {row['target']} does not match the commitment sent to miners")
            if ans is not None:
                if verify_answer(row.get("hotkey", ""), query, ans):
                    out.proven += 1
                else:
                    total = 0.0  # unsigned or forged answers earn nothing, as in the validator
            if row.get("signed") and not verify_answer(row.get("hotkey", ""), query, ans):
                out.proof_failures.append(f"{where}: logged as signed, but the signature does not verify")
        else:
            out.unproven += 1
        if abs(total - row["score"]["total"]) > TOL:
            out.score_mismatches.append(f"{where}: logged {row['score']['total']}, recomputed {total}")
        ema[row["uid"]] = (1 - ALPHA) * ema.get(row["uid"], 0.0) + ALPHA * total
        per_uid[row["uid"]].append(total)
    out.means = {u: sum(v) / len(v) for u, v in per_uid.items()}
    return out


def spearman(a: dict[int, float], b: dict[int, float]) -> float:
    """Rank correlation over the miners both validators scored (average ranks for ties)."""
    common = sorted(set(a) & set(b))
    if len(common) < 2:
        return float("nan")

    def ranks(vals: list[float]) -> list[float]:
        order = sorted(range(len(vals)), key=lambda i: vals[i])
        r = [0.0] * len(vals)
        i = 0
        while i < len(order):
            j = i
            while j + 1 < len(order) and vals[order[j + 1]] == vals[order[i]]:
                j += 1
            for k in range(i, j + 1):
                r[order[k]] = (i + j) / 2
            i = j + 1
        return r

    ra, rb = ranks([a[u] for u in common]), ranks([b[u] for u in common])
    ma, mb = sum(ra) / len(ra), sum(rb) / len(rb)
    cov = sum((x - ma) * (y - mb) for x, y in zip(ra, rb))
    va = sum((x - ma) ** 2 for x in ra) ** 0.5
    vb = sum((y - mb) ** 2 for y in rb) ** 0.5
    return cov / (va * vb) if va and vb else float("nan")


def load(path: str) -> list[dict]:
    with open(path) as f:
        return [json.loads(line) for line in f if line.strip()]


def report(name: str, a: Audit) -> None:
    for m in a.score_mismatches[:20]:
        print(f"  SCORE MISMATCH {m}")
    for m in a.weight_mismatches[:20]:
        print(f"  WEIGHT MISMATCH {m}")
    for m in a.proof_failures[:20]:
        print(f"  PROOF FAILURE {m}")
    verdict = "PASS" if a.ok else "FAIL"
    print(f"{name}: {verdict}. {a.answers} answers re-scored ({len(a.score_mismatches)} mismatches), "
          f"{a.weight_sets} weight sets checked ({len(a.weight_mismatches)} mismatches), "
          f"{a.proven} answers with valid miner signatures, {len(a.proof_failures)} proof failures"
          + (f", {a.unproven} older rows without proofs" if a.unproven else ""))
    for uid in sorted(a.means):
        print(f"  uid {uid}: mean {a.means[uid]:.3f}")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("logs", nargs="+", help="validator log files, one run each")
    p.add_argument("--compare", help="a second validator's log, to measure agreement with the first")
    args = p.parse_args()
    corpus = CorpusSet.load()
    failed = False
    first = None
    for path in args.logs:
        a = audit(load(path), corpus)
        report(path, a)
        failed |= not a.ok
        first = first or a
    if args.compare:
        b = audit(load(args.compare), corpus)
        report(args.compare, b)
        failed |= not b.ok
        print(f"agreement (Spearman rank correlation of per-miner means): {spearman(first.means, b.means):.3f}")
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    main()
