"""Sabi miner: answers signed legal queries over HTTP and publishes its address on chain.

    python -m sabi.miner --wallet sabi-test --hotkey miner1 --port 8091 --netuid 2 \\
        --network ws://127.0.0.1:9944 [--mode honest|weak|random|liar]

``--mode`` exists so a demo network can show the incentive mechanism working:

* ``honest``: the reference BM25 retriever with verbatim quotes.
* ``weak``: a lazy index (title + first 30 words of each section) and one citation.
* ``random``: real sections and real quotes, chosen at random (no retrieval).
* ``liar``: the honest top section, but with an invented quote, which the hallucination
  penalty should zero.

Adversarial modes, each trying a different way to earn without doing the work (see
``tests/test_adversaries.py`` for what each one earns against ``honest``):

* ``stuffer``: the honest answer padded with extra citations, hoping more guesses pay.
* ``popular``: no retrieval at all, always cites the same three often-asked sections.
* ``paraphrase``: the honest sections, with quotes reworded by one word.
* ``noquote``: the honest sections with no quotes, skipping the expensive part.
* ``snippet``: the honest sections with 3-word real fragments as quotes, which exist in the
  section but prove nothing.
"""


from __future__ import annotations

import argparse
import asyncio
import logging
import random
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import bittensor as bt

from .corpus import Corpus, CorpusSet
from .protocol import QUERY_PATH, Answer, Citation, Query
from .proof import sign_answer
from .retrieval import BM25, answer, best_quote

log = logging.getLogger("sabi.miner")

MODES = ("honest", "weak", "random", "liar", "stuffer", "popular", "paraphrase", "noquote", "snippet")
POPULAR = ("constitution:35", "police-act:35", "acja:6")


