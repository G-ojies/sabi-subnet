"""How hard are the validator's questions? A held-out benchmark for the question generator.

    GROQ_API_KEY=... python scripts/question_bench.py --n 80            # generate + evaluate
    python scripts/question_bench.py --load logs/question-bench-X.json  # re-evaluate a saved set

For each hidden section it keeps three questions: the offline template question, and an LLM
question in English or Nigerian Pidgin. It then scores the reference miners on each kind.
If the LLM questions are much harder for BM25 than the templates, there is room for better
miners (semantic retrieval, Pidgin query rewriting) to earn more, which is the point.

The question set is written to logs/ (git-ignored): it is a held-out set and must not be
published, or miners could memorise it.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sabi.corpus import Corpus  # noqa: E402
from sabi.miner import Engine  # noqa: E402
from sabi.protocol import Answer, Query  # noqa: E402
from sabi.questions import LLMGenerator  # noqa: E402
from sabi.scoring import score  # noqa: E402


def generate(corpus: Corpus, n: int, seed: int, pause: float) -> list[dict]:
    gen = LLMGenerator.from_env(corpus, random.Random(seed))
    if not isinstance(gen, LLMGenerator):
        raise SystemExit("set GROQ_API_KEY (or SABI_LLM_API_KEY) to generate LLM questions")
    rows = []
    for i in range(n):
        t = gen.next()
        if t.generator == "llm":
            rows.append({"target": t.target.id, "style": t.style, "llm": t.question, "template": gen.question_for(t.target)})
        print(f"{i + 1}/{n} {t.generator}/{t.style or '-'} {t.target.id}: {t.question[:90]}", file=sys.stderr)
        time.sleep(pause)
    print(f"fallbacks: {gen.fallbacks}", file=sys.stderr)
    return rows


def evaluate(corpus: Corpus, rows: list[dict]) -> dict:
    out = {}
    for mode in ("honest", "weak"):
        eng = Engine(corpus, mode, seed=3)
        for kind in ("template", "english", "pidgin"):
            sel = [(r["template"] if kind == "template" else r["llm"], r["target"]) for r in rows if kind == "template" or r["style"] == kind]
            if not sel:
                continue
            top1 = top3 = total = 0.0
            for q, target in sel:
                a = Answer.from_bytes(eng.respond(Query(q)).to_bytes())
                ids = [f"{c.statute}:{c.section}" for c in a.citations[:3]]
                top1 += bool(ids) and ids[0] == target
                top3 += target in ids
                total += score(corpus, target, a, 0.2, 12).total
            n = len(sel)
            out[f"{mode}/{kind}"] = {"n": n, "top1": round(top1 / n, 3), "top3": round(top3 / n, 3), "mean_score": round(total / n, 3)}
    return out


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--n", type=int, default=80)
    p.add_argument("--seed", type=int, default=2026)
    p.add_argument("--pause", type=float, default=2.5, help="seconds between model calls (free-tier rate limits)")
    p.add_argument("--load", help="evaluate a saved question set instead of generating one")
    args = p.parse_args()
    corpus = Corpus.load()
    if args.load:
        rows = json.loads(Path(args.load).read_text())
    else:
        rows = generate(corpus, args.n, args.seed, args.pause)
        path = Path("logs") / f"question-bench-{time.strftime('%Y%m%d-%H%M%S')}.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(rows, indent=1, ensure_ascii=False))
        print(f"saved {len(rows)} questions to {path}", file=sys.stderr)
    for k, v in evaluate(corpus, rows).items():
        print(f"{k:18s} n={v['n']:3d}  top1 {v['top1']:.2f}  top3 {v['top3']:.2f}  mean score {v['mean_score']:.3f}")


if __name__ == "__main__":
    main()
