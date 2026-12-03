"""Smart crop (2.0.4): focus validation, placement, fingerprint and rendering."""

from __future__ import annotations

import io
import json
import math

import pytest
from PIL import Image

from custom_components.samsung_frame_art_director import crop
from custom_components.samsung_frame_art_director.crop import Placement, place

# -- focus validation --------------------------------------------------------


def test_focus_from_ai_converts_gemini_box_to_fractions():
    focus = crop.focus_from_ai([0, 317, 706, 692], "candy canes heart", "gemini-x", "2026-12-03T00:00:00")
    assert focus == {
        "box": [0.317, 0.0, 0.692, 0.706],
        "source": "ai",
        "subject": "candy canes heart",
        "keep_whole": False,
        "model": "gemini-x",
        "at": "2026-12-03T00:00:00",
    }


@pytest.mark.parametrize(
    "box",
    [
        None,
        [1, 2, 3],
        [0, 0, 0, 10],  # ymin == ymax
        [500, 0, 100, 10],  # ymin > ymax
        [0, 600, 10, 500],  # xmin > xmax
        [-1, 0, 10, 10],
        [0, 0, 1001, 10],
        [0, 0, "10", 10],
        [0, 0, float("nan"), 10],
        [0, 0, float("inf"), 10],
        [True, 0, 10, 10],
        "0,0,10,10",
    ],
)
def test_focus_from_ai_rejects_bad_boxes(box):
    assert crop.focus_from_ai(box, "x", "m", "t") is None


def test_parse_focus_round_trip_and_rejections():
    good = {"box": [0.1, 0.2, 0.5, 0.9], "source": "ai", "subject": "s", "model": "m", "at": "t"}
    assert crop.parse_focus(json.dumps(good)) == good
    manual = {"crop": [0.0, 0.1, 1.0, 0.9], "box": [0.1, 0.2, 0.5, 0.9], "source": "manual"}
    assert crop.parse_focus(json.dumps(manual)) == manual
    whole = {"fit": "blur", "source": "manual"}
    assert crop.parse_focus(json.dumps(whole)) == whole
    for bad in (
        None,
        "",
        "not json",
        "[]",
        json.dumps({"source": "ai"}),  # nothing to use
        json.dumps({"box": [0.5, 0.2, 0.4, 0.9], "source": "ai"}),
        json.dumps({"box": [0.1, 0.2, 0.5, 1.2], "source": "ai"}),
        json.dumps({"box": [0.1, 0.2, 0.5, 0.9], "source": "robot"}),
        json.dumps({"fit": "stretch", "source": "manual"}),
        json.dumps({"crop": [0.0, 0.1, 1.0, 0.9], "source": "ai"}),  # crop is manual only
    ):
        assert crop.parse_focus(bad) is None, bad


def test_manual_and_reset_keep_the_ai_box():
    ai = {"box": [0.1, 0.2, 0.5, 0.9], "source": "ai", "subject": "s", "model": "m", "at": "t"}
    manual = crop.manual_focus(ai, window=[0.0, 0.1, 1.0, 0.9], at="t2")
    assert manual == {
        "box": [0.1, 0.2, 0.5, 0.9],
        "subject": "s",
        "model": "m",
        "source": "manual",
        "crop": [0.0, 0.1, 1.0, 0.9],
        "at": "t2",
    }
    whole = crop.manual_focus(ai, whole=True, at="t3")
    assert whole["fit"] == "blur" and "crop" not in whole and whole["box"] == ai["box"]
    assert crop.reset_focus(manual) == {"box": [0.1, 0.2, 0.5, 0.9], "subject": "s", "model": "m", "source": "ai"}
    assert crop.reset_focus({"crop": [0, 0.1, 1, 0.9], "source": "manual"}) is None
    with pytest.raises(ValueError):
        crop.manual_focus(None, window=[0.5, 0.1, 0.4, 0.9], at="t")
    with pytest.raises(ValueError):
        crop.manual_focus(None, at="t")


# -- placement ---------------------------------------------------------------


def _close(a, b):
    return all(math.isclose(x, y, abs_tol=1e-4) for x, y in zip(a, b, strict=True))


def test_fit_and_crop_modes_keep_their_behaviour():
    assert place(3000, 2160, None, "fit") == Placement("letterbox", None)
    centre = place(3000, 2160, {"box": [0.3, 0, 0.7, 0.7], "source": "ai"}, "crop")
    assert centre.kind == "crop"
    h = (3000 * 9 / 16) / 2160
    assert _close(centre.window, (0.0, (1 - h) / 2, 1.0, (1 + h) / 2))


def test_smart_16_9_is_a_plain_resize():
    assert place(3840, 2160, None, "smart") == Placement("resize", None)
    assert place(3820, 2160, None, "smart").kind == "resize"  # within 1%


