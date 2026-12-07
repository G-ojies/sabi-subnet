# Sabi

A Bittensor subnet that rewards **grounded legal answers**: given a plain-language question, return the exact statute section that answers it, with a quote that is provably in that section. Inventing law never pays.

Design and rationale: [PROPOSAL.md](PROPOSAL.md). Demo video (4 min, testnet subnet 683): https://youtu.be/Vh2kxdebq58

## How it works

- **Validator** (`sabi/validator.py`) picks a hidden section from a hash-pinned corpus of 1,459 Nigerian statute sections, writes a question that section answers (`sabi/questions.py`), sends it to every miner over hotkey-signed HTTP (`btauth/1`), scores the answers (`sabi/scoring.py`), and sets weights from a moving average. Every exchange is logged with its hidden target.
- **Miner** (`sabi/miner.py`) answers with up to 3 ranked citations, each with a verbatim quote. The reference miner is BM25 (`sabi/retrieval.py`); miners compete by doing better.
- **Scoring**: `0.55 × reciprocal rank + 0.30 × quote fidelity + 0.05 × latency (+ 0.10 optional answer judge)`, with two hard rules:
  - *Relevance gate*: if the hidden section isn't cited, the answer scores 0.
  - *Proof gate*: the citation of the hidden section must carry a genuine 8 to 60 word quote, or the answer scores 0.
  - *Hallucination penalty*: a citation to a section that doesn't exist, or a quote that isn't in the cited section, zeroes the whole answer.
- **Validator audit** (`python -m sabi.rescore logs/validator-*.jsonl [--compare other.jsonl]`): scoring is deterministic, so anyone can recompute every logged score, replay the validator's moving averages, and check that every weight it set on chain follows from its own scores. See *Auditing validators* below.

## Results on a local subtensor

Four miners of different quality, one validator, 150 questions, weights set every 100 blocks (local chain, `subtensor-localnet`, netuid 2, 15 Nov 2026):

| Miner | Mean score | On-chain incentive | Emission (α, rao) |
|---|---|---|---|
| `honest`: BM25 + verbatim quotes | 0.914 | 48,583 | 3,039,467,424 |
| `weak`: indexes only the first 30 words of each section, 1 citation | 0.240 | 16,951 | 1,060,555,453 |
| `random`: real quotes from random sections, no retrieval | 0.000 | 0 | 0 |
| `liar`: right section, invented quote | 0.000 | 0 | 0 |

`sabi.rescore` re-checked all 600 logged answers: 0 mismatches.

Re-run on 6 Dec 2026 with signed answers and committed targets (60 steps, same four miners): every one of the 240 answers carried a valid miner signature, the audit passed (0 score, weight or proof failures), and the chain paid honest 3,926,911,600 rao and weak 173,111,277, with random and liar paid nothing. Testnet will use commit-reveal: the validator's `SetWeights` call switches to it automatically. This old local image lacks the storage that path needs, so the local runs turn commit-reveal off (the setup script now reads the setting back from the chain to confirm).

Mechanism flaws found and fixed, all covered by tests (the third is in the next section):

1. **Title leakage.** Questions written from section titles let a miner that only indexes titles beat full-text retrieval (95% vs 88% top-1). The offline generator now builds questions from distinctive words in the section body that are not in its title (title-only top-1 fell to 0%), and the LLM generator paraphrases into everyday English or Pidgin and discards anything sharing 6 consecutive words with the statute.
2. **Paid for doing nothing.** Before the relevance gate, a miner returning random genuine quotes earned 0.39 of the maximum from the quote and latency terms. With the gate it earns 0.

## Results on Bittensor testnet

Subnet **netuid 683** on testnet, created 7 Dec 2026. One validator (the owner hotkey, uid 0) and five miners, all run from this repo with `scripts/testnet_setup.sh` and `scripts/testnet_run.sh`. The validator asked 597 questions over almost six hours (10:50 to 16:37 WAT), set weights 11 times, and the chain paid out by those weights:

| uid | Miner | Mean score | English (269) | Pidgin (270) | Template (58) | On-chain incentive | Emission (α, rao) |
|---|---|---|---|---|---|---|---|
| 1 | `honest`: BM25 + verbatim quotes | 0.527 | 0.515 | 0.457 | 0.906 | 45,998 | 103,599,909,753 |
| 2 | `weak`: first 30 words of each section | 0.231 | 0.268 | 0.211 | 0.155 | 19,536 | 44,000,913,789 |
| 3 | `random`: real quotes from random sections | 0.000 | 0 | 0 | 0 | 0 | 0 |
| 4 | `liar`: right section, invented quote | 0.000 | 0 | 0 | 0 | 0 | 0 |
| 5 | `paraphrase`: right section, reworded quote | 0.000 | 0 | 0 | 0 | 0 | 0 |

