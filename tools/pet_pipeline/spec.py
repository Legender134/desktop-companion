"""Declarative pet pipeline specification loader."""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from pathlib import Path
import re
from typing import Any

import yaml

NormalizedRegion = tuple[float, float, float, float]
RgbGain = tuple[float, float, float]


def _parse_rgb_gain(value: Any, field_name: str) -> RgbGain:
    message = f"{field_name} must contain three finite positive RGB gains"
    if not isinstance(value, (list, tuple)) or len(value) != 3 or any(
        type(channel) not in (int, float) for channel in value
    ):
        raise ValueError(message)
    try:
        red, green, blue = (float(channel) for channel in value)
    except OverflowError as error:
        raise ValueError(message) from error
    if any(not math.isfinite(channel) or channel <= 0 for channel in (red, green, blue)):
        raise ValueError(message)
    return red, green, blue


def validate_pet_id(pet_id: str) -> None:
    if not isinstance(pet_id, str) or re.fullmatch(r"[a-z][A-Za-z0-9]{0,63}", pet_id) is None:
        raise ValueError("pet id must start with a lowercase ASCII letter and contain at most 64 ASCII letters or digits")


def validate_sample_frames(indices: Any, count: int) -> tuple[int, ...]:
    if not isinstance(indices, (list, tuple)) or len(indices) != count or not indices:
        raise ValueError("sample_frames must contain frame_count indices")
    if any(type(i) is not int or i < 0 for i in indices) or any(b <= a for a, b in zip(indices, indices[1:])):
        raise ValueError("sample_frames indices must be increasing nonnegative integers")
    return tuple(indices)


@dataclass(frozen=True)
class AtlasConfig:
    cell_width: int = 288
    cell_height: int = 416
    columns_per_row: int = 8
    webp_quality: int = 92
    webp_lossless: bool = False
    highres_preview_size: tuple[int, int] = (320, 480)
    max_rows_per_atlas: int = 30
    pixel_ratio: float = 1.0
    row_strips: bool = False


@dataclass(frozen=True)
class MattingConfig:
    model_name: str = "isnet-anime"
    alpha_floor: int = 16
    bg_color_tol: float = 28.0
    bg_semi_alpha_cap: int = 215
    despill_strength: float = 0.85
    min_component_area_ratio: float = 0.0015
    corner_zero_px: int = 4


@dataclass(frozen=True)
class AlignConfig:
    mode: str = "fixed_camera"  # fixed_camera | per_frame_anchor
    top_margin_px: int = 14
    bottom_margin_px: int = 8
    side_margin_px: int = 12
    height_drift_correction: bool = True
    max_scale_adjustment: float = 0.08


@dataclass(frozen=True)
class QaConfig:
    max_footline_drift_px: float = 1.5
    max_anchor_x_drift_px: float = 1.5
    max_area_cv: float = 0.25
    allow_edge_clipped_frames: int = 0


@dataclass(frozen=True)
class EndPoseFit:
    """Source-space registration reached at settle_frame, then held."""
    scale: float
    offset_x: float
    offset_y: float
    settle_frame: int
    start_frame: int = 0
    rotation_degrees: float = 0.0


def _pose_fit(cfg: dict[str, Any], action_name: str, field_name: str) -> EndPoseFit | None:
    fit = cfg.get(field_name)
    if fit is None:
        return None
    where = f"actions.{action_name}.{field_name}"
    required = {"scale", "offset_x", "offset_y", "settle_frame"}
    if not isinstance(fit, dict) or not required <= fit.keys() or fit.keys() - required - {"start_frame", "rotation_degrees"}:
        raise ValueError(f"{where} requires scale, offset_x, offset_y and settle_frame")
    if any(type(fit[k]) not in (float, int) or not math.isfinite(fit[k]) for k in ("scale", "offset_x", "offset_y")):
        raise ValueError(f"{where} requires finite scale and offsets")
    rotation = fit.get("rotation_degrees", 0.0)
    if type(rotation) not in (int, float) or not math.isfinite(rotation):
        raise ValueError(f"{where}.rotation_degrees must be finite")
    start, end = fit.get("start_frame", 0), fit["settle_frame"]
    if (fit["scale"] <= 0 or type(start) is not int or type(end) is not int
            or not 0 <= start < end < int(cfg.get("frame_count", 16))):
        raise ValueError(f"{where} requires positive scale and ordered start and settle frames inside the action")
    if not cfg.get("video") or cfg.get("mirror_of") or cfg.get("copy_from"):
        raise ValueError(f"{where} requires a video with its own source frames")
    return EndPoseFit(**fit)


