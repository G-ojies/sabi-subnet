"""Corpus versioning: a new version rolls out at an announced block, without a flag day."""

import hashlib
import json
import shutil
from dataclasses import asdict

import pytest
from bittensor.sp_core import Keypair

from sabi.corpus import CORPUS_DIR, CorpusSet
from sabi.miner import VersionedEngine
from sabi.proof import commitment, new_salt, sign_answer
from sabi.protocol import Answer, Query
from sabi.rescore import audit
from sabi.scoring import score

V1_FILE = CORPUS_DIR / "ng-statutes-v1.json"
NEW = {"id": "ghana-constitution:14", "statute": "ghana-constitution", "statuteShort": "Constitution of Ghana",
       "statuteName": "Constitution of the Republic of Ghana 1992", "section": 14,
       "title": "Protection of personal liberty",
       "text": "Every person who is arrested, restricted or detained shall be informed immediately, in a language that he understands, of the reasons for his arrest, restriction or detention and of his right to a lawyer of his choice.",
       "url": "https://example.org/ghana-1992.pdf", "jurisdiction": "GH"}
AMENDED_ID = "acja:14"
AMENDED_TEXT = "A suspect who is arrested, with or without a warrant, shall be taken within twelve hours to a police station and told in writing of the offence for which he is arrested."


def _write(tmp, name, rows):
    p = tmp / f"{name}.json"
    p.write_bytes(json.dumps(rows).encode())
    return {"name": name, "file": p.name, "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}


@pytest.fixture
def manifest(tmp_path):
    shutil.copy(V1_FILE, tmp_path / V1_FILE.name)
    rows = json.loads(V1_FILE.read_bytes())
    v1 = {"name": "ng-statutes-v1", "file": V1_FILE.name, "sha256": hashlib.sha256(V1_FILE.read_bytes()).hexdigest(), "activate_block": 0}
    removed = rows[-1]["id"]
    v2_rows = [dict(r, text=AMENDED_TEXT) if r["id"] == AMENDED_ID else r for r in rows if r["id"] != removed] + [NEW]
    v2 = dict(_write(tmp_path, "ng-gh-statutes-v2", v2_rows), activate_block=1000)
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps({"versions": [v1, v2]}))
    return path, v1, v2, removed, rows


def test_active_version_follows_the_announced_block(manifest):
    path, v1, v2, *_ = manifest
    cs = CorpusSet.load(path)
    assert cs.active(999).sha256 == v1["sha256"] and cs.active(1000).sha256 == v2["sha256"]
    assert cs.latest.sha256 == v2["sha256"]


def test_miner_answers_each_validator_with_the_version_it_named(manifest):
    path, v1, v2, *_ = manifest
    cs = CorpusSet.load(path)
    eng = VersionedEngine(cs, "honest")
    q = "If I am arrested in Ghana, must they tell me the reasons in a language I understand and about my lawyer?"
    new_ans = eng.respond(Query(q, corpus_sha256=v2["sha256"]))
    old_ans = eng.respond(Query(q, corpus_sha256=v1["sha256"]))
    assert score(cs.get(v2["sha256"]), NEW["id"], new_ans, 0.2, 12).total > 0.8
    assert all(f"{c.statute}:{c.section}" in cs.get(v1["sha256"]).by_id for c in old_ans.citations)
    assert eng.respond(Query(q, corpus_sha256="ff" * 32)).citations == []


def test_amended_section_quotes_follow_the_version(manifest):
    path, v1, v2, *_ = manifest
    cs = CorpusSet.load(path)
    new_quote = "shall be taken within twelve hours to a police station and told in writing of the offence"
    assert cs.get(v2["sha256"]).quote_in(AMENDED_ID, new_quote)
    assert not cs.get(v1["sha256"]).quote_in(AMENDED_ID, new_quote)


def test_audit_scores_each_row_against_the_version_its_query_named(manifest):
    path, v1, v2, *_ = manifest
    cs = CorpusSet.load(path)
    key = Keypair.create_from_uri("//SabiVersionMiner")
    eng = VersionedEngine(cs, "honest")
    rows = []
    for step, (ver, target, q) in enumerate([
        (v1, "acja:14", "Where must police take someone they have just arrested?"),
        (v2, NEW["id"], "If I am arrested in Ghana, must they tell me the reasons in a language I understand and about my lawyer?"),
    ], start=1):
        salt = new_salt()
        body = Query(q, corpus_sha256=ver["sha256"], target_commitment=commitment(target, salt)).to_bytes()
        ans = sign_answer(key, body, eng.respond(Query.from_bytes(body)))
        s = score(cs.get(ver["sha256"]), target, ans, 0.2, 12)
        rows.append({"step": step, "uid": 1, "hotkey": key.ss58_address, "target": target, "answer": asdict(ans),
                     "latency_s": 0.2, "query": body.decode(), "salt": salt, "signed": True, "score": asdict(s)})
    a = audit(rows, cs)
    assert a.ok and a.proven == 2 and a.means[1] > 0.4
    # The same log checked against v1 alone can't verify the Ghana answer.
    assert not audit(rows, cs.get(v1["sha256"])).ok


def test_manifest_that_reuses_a_retired_id_is_refused(manifest, tmp_path):
    path, v1, v2, removed, rows = manifest
    v3_rows = json.loads((tmp_path / v2["file"]).read_bytes()) + [dict(rows[-1], text="A different provision under a recycled number.")]
    v3 = dict(_write(tmp_path, "v3", v3_rows), activate_block=2000)
    path.write_text(json.dumps({"versions": [v1, v2, v3]}))
    with pytest.raises(ValueError, match="reuses retired section ids"):
        CorpusSet.load(path)


def test_versions_must_activate_in_order(manifest):
    path, v1, v2, *_ = manifest
    path.write_text(json.dumps({"versions": [v1, dict(v2, activate_block=0)]}))
    with pytest.raises(ValueError, match="strictly increasing"):
        CorpusSet.load(path)
