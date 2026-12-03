"""2.0.4: the AI returns an optional subject box (focus) with the tags."""

from __future__ import annotations

import io
import json

import pytest
from PIL import Image

from custom_components.samsung_frame_art_director import ai
from custom_components.samsung_frame_art_director.ai import (
    TAGGING_SCHEMA,
    _normalized_analysis,
    create_analyzer,
)


class _Response:
    status = 200

    def __init__(self, payload):
        self._payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self):
        return self._payload


class _Session:
    def __init__(self, text):
        self.payload = {"candidates": [{"content": {"parts": [{"text": text}]}}]}
        self.json = None

    def post(self, url, *, json, headers, timeout, allow_redirects):
        self.url = url
        self.json = json
        return _Response(self.payload)


def _png(width=4, height=3) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), (10, 20, 30)).save(buffer, "PNG")
    return buffer.getvalue()


TAGS = {"tags": ["heart", "candy cane"], "description": "A heart of candy canes."}
FOCUS = {"box_2d": [0, 317, 706, 692], "subject": "candy canes heart"}


# -- the contract -------------------------------------------------------------


def test_normalized_analysis_accepts_an_optional_focus():
    assert ai._parse_analysis(json.dumps(TAGS)) == (["heart", "candy cane"], "A heart of candy canes.", None)
    tags, description, focus = ai._parse_analysis(json.dumps({**TAGS, "focus": FOCUS}))
    # The two-value form the callers used before 2.0.4 is unchanged.
    assert _normalized_analysis(json.dumps({**TAGS, "focus": FOCUS})) == (tags, description)
    assert tags == ["heart", "candy cane"] and focus == FOCUS


@pytest.mark.parametrize(
    "payload",
    [
        {**TAGS, "subject": "x"},  # unknown key
        {**TAGS, "focus": FOCUS, "extra": 1},
        {"tags": TAGS["tags"], "focus": FOCUS},  # description missing
    ],
)
def test_normalized_analysis_keeps_strict_keys(payload):
    with pytest.raises(ValueError):
        _normalized_analysis(json.dumps(payload))


@pytest.mark.parametrize(
    "bad_focus",
    [
        {"box_2d": [0, 0, 0, 0], "subject": "x"},
        {"box_2d": [0, 0, 2000, 10], "subject": "x"},
        {"box_2d": "nope", "subject": "x"},
        "a string",
        None,
        {"box_2d": [0, 0, 10, 10]},  # no subject is fine? no: subject optional
    ],
)
def test_an_invalid_focus_never_fails_tagging(bad_focus):
    result = ai._analysis_result(
        json.dumps({**TAGS, "focus": bad_focus}), provider="p", model="m", start_time=0.0
    )
    assert result["tags"] == ["heart", "candy cane"]
    if isinstance(bad_focus, dict) and bad_focus.get("box_2d") == [0, 0, 10, 10]:
        assert result["focus"]["box"] == [0.0, 0.0, 0.01, 0.01]
        assert result["focus"]["subject"] == ""
    else:
        assert "focus" not in result


def test_analysis_result_converts_the_focus():
    result = ai._analysis_result(json.dumps({**TAGS, "focus": FOCUS}), provider="p", model="gem", start_time=0.0)
    assert result["focus"]["box"] == [0.317, 0.0, 0.692, 0.706]
    assert result["focus"]["source"] == "ai"
    assert result["focus"]["model"] == "gem"
    assert result["focus"]["subject"] == "candy canes heart"
    assert isinstance(result["focus"]["at"], str)


# -- Gemini ---------------------------------------------------------------------


async def test_gemini_tagging_asks_for_the_focus_box():
    session = _Session(json.dumps({**TAGS, "focus": FOCUS}))
    analyzer, error = create_analyzer("gemini", session=session)
    assert error is None
    result = await analyzer.analyze_image(_png(), "Describe", api_key="k")
    assert result["focus"]["box"] == [0.317, 0.0, 0.692, 0.706]
    config = session.json["generationConfig"]
    schema = config["responseJsonSchema"]
    assert set(schema["properties"]) == {"tags", "description", "focus"}
    assert schema["required"] == ["tags", "description"]
    assert schema["additionalProperties"] is False
    prompt = session.json["contents"][0]["parts"][0]["text"]
    assert "box_2d" in prompt and "0-1000" in prompt
    _assert_focus_wording(prompt)