@dataclass(frozen=True)
class ActionSpec:
    name: str
    label: str
    role: str  # idle | move | interaction | burstMove | gaze
    direction: str | None = None  # left | right
    video: Path | None = None
    mirror_of: str | None = None
    copy_from: str | None = None
    flip_horizontal: bool = False
    frame_count: int = 16
    frame_ms: int | None = 120
    frame_durations: tuple[int, ...] | None = None
    trim_start_sec: float = 0.0
    trim_end_sec: float = 0.0
    loop: bool | None = None
    loop_close: bool = True
    repeat_count: int | None = None
    hold_ms: int | None = None
    autoplay_weight: int | None = None
    cooldown_ms: int | None = None
    autoplay_group: str | None = None
    takeoff_action: str | None = None
    land_action: str | None = None
    show_in_menu: bool = True
    include_in_showcase: bool | None = None
    allow_vertical_motion: bool = False
    audio: bool = False
    audio_file: Path | None = None
    audio_volume: float = 0.85
    audio_loop: bool = False
    min_distance: int | None = None
    travel_start_frame: int | None = None
    travel_end_frame: int | None = None
    travel_distance_ratio: float | None = None
    max_vertical_ratio: float | None = None
    rescue_detached_fx: bool = False
    rescue_optical_fx: bool = False
    luminous_glow_clean: bool = False
    opaque_glow_regions: tuple[NormalizedRegion, ...] = ()
    recover_luminous_trails: bool = False
    planted_foot_region: NormalizedRegion | None = None  # normalized source video
    glow_only_regions: dict[int, tuple[NormalizedRegion, ...]] = field(default_factory=dict)
    overlay_alpha_mode: str | None = None
    warm_rgb_gain: RgbGain | None = None
    warm_rgb_gain_end: RgbGain | None = None
    fx_edge_feather: tuple[float, float] | None = None
    end_pose_fit: EndPoseFit | None = None
    sample_frames: tuple[int, ...] | None = None
    stabilize_body_motion: bool = False
    start_pose_fit: EndPoseFit | None = None
    glow_subject_mask: Path | None = None
    cell_size: tuple[int, int] | None = None
    anchor_bottom_pad_px: int = 0

    def __post_init__(self) -> None:
        if type(self.rescue_optical_fx) is not bool:
            raise ValueError(f"actions.{self.name}.rescue_optical_fx must be a boolean")
        if self.rescue_optical_fx and (
            not self.video or self.mirror_of or self.copy_from
            or self.rescue_detached_fx or self.recover_luminous_trails
        ):
            raise ValueError(f"actions.{self.name}.rescue_optical_fx requires its own video and a single rescue method")
        if self.glow_subject_mask is not None and not (
            self.video and self.luminous_glow_clean and self.rescue_detached_fx
        ):
            raise ValueError(f"actions.{self.name}.glow_subject_mask requires a cleaned video with detached effects")
        if type(self.stabilize_body_motion) is not bool:
            raise ValueError(f"actions.{self.name}.stabilize_body_motion must be a boolean")
        if self.stabilize_body_motion and (
            self.video is None or self.mirror_of or self.copy_from
            or self.overlay_alpha_mode or self.planted_foot_region
        ):
            raise ValueError(
                f"actions.{self.name}.stabilize_body_motion requires its own body video "
                "and no planted_foot_region"
            )
        if self.sample_frames is not None:
            if self.video is None or self.mirror_of or self.copy_from:
                raise ValueError(f"actions.{self.name}.sample_frames requires a video with its own frames")
            object.__setattr__(self, "sample_frames", validate_sample_frames(self.sample_frames, self.frame_count))
        if not isinstance(self.name, str) or re.fullmatch(r"[a-z][A-Za-z0-9-]{0,63}", self.name) is None:
            raise ValueError(f"invalid action id: {self.name!r}")
        if self.opaque_glow_regions and not self.luminous_glow_clean:
            raise ValueError(f"actions.{self.name}.opaque_glow_regions requires luminous_glow_clean")
        if self.recover_luminous_trails and (not self.luminous_glow_clean or self.rescue_detached_fx):
            raise ValueError(f"actions.{self.name}.recover_luminous_trails requires luminous_glow_clean and a single rescue method")
        if self.glow_only_regions and not (
            self.recover_luminous_trails or (self.rescue_detached_fx and self.luminous_glow_clean)
        ):
            raise ValueError(f"actions.{self.name}.glow_only_regions requires luminous trail recovery or cleaned detached FX")

        gain_fields = ("warm_rgb_gain", "warm_rgb_gain_end")
        for field_name in gain_fields:
            value = getattr(self, field_name)
            if value is not None:
                gain = _parse_rgb_gain(value, f"actions.{self.name}.{field_name}")
                object.__setattr__(self, field_name, gain)
        if self.warm_rgb_gain_end is not None and self.warm_rgb_gain is None:
            raise ValueError(f"actions.{self.name}.warm_rgb_gain_end requires warm_rgb_gain")
        if self.warm_rgb_gain is not None and (self.video is None or self.mirror_of or self.copy_from):
            raise ValueError(f"actions.{self.name}.warm_rgb_gain requires a video action with its own frames")

        if self.fx_edge_feather is not None:
            widths = self.fx_edge_feather
            if not isinstance(widths, (list, tuple)) or len(widths) != 2 or any(
                type(v) not in (float, int) or not 0 <= v < 0.5 for v in widths
            ):
                raise ValueError(f"actions.{self.name}.fx_edge_feather requires two fractions in [0, 0.5)")
            if self.video is None or not (self.overlay_alpha_mode or self.luminous_glow_clean):
                raise ValueError(f"actions.{self.name}.fx_edge_feather requires a video with an optical effect")
            object.__setattr__(self, "fx_edge_feather", tuple(float(v) for v in widths))

        if self.cell_size is not None:
            cs = self.cell_size
            if (
                not isinstance(cs, (list, tuple))
                or len(cs) != 2
                or any(type(v) is not int or not 1 <= v <= 16383 for v in cs)
            ):
                raise ValueError(f"actions.{self.name}.cell_size must be [width, height] positive integers <= 16383")
            object.__setattr__(self, "cell_size", (int(cs[0]), int(cs[1])))

        if self.overlay_alpha_mode not in (None, "additive_black", "cosmic_domain"):
            raise ValueError(f"actions.{self.name}.overlay_alpha_mode must be additive_black or cosmic_domain")
        if self.overlay_alpha_mode and (
            self.rescue_detached_fx or self.rescue_optical_fx or self.luminous_glow_clean or self.planted_foot_region
        ):
            raise ValueError(f"actions.{self.name} cannot combine overlay alpha with body matting or alignment settings")


