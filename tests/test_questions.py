"""LLM question generator, without the network: _ask is replaced by canned model replies."""

import json
import random

from sabi.corpus import Corpus
from sabi.questions import LLMGenerator

C = Corpus.load()


class Canned(LLMGenerator):
    def __init__(self, replies):
        super().__init__(C, random.Random(4), api_key="x", base_url="http://unused", model="openai/gpt-oss-20b")
        self.replies = list(replies)

    def _ask(self, s, style):
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def test_good_question_is_kept_with_its_style():
    t = Canned(["Police don hold my brother since yesterday, dem fit keep am like that?"]).next()
    assert t.generator == "llm" and t.style in ("english", "pidgin")


def test_every_fallback_is_counted_by_reason():
    section = C.get("acja", 14)
    copied = " ".join(section.text.split()[:10])
    g = Canned([TimeoutError(), "Why?", copied])
    g.pick = lambda: section
    a = g.next()  # API failure
    b = g.next()  # too short
    c = g.next()  # copies the statute
    assert (a.generator, b.generator, c.generator) == ("template", "template", "template")
    assert g.fallbacks == {"api: TimeoutError": 1, "too short": 1, "copies the statute": 1}


def test_repeated_model_output_is_cut_in_half(monkeypatch):
    q = "Can my landlord lock me out without a court order?"
    g = LLMGenerator(C, random.Random(1), api_key="x", base_url="http://unused", model="openai/gpt-oss-20b")

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps({"choices": [{"message": {"content": q + q}}]}).encode()

    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: Resp())
    assert g._ask(C.sections[0], "english") == q
