"""API gateway: lets an app (for example the Wetin hotline) ask the subnet a question.

    python -m sabi.gateway --wallet W --hotkey validator --netuid N --network test --port 8080
    curl -s localhost:8080/ask -H 'Content-Type: application/json' \\
         -d '{"question": "Police arrested my brother. Where must they take him?"}'

It runs next to a validator and signs queries with the validator's hotkey (miners only answer
permit holders). For each question it asks the miners with the highest on-chain incentive,
then returns only what it can check:

* answers must carry the miner's hotkey signature over the exact query;
* an answer with any fabricated citation (unknown section, or a quote not in that section) is
  dropped whole, the same rule the validator scores by;
* surviving citations are ranked by incentive-weighted agreement (reciprocal rank), and each
  comes back with its verified quote, the statute's name and the official source link.

Miners' free-text answers are not passed on, because they can't be checked. The app writes
its explanation from the verified quotes.

Each organic query carries a random commitment, so miners can't tell it from a scored one.

Set SABI_GATEWAY_KEY to require ``Authorization: Bearer <key>``.
"""

from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import logging
import os
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable

from .corpus import Corpus
from .proof import commitment, verify_answer
from .protocol import Answer, Query
from .scoring import _quote_ok

log = logging.getLogger("sabi.gateway")

MAX_QUESTION = 500


@dataclass
class Miner:
    uid: int
    hotkey: str
    url: str
    weight: float  # on-chain incentive, used to weigh agreement


def aggregate(corpus: Corpus, replies: list[tuple[Miner, Answer | None]], k: int = 3) -> dict:
    """Combine verified miner answers into a ranked list of checked citations."""
    support: dict[str, float] = {}
    quotes: dict[str, tuple[float, str]] = {}
    used = dropped = 0
    # Before the first epoch pays out every incentive is 0: weigh the miners equally then.
    uniform = not any(m.weight > 0 for m, a in replies if a is not None)
    wt = (lambda m: 1.0) if uniform else (lambda m: max(m.weight, 0.0))
    total_weight = 0.0  # over the answers that survive the checks
    for m, ans in replies:
        if ans is None:
            continue
        cites = ans.citations[:k]
        ids = [f"{c.statute}:{c.section}" for c in cites]
        if not cites or any(i not in corpus.by_id or not _quote_ok(corpus, i, c.quote) for i, c in zip(ids, cites)):
            dropped += 1
            continue
        used += 1
        w = wt(m) or 1e-9
        total_weight += w
        for rank, (sid, c) in enumerate(zip(ids, cites), start=1):
            support[sid] = support.get(sid, 0.0) + w / rank
            if w > quotes.get(sid, (-1.0, ""))[0]:
                quotes[sid] = (w, c.quote)
    ranked = sorted(support, key=lambda s: -support[s])[:k]
    out = []
    for sid in ranked:
        s = corpus.by_id[sid]
        out.append({
            "statute": s.statute, "statute_name": s.statute_name, "section": s.number, "title": s.title,
            "quote": quotes[sid][1], "source": s.url, "support": round(min(support[sid] / (total_weight or 1.0), 1.0), 3),
        })
    return {"citations": out, "miners_used": used, "miners_dropped": dropped, "uniform_weights": uniform}


class Gateway:
    def __init__(self, corpus: Corpus, wallet, miners: Callable[[], list[Miner]], query_one,
                 fanout: int = 8, k: int = 3):
        self.corpus, self.wallet, self.miners, self.query_one = corpus, wallet, miners, query_one
        self.fanout, self.k = fanout, k
        self.pool = ThreadPoolExecutor(max_workers=32)

    def ask(self, question: str) -> dict:
        t0 = time.perf_counter()
        chosen = sorted(self.miners(), key=lambda m: -m.weight)[: self.fanout]
        body = Query(question, corpus_sha256=self.corpus.sha256,
                     target_commitment=commitment("organic", secrets.token_hex(16))).to_bytes()
        results = list(self.pool.map(lambda m: self.query_one(self.wallet, m.hotkey, m.url, body), chosen))
        replies, unsigned = [], 0
        for m, (ans, _lat, _err) in zip(chosen, results):
            if ans is not None and not verify_answer(m.hotkey, body, ans):
                unsigned += 1
                ans = None
            replies.append((m, ans))
        out = aggregate(self.corpus, replies, self.k)
        out.update(question=question, miners_asked=len(chosen), unsigned=unsigned,
                   corpus_sha256=self.corpus.sha256, latency_s=round(time.perf_counter() - t0, 3))
        return out