@dataclass(frozen=True)
class FormTransitionEffectSpec:
    action: str
    swap_frame: int


@dataclass(frozen=True)
class PetSpec:
    pet_id: str
    display_name: str
    description: str
    base_dir: Path
    output_dir: Path
    cache_dir: Path
    reference_image: Path | None
    atlas: AtlasConfig = field(default_factory=AtlasConfig)
    matting: MattingConfig = field(default_factory=MattingConfig)
    align: AlignConfig = field(default_factory=AlignConfig)
    qa: QaConfig = field(default_factory=QaConfig)
    actions: tuple[ActionSpec, ...] = ()
    default_form: str = "default"
    gaze_anchor_ratio: dict[str, float] | None = None
    forms: dict[str, Any] | None = None
    transformations: dict[str, Any] | None = None
    sequences: dict[str, Any] | None = None
    cooldown_groups: dict[str, Any] | None = None
    digit_shortcuts: dict[str, str] | None = None
    form_transition_effect: FormTransitionEffectSpec | None = None
    form_rotation: str | None = None
    burst_footprint_width: int | None = None

    def __post_init__(self) -> None:
        validate_pet_id(self.pet_id)
        if self.burst_footprint_width is not None and (
            type(self.burst_footprint_width) is not int or not 1 <= self.burst_footprint_width <= 16384
        ):
            raise ValueError("burst_footprint_width must be an integer from 1 to 16384")
        if self.form_rotation not in (None, "hubDefault", "peerUniform"):
            raise ValueError("form_rotation.mode must be hubDefault or peerUniform")
        if self.form_transition_effect is not None:
            effect = self.form_transition_effect
            action = next((item for item in self.actions if item.name == effect.action), None)
            if action is None:
                raise ValueError("form_transition_effect.action references an unknown action")
            if action.stabilize_body_motion:
                raise ValueError(f"actions.{action.name}.stabilize_body_motion requires a body video")
            if type(effect.swap_frame) is not int or not 0 <= effect.swap_frame <= 599:
                raise ValueError("form_transition_effect.swap_frame must be an integer from 0 to 599")

    @property
    def transition_effect_action(self) -> str | None:
        return self.form_transition_effect.action if self.form_transition_effect is not None else None

    def is_overlay_action(self, action: ActionSpec) -> bool:
        return action.overlay_alpha_mode is not None or action.name == self.transition_effect_action