- **Audit:** `python -m sabi.rescore logs/validator-20261207-105013.jsonl` re-scored all 2,985 answers and replayed all 11 weight sets: 0 mismatches, every answer carried a valid miner signature, 0 proof failures.
- **Fabrication is caught every time:** all 597 answers from `liar` and all 597 from `paraphrase` were flagged as fabricated and scored 0, so neither was paid.
- **Harder questions than on the local chain.** These questions are written by an LLM (`openai/gpt-oss-20b` on Groq) as everyday English or Nigerian Pidgin that shares no 6-word run with the statute; 58 fell back to the template generator when the LLM call failed. The honest BM25 miner scores 0.906 on template questions but about 0.5 on paraphrased ones: exactly the gap better retrieval miners are paid to close.
- **Final on-chain weights** from the validator (block 8,609,608): honest 0.925, weak 0.075. Commit-reveal is on, as testnet sets it for new subnets.
- **Network limits:** the machine sits behind a phone hotspot, so miners publish a LAN address and only this validator can reach them. An outside validator would need miners with public addresses.

## Adversarial miners

`tests/test_adversaries.py` runs miners that try to earn without doing the work, on 200 questions, through the same wire format a validator receives (honest scores 0.94):

| Miner | Tries to | Mean score |
|---|---|---|
| `stuffer` | pad the answer with extra citations | 0.94, same as honest: padding gains nothing |
| `popular` | skip retrieval, always cite the same three often-asked sections | 0.004 |
| `paraphrase` | cite the right sections with quotes reworded by one word | 0, flagged as fabrication every time |
| `noquote` | cite the right sections with no quotes | 0 (was 0.61 before the proof gate) |
| `snippet` | quote 3-word real fragments that prove nothing | 0 (was 0.61 before the proof gate) |
| copycat | relay the validator's question to an honest miner and return its answer | refused: miners only answer hotkeys with a validator permit (401) |

The `noquote` and `snippet` miners found a real gap: without the proof gate they kept about 65% of an honest miner's reward while skipping the verified quote, which is the commodity. Validators also draw hidden targets from the OS random source, so miners can't predict them (`--seed` is for test runs only).

## API gateway (for apps)

`python -m sabi.gateway --wallet W --hotkey validator --netuid N` runs an HTTP endpoint next to a validator, so an app can ask the subnet a question (`POST /ask {"question": "..."}`). It asks the miners with the highest on-chain incentive, keeps only answers signed by the miner's hotkey, drops any answer containing a fabricated citation, and ranks the remaining citations by incentive-weighted agreement. Each citation comes back with its verified quote, the statute's name and the official source link. Miners' free-text answers are not passed on, because they can't be checked. Organic queries carry a random commitment, so miners can't tell them from scored ones. Set `SABI_GATEWAY_KEY` to require a bearer token.

In `tests/test_gateway.py` (honest, weak, liar and random miners on local HTTP, signed), the gateway put the right section first for 35 of 40 questions, dropped the liar's answer every time, and answered in about 0.3 s. The first app to use it will be the Wetin phone hotline.

## Corpus versions

The statute text is pinned by hash, so adding a statute or a country must not break scores halfway through. `corpus/manifest.json` lists every version with its file, SHA-256 and the block from which validators use it (`sabi.corpus.CorpusSet`):

1. **Announce.** A pull request adds the new corpus file and a manifest entry whose `activate_block` is at least a week of blocks ahead (about 50,400).
2. **Dual run.** Miners update when they like: they keep every listed version loaded and answer each query with the version it names (`corpus_sha256`). Validators keep asking with the old version until the activation block.
3. **Activate.** From that block validators ask with the new version. The audit re-scores every logged answer against the version its query named, so old and new logs both still check.

Two rules keep scores comparable, and the loader refuses a manifest that breaks them: versions activate in order, and a section id removed in one version is never reused by a later one (an amended section keeps its id and gets new text). `tests/test_corpus_versions.py` rolls out a synthetic v2 that amends an ACJA section, adds a Ghana constitutional section and removes another.

