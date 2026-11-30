"""One-pass clip export (#166): the clip's camera path and its audio chain."""
import pytest

from app.shorts.cutter.render import (
    PEAK_LIMIT, CropPoint, _x_at, audio_filter, clip_crop_points,
)


def test_the_limiter_leaves_room_under_minus_one_dbfs_for_aac():
    assert PEAK_LIMIT < 10 ** (-1 / 20)


def test_a_clip_path_starts_at_zero_with_the_camera_where_it_was():
    points = [CropPoint(0.0, 100, "plan"), CropPoint(10.0, 300, "plan"),
              CropPoint(20.0, 300, "plan"), CropPoint(30.0, 900, "plan")]
    clip = clip_crop_points(points, 5.0, 25.0)
    assert [(p.time, p.x) for p in clip] == [(0.0, 200), (5.0, 300), (15.0, 300)]


def test_x_follows_the_ramp_and_holds_after_the_last_point():
    points = [CropPoint(1.0, 0, "plan"), CropPoint(2.0, 100, "plan")]
    assert _x_at(points, 0.5) == 0
    assert _x_at(points, 1.5) == 50
    assert _x_at(points, 9.0) == 100


def test_audio_fades_are_the_pause_fits_then_the_limiter():
    chain = audio_filter(47.0, 0.3, 0.12)
    assert chain.startswith("afade=t=in:st=0:d=0.300,afade=t=out:st=46.880:d=0.120,")
    assert f"alimiter=limit={PEAK_LIMIT:.4f}:level=false:latency=true" in chain


def test_unknown_fades_use_the_default():
    assert "afade=t=in:st=0:d=0.150" in audio_filter(40.0, None, None)