def _resolve(base_dir: Path, raw: str | None) -> Path | None:
    if not raw:
        return None
    p = Path(raw)
    return p if p.is_absolute() else (base_dir / p).resolve()


def _parse_opaque_glow_regions(value: Any, action_name: str) -> tuple[NormalizedRegion, ...]:
    field_name = f"actions.{action_name}.opaque_glow_regions"
    if not isinstance(value, list):
        raise ValueError(f"{field_name} must be a list of normalized [left, top, right, bottom] rectangles")
    return tuple(_normalized_region(region, f"{field_name} entries") for region in value)


def _normalized_region(region: Any, field_name: str) -> NormalizedRegion:
    if not isinstance(region, list) or len(region) != 4 or any(type(v) not in (int, float) for v in region):
        raise ValueError(f"{field_name} must be numeric [left, top, right, bottom] rectangles")
    left, top, right, bottom = region
    if not (0 <= left < right <= 1 and 0 <= top < bottom <= 1):
        raise ValueError(f"{field_name} require 0 <= left < right <= 1 and 0 <= top < bottom <= 1")
    return float(left), float(top), float(right), float(bottom)


def _frame_glow_regions(value: Any, name: str, count: int) -> dict[int, tuple[NormalizedRegion, ...]]:
    field_name = f"actions.{name}.glow_only_regions"
    if not isinstance(value, dict):
        raise ValueError(f"{field_name} must map sampled frame indices to rectangle lists")
    regions = {}
    for index, boxes in value.items():
        if type(index) is not int or not 0 <= index < count or not isinstance(boxes, list):
            raise ValueError(f"{field_name} requires an in-range frame index and a rectangle list")
        regions[index] = tuple(_normalized_region(box, field_name) for box in boxes)
    return regions


def _load_transition_effect(data: dict[str, Any]) -> FormTransitionEffectSpec | None:
    if "form_transition_effect" not in data:
        return None
    entry = data["form_transition_effect"]
    if not isinstance(entry, dict) or set(entry) != {"action", "swap_frame"}:
        raise ValueError("form_transition_effect must contain action and swap_frame")
    if not isinstance(entry["action"], str):
        raise ValueError("form_transition_effect.action must name an action")
    return FormTransitionEffectSpec(entry["action"], entry["swap_frame"])


def _load_form_rotation(data: dict[str, Any]) -> str | None:
    if "form_rotation" not in data:
        return None
    entry = data["form_rotation"]
    if not isinstance(entry, dict) or set(entry) != {"mode"} or not isinstance(entry["mode"], str):
        raise ValueError("form_rotation must contain a mode")
    return entry["mode"]