def test_smart_box_that_fits_centres_and_clamps():
    # The candy-cane heart: 3000x2160, box y 0..0.706 → window y 0..0.781.
    focus = {"box": [0.317, 0.0, 0.692, 0.706], "source": "ai"}
    result = place(3000, 2160, focus, "smart")
    assert result.kind == "crop"
    h = (3000 * 9 / 16) / 2160
    assert _close(result.window, (0.0, 0.0, 1.0, h))  # centred at 0.353, clamped to the top


def test_smart_wide_image_trims_x_around_the_box():
    focus = {"box": [0.7, 0.2, 0.9, 0.8], "source": "ai"}
    result = place(4000, 1500, focus, "smart")
    w = (1500 * 16 / 9) / 4000
    assert result.kind == "crop"
    assert _close(result.window, (1 - w, 0.0, 1.0, 1.0))  # clamped right


def test_smart_box_too_big_for_the_window_is_shown_whole_only_for_an_artwork():
    # Since the keep_whole decision (2026-12-03) a too-big box blurs only when
    # the AI marks the image as an artwork; otherwise it is cropped (below).
    focus = {"box": [0.1, 0.05, 0.9, 0.95], "source": "ai", "keep_whole": True}
    assert place(3000, 2160, focus, "smart") == Placement("blur", None)


def test_smart_without_focus_uses_the_trim_rule():
    # 3500x2160: trim 1 - 1969/2160 = 8.8% → centre crop.
    small = place(3500, 2160, None, "smart")
    assert small.kind == "crop"
    # 3000x2160: trim 21.9% → blurred sides.
    assert place(3000, 2160, None, "smart") == Placement("blur", None)


def test_smart_manual_crop_wins_forced_to_16_9_and_clamped():
    focus = {"box": [0.3, 0.0, 0.7, 0.7], "source": "manual", "crop": [0.0, 0.5, 1.0, 1.4]}
    result = place(3000, 2160, focus, "smart")
    h = (3000 * 9 / 16) / 2160
    assert result.kind == "crop"
    assert _close(result.window, (0.0, 1 - h, 1.0, 1.0))
    whole = {"source": "manual", "fit": "blur", "box": [0.3, 0.0, 0.7, 0.2]}
    assert place(3000, 2160, whole, "smart") == Placement("blur", None)


def test_unknown_size_falls_back_safely():
    assert place(None, None, None, "smart") == Placement("crop", None)
    assert place(0, 100, None, "fit") == Placement("letterbox", None)


def test_fingerprint_changes_with_the_decision_and_the_mode():
    a = crop.fingerprint(place(3000, 2160, None, "smart"), "smart")
    b = crop.fingerprint(place(3000, 2160, {"box": [0.3, 0, 0.7, 0.7], "source": "ai"}, "smart"), "smart")
    c = crop.fingerprint(place(3000, 2160, None, "fit"), "fit")
    assert len({a, b, c}) == 3
    assert crop.fingerprint(place(3000, 2160, None, "smart"), "smart") == a


# -- rendering ---------------------------------------------------------------


def _image(width, height, color=(200, 40, 40)):
    return Image.new("RGB", (width, height), color)


def test_render_blur_fills_3840x2160_with_a_darker_blurred_background():
    image = Image.new("RGB", (1500, 1080), (240, 240, 240))
    out = crop.render(image, Placement("blur", None))
    assert out.size == (3840, 2160)
    side = out.getpixel((40, 1080))
    centre = out.getpixel((1920, 1080))
    assert centre == pytest.approx((240, 240, 240), abs=3)
    assert side[0] < 200, "the side is the darkened background, not black or the image"
    assert side[0] > 60


def test_render_crop_and_letterbox_and_resize_sizes():
    image = _image(3000, 2160)
    assert crop.render(image, Placement("crop", (0.0, 0.0, 1.0, 0.78))).size == (3840, 2160)
    letter = crop.render(image, Placement("letterbox", None))
    assert letter.size == (3840, 2160) and letter.getpixel((5, 1080)) == (0, 0, 0)
    assert crop.render(_image(1920, 1080), Placement("resize", None)).size == (3840, 2160)


def test_render_crop_window_none_is_the_centre_crop():
    image = Image.new("RGB", (3000, 2160))
    # Top half red, bottom half blue: a centre crop keeps both.
    image.paste((255, 0, 0), (0, 0, 3000, 1080))
    image.paste((0, 0, 255), (0, 1080, 3000, 2160))
    out = crop.render(image, Placement("crop", None))
    assert out.getpixel((1920, 10))[0] > 200 and out.getpixel((1920, 2150))[2] > 200


def test_jpeg_bytes_round_trip():
    data = crop.to_jpeg(_image(3840, 2160))
    with Image.open(io.BytesIO(data)) as im:
        assert im.format == "JPEG" and im.size == (3840, 2160)


# -- keep_whole (2.0.4, live sample decision 2026-12-03) -------------------------

FULL = [0.0, 0.0, 1.0, 1.0]