async def test_gemini_tagging_without_focus_still_works():
    session = _Session(json.dumps(TAGS))
    analyzer, _ = create_analyzer("gemini", session=session)
    result = await analyzer.analyze_image(_png(), "Describe", api_key="k")
    assert result["tags"] == ["heart", "candy cane"] and "focus" not in result


def test_openai_and_anthropic_keep_the_strict_two_key_schema():
    assert set(TAGGING_SCHEMA["properties"]) == {"tags", "description"}
    assert TAGGING_SCHEMA["required"] == ["tags", "description"]


async def test_gemini_focus_only_request():
    session = _Session(json.dumps(FOCUS))
    analyzer, _ = create_analyzer("gemini", model="gemini-3.5-flash-lite", session=session)
    assert analyzer.supports_focus is True
    big = _png(3000, 2160)
    result = await analyzer.analyze_focus(big, api_key="k")
    assert result["focus"]["box"] == [0.317, 0.0, 0.692, 0.706]
    assert result["focus"]["model"] == "gemini-3.5-flash-lite"
    config = session.json["generationConfig"]
    assert set(config["responseJsonSchema"]["properties"]) == {"box_2d", "subject"}
    assert config["temperature"] == 0
    # A downscaled copy (long edge <= 1536) is sent, not the original.
    sent = session.json["contents"][0]["parts"][1]["inline_data"]
    assert sent["mime_type"] == "image/jpeg"
    import base64

    with Image.open(io.BytesIO(base64.b64decode(sent["data"]))) as image:
        assert max(image.size) <= 1536 and image.size == (1536, 1106)


@pytest.mark.parametrize(
    "text",
    [
        json.dumps({"box_2d": [0, 0, 0, 0], "subject": "x"}),
        json.dumps({"box_2d": [0, 317, 706, 692], "subject": "x", "tags": []}),
        "not json",
    ],
)
async def test_gemini_focus_only_rejects_bad_answers(text):
    analyzer, _ = create_analyzer("gemini", session=_Session(text))
    result = await analyzer.analyze_focus(_png(), api_key="k")
    assert "error" in result and "focus" not in result


async def test_other_providers_do_not_support_focus_only():
    for provider in ("openai", "anthropic"):
        analyzer, _ = create_analyzer(provider, session=_Session("{}"))
        assert analyzer.supports_focus is False
        result = await analyzer.analyze_focus(_png(), api_key="k")
        assert "error" in result


def test_downscale_keeps_small_images_and_shrinks_big_ones():
    small = _png(100, 50)
    assert ai.downscale_for_focus(small) == small
    with Image.open(io.BytesIO(ai.downscale_for_focus(_png(2160, 3000)))) as image:
        assert image.size == (1106, 1536)


# -- the curator stores the focus (2.0.4) ---------------------------------------


class _FocusAnalyzer:
    supports_focus = True

    def __init__(self, focus=True):
        self._focus = focus

    async def analyze_image(self, data, prompt, *, api_key):
        result = {"tags": ["heart"], "description": "A heart."}
        if self._focus:
            result["focus"] = {"box": [0.3, 0.0, 0.7, 0.7], "source": "ai", "subject": "heart", "model": "g", "at": "t"}
        return result


def _curator_for(hass, name, api, analyzer):
    from pathlib import Path
    from types import SimpleNamespace

    from custom_components.samsung_frame_art_director.curator import ContentCurator

    inbox = Path(hass.config.path("www", f"{name}-inbox"))
    library = Path(hass.config.path("www", f"{name}-library"))
    inbox.mkdir(parents=True, exist_ok=True)
    (inbox / "art.png").write_bytes(_png(8, 6))
    entry = SimpleNamespace(options={"inbox_dir": str(inbox), "library_dir": str(library), "ai_provider": "gemini", "gemini_api_key": "k"})
    curator = ContentCurator(hass, entry, api)
    curator._build_analyzer = lambda: (analyzer, "k", None)
    return curator