def load_spec(spec_path: str | Path) -> PetSpec:
    path = Path(spec_path).resolve()
    base_dir = path.parent
    data: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))

    atlas_raw = data.get("atlas", {})
    atlas_defaults = AtlasConfig()
    cell_w = int(atlas_raw.get("cell_width", atlas_defaults.cell_width))
    cell_h = int(atlas_raw.get("cell_height", atlas_defaults.cell_height))
    hr = atlas_raw.get("highres_preview_size", [320, 480])
    atlas = AtlasConfig(
        cell_width=cell_w,
        cell_height=cell_h,
        columns_per_row=int(atlas_raw.get("columns_per_row", 8)),
        webp_quality=int(atlas_raw.get("webp_quality", 92)),
        webp_lossless=bool(atlas_raw.get("webp_lossless", False)),
        highres_preview_size=(int(hr[0]), int(hr[1])),
        max_rows_per_atlas=int(atlas_raw.get("max_rows_per_atlas", atlas_defaults.max_rows_per_atlas)),
        pixel_ratio=float(atlas_raw.get("pixel_ratio", atlas_defaults.pixel_ratio)),
        row_strips=bool(atlas_raw.get("row_strips", atlas_defaults.row_strips)),
    )

    mat_raw = data.get("matting", {})
    matting = MattingConfig(
        model_name=str(mat_raw.get("model_name", "isnet-anime")),
        alpha_floor=int(mat_raw.get("alpha_floor", 16)),
        bg_color_tol=float(mat_raw.get("bg_color_tol", 28.0)),
        bg_semi_alpha_cap=int(mat_raw.get("bg_semi_alpha_cap", 215)),
        despill_strength=float(mat_raw.get("despill_strength", 0.85)),
        min_component_area_ratio=float(mat_raw.get("min_component_area_ratio", 0.0015)),
        corner_zero_px=int(mat_raw.get("corner_zero_px", 4)),
    )

    align_raw = data.get("align", {})
    align_defaults = AlignConfig()
    align = AlignConfig(
        mode=str(align_raw.get("mode", "fixed_camera")),
        top_margin_px=int(align_raw.get("top_margin_px", align_defaults.top_margin_px)),
        bottom_margin_px=int(align_raw.get("bottom_margin_px", align_defaults.bottom_margin_px)),
        side_margin_px=int(align_raw.get("side_margin_px", align_defaults.side_margin_px)),
        height_drift_correction=bool(align_raw.get("height_drift_correction", True)),
        max_scale_adjustment=float(align_raw.get("max_scale_adjustment", 0.08)),
    )

    qa_raw = data.get("qa", {})
    qa = QaConfig(
        max_footline_drift_px=float(qa_raw.get("max_footline_drift_px", 1.5)),
        max_anchor_x_drift_px=float(qa_raw.get("max_anchor_x_drift_px", 1.5)),
        max_area_cv=float(qa_raw.get("max_area_cv", 0.25)),
        allow_edge_clipped_frames=int(qa_raw.get("allow_edge_clipped_frames", 0)),
    )

    actions: list[ActionSpec] = []
    for name, cfg in data.get("actions", {}).items():
        durs = cfg.get("frame_durations")
        frame_durations = tuple(int(v) for v in durs) if durs is not None else None
        frame_ms = None if frame_durations is not None else int(cfg.get("frame_ms", 120))
        actions.append(
            ActionSpec(
                name=name,
                label=str(cfg["label"]),
                role=str(cfg["role"]),
                direction=cfg.get("direction"),
                video=_resolve(base_dir, cfg.get("video")),
                mirror_of=cfg.get("mirror_of"),
                copy_from=cfg.get("copy_from"),
                flip_horizontal=bool(cfg.get("flip_horizontal", False)),
                frame_count=int(cfg.get("frame_count", 16)),
                frame_ms=frame_ms,
                frame_durations=frame_durations,
                trim_start_sec=float(cfg.get("trim_start_sec", 0.0)),
                trim_end_sec=float(cfg.get("trim_end_sec", 0.0)),
                loop=cfg.get("loop"),
                loop_close=bool(cfg.get("loop_close", True)),
                repeat_count=cfg.get("repeat_count"),
                hold_ms=cfg.get("hold_ms"),
                autoplay_weight=cfg.get("autoplay_weight"),
                cooldown_ms=cfg.get("cooldown_ms"),
                autoplay_group=cfg.get("autoplay_group"),
                takeoff_action=cfg.get("takeoff_action"),
                land_action=cfg.get("land_action"),
                show_in_menu=bool(cfg.get("show_in_menu", cfg["role"] != "gaze")),
                include_in_showcase=cfg.get("include_in_showcase"),
                allow_vertical_motion=bool(cfg.get("allow_vertical_motion", False)),
                stabilize_body_motion=cfg.get("stabilize_body_motion", False),
                audio=bool(cfg.get("audio", False)),
                audio_file=_resolve(base_dir, cfg.get("audio_file")),
                audio_volume=float(cfg.get("audio_volume", 0.85)),
                audio_loop=bool(cfg.get("audio_loop", False)),
                min_distance=cfg.get("min_distance"),
                travel_start_frame=cfg.get("travel_start_frame"),
                travel_end_frame=cfg.get("travel_end_frame"),
                travel_distance_ratio=cfg.get("travel_distance_ratio"),
                max_vertical_ratio=cfg.get("max_vertical_ratio"),
                rescue_detached_fx=bool(cfg.get("rescue_detached_fx", False)),
                rescue_optical_fx=cfg.get("rescue_optical_fx", False),
                luminous_glow_clean=bool(cfg.get("luminous_glow_clean", False)),
                opaque_glow_regions=_parse_opaque_glow_regions(cfg.get("opaque_glow_regions", []), name),
                recover_luminous_trails=bool(cfg.get("recover_luminous_trails", False)),
                glow_only_regions=_frame_glow_regions(cfg.get("glow_only_regions", {}), name, int(cfg.get("frame_count", 16))),
                overlay_alpha_mode=cfg.get("overlay_alpha_mode"),
                warm_rgb_gain=cfg.get("warm_rgb_gain"),
                warm_rgb_gain_end=cfg.get("warm_rgb_gain_end"),
                fx_edge_feather=cfg.get("fx_edge_feather"),
                end_pose_fit=_pose_fit(cfg, name, "end_pose_fit"),
                start_pose_fit=_pose_fit(cfg, name, "start_pose_fit"),
                glow_subject_mask=_resolve(base_dir, cfg.get("glow_subject_mask")),
                cell_size=cfg.get("cell_size"),
                anchor_bottom_pad_px=int(cfg.get("anchor_bottom_pad_px", 0)),
                sample_frames=cfg.get("sample_frames"),
                planted_foot_region=(
                    _normalized_region(cfg["planted_foot_region"], f"actions.{name}.planted_foot_region")
                    if "planted_foot_region" in cfg else None
                ),
            )
        )

    output_dir = _resolve(base_dir, data.get("output_dir", "out"))
    cache_dir = _resolve(base_dir, data.get("cache_dir", "cache"))
    assert output_dir is not None and cache_dir is not None

    return PetSpec(
        pet_id=data["id"],
        display_name=str(data["display_name"]),
        description=str(data.get("description", "")),
        base_dir=base_dir,
        output_dir=output_dir,
        cache_dir=cache_dir,
        reference_image=_resolve(base_dir, data.get("reference_image")),
        atlas=atlas,
        matting=matting,
        align=align,
        qa=qa,
        actions=tuple(actions),
        default_form=str(data.get("default_form", "default")),
        gaze_anchor_ratio=data.get("gaze_anchor_ratio"),
        forms=data.get("forms"),
        transformations=data.get("transformations"),
        sequences=data.get("sequences"),
        cooldown_groups=data.get("cooldown_groups"),
        digit_shortcuts=data.get("digit_shortcuts"),
        form_transition_effect=_load_transition_effect(data),
        form_rotation=_load_form_rotation(data),
        burst_footprint_width=data.get("burst_footprint_width"),
    )
