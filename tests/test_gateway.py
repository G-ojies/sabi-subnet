"""API gateway: an app's question goes to real (local, signed) miners; only checked citations come back."""

import json
import random
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import bittensor as bt
import pytest
from bittensor.sp_core import Keypair

from sabi.corpus import Corpus
from sabi.gateway import Gateway, Miner, aggregate, make_handler
from sabi.miner import Engine
from sabi.miner import make_handler as miner_handler
from sabi.protocol import QUERY_PATH, Answer, Citation
from sabi.questions import TemplateGenerator
from sabi.validator import query_one

C = Corpus.load()
VALIDATOR = Keypair.create_from_uri("//SabiGatewayValidator")
WALLET = type("W", (), {"hotkey": VALIDATOR, "coldkey": VALIDATOR, "coldkeypub": VALIDATOR})()


def _sec(i):
    return C.sections[i]


def _cite(s, words=12):
    return Citation(s.statute, s.number, " ".join(s.text.split()[:words]))


def test_fabricated_answers_are_dropped_and_agreement_ranks():
    a, b = _sec(10), _sec(200)
    good = Answer([_cite(a), _cite(b)])
    agree = Answer([_cite(a)])
    fake = Answer([_cite(b), Citation(a.statute, a.number, "the police may detain anyone for as long as they like without charge")])
    out = aggregate(C, [(Miner(1, "h1", "u", 0.5), good), (Miner(2, "h2", "u", 0.3), agree),
                        (Miner(3, "h3", "u", 0.9), fake), (Miner(4, "h4", "u", 0.2), None)])
    assert out["miners_used"] == 2 and out["miners_dropped"] == 1
    assert [(c["statute"], c["section"]) for c in out["citations"]] == [(a.statute, a.number), (b.statute, b.number)]
    assert out["citations"][0]["source"] == a.url and out["citations"][0]["quote"] in a.text


def test_zero_incentive_falls_back_to_equal_weights():
    # A fresh subnet has paid no incentive yet: agreement must still rank and show support.
    a, b = _sec(10), _sec(200)
    out = aggregate(C, [(Miner(1, "h1", "u", 0.0), Answer([_cite(a), _cite(b)])),
                        (Miner(2, "h2", "u", 0.0), Answer([_cite(a)]))])
    assert out["uniform_weights"] is True
    assert out["citations"][0]["section"] == a.number and out["citations"][0]["support"] == 1.0
    assert 0 < out["citations"][1]["support"] < 1


@pytest.fixture(scope="module")
def gateway_url():
    servers, miners = [], []
    for i, mode in enumerate(["honest", "weak", "liar", "random"]):
        key = Keypair.create_from_uri(f"//SabiGatewayMiner{i}")
        bt.http_auth.configure_verifier(key.ss58_address, trusted_sender_schemes={VALIDATOR.ss58_address: bt.CRYPTO_SR25519})
        srv = ThreadingHTTPServer(("127.0.0.1", 0), miner_handler(Engine(C, mode, seed=i), key.ss58_address, key))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        servers.append((srv, key))
        # Incentive as the chain would set it after the validator has scored them.
        weight = {"honest": 0.8, "weak": 0.2, "liar": 0.0, "random": 0.0}[mode]
        miners.append(Miner(i, key.ss58_address, f"http://127.0.0.1:{srv.server_address[1]}{QUERY_PATH}", weight))
    gw = Gateway(C, WALLET, lambda: miners, query_one, fanout=4)
    api = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(gw, "test-key"))
    threading.Thread(target=api.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{api.server_address[1]}"
    api.shutdown()
    for srv, key in servers:
        srv.shutdown()
        bt.http_auth.clear_verifier(key.ss58_address)


def _ask(url, question, key="test-key"):
    req = urllib.request.Request(f"{url}/ask", data=json.dumps({"question": question}).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, None


def test_gateway_returns_only_checked_citations(gateway_url):
    gen = TemplateGenerator(C, random.Random(7))
    tasks = [gen.next() for _ in range(10)]
    hits = 0
    for t in tasks:
        status, out = _ask(gateway_url, t.question)
        assert status == 200 and out["miners_asked"] == 4 and out["unsigned"] == 0
        assert out["miners_dropped"] >= 1  # the liar's invented quotes never get through
        for c in out["citations"]:
            sec = C.get(c["statute"], c["section"])
            assert sec is not None and C.quote_in(sec.id, c["quote"]) and c["source"] == sec.url
        hits += bool(out["citations"]) and f"{out['citations'][0]['statute']}:{out['citations'][0]['section']}" == t.target.id
    assert hits >= len(tasks) * 0.7


def test_gateway_requires_the_key_and_a_question(gateway_url):
    assert _ask(gateway_url, "Can police search my phone?", key="wrong")[0] == 401
    assert _ask(gateway_url, "")[0] == 400
    assert _ask(gateway_url, "x" * 600)[0] == 400
