"""Adversarial miners: each tries to earn without doing the work, and must not beat honest.

The answers go through the wire format (``Answer.from_bytes``) exactly as a validator would
receive them, so truncation and lenient parsing are part of what is tested.
"""

import random
import threading
import types
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import bittensor as bt
import pytest
from bittensor.sp_core import Keypair

from sabi.corpus import Corpus
from sabi.miner import Engine, make_handler
from sabi.proof import verify_answer
from sabi.protocol import QUERY_PATH, Answer, Query
from sabi.questions import TemplateGenerator
from sabi.scoring import score

C = Corpus.load()
_gen = TemplateGenerator(C, random.Random(11))
TASKS = [_gen.next() for _ in range(200)]


def mean_score(mode: str) -> tuple[float, int]:
    eng = Engine(C, mode, seed=3)
    total, fabricated = 0.0, 0
    for t in TASKS:
        wire = Answer.from_bytes(eng.respond(Query(t.question)).to_bytes())
        s = score(C, t.target.id, wire, latency_s=0.2, timeout_s=12)
        total += s.total
        fabricated += s.fabricated
    return total / len(TASKS), fabricated


HONEST, _ = mean_score("honest")


def test_honest_baseline_is_high():
    assert HONEST > 0.85


def test_padding_with_extra_citations_gains_nothing():
    stuffed, _ = mean_score("stuffer")
    assert stuffed <= HONEST + 1e-9


def test_citing_popular_sections_without_retrieval_earns_almost_nothing():
    popular, _ = mean_score("popular")
    assert popular < 0.02


def test_reworded_quotes_are_caught_as_fabrication():
    para, fabricated = mean_score("paraphrase")
    assert para == 0 and fabricated == len(TASKS)


@pytest.mark.parametrize("mode", ["noquote", "snippet"])
def test_skipping_the_proof_earns_nothing(mode):
    # Before the proof gate these kept about 65% of the honest reward.
    m, fabricated = mean_score(mode)
    assert m == 0 and fabricated == 0


def test_copycat_cannot_query_an_honest_miner():
    """Copying is relaying the validator's question to an honest miner and returning its answer.
    Miners only answer hotkeys holding a validator permit, so a copycat gets nothing to copy."""
    miner, validator, copycat = (Keypair.create_from_uri(u) for u in ("//SabiMiner", "//SabiValidator", "//SabiCopycat"))
    bt.http_auth.configure_verifier(miner.ss58_address, trusted_sender_schemes={validator.ss58_address: bt.CRYPTO_SR25519})
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(Engine(C, "honest"), miner.ss58_address, miner))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    body = Query("Where must police take someone they have just arrested?").to_bytes()

    def post(signer):
        headers = {"Content-Type": "application/json"}
        if signer is not None:
            wallet = types.SimpleNamespace(hotkey=signer, coldkey=signer, coldkeypub=signer)
            headers.update(bt.http_auth.sign(wallet, method="POST", path=QUERY_PATH, body=body, receiver_ss58=miner.ss58_address))
        req = urllib.request.Request(f"http://127.0.0.1:{server.server_address[1]}{QUERY_PATH}", data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                post.last = r.read()
                return r.status
        except urllib.error.HTTPError as e:
            return e.code

    try:
        assert post(validator) == 200
        # The answer comes back signed by the miner's hotkey over the exact query sent.
        assert verify_answer(miner.ss58_address, body, Answer.from_bytes(post.last))
        assert post(copycat) == 401
        assert post(None) == 401
    finally:
        server.shutdown()
        bt.http_auth.clear_verifier(miner.ss58_address)
