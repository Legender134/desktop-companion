"""Discover safe data-only desktop-pet packs."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING

from .addon_pack import apply_addon_pack, discover_pet_addon_dirs
from ._animation_atlas import _inspect_atlases
from ._pet_manifest import _load_manifest
from ._pet_pack_files import _MANIFEST_NAME, _read_manifest, is_valid_pet_id
from .async_preloader import DecodeBudgetBusy
from .models import PetDefinition
from .render_resources import is_render_budget_error
from .ui.previews import PetPreviewStore, _PreviewSource

if TYPE_CHECKING:
    from PySide6.QtGui import QImage

    from ._animation_atlas import _AtlasInspection
    from .animation_catalog import AnimationCatalog
    from .render_resources import PackRevision, SharedRenderResources


_PACK_ERRORS = (OSError, TypeError, ValueError, DecodeBudgetBusy)
_ADDON_ERRORS = (*_PACK_ERRORS, OverflowError, RecursionError)


@dataclass(frozen=True)
class PetLoadIssue:
    pet_directory: Path
    message: str


@dataclass(frozen=True)
class PetRegistrySnapshot:
    pets: tuple[PetDefinition, ...]
    issues: tuple[PetLoadIssue, ...]
    scan_complete: bool = True
    unavailable_pet_ids: frozenset[str] = frozenset()
    previews: PetPreviewStore = field(default_factory=PetPreviewStore, repr=False, compare=False)
    _inspections: Mapping[Path, _AtlasInspection] = field(default_factory=dict, repr=False, compare=False)
    incomplete_addon_pet_ids: frozenset[str] = frozenset()

    @property
    def choices(self) -> tuple[tuple[str, str], ...]:
        return tuple((pet.pet_id, pet.display_name) for pet in self.pets)

    def preparation_directories(self, pet: PetDefinition) -> frozenset[Path]:
        """Paths that catalog inspection and opening-frame preparation may read."""
        inspection = self._inspections.get(pet.manifest_path)
        if inspection is not None:
            return frozenset(inspection.revision.asset_directories)
        directories = {pet.manifest_path.parent}
        for atlas in pet.atlases:
            directories.add(atlas.path.parent)
            directories.update(path.parent for path in atlas.row_strips)
        return frozenset(directory.resolve() for directory in directories)

    @property
    def inspected_revisions(self) -> tuple[PackRevision, ...]:
        return tuple(self._inspections[pet.manifest_path].revision for pet in self.pets
                     if pet.manifest_path in self._inspections)

    def matches_revision(self, pet: PetDefinition, revision: PackRevision | None) -> bool:
        """Compare inspected content, independent of the runtime's reload epoch."""
        inspection = self._inspections.get(pet.manifest_path)
        return (revision is not None and inspection is not None and self.by_id(pet.pet_id) == pet
                and inspection.revision == replace(revision, reload_epoch=0))

    def opening_memory_bytes(self, pet: PetDefinition, form_id: str, scale: int, dpr: float) -> tuple[int, int]:
        """Estimate the displayed opening and the source images needed to decode it."""
        form = next((item for item in pet.forms if item.key == form_id), None)
        if form is None:
            form = next(item for item in pet.forms if item.key == pet.default_form)
        action = next(item for item in pet.actions if item.action_id == form.idle_action)
        sources = {layer.atlas_id for layer in action.layers}
        sources.add(pet.icon_atlas or pet.atlases[0].key)
        inspection = self._inspections.get(pet.manifest_path)
        dimensions = inspection[0] if inspection is not None else {}
        scratch = 0
        cell = 0
        for atlas in pet.atlases:
            if atlas.key in sources:
                width, height = dimensions.get(atlas.key, (atlas.cell_width, atlas.cell_height))
                encoded = getattr(inspection, "encoded_bytes", {})
                path = atlas.row_strips[0] if atlas.row_strips else atlas.path
                scratch += width * (atlas.cell_height if atlas.row_strips else height) * 4 + encoded.get(path, 0)
                cell = max(cell, atlas.cell_width * atlas.cell_height * 4)
        ratio = action.pixel_ratio or pet.pixel_ratio
        return int(cell * (scale / 100 * dpr / ratio) ** 2), scratch

    def by_id(self, pet_id: str) -> PetDefinition | None:
        requested = str(pet_id)
        exact = next((pet for pet in self.pets if pet.pet_id == requested), None)
        if exact is not None:
            return exact
        normalized = requested.lower()
        return next(
            (
                pet
                for pet in self.pets
                if pet.pet_id == normalized
            ),
            None,
        )


