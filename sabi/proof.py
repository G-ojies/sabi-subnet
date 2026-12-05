"""Proofs that make a validator's log checkable end to end.

* Target commitment: before asking, the validator puts ``sha256(target | salt)`` in the query
  and keeps the salt. It cannot later claim a different hidden section (for example the one a
  friend's miner happened to cite), because the commitment is in the query the miners signed.
* Signed answers: each miner signs ``sabi-answer/1 | sha256(query bytes) | sha256(answer)``
  with its hotkey. A validator cannot invent or edit a miner's answer, and an answer without a
  valid signature scores 0, so a fabricated answer can never earn.

The audit (``sabi.rescore``) checks both from the log: the salt opens the commitment, and each
logged answer verifies against the miner's hotkey.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from dataclasses import asdict

from .protocol import Answer

DOMAIN = b"sabi-answer/1"


def new_salt() -> str:
    return secrets.token_hex(16)


def commitment(target_id: str, salt: str) -> str:
    return hashlib.sha256(f"{target_id}|{salt}".encode()).hexdigest()


def canonical(answer: Answer) -> bytes:
    """The answer as signed: citations and text only, fixed key order and separators."""
    d = asdict(answer)
    d.pop("signature", None)
    return json.dumps(d, separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode()


def message(query_bytes: bytes, answer: Answer) -> bytes:
    return b"|".join([DOMAIN, hashlib.sha256(query_bytes).hexdigest().encode(), hashlib.sha256(canonical(answer)).hexdigest().encode()])


def sign_answer(keypair, query_bytes: bytes, answer: Answer) -> Answer:
    answer.signature = keypair.sign(message(query_bytes, answer)).hex()
    return answer


def verify_answer(hotkey_ss58: str, query_bytes: bytes, answer: Answer | None) -> bool:
    if answer is None or not answer.signature:
        return False
    try:
        from bittensor.sp_core import Keypair

        return bool(Keypair(ss58_address=hotkey_ss58).verify(message(query_bytes, answer), bytes.fromhex(answer.signature)))
    except Exception:
        return False
