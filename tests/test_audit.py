"""Validator audit: honest validators pass and agree; cheating validators are caught from their logs.

Validator runs are simulated offline: the same miners (as engines) answer each validator's own
random questions, rows are written exactly as sabi.validator writes them, and weights are set
every few steps.
"""

import random
from dataclasses import asdict

from sabi.corpus import Corpus
from sabi.miner import Engine
from sabi.protocol import Answer, Query
from sabi.questions import TemplateGenerator
from sabi.rescore import ALPHA, audit, spearman, to_weights
from sabi.scoring import score

C = Corpus.load()
MINERS = {1: "honest", 2: "weak", 3: "random", 4: "noquote", 5: "popular"}
ENGINES = {uid: Engine(C, mode, seed=uid) for uid, mode in MINERS.items()}


def run(seed: int, steps: int = 60, every: int = 10, tamper=None) -> list[dict]:
    gen = TemplateGenerator(C, random.Random(seed))
    ema: dict[int, float] = {}
    rows = []
    for step in range(1, steps + 1):
        task = gen.next()
        for uid, eng in ENGINES.items():
            ans = Answer.from_bytes(eng.respond(Query(task.question)).to_bytes())
            s = score(C, task.target.id, ans, 0.2, 12)
            ema[uid] = (1 - ALPHA) * ema.get(uid, 0.0) + ALPHA * s.total
            rows.append({"step": step, "uid": uid, "target": task.target.id, "question": task.question,
                         "answer": asdict(ans), "latency_s": 0.2, "score": asdict(s)})
        if step % every == 0:
            uids, weights = to_weights(ema)
            rows.append({"kind": "weights", "step": step, "uids": uids, "weights": weights, "ok": True})
    return tamper(rows) if tamper else rows


HONEST_A = run(seed=1)
HONEST_B = run(seed=2)


def test_honest_validators_pass_and_agree():
    a, b = audit(HONEST_A, C), audit(HONEST_B, C)
    assert a.ok and b.ok and a.weight_sets == 6
    assert a.means[1] > a.means[2] > a.means[3]
    assert spearman(a.means, b.means) > 0.8


def test_favouritism_is_caught():
    """Honest scores, but the weak miner (a friend) gets a bigger share of the weights."""
    def boost(rows):
        out = []
        for r in rows:
            if r.get("kind") == "weights":
                w = dict(zip(r["uids"], r["weights"]))
                w[2] += 0.2
                total = sum(w.values())
                r = {**r, "uids": sorted(w), "weights": [w[u] / total for u in sorted(w)]}
            out.append(r)
        return out

    a = audit(run(seed=1, tamper=boost), C)
    assert not a.score_mismatches and len(a.weight_mismatches) > 0


def test_weight_copier_with_no_queries_is_caught():
    copied = [r for r in HONEST_A if r.get("kind") == "weights"]
    a = audit(copied, C)
    assert not a.ok and all("no scored queries" in m for m in a.weight_mismatches)


def test_weight_copier_with_a_few_token_queries_is_caught():
    """Queries a little to look active, but sets another validator's weights."""
    own = run(seed=3, steps=3, every=1000)
    copied = [r for r in HONEST_A if r.get("kind") == "weights"]
    a = audit(own + copied, C)
    assert not a.score_mismatches and len(a.weight_mismatches) > 0


def test_inflated_score_is_caught():
    def inflate(rows):
        r = next(r for r in rows if r.get("uid") == 3 and r["score"]["total"] == 0)
        r["score"] = {**r["score"], "total": 0.9}
        return rows

    a = audit(run(seed=1, tamper=inflate), C)
    assert len(a.score_mismatches) == 1