async def test_process_inbox_stores_the_focus(hass):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    api = SimpleNamespace(async_add_local_art=AsyncMock())
    curator = _curator_for(hass, "focus", api, _FocusAnalyzer())
    assert (await curator.async_process_inbox())["count"] == 1
    kwargs = api.async_add_local_art.await_args.kwargs
    assert kwargs["focus"]["box"] == [0.3, 0.0, 0.7, 0.7]


async def test_process_inbox_without_focus_passes_none(hass):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    api = SimpleNamespace(async_add_local_art=AsyncMock())
    curator = _curator_for(hass, "nofocus", api, _FocusAnalyzer(focus=False))
    assert (await curator.async_process_inbox())["count"] == 1
    assert api.async_add_local_art.await_args.kwargs["focus"] is None


async def test_add_and_tag_local_art_write_focus(hass, tmp_path):
    import json as _json

    from custom_components.samsung_frame_art_director.api import SamsungFrameClient

    client = SamsungFrameClient(hass, "1.2.3.4")
    client.set_db_path(str(tmp_path / "art_library_x.db"))
    focus = {"box": [0.3, 0.0, 0.7, 0.7], "source": "ai", "subject": "heart", "model": "g", "at": "t"}
    await client.async_add_local_art("/media/lib/a.jpg", "red", "d", 3000, 2160, 10, focus=focus)
    await client.async_add_local_art("/media/lib/b.jpg", "", "", 3000, 2160, 10)
    assert await client.async_tag_local_art("/media/lib/b.jpg", "blue", "d", focus=focus)
    with client._get_db() as conn:
        rows = {row["name"]: row["focus"] for row in conn.execute("SELECT name, focus FROM local_art")}
    assert _json.loads(rows["a.jpg"]) == focus and _json.loads(rows["b.jpg"]) == focus


def test_both_parsers_reject_duplicate_keys():
    """One module-level _unique_keys guards the tagging and focus-only answers."""
    with pytest.raises(ValueError, match="Duplicate"):
        ai._parse_analysis('{"tags": ["a"], "tags": ["b"], "description": "d"}')
    with pytest.raises(ValueError, match="Duplicate"):
        ai._parse_focus_only('{"box_2d": [0, 0, 1, 1], "box_2d": [0, 0, 2, 2], "subject": "s"}')
    assert not hasattr(ai._parse_analysis, "unique_keys")


def _assert_focus_wording(prompt: str) -> None:
    """The focus instruction that found the whole candy-cane heart in the live probe."""
    assert "16:9" in prompt and "cropped" in prompt
    assert "smallest region that must stay fully visible" in prompt
    assert "keep its meaning" in prompt
    assert "whole object being held, not the hand or wrist" in prompt
    assert "landscape" in prompt
    assert "body parts" in prompt and "background" in prompt and "empty space" in prompt
    assert "[ymin,xmin,ymax,xmax]" in prompt and "0-1000" in prompt


def test_both_prompts_carry_the_cropping_wording():
    _assert_focus_wording(ai._tagging_prompt("Describe this image", focus=True))
    _assert_focus_wording(ai._FOCUS_ONLY_PROMPT)
    # Without focus (OpenAI, Anthropic) the tagging prompt says nothing about it.
    assert "16:9" not in ai._tagging_prompt("Describe this image")


async def test_focus_only_request_sends_the_new_prompt():
    session = _Session(json.dumps(FOCUS))
    analyzer, _ = create_analyzer("gemini", session=session)
    await analyzer.analyze_focus(_png(), api_key="k")
    _assert_focus_wording(session.json["contents"][0]["parts"][0]["text"])
