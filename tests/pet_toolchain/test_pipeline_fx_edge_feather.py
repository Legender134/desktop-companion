from pathlib import Path

import numpy as np
from PIL import Image
import pytest

from tools.pet_pipeline import matting
from tools.pet_pipeline.align import feather_effect_edges, fit_end_pose
from tools.pet_pipeline.cli import _matte_images
from tools.pet_pipeline.spec import ActionSpec, EndPoseFit, MattingConfig


def test_cut_optical_trail_tapers_without_changing_an_inset_subject():
    rgba = np.zeros((100, 200, 4), dtype=np.uint8)
    rgba[10:15, :100] = (250, 200, 240, 180)
    rgba[70:85, 4:30] = (80, 60, 30, 255)
    source = Image.fromarray(rgba)
    result = np.asarray(feather_effect_edges(source, (0.1, 0.06)))
    assert result[12, 0, 3] == 0
    assert 0 < result[12, 6, 3] < result[12, 13, 3] < 180
    np.testing.assert_array_equal(result[:, 20:], rgba[:, 20:])
    np.testing.assert_array_equal(result[70:85], rgba[70:85])
    np.testing.assert_array_equal(result[:, :, :3], rgba[:, :, :3])
    np.testing.assert_array_equal(np.asarray(source), rgba)


def test_additive_plate_can_taper_both_axes():
    pixels = np.asarray(feather_effect_edges(Image.new("RGBA", (48, 32), "white"), (0.125, 0.125)))
    assert not pixels[:, [0, -1], 3].any() and not pixels[[0, -1], :, 3].any()
    assert (pixels[4:-4, 6:-6, 3] == 255).all()


@pytest.mark.parametrize("widths", [(0.5, 0.1), (0.2,), (float("nan"), 0), (-0.1, 0)])
def test_effect_feather_rejects_invalid_widths(widths):
    with pytest.raises(ValueError, match="two fractions"):
        ActionSpec("effect", "Effect", "interaction", video=Path("fx.mp4"),
                   overlay_alpha_mode="additive_black", fx_edge_feather=widths)


def test_body_actions_require_an_optical_plate_for_edge_feather():
    with pytest.raises(ValueError, match="optical effect"):
        ActionSpec("idle", "Idle", "idle", video=Path("idle.mp4"), fx_edge_feather=(0.1, 0))


def test_end_pose_registration_preserves_takeoff_and_holds_the_fitted_landing():
    pose = Image.new("RGBA", (100, 100))
    pose.paste((230, 190, 150, 255), (30, 20, 70, 90))
    fit = EndPoseFit(0.8, 0.02, -0.04, 4)
    assert fit_end_pose(pose, 0, fit) is pose
    mid = fit_end_pose(pose, 2, fit).getchannel("A").point(lambda a: 255 if a >= 128 else 0)
    final = fit_end_pose(pose, 4, fit)
    assert mid.getbbox() == (33, 21, 69, 84)
    assert final.getchannel("A").point(lambda a: 255 if a >= 128 else 0).getbbox() == (36, 22, 68, 78)
    assert final.tobytes() == fit_end_pose(pose, 7, fit).tobytes()
    with pytest.raises(ValueError, match="would clip"):
        fit_end_pose(pose, 4, EndPoseFit(1, 0.55, 0, 4))


def test_only_annotated_rescued_frames_recover_optical_light(tmp_path, monkeypatch):
    plate = Image.new("RGB", (64, 96), (128, 128, 128))
    plate.paste((192, 160, 144), (12, 40, 52, 55))
    monkeypatch.setattr(matting, "matte_frame", lambda image, cfg, **kwargs: image.convert("RGBA"))
    kwargs = dict(rescue_detached_fx=True, luminous_glow_clean=True)
    action = ActionSpec("dash", "Dash", "burstMove", video=Path("dash.mp4"), frame_count=2,
                        glow_only_regions={1: ((0.0, 0.0, 1.0, 1.0),)}, **kwargs)
    before = matting.matte_frame_paths_cached([plate, plate], MattingConfig(), tmp_path, "dash", **kwargs)
    after = matting.matte_frame_paths_cached([plate, plate], MattingConfig(), tmp_path, "dash",
                                              glow_only_regions=action.glow_only_regions, **kwargs)
    assert before[0].parent != after[0].parent
    assert before[0].read_bytes() == after[0].read_bytes()
    with Image.open(after[1]) as effect:
        red, green, blue, alpha = effect.getpixel((32, 48))
        assert red == 255 and 126 <= alpha <= 130
        assert effect.getpixel((3, 24))[3] == 0
        restored = Image.alpha_composite(Image.new("RGBA", plate.size, (128, 128, 128)), effect)
        np.testing.assert_allclose(restored.getpixel((32, 48))[:3], plate.getpixel((32, 48)), atol=1)


def test_camera_rotation_about_center_releases_on_landing(tmp_path):
    path = tmp_path / "pose.png"
    pose = Image.new("RGBA", (100, 100))
    pose.paste((180, 80, 30, 255), (59, 38, 65, 44))
    pose.save(path)
    fit = EndPoseFit(1, 0, 0, 2, rotation_degrees=90)
    frames = []
    for frame in _matte_images([path] * 4, start_pose_fit=fit):
        frames.append(frame.copy())
    assert frames[0].getchannel("A").getbbox() == (56, 59, 62, 65)
    assert frames[1].tobytes() == fit_end_pose(pose, 1, fit).tobytes()
    assert frames[2].tobytes() == frames[3].tobytes() == pose.tobytes()
    with pytest.raises(ValueError, match="would clip"):
        fit_end_pose(pose, 2, EndPoseFit(1, 0.5, 0, 2, rotation_degrees=90))


def test_detached_starlight_preserves_the_white_subject_and_tracks_the_mask_bytes(tmp_path):
    plate = Image.new("RGB", (64, 96), (128, 128, 128))
    plate.paste((188, 180, 178), (22, 18, 41, 64))
    plate.paste((162, 162, 162), (48, 38, 54, 44))
    original = plate.convert("RGBA")
    base = tmp_path / "matte.png"
    original.save(base)
    mask = Image.new("L", plate.size)
    mask.paste(255, (20, 16, 43, 66))
    path = tmp_path / "protect.png"
    mask.save(path)

    def recover():
        return matting.recover_exterior_light_cached(
            [plate, plate], [base, base], path, cache_dir=tmp_path, corner_zero_px=1, effect_only_frames={1},
        )

    repaired, unchanged = recover()
    assert unchanged == base
    with Image.open(repaired) as frame:
        assert frame.getpixel((31, 40)) == original.getpixel((31, 40))
        red, green, blue, alpha = frame.getpixel((51, 41))
        assert red == green == blue == 255 and 65 <= alpha <= 71
    mask.paste(255, (47, 37, 55, 45))
    mask.save(path)
    changed_mask = recover()[0]
    assert changed_mask != repaired
    plate.putpixel((51, 41), (192, 192, 192))
    assert recover()[0] != changed_mask