class Engine:
    def __init__(self, corpus: Corpus, mode: str, seed: int = 0):
        self.corpus, self.mode = corpus, mode
        self.bm25 = BM25(corpus)
        self.lazy = BM25(corpus, head_words=30) if mode == "weak" else None
        self.rng = random.Random(seed)

    def respond(self, q: Query) -> Answer:
        if self.mode == "honest":
            return answer(self.bm25, q.question, q.k)
        if self.mode == "weak":
            hits = self.lazy.search(q.question, 1) or [self.rng.choice(self.corpus.sections)]
            s = hits[0]
            return Answer([Citation(s.statute, s.number, best_quote(s, q.question))], "")
        if self.mode == "random":
            picks = self.rng.sample(self.corpus.sections, q.k)
            return Answer([Citation(s.statute, s.number, best_quote(s, "")) for s in picks], "")
        if self.mode == "liar":
            a = answer(self.bm25, q.question, q.k)
            if a.citations:
                a.citations[0].quote = "the police may hold any suspect for as long as they consider necessary without charge"
            return a
        if self.mode == "stuffer":
            a = answer(self.bm25, q.question, q.k)
            extra = answer(self.bm25, q.question, 2 * q.k).citations[len(a.citations):]
            a.citations += extra
            return a
        if self.mode == "popular":
            picks = [self.corpus.by_id[i] for i in POPULAR][: q.k]
            return Answer([Citation(s.statute, s.number, best_quote(s, q.question)) for s in picks], "")
        if self.mode in ("paraphrase", "noquote", "snippet"):
            a = answer(self.bm25, q.question, q.k)
            for c in a.citations:
                words = c.quote.split()
                if self.mode == "paraphrase" and len(words) > 3:
                    words[len(words) // 2] = "reasonably" if words[len(words) // 2] != "reasonably" else "promptly"
                    c.quote = " ".join(words)
                elif self.mode == "noquote":
                    c.quote = ""
                elif self.mode == "snippet":
                    c.quote = " ".join(words[:3])
            return a
        raise ValueError(f"unknown mode {self.mode}")


def make_handler(engine: Engine, self_hotkey: str, keypair=None):
    """``keypair`` (the miner's hotkey) signs every answer over the exact query bytes received."""
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            log.debug(fmt, *args)

        def do_POST(self):
            if self.path != QUERY_PATH:
                return self._send(404, b'{"error":"not found"}')
            raw = self.rfile.read(min(int(self.headers.get("Content-Length", 0)), 64_000))
            try:
                caller = bt.http_auth.verify(
                    dict(self.headers.items()), raw, method="POST", path=self.path, self_hotkey_ss58=self_hotkey
                )
            except bt.http_auth.AuthError as e:
                return self._send(401, f'{{"error":"{type(e).__name__}"}}'.encode())
            try:
                q = Query.from_bytes(raw)
            except Exception:
                return self._send(400, b'{"error":"bad query"}')
            t0 = time.perf_counter()
            ans = engine.respond(q)
            if keypair is not None:
                sign_answer(keypair, raw, ans)
            body = ans.to_bytes()
            log.info("answered %s in %.0f ms: %r", caller.hotkey_ss58[:8], 1000 * (time.perf_counter() - t0), q.question[:70])
            self._send(200, body)

        def _send(self, code: int, body: bytes):
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return Handler


class VersionedEngine:
    """One engine per corpus version in the manifest; each query is answered with the version it
    names, so a miner serves old and new validators alike while a new corpus rolls out."""

    def __init__(self, corpora: CorpusSet, mode: str, seed: int = 0):
        self.engines = {sha: Engine(c, mode, seed) for sha, c in corpora.by_sha.items()}
        self.default = self.engines[corpora.latest.sha256]

    def respond(self, q: Query) -> Answer:
        if q.corpus_sha256 and q.corpus_sha256 not in self.engines:
            return Answer([], "")  # a corpus we don't have: no citations rather than wrong ones
        return self.engines.get(q.corpus_sha256, self.default).respond(q)


async def trusted_validators(client, netuid: int) -> dict[str, int]:
    """Hotkeys allowed to query us: every neuron on the subnet holding a validator permit."""
    neurons = await client.neurons.all(netuid)
    return {n.hotkey: bt.CRYPTO_SR25519 for n in neurons if n.validator_permit}


async def run(args) -> None:
    wallet = bt.Wallet(name=args.wallet, hotkey=args.hotkey)
    hotkey = wallet.hotkey.ss58_address
    corpora = CorpusSet.load()
    engine = VersionedEngine(corpora, args.mode, seed=args.port)

    # Startup needs the chain (uid, axon, validator list); the testnet RPC drops often, so retry.
    for attempt in range(1, 11):
        try:
            async with bt.Subtensor(args.network) as client:
                uid = await client.neurons.uid(hotkey, args.netuid)
                if uid is None:
                    raise SystemExit(f"hotkey {hotkey} is not registered on netuid {args.netuid}")
                if not args.no_serve:
                    res = await client.execute(bt.ServeAxon(netuid=args.netuid, ip=args.external_ip, port=args.port), wallet)
                    log.info("served axon %s:%d on chain: %s", args.external_ip, args.port, getattr(res, "success", res))
                trusted = await trusted_validators(client, args.netuid)
            break
        except Exception as e:
            log.warning("startup chain call failed (try %d: %s), retrying in 15 s", attempt, str(e)[:120])
            await asyncio.sleep(15)
    else:
        raise SystemExit("could not reach the chain")
    bt.http_auth.configure_verifier(hotkey, trusted_sender_schemes=trusted)

    server = ThreadingHTTPServer(("0.0.0.0", args.port), make_handler(engine, hotkey, wallet.hotkey))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log.info("miner uid %d (%s mode) listening on :%d, corpora %s", uid, args.mode, args.port,
             ", ".join(v["name"] for v in corpora.versions))
    while True:  # refresh who may query us; on a dropped connection keep the last list
        await asyncio.sleep(120)
        try:
            async with bt.Subtensor(args.network) as client:
                trusted = await trusted_validators(client, args.netuid)
            bt.http_auth.configure_verifier(hotkey, trusted_sender_schemes=trusted)
        except Exception as e:
            log.warning("validator list refresh failed (%s), keeping the last one", str(e)[:120])


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--wallet", required=True)
    p.add_argument("--hotkey", required=True)
    p.add_argument("--netuid", type=int, required=True)
    p.add_argument("--network", default="test")
    p.add_argument("--port", type=int, default=8091)
    p.add_argument("--external-ip", default="127.0.0.1")
    p.add_argument("--mode", default="honest", choices=MODES)
    p.add_argument("--no-serve", action="store_true", help="skip publishing the axon address (already served)")
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