class PetRegistry:
    """Combine immutable bundled pets with validated per-user pet packs."""

    def __init__(
        self,
        bundled_root: Path,
        user_root: Path | None,
        *,
        validator: Callable[[PetDefinition], object] | None = None,
        logger: logging.Logger | None = None,
        preview_cache_dir: Path | None = None,
        hd_root: Path | None = None,
        hd_enabled_supplier: Callable[[], frozenset[str]] | None = None,
        uhd_root: Path | None = None,
        uhd_enabled_supplier: Callable[[], frozenset[str]] | None = None,
        addon_root: Path | None = None,
    ) -> None:
        self.bundled_root = Path(bundled_root)
        self.user_root = Path(user_root) if user_root is not None else None
        self.hd_root = Path(hd_root) if hd_root is not None else None
        self._hd_enabled_supplier = hd_enabled_supplier
        self.uhd_root = Path(uhd_root) if uhd_root is not None else None
        self._uhd_enabled_supplier = uhd_enabled_supplier
        self.addon_root = Path(addon_root) if addon_root is not None else None
        self._validator = validator
        self._logger = logger or logging.getLogger(__name__)
        self._preview_cache_dir = preview_cache_dir
        self.render_resources: SharedRenderResources | None = None
        self._snapshot = PetRegistrySnapshot((), ())

    @property
    def snapshot(self) -> PetRegistrySnapshot:
        return self._snapshot

    def set_storage_roots(
        self,
        user_root: Path | None,
        hd_root: Path | None,
        uhd_root: Path | None,
        addon_root: Path | None = None,
    ) -> None:
        self.user_root = Path(user_root) if user_root is not None else None
        self.hd_root = Path(hd_root) if hd_root is not None else None
        self.uhd_root = Path(uhd_root) if uhd_root is not None else None
        if addon_root is not None:
            self.addon_root = Path(addon_root)

    def refresh(self) -> PetRegistrySnapshot:
        snapshot, _ = self._scan(None)
        self.publish_snapshot(snapshot)
        return snapshot

    def refresh_with_selected(
        self, preferred_ids: tuple[str, ...], *, publish: bool = True, validate_all: bool = False,
        hd_enabled: frozenset[str] | None = None,
        uhd_enabled: frozenset[str] | None = None,
        excluded_directories: frozenset[Path] = frozenset(),
    ) -> tuple[PetRegistrySnapshot, object | None]:
        """Return the snapshot and the selected pack's validator result.

        Prefer the supplied IDs in order, then the first valid pack. Validator
        results are released during the scan unless selected for the caller.
        Use publish=False to stage the snapshot until the selected pet is ready.
        A preview cache without a custom validator enables selecting a catalog
        after header validation, with unused packs' preview decodes deferred.
        Use validate_all=True to eagerly validate every icon during manual refresh.
        """
        snapshot, result = self._scan(tuple(str(pet_id) for pet_id in preferred_ids),
                                      validate_all=validate_all, enabled_hd=hd_enabled,
                                      enabled_uhd=uhd_enabled, excluded_directories=excluded_directories)
        if publish:
            self.publish_snapshot(snapshot)
        return snapshot, result

    def publish_snapshot(self, snapshot: PetRegistrySnapshot) -> None:
        """Publish a staged snapshot after the caller accepts its selected pack."""
        self._snapshot = snapshot

    def _scan(
        self, preferred_ids: tuple[str, ...] | None, *, validate_all: bool = False,
        enabled_hd: frozenset[str] | None = None,
        enabled_uhd: frozenset[str] | None = None,
        excluded_directories: frozenset[Path] = frozenset(),
    ) -> tuple[PetRegistrySnapshot, object | None]:
        pets: list[PetDefinition] = []
        issues: list[PetLoadIssue] = []
        seen: set[str] = set()
        cache_dir = (
            self._preview_cache_dir
            if preferred_ids is not None and self._validator is None else None
        )
        defer_previews = cache_dir is not None and not validate_all
        previews = PetPreviewStore(cache_dir)
        inspections: dict[Path, _AtlasInspection] = {}
        seen_manifests: set[Path] = set()
        deferred_duplicate_icons: dict[Path, str] = {}
        preview_sources: dict[Path, _PreviewSource] = {}
        selected_overlay: AnimationCatalog | None = None
        selected_result: object | None = None
        selected_rank: tuple[int, bool] | None = None
        release_previous_frames: Callable[[], None] | None = None
        scan_complete = True
        unavailable_pet_ids: set[str] = set()
        incomplete_addon_pet_ids: set[str] = set()

        def excluded(directory: Path) -> bool:
            if not excluded_directories:
                return False
            if any(directory.absolute().is_relative_to(root) for root in excluded_directories):
                return True
            resolved = directory.resolve()
            return any(resolved.is_relative_to(root) for root in excluded_directories)

        sources: list[tuple[Path, bool, str]] = [(self.bundled_root, True, "standard")]
        if self.user_root is not None and not excluded(self.user_root):
            try:
                self.user_root.mkdir(parents=True, exist_ok=True)
            except OSError as error:
                scan_complete = False
                issues.append(PetLoadIssue(self.user_root, str(error)))
                self._logger.warning(
                    "Cannot prepare user pet directory %s (%s: %s)",
                    self.user_root,
                    type(error).__name__,
                    error,
                )
            else:
                sources.append((self.user_root, False, "standard"))
        if self.uhd_root is not None:
            sources.append((self.uhd_root, False, "uhd"))
        if self.hd_root is not None:
            sources.append((self.hd_root, False, "hd"))
        if enabled_hd is None:
            enabled_hd = (
                self._hd_enabled_supplier()
                if self.hd_root is not None and self._hd_enabled_supplier is not None
                else frozenset()
            )
        if enabled_uhd is None:
            enabled_uhd = (
                self._uhd_enabled_supplier()
                if self.uhd_root is not None and self._uhd_enabled_supplier is not None
                else frozenset()
            )

        for root, is_bundled, source_tier in sources:
            if excluded(root):
                continue
            standalone_overlay = source_tier != "standard"
            try:
                if not root.is_dir():
                    if standalone_overlay:
                        continue
                    scan_complete = False
                    issues.append(PetLoadIssue(root, "pet root is missing"))
                    continue
                directories = sorted(root.iterdir(), key=lambda path: path.name.lower())
            except OSError as error:
                scan_complete = False
                issues.append(PetLoadIssue(root, str(error)))
                continue
            for directory in directories:
                if directory.name.startswith(".") or (standalone_overlay and directory.name in seen):
                    continue
                if excluded(directory):
                    continue
                try:
                    if not directory.is_dir():
                        continue
                except OSError as error:
                    scan_complete = False
                    issues.append(PetLoadIssue(directory, str(error)))
                    continue
                candidates: list[tuple[Path, str]] = [(directory, source_tier)]
                if not standalone_overlay and self.hd_root is not None and directory.name in enabled_hd:
                    overlay = self.hd_root / directory.name
                    try:
                        if (overlay / _MANIFEST_NAME).is_file():
                            candidates.insert(0, (overlay, "hd"))
                    except OSError as error:
                        self._logger.warning("Cannot inspect HD pack %s: %s", overlay, error)
                if not standalone_overlay and self.uhd_root is not None and directory.name in enabled_uhd:
                    overlay = self.uhd_root / directory.name
                    try:
                        if (overlay / _MANIFEST_NAME).is_file():
                            candidates.insert(0, (overlay, "uhd"))
                    except OSError as error:
                        self._logger.warning("Cannot inspect UHD pack %s: %s", overlay, error)
                elif source_tier == "uhd" and self.hd_root is not None and directory.name in enabled_hd and directory.name not in enabled_uhd:
                    overlay = self.hd_root / directory.name
                    try:
                        if (overlay / _MANIFEST_NAME).is_file():
                            candidates.insert(0, (overlay, "hd"))
                    except OSError as error:
                        self._logger.warning("Cannot inspect HD pack %s: %s", overlay, error)

                already_loaded = False
                for effective_dir, effective_tier in candidates:
                    if excluded(effective_dir):
                        continue
                    manifest_file = effective_dir / _MANIFEST_NAME
                    if manifest_file in seen_manifests:
                        # Both standard roots can select the same installed overlay.
                        already_loaded = True
                        break
                    try:
                        # Only reuse observations made while parsing this candidate.
                        # Deferred preview and catalog loads recheck their sources.
                        stamps = {} if cache_dir is not None else None
                        definition = self._load_definition(effective_dir, is_bundled=is_bundled, stamps=stamps)
                        if effective_tier != "standard":
                            definition = replace(definition, is_hd_pack=True, pack_tier=effective_tier)
                        if not defer_previews and definition.pet_id in seen:
                            raise ValueError(f"duplicate pet id: {definition.pet_id}")
                        icon_atlas = definition.icon_atlas or definition.atlases[0].key
                        source = None
                        if stamps is not None:
                            atlas = next(atlas for atlas in definition.atlases if atlas.key == icon_atlas)
                            icon_row, _ = definition.icon_frame
                            if atlas.row_strips:
                                if not 0 <= icon_row < len(atlas.row_strips):
                                    raise ValueError("iconFrame is outside the atlas")
                                icon_path = atlas.row_strips[icon_row]
                            else:
                                icon_path = atlas.path
                            source = _PreviewSource(
                                definition.pet_id, definition.manifest_path, icon_path, definition.icon_frame,
                                stamps[manifest_file], stamps[icon_path],
                            )
                        if defer_previews and definition.pet_id in seen:
                            # Defer full atlas header inspection for a distinct duplicate
                            # directory unless the primary candidate fails icon decode.
                            inspection = None
                            result = None
                            deferred_duplicate_icons[definition.manifest_path] = icon_atlas
                            break
                        inspection = _inspect_atlases(definition, icon_atlas)
                        result = None
                        # An overlay must be usable before it can mask its standard pack.
                        validate_preview = not defer_previews or (
                            effective_dir != directory and preferred_ids and definition.pet_id == preferred_ids[0]
                        )
                        if validate_preview:
                            if callable(release_previous_frames):
                                release_previous_frames()
                                release_previous_frames = None
                            if self._validator is not None:
                                result = self._validate_definition(definition, inspection)
                        addon_namespace_blocked = (
                            self.addon_root is not None and excluded(self.addon_root / definition.pet_id)
                        )
                        addon_dirs = () if addon_namespace_blocked else discover_pet_addon_dirs(
                            self.addon_root, definition.pet_id, incomplete_pet_ids=incomplete_addon_pet_ids,
                        )
                        for addon_dir in addon_dirs:
                            if excluded(addon_dir):
                                continue
                            try:
                                candidate = apply_addon_pack(definition, addon_dir)
                                if candidate is definition:
                                    continue
                                candidate_inspection = _inspect_atlases(
                                    candidate, icon_atlas, previous=(definition, inspection)
                                )
                                candidate_result = self._validate_definition(candidate, candidate_inspection)
                            except _ADDON_ERRORS as error:
                                if isinstance(error, OSError):
                                    incomplete_addon_pet_ids.add(definition.pet_id)
                                issues.append(PetLoadIssue(addon_dir, str(error)))
                                self._logger.warning(
                                    "Skipping invalid addon pack %s for pet %s: %s", addon_dir, definition.pet_id, error
                                )
                                continue
                            definition, inspection, result = candidate, candidate_inspection, candidate_result
                        if validate_preview and source is not None:
                            previews.prepare(source, partial(self._load_preview_icon, definition, inspection))
                            try:
                                result = self._load_catalog(definition, inspection)
                            except _PACK_ERRORS as error:
                                if not is_render_budget_error(error):
                                    raise
                                result = None
                    except _PACK_ERRORS as error:
                        if effective_dir != directory:
                            self._logger.warning(
                                "HD pack for %s could not be loaded, falling back to standard: %s",
                                directory.name, error,
                            )
                        else:
                            self._record_issue(directory, error, issues, unavailable_pet_ids)
                        continue
                    break
                else:
                    continue
                if already_loaded:
                    continue
                if inspection is not None:
                    inspections[definition.manifest_path] = inspection
                seen_manifests.add(manifest_file)
                if source is not None:
                    preview_sources[definition.manifest_path] = source
                seen.add(definition.pet_id)
                icon_image = getattr(result, "icon_image", None)
                if callable(icon_image) and previews.get(definition.pet_id) is None:
                    previews.capture(definition.pet_id, icon_image())
                del icon_image
                pets.append(definition)
                if defer_previews and preferred_ids and definition.pet_id == preferred_ids[0]:
                    # An HD overlay was already decoded to validate it against its standard fallback.
                    if selected_overlay is None:
                        selected_overlay = result
                elif preferred_ids is not None and not defer_previews:
                    rank = self._selection_rank(definition, preferred_ids)
                    if selected_rank is None or rank < selected_rank:
                        selected_rank = rank
                        selected_result = result
                        release_previous_frames = getattr(result, "clear_frame_cache", None)
                del result

        if defer_previews:
            assert preferred_ids is not None
            selected_result = self._prepare_cached_scan(
                preferred_ids, pets, issues, unavailable_pet_ids, previews, inspections, preview_sources,
                selected_overlay, deferred_duplicate_icons,
            )

        return (
            PetRegistrySnapshot(
                tuple(pets),
                tuple(issues),
                scan_complete=scan_complete,
                unavailable_pet_ids=frozenset(unavailable_pet_ids),
                incomplete_addon_pet_ids=frozenset(incomplete_addon_pet_ids),
                previews=previews,
                _inspections=MappingProxyType(inspections),
            ),
            selected_result,
        )

    def _prepare_cached_scan(
        self,
        preferred_ids: tuple[str, ...],
        pets: list[PetDefinition],
        issues: list[PetLoadIssue],
        unavailable_pet_ids: set[str],
        previews: PetPreviewStore,
        inspections: dict[Path, _AtlasInspection],
        preview_sources: dict[Path, _PreviewSource],
        selected_overlay: AnimationCatalog | None,
        deferred_duplicate_icons: dict[Path, str],
    ) -> AnimationCatalog | None:
        def ensure_inspection(definition: PetDefinition) -> _AtlasInspection:
            inspection = inspections.get(definition.manifest_path)
            if inspection is None:
                icon_atlas = deferred_duplicate_icons.get(
                    definition.manifest_path, definition.icon_atlas or definition.atlases[0].key
                )
                inspection = _inspect_atlases(definition, icon_atlas)
                inspections[definition.manifest_path] = inspection
            return inspection

        def prepare_preview(definition: PetDefinition, inspection: _AtlasInspection) -> None:
            previews.prepare(
                preview_sources[definition.manifest_path],
                partial(self._load_preview_icon, definition, inspection),
            )

        selected = None
        for definition in sorted(pets, key=lambda pet: self._selection_rank(pet, preferred_ids)):
            if selected_overlay is not None and selected_overlay.manifest_path == definition.manifest_path:
                selected = selected_overlay
                break
            pet_id = definition.pet_id
            try:
                inspection = ensure_inspection(definition)
                prepare_preview(definition, inspection)
                selected = self._load_catalog(definition, inspection)
            except _PACK_ERRORS as error:
                if is_render_budget_error(error):
                    continue
                self._record_issue(definition.manifest_path.parent, error, issues, unavailable_pet_ids)
                pets.remove(definition)
                previews.discard(pet_id)
                continue
            if previews.get(pet_id) is None:
                previews.capture(pet_id, selected.icon_image())
            break

        seen = set()
        for definition in tuple(pets):
            pet_id = definition.pet_id
            if pet_id in seen:
                self._record_issue(
                    definition.manifest_path.parent, ValueError(f"duplicate pet id: {pet_id}"),
                    issues, unavailable_pet_ids,
                )
                pets.remove(definition)
                continue
            seen.add(pet_id)
            if selected is None or pet_id != selected.pet_id:
                try:
                    inspection = ensure_inspection(definition)
                except _PACK_ERRORS as error:
                    self._record_issue(definition.manifest_path.parent, error, issues, unavailable_pet_ids)
                    pets.remove(definition)
                    previews.discard(pet_id)
                    continue
                prepare_preview(definition, inspection)
        return selected

    def load_inspected_catalog(
        self, snapshot: PetRegistrySnapshot, definition: PetDefinition,
    ) -> AnimationCatalog | None:
        """Build another startup candidate from its already inspected geometry."""
        inspection = snapshot._inspections.get(definition.manifest_path)
        if inspection is None:
            return None
        if not inspection.revision.sources_match():
            inspection = _inspect_atlases(definition, definition.icon_atlas or definition.atlases[0].key)
        return self._load_catalog(definition, inspection)

    def _validate_definition(self, definition: PetDefinition, inspection: _AtlasInspection):
        from .animation_catalog import AnimationCatalog

        try:
            if self._validator == AnimationCatalog.load_definition:
                return self._load_catalog(definition, inspection)
            return self._validator(definition) if self._validator is not None else None
        except _PACK_ERRORS as error:
            if not is_render_budget_error(error):
                raise
            # Keep the inspected pack available for later startup or restore.
            return None

    def _load_catalog(self, definition: PetDefinition, inspection: _AtlasInspection) -> AnimationCatalog:
        from .animation_catalog import AnimationCatalog

        return AnimationCatalog.load_definition(
            definition, inspected_atlases=inspection, render_resources=self.render_resources,
        )

    def _load_preview_icon(self, definition: PetDefinition, inspection: _AtlasInspection) -> QImage | None:
        try:
            # A queued preview can outlive its scan. Keep its reads within the
            # shared budget without publishing the captured fingerprint again.
            resources = self.render_resources
            with resources.reloading(definition.pet_id) if resources is not None else nullcontext():
                return self._load_catalog(definition, inspection).icon_image()
        except _PACK_ERRORS as error:
            self._logger.warning("Cannot load the preview for pet %s: %s", definition.pet_id, error)
            return None

    def _record_issue(
        self, directory: Path, error: Exception, issues: list[PetLoadIssue], unavailable: set[str]
    ) -> None:
        if isinstance(error, OSError) and not isinstance(error, (FileNotFoundError, NotADirectoryError)):
            unavailable.add(directory.name)
        issues.append(PetLoadIssue(directory, str(error)))
        self._logger.warning(
            "Ignoring invalid pet pack %s (%s: %s)", directory, type(error).__name__, error
        )

    @staticmethod
    def _selection_rank(
        definition: PetDefinition, preferred_ids: tuple[str, ...]
    ) -> tuple[int, bool]:
        for index, requested in enumerate(preferred_ids):
            if definition.pet_id == requested:
                return index, False
            if definition.pet_id == requested.lower():
                return index, True
        return len(preferred_ids), False

    @staticmethod
    def _load_definition(
        directory: Path, *, is_bundled: bool, stamps: dict[Path, tuple[int, int]] | None = None,
    ) -> PetDefinition:
        """Validate a pack's manifest, sidecar, and declared asset references."""
        manifest_path, manifest = _read_manifest(directory, stamps=stamps)
        return _load_manifest(manifest, manifest_path, is_bundled=is_bundled, stamps=stamps)