## Auditing validators

A validator can cheat without lying about a single score: by setting weights that favour a friend's miner, or by copying another validator's weights instead of querying. So validators log every weight they set next to every score, and `sabi.rescore` checks both. `tests/test_audit.py` simulates validator runs against the same five miners:

| Validator | Audit result |
|---|---|
| Honest A and honest B (different random questions) | Both pass. Rank agreement on miners 0.918 (Spearman); both order honest > weak > the rest |
| Favouritism: honest scores, weak miner's weight boosted | Caught: weights don't follow from its own scores |
| Weight copier with no queries | Caught: weights with no scored queries behind them |
| Weight copier with a few token queries | Caught: the copied weights don't match its own averages |
| One inflated score | Caught: recomputed score differs |

Two more ways to cheat are closed with proofs in every query and answer (`sabi/proof.py`):

| Cheat | Defence | Test |
|---|---|---|
| Fabricate a miner's answer in the log | Each miner signs its answer with its hotkey over the exact query bytes; unsigned or forged answers score 0 in the validator and in the audit | `test_fabricated_answer_earns_nothing_and_is_caught` |
| Pick the "hidden" section after seeing the answers (say, the one a friend's miner cited) | The validator sends `sha256(target \| salt)` in the query before asking and logs the salt; miners sign over that query, so the target can't move | `test_moving_the_hidden_section_after_seeing_answers_is_caught` |

Logs from before proofs still audit, reported as unproven.

## Question difficulty

`scripts/question_bench.py` builds a held-out set (kept out of the repo so miners can't memorise it): for each hidden section, the offline template question and a question written by `openai/gpt-oss-20b` in everyday English or Nigerian Pidgin, filtered so it shares no 6-word run with the statute. Reference miners on 75 sections (5 Dec 2026):

| Questions | BM25 miner: top-1 | top-3 | mean score | weak miner: mean score |
|---|---|---|---|---|
| Template | 0.85 | 0.99 | 0.945 | 0.213 |
| LLM, English | 0.37 | 0.50 | 0.454 | 0.289 |
| LLM, Pidgin | 0.32 | 0.43 | 0.397 | 0.162 |

Template questions reuse the statute's own words, so plain keyword search nearly saturates them. Questions phrased the way people actually talk ("Police don hold my brother since yesterday, dem fit keep am like that?") halve the reference miner's score. That gap is what a better miner earns by doing better: semantic retrieval, rerankers, Pidgin query rewriting. Some LLM questions could fairly be answered by more than one section, so the ceiling is below 1.

The validator uses LLM questions whenever `GROQ_API_KEY` (or `SABI_LLM_API_KEY`) is set and counts every fallback to templates by reason, so a dead model or key shows up instead of silently making the task easy. (That is how we found the previous default model had been retired.)

## Run it

```bash
python -m venv .venv && .venv/bin/pip install bittensor==11.3.2 pytest
.venv/bin/python -m pytest -q          # 40 tests: scoring, corpus versions, generators, incentives, adversarial miners, validator audit, proofs, gateway

# local chain
podman run -d --name sabi-localnet -p 9944:9944 ghcr.io/opentensor/subtensor-localnet:main
# create a subnet and register hotkeys (scripts/localnet_register.py works around
# the published localnet images lagging the 11.3 SDK; not needed on testnet)

python -m sabi.miner --wallet W --hotkey miner1 --netuid 2 --network ws://127.0.0.1:9944 \
    --port 8091 --external-ip <LAN IP> --mode honest
python -m sabi.validator --wallet W --hotkey owner --netuid 2 --network ws://127.0.0.1:9944
python -m sabi.rescore logs/validator-*.jsonl   # audit scores and weights

# or everything at once (4 miners + validator + on-chain payout + re-score):
scripts/demo.sh <wallet> <netuid>
```


Set `GROQ_API_KEY` (or `SABI_LLM_API_KEY` + `SABI_LLM_BASE_URL`) on the validator to use LLM-paraphrased questions.

## Corpus

`corpus/ng-statutes-v1.json`, SHA-256 `68c53bf6…967c0`: Constitution of Nigeria 1999, Administration of Criminal Justice Act 2015, Police Act 2020, Child's Rights Act 2003, Labour Act, Nigeria Data Protection Act 2023, Cybercrimes Act 2015, Lagos Tenancy Law 2011. Parsed from public PDFs for [Wetin](https://wetin.vercel.app).

## Licence

MIT
