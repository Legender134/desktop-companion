"""End-to-end verification of per-action wide-canvas spell packing and stationary PetWindow anchor."""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw
import pytest
from PySide6.QtCore import QPoint

from shiyi_desktop_pet.animation_catalog import AnimationCatalog
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.pet_window import PetWindow
from tools.pet_pipeline.align import FrameAligner, measure_geometry
from tools.pet_pipeline.pack_and_qa import pack_and_verify
from tools.pet_pipeline.spec import ActionSpec, AlignConfig, AtlasConfig, PetSpec, QaConfig


def _draw_standing_character(
    size: tuple[int, int],
    *,
    body_height: int,
    foot_y: int,
    spell_wingspan: int = 0,
) -> Image.Image:
    """Draw a synthetic transparent character (and optional wide spell aura)."""
    w, h = size
    cx = w // 2
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    if spell_wingspan > 0:
        # Wide Nascent Soul crescent moon + phoenix wings behind the character
        draw.ellipse(
            [cx - spell_wingspan // 2, max(8, foot_y - body_height - 90),
             cx + spell_wingspan // 2, foot_y - body_height // 3],
            fill=(245, 195, 70, 210),
        )

    body_w = max(24, round(body_height * 0.34))
    head_r = max(10, round(body_height * 0.11))
    top_y = foot_y - body_height
    # Body robe
    draw.rectangle(
        [cx - body_w // 2, top_y + head_r * 2, cx + body_w // 2, foot_y],
        fill=(95, 145, 220, 255),
    )
    # Head
    draw.ellipse(
        [cx - head_r, top_y, cx + head_r, top_y + head_r * 2],
        fill=(245, 220, 200, 255),
    )
    return img


def test_wide_canvas_spell_packs_and_keeps_feet_stationary_in_pet_window(
    tmp_path: Path, qapp
) -> None:
    # Simulate 1.5x HD pack matching real nangongwan3d proportions:
    # normal cell 576x744 (logical 384x496), wide cell 1536x864 (logical 1024x576, exact 16:9)
    normal_cell = (576, 744)
    wide_cell = (1536, 864)

    # Normal 9:16 standing master (1080x1920) with realistic envelope headroom (~533px body in 744px HD cell)
    ref_master = _draw_standing_character((1080, 1920), body_height=1000, foot_y=1500)
    idle_frames = [
        _draw_standing_character((1080, 1920), body_height=1000, foot_y=1500)
        for _ in range(4)
    ]
    # Add one hovering envelope frame so idle has realistic headroom (~533px body in 744px HD cell)
    envelope = idle_frames + [_draw_standing_character((1080, 1920), body_height=1000, foot_y=1860)]

    # 16:9 wide spell video frames (1920x1080): Frame 0 is standing master (680px tall),
    # mid frames erupt 1700px wide + 240px above head!
    wide_frames = [
        _draw_standing_character((1920, 1080), body_height=680, foot_y=972, spell_wingspan=0),
        _draw_standing_character((1920, 1080), body_height=680, foot_y=972, spell_wingspan=1200),
        _draw_standing_character((1920, 1080), body_height=680, foot_y=972, spell_wingspan=1700),
        _draw_standing_character((1920, 1080), body_height=680, foot_y=972, spell_wingspan=0),
    ]

    align_cfg = AlignConfig(mode="fixed_camera", top_margin_px=9, bottom_margin_px=6, side_margin_px=9)
    aligner = FrameAligner(
        ref_master,
        normal_cell,
        normal_cell,
        align_cfg,
        envelope_frames=envelope,
    )
    aligned_idle = aligner.align_action(idle_frames)
    aligned_wide = aligner.align_wide_action(wide_frames, wide_cell)

    # 1) Frame 0 of wide spell must match idle body height 1:1 and share exact feet offset above anchorY
    idle_geom = measure_geometry(aligned_idle.frames[0])
    wide_f0_geom = measure_geometry(aligned_wide.frames[0])
    assert abs(wide_f0_geom.height - idle_geom.height) <= 2
    idle_foot_above_anchor = (normal_cell[1] - align_cfg.bottom_margin_px) - idle_geom.footline_y
    wide_foot_above_anchor = (wide_cell[1] - align_cfg.bottom_margin_px) - wide_f0_geom.footline_y
    assert abs(wide_foot_above_anchor - idle_foot_above_anchor) <= 1.5
    assert aligned_wide.metrics.edge_clipped_frames == 0

    # 2) Pack into v4 rowStrips HD pack and verify schema + runtime loader
    spec = PetSpec(
        pet_id="wideSpellTest",
        display_name="宽画幅仙法测试",
        description="Test wide-canvas atlas packing and anchor preservation.",
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        cache_dir=tmp_path / "cache",
        reference_image=None,
        atlas=AtlasConfig(
            cell_width=normal_cell[0],
            cell_height=normal_cell[1],
            columns_per_row=14,
            max_rows_per_atlas=12,
            pixel_ratio=1.5,
            row_strips=True,
        ),
        align=align_cfg,
        qa=QaConfig(max_footline_drift_px=2.0, max_anchor_x_drift_px=2.0, max_area_cv=0.65),
        actions=(
            ActionSpec(name="idle", label="静立", role="idle", frame_count=4, frame_ms=42, loop=True),
            ActionSpec(name="moveRight", label="右飞", role="move", direction="right", copy_from="idle", frame_count=4, frame_ms=42, loop=True),
            ActionSpec(name="moveLeft", label="左飞", role="move", direction="left", mirror_of="moveRight", frame_count=4, frame_ms=42, loop=True),
            ActionSpec(
                name="grandMoonPhoenix",
                label="皓月朱雀诀",
                role="interaction",
                frame_count=4,
                frame_ms=42,
                loop=False,
                allow_vertical_motion=True,
                cell_size=wide_cell,
            ),
        ),
    )

    aligned = {
        "idle": aligned_idle,
        "moveRight": aligned_idle,
        "moveLeft": aligned_idle.mirrored(),
        "grandMoonPhoenix": aligned_wide,
    }
    report = pack_and_verify(spec, aligned, skip_previews=True)
    assert report["schema_ok"], report["schema_errors"]
    assert report["manifest_ok"], report["manifest_errors"]
    assert report["pillow_ok"]
    assert report["qt_webp"]["ok"]
    assert report["all_gates_pass"], report["actions"]
    assert "main" in report["atlases"]
    assert "wide" in report["atlases"]

    # 3) Load into real DesktopCompanion runtime + PetWindow and confirm 0px global feet drift
    pack_dir = spec.output_dir / spec.pet_id
    definition = PetRegistry._load_definition(pack_dir, is_bundled=False)
    catalog = AnimationCatalog.load_definition(definition)
    window = PetWindow(catalog, use_window_mask=False)
    try:
        idle_frame = catalog.rendered_frame("idle", 0)
        wide_frame_0 = catalog.rendered_frame("grandMoonPhoenix", 0)
        wide_frame_peak = catalog.rendered_frame("grandMoonPhoenix", 2)

        window.move(QPoint(500, 300))
        window.set_frame(idle_frame, 100, preserve_anchor=False)
        idle_anchor_global = window.geometry().topLeft() + window._scaled_anchor()
        assert window.width() == 384
        assert window.height() == 496

        window.set_frame(wide_frame_0, 100, preserve_anchor=True)
        wide0_anchor_global = window.geometry().topLeft() + window._scaled_anchor()
        assert window.width() == 1024
        assert window.height() == 576
        assert wide0_anchor_global == idle_anchor_global

        window.set_frame(wide_frame_peak, 100, preserve_anchor=True)
        peak_anchor_global = window.geometry().topLeft() + window._scaled_anchor()
        assert peak_anchor_global == idle_anchor_global

        # Returning to idle snaps back to 384x496 with the exact same feet global pixel
        window.set_frame(idle_frame, 100, preserve_anchor=True)
        returned_anchor_global = window.geometry().topLeft() + window._scaled_anchor()
        assert window.width() == 384
        assert window.height() == 496
        assert returned_anchor_global == idle_anchor_global
    finally:
        window.close()
