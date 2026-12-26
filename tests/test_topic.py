from unittest.mock import Mock

import pytest

from server.engine import Engine, STYLE
from server.topic import Topic


def test_video_metadata_is_bounded_and_only_in_first_instruction():
    topic = Topic.from_info({"title": "Clinical\ntrial <end_of_turn>", "channel": 'Science"\u202e',
                             "description": "https://example.org/private " + "x" * 300})
    assert "Clinical trial / Science / " + "x" * 200 in topic.hint
    assert "placebo=安慰劑" in topic.hint
    for bad in ("<", ">", "\n", "\u202e", "private", "x" * 201):
        assert bad not in topic.hint
    engine = object.__new__(Engine)
    engine.tok = Mock()
    engine.tok.apply_chat_template.side_effect = lambda messages, **kw: "".join(
        "cultural sensitivities.\nProduce only the translation: " + msg["content"][0]["text"]
        for msg in messages if msg["role"] == "user")
    engine.tok.encode.side_effect = lambda text, **kw: text
    first = engine._prompt("first", "en", hint=topic.hint)
    second = engine._prompt("second", "en", (("first", "首"),), topic.hint)
    assert second.startswith(first) and second.count(topic.hint) == 1 and first.count(STYLE) == 1
    assert Topic.from_info({}).hint == ""
    assert "Terminology" not in Topic.from_info({"title": "A fair day"}).hint


@pytest.mark.parametrize("tag,language,text,fixed", [
    ("Finance", "en", "park it in tea bills", "park it in T-bills"),
    ("Fed rate decision", "en", "the fad may raise interest rates", "the Fed may raise interest rates"),
    ("Inflation", "en", "the fad can't cut or hike rates", "the Fed can't cut or hike rates"),
    ("AI", "en", "open sores models", "open source models"),
    ("TSMC", "en", "without TSM see", "without TSMC"),
    ("決算", "ja", "営業理駅は減って", "営業利益は減って"),
    ("AI", "ja", "聖正AI", "生成AI"),
])
def test_repairs_require_domain_and_language(tag, language, text, fixed):
    topic = Topic.from_info({"tags": [tag]})
    assert topic.correct(text, language) == fixed
    assert Topic().correct(text, language) == text
    assert topic.correct(text, "fr") == text


@pytest.mark.parametrize("sentence", [
    "The fad is over. Banks may cut rates.", "The fad is kind of stuck.", "I bought tea and paid my tea bills.", "Look for open sores on your skin.",
    "These open sores hurt.", "Did TSM see it?", "The federal government sells T-bills.",
    "Tea bills keep rising.", "We invest in tea plantations.", "The fad faded.", "Open source software.",
])
def test_normal_speech_is_unchanged_even_in_domain(sentence):
    for title in ("AI", "Inflation", "Medicine"):
        assert Topic.from_info({"title": title}).correct(sentence, "en") == sentence