def test_box_too_big_crops_centred_unless_keep_whole():
    # Textures, patterns, scenes: the AI's box is the whole image; crop anyway.
    texture = {"box": FULL, "source": "ai"}
    result = place(3000, 2160, texture, "smart")
    h = (3000 * 9 / 16) / 2160
    assert result.kind == "crop"
    assert _close(result.window, (0.0, (1 - h) / 2, 1.0, (1 + h) / 2))
    # A full-height box off-centre on x is irrelevant on a narrow image: y centre.
    stocking = {"box": [0.3, 0.0, 0.6, 1.0], "source": "ai", "keep_whole": False}
    assert place(3000, 2160, stocking, "smart").kind == "crop"
    # A wide image, box too wide and right of centre: window centred on the box.
    wide = {"box": [0.3, 0.1, 1.0, 0.9], "source": "ai"}
    w = (1500 * 16 / 9) / 4000
    assert _close(place(4000, 1500, wide, "smart").window, (0.65 - w / 2, 0.0, 0.65 + w / 2, 1.0))
    # An artwork stays whole.
    art = {"box": FULL, "source": "ai", "keep_whole": True}
    assert place(3000, 2160, art, "smart") == Placement("blur", None)
    # An artwork is never cropped, even when its box would fit (decision 2026-12-03).
    fits = {"box": [0.317, 0.0, 0.692, 0.706], "source": "ai", "keep_whole": True}
    assert place(3000, 2160, fits, "smart") == Placement("blur", None)


def test_keep_whole_leaves_the_other_rules_alone():
    marker = {"source": "ai", "none": True, "model": "m", "at": "t"}
    assert place(3000, 2160, marker, "smart").kind == "blur"  # 22% trim, no box
    assert place(3500, 2160, marker, "smart").kind == "crop"  # 8.8% trim
    manual = {"source": "manual", "crop": [0, 0.5, 1, 1.4], "box": FULL, "keep_whole": True}
    assert place(3000, 2160, manual, "smart").kind == "crop"
    whole = {"source": "manual", "fit": "blur", "box": FULL, "keep_whole": False}
    assert place(3000, 2160, whole, "smart") == Placement("blur", None)
    assert place(3000, 2160, {"box": FULL, "source": "ai", "keep_whole": True}, "fit").kind == "letterbox"


def test_keep_whole_changes_the_fingerprint():
    texture = place(3000, 2160, {"box": FULL, "source": "ai"}, "smart")
    art = place(3000, 2160, {"box": FULL, "source": "ai", "keep_whole": True}, "smart")
    assert crop.fingerprint(texture, "smart") != crop.fingerprint(art, "smart")


def test_keep_whole_parsing_and_conversion():
    assert crop.focus_from_ai([0, 0, 1000, 1000], "facade", "m", "t", keep_whole=True)["keep_whole"] is True
    assert crop.focus_from_ai([0, 0, 1000, 1000], "facade", "m", "t")["keep_whole"] is False
    # Not a bool: false, never a rejection.
    assert crop.focus_from_ai([0, 0, 1000, 1000], "x", "m", "t", keep_whole="yes")["keep_whole"] is False
    stored = {"box": FULL, "source": "ai", "keep_whole": True}
    assert crop.parse_focus(json.dumps(stored)) == stored
    odd = crop.parse_focus(json.dumps({"box": FULL, "source": "ai", "keep_whole": "true"}))
    assert odd == {"box": FULL, "source": "ai"}  # a non-bool value is dropped
    # Manual choices and Reset keep the AI's keep_whole.
    manual = crop.manual_focus(stored, window=[0, 0.1, 1, 0.9], at="t2")
    assert manual["keep_whole"] is True
    assert crop.reset_focus(manual)["keep_whole"] is True


def test_keep_whole_always_shows_the_whole_artwork():
    """keep_whole: blurred sides, or a plain resize near 16:9; whatever the box."""
    small_box = {"box": [0.4, 0.4, 0.6, 0.6], "source": "ai", "keep_whole": True}
    # The Hubert Robert case: 3840x1659 lost ~23% of its width to a fitting box.
    assert place(3840, 1659, small_box, "smart") == Placement("blur", None)
    assert place(2333, 2160, small_box, "smart") == Placement("blur", None)
    assert place(3820, 2160, small_box, "smart") == Placement("resize", None)  # within 1%
    no_box = {"source": "ai", "keep_whole": True, "box": [0.0, 0.0, 1.0, 1.0]}
    assert place(3500, 2160, no_box, "smart") == Placement("blur", None)  # even at 8.8% trim
    # A manual crop still overrides it; Crop and Fit modes keep their behaviour.
    manual = {**small_box, "source": "manual", "crop": [0.0, 0.0, 0.6, 1.0]}
    assert place(3840, 1659, manual, "smart").kind == "crop"
    assert place(3840, 1659, small_box, "crop").kind == "crop"
    assert place(3840, 1659, small_box, "fit").kind == "letterbox"
    # keep_whole false: unchanged (fitting box crops around it).
    photo = {**small_box, "keep_whole": False}
    assert place(3840, 1659, photo, "smart").kind == "crop"