def make_handler(gw: Gateway, api_key: str | None):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, obj: dict) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/health":
                return self._send(200, {"ok": True, "corpus_sha256": gw.corpus.sha256})
            self._send(404, {"error": "not found"})

        def do_POST(self):
            if self.path != "/ask":
                return self._send(404, {"error": "not found"})
            if api_key and not hmac.compare_digest(self.headers.get("Authorization", ""), f"Bearer {api_key}"):
                return self._send(401, {"error": "unauthorised"})
            try:
                n = int(self.headers.get("Content-Length") or 0)
                q = str(json.loads(self.rfile.read(min(n, 8192)) or b"{}").get("question", "")).strip()
            except (ValueError, AttributeError):
                return self._send(400, {"error": "body must be JSON with a question"})
            if not q or len(q) > MAX_QUESTION:
                return self._send(400, {"error": f"question must be 1 to {MAX_QUESTION} characters"})
            try:
                self._send(200, gw.ask(q))
            except Exception as e:  # noqa: BLE001
                log.exception("ask failed")
                self._send(502, {"error": type(e).__name__})

        def log_message(self, fmt, *args):
            log.info("%s %s", self.address_string(), fmt % args)

    return Handler


def chain_miners(network: str, netuid: int, me: str, refresh_s: float = 60.0) -> Callable[[], list[Miner]]:
    """Miners with a served address, weighted by incentive; refreshed in the background."""
    import bittensor as bt

    from .validator import axon_url

    cache: list[Miner] = []

    async def load() -> list[Miner]:
        async with bt.Subtensor(network) as c:
            out = []
            for n in await c.neurons.all(netuid):
                url = axon_url(n.raw)
                if url and n.hotkey != me:
                    out.append(Miner(n.uid, n.hotkey, url, float(n.raw.get("incentive") or 0)))
            return out

    def loop():
        while True:
            try:
                cache[:] = asyncio.run(load())
            except Exception as e:  # noqa: BLE001
                log.warning("miner refresh failed: %s", e)
            time.sleep(refresh_s)

    for attempt in range(1, 11):  # public testnet RPC often drops the handshake
        try:
            cache[:] = asyncio.run(load())
            break
        except Exception as e:  # noqa: BLE001
            if attempt == 10:
                raise
            log.warning("miner load failed (%s), retry %d", type(e).__name__, attempt)
            time.sleep(min(5 * attempt, 30))
    threading.Thread(target=loop, daemon=True).start()
    return lambda: list(cache)


def main() -> None:
    import bittensor as bt

    from .validator import query_one

    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--wallet", required=True)
    p.add_argument("--hotkey", required=True)
    p.add_argument("--netuid", type=int, required=True)
    p.add_argument("--network", default="test")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8080)
    p.add_argument("--fanout", type=int, default=8, help="miners asked per question")
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    wallet = bt.Wallet(name=args.wallet, hotkey=args.hotkey)
    gw = Gateway(Corpus.load(), wallet, chain_miners(args.network, args.netuid, wallet.hotkey.ss58_address),
                 query_one, fanout=args.fanout)
    server = ThreadingHTTPServer((args.host, args.port), make_handler(gw, os.environ.get("SABI_GATEWAY_KEY")))
    log.info("gateway on http://%s:%d (POST /ask)", args.host, args.port)
    server.serve_forever()


if __name__ == "__main__":
    main()
