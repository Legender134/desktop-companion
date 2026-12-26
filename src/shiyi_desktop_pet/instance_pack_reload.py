"""Prepare every replacement before committing the desktop's pack selection."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager, ExitStack, nullcontext
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

from .async_preloader import DecodeBudgetBusy
from .hd_pack_service import PackFileAccess
from .pet_registry import PetRegistry
from .product import DEFAULT_PET_ID
from .render_resources import is_render_budget_error
from .settings import SettingsStore

if TYPE_CHECKING:
    from .animation_catalog import AnimationCatalog
    from .app import DesktopPetApplication
    from .hd_pack_service import PackFileChange
    from .pet_instance import _PreparedPet, PetInstance
    from .pet_presentation import PetPresentation
    from .pet_registry import PetDefinition, PetRegistrySnapshot
    from .render_resources import DecodeSession
    from .settings import AppSettings


class ReloadUnavailable(ValueError):
    """A read failure prevented trusting a pack selection."""


class ReloadPreparationStale(ReloadUnavailable):
    """Preparation must be repeated against the current desktop state."""


def reload_inputs(settings: AppSettings, ids: Iterable[str]) -> tuple:
    """Only these preferences affect pack selection or prepared runtimes."""
    return (
        settings.pack_storage_dir, settings.hd_pack_pets, settings.uhd_pack_pets,
        settings.effects_quality, settings.auto_form_switch_enabled, settings.form_switch_mode,
        settings.active_instances, settings.primary_instance_id,
        tuple((record, settings.pet_overrides.get(record.pet_id) if record else None)
              for key in ids for record in (settings.instances.get(key),)),
    )


def merge_reload_settings(
    current: AppSettings, candidate: AppSettings, ids: Iterable[str],
) -> AppSettings:
    """Carry only the reload's storage, tier and selected records into live settings."""
    records = {key: candidate.instances[key] for key in ids if key in candidate.instances}
    return replace(current, instances=current.instances | records, pack_storage_dir=candidate.pack_storage_dir,
                   hd_pack_pets=candidate.hd_pack_pets, uhd_pack_pets=candidate.uhd_pack_pets)


@dataclass(frozen=True)
class ReloadTarget:
    pet: PetInstance
    definition: PetDefinition
    prepared: _PreparedPet
    placement: AppSettings
    requested_pet_id: str


@dataclass
class ReloadPlan:
    """A GUI-thread transaction. Commit or roll back before returning to the event loop."""
    host: DesktopPetApplication
    snapshot: PetRegistrySnapshot
    settings: AppSettings
    targets: tuple[ReloadTarget, ...]
    previous_snapshot: PetRegistrySnapshot
    staged: ExitStack
    publish_resources: Callable[[], None]
    sessions: list[tuple[PetPresentation, DecodeSession]] = field(default_factory=list)
    closed: bool = False


def _select_targets(
    host: DesktopPetApplication,
    snapshot: PetRegistrySnapshot,
    affected_ids: Iterable[str],
    settings: AppSettings,
    scanned_catalog: AnimationCatalog | None,
    *,
    replacement_id: str | None = None,
    require_selected: bool = False,
    skip_unchanged: bool = False,
    allowed_changes: frozenset[PackFileChange],
    revalidate: Callable[[], None],
) -> tuple[AppSettings, tuple[ReloadTarget, ...]]:
    """Validate catalog, stable form and opening frame for the affected copies."""
    settings = replace(settings, pet_overrides=settings.validated_overrides(snapshot))
    records = dict(settings.instances)
    targets = []
    for instance_id in dict.fromkeys(affected_ids):
        pet = host.instance_router.get(instance_id)
        if pet is None or pet.is_closing:
            continue
        record = records.get(instance_id)
        requested = replacement_id or (record.pet_id if record else pet.requested_pet_id)
        selected = snapshot.by_id(requested)
        if host._scan_missed_pet(snapshot, requested):
            raise ReloadUnavailable(f"无法读取 {requested} 的灵伴资源。")
        if (skip_unchanged and requested == pet.pet_id and pet._pack_paused_timers is None
                and snapshot.matches_revision(pet.definition, pet.pack_revision)
                and host.render_resources.is_valid(pet.pack_revision)):
            continue
        candidates = (selected,) if require_selected else (selected, snapshot.by_id(DEFAULT_PET_ID), *snapshot.pets)
        attempted = set()
        failure = None
        for definition in candidates:
            if definition is None or definition.pet_id in attempted:
                continue
            attempted.add(definition.pet_id)

            def load(opening_catalog: AnimationCatalog | None):
                if opening_catalog is None and isinstance(host.pet_registry, PetRegistry):
                    opening_catalog = host.pet_registry.load_inspected_catalog(snapshot, definition)
                return pet._prepare_pet_media(definition, settings, catalog=opening_catalog)

            try:
                catalog = None
                if scanned_catalog is not None and scanned_catalog.manifest_path == definition.manifest_path:
                    catalog, scanned_catalog = scanned_catalog, None
                media = host._prepare_directory_media(definition, lambda: load(catalog), snapshot=snapshot,
                                                     allowed_changes=allowed_changes)
            except (OSError, ValueError, DecodeBudgetBusy) as error:
                revalidate()
                if isinstance(error, ReloadUnavailable):
                    raise
                if is_render_budget_error(error):
                    raise ReloadUnavailable(f"暂时无法为 {requested} 分配所需的渲染资源。") from error
                if (isinstance(error, OSError) or isinstance(error.__cause__, OSError)
                        or require_selected):
                    raise
                failure = error
                host.logger.warning("Could not load %s for %s: %s", definition.pet_id, instance_id, error)
                continue
            revalidate()
            if not host.render_resources.is_valid(media.revision):
                raise ReloadUnavailable("已准备的灵伴资源已失效。")
            rng_state = pet.rng.getstate()
            try:
                prepared = pet._prepare_pet_runtime(definition, media, settings)
            finally:
                pet.rng.setstate(rng_state)
            break
        else:
            raise ValueError(f"找不到可用的灵伴资源：{requested}") from failure

        placement = replace(pet.placement_settings(settings), pet_id=definition.pet_id)
        targets.append(ReloadTarget(pet, definition, prepared, placement, definition.pet_id))
        if record is not None:
            form_id = prepared.multiform.current_form
            records[instance_id] = replace(record, pet_id=definition.pet_id, form_id=form_id)
    if records != settings.instances:
        settings = replace(settings, instances=records)
    return settings, tuple(targets)


def prepare_reload(
    snapshot: PetRegistrySnapshot, affected_ids: Iterable[str], *, host: DesktopPetApplication,
    settings: AppSettings | None = None, scanned_catalog: AnimationCatalog | None = None,
    replacement_id: str | None = None, require_selected: bool = False,
    skip_unchanged: bool = False,
    publish_resources: Callable[[], None] | None = None,
    validate: Callable[[ReloadPlan], None] | None = None,
    pending_directories: frozenset[Path] = frozenset(),
    allowed_changes: frozenset[PackFileChange] = frozenset(),
) -> ReloadPlan:
    """Decode and stage all affected windows, keeping their current runtimes reversible."""
    host._require_gui_thread()
    affected_ids = tuple(dict.fromkeys(affected_ids))
    previous_snapshot, previous_settings = host._pet_snapshot, host._settings
    inputs = reload_inputs(previous_settings, affected_ids)
    previous_changes = frozenset(host._pack_changes)
    previous_recovery = host._pack_recovery_pending
    previous_instances = host._pack_selection_instances()

    def revalidate() -> None:
        if host._shut_down:
            raise ReloadUnavailable("应用正在退出，已中止载入灵伴资源。")
        if (host._pet_snapshot is not previous_snapshot or reload_inputs(host._settings, affected_ids) != inputs
                or host._pack_changes != previous_changes
                or host._pack_recovery_pending != previous_recovery
                or PackFileAccess.pending_install_directories() != pending_directories
                or host._pack_selection_instances() != previous_instances):
            raise ReloadPreparationStale("灵伴状态在准备期间发生变化。")

    staged = ExitStack()
    try:
        revalidate()
        if publish_resources is None:
            publish_batch = staged.enter_context(host.render_resources.reloading(None))
            publish_resources = lambda: publish_batch(snapshot)
        try:
            candidate, targets = _select_targets(
                host, snapshot, affected_ids, host._settings if settings is None else settings, scanned_catalog,
                replacement_id=replacement_id, require_selected=require_selected, skip_unchanged=skip_unchanged,
                allowed_changes=allowed_changes, revalidate=revalidate,
            )
        except (OSError, ValueError) as error:
            if replacement_id is not None:
                raise ReloadUnavailable(str(error)) from error
            raise
        plan = ReloadPlan(host, snapshot, candidate, targets, previous_snapshot, staged, publish_resources)
        if validate is not None:
            try:
                validate(plan)
            except (OSError, ValueError, DecodeBudgetBusy):
                revalidate()
                raise
        revalidate()
        if any(not host.render_resources.is_valid(target.prepared.revision) for target in targets):
            raise ReloadUnavailable("已准备的灵伴资源已失效。")
        if host._settings is not previous_settings:
            for target in targets:
                key = target.definition.pet_id
                if host._settings.pet_overrides.get(key) != previous_settings.pet_overrides.get(key):
                    raise ReloadPreparationStale("灵伴状态在准备期间发生变化。")
            merged = merge_reload_settings(host._settings, candidate, affected_ids)
            plan.settings = replace(merged, pet_overrides=merged.validated_overrides(snapshot))
        for target in targets:
            plan.sessions.append(staged.enter_context(target.pet._stage_reload(target)))
        return plan
    except BaseException as error:
        staged.__exit__(type(error), error, error.__traceback__)
        raise


def rollback_reload(plan: ReloadPlan) -> None:
    """Restore staged windows and any provisional publication; safe to call twice."""
    if plan.closed:
        return
    host = plan.host
    host._require_gui_thread()
    plan.closed = True
    cancellation = RuntimeError("Pack reload rolled back")
    plan.staged.__exit__(type(cancellation), cancellation, None)
    previous_snapshot = plan.previous_snapshot
    registry = host.pet_registry
    if getattr(registry, "snapshot", previous_snapshot) is not previous_snapshot:
        if isinstance(registry, PetRegistry):
            PetRegistry.publish_snapshot(registry, previous_snapshot)
        else:
            host._publish_pets(previous_snapshot)


def commit_reload(
    plan: ReloadPlan,
    *,
    save: bool = True,
    before_save: Callable[[ReloadPlan], AbstractContextManager[None]] | None = None,
    unblock: Callable[[], None] | None = None,
) -> None:
    """Apply reversible windows and file changes, then save and publish once."""
    if plan.closed:
        raise ValueError("Pack reload plan is already closed")
    host = plan.host
    host._require_gui_thread()
    try:
        with before_save(plan) if before_save is not None else nullcontext():
            resume = tuple(
                target.pet._finish_reload(target, presentation, session)
                for target, (presentation, session) in zip(plan.targets, plan.sessions, strict=True)
            )
            for target in plan.targets:
                if plan.snapshot.previews.get(target.definition.pet_id) is None:
                    plan.snapshot.previews.capture(target.definition.pet_id, target.prepared.icon)
            host._publish_pets(plan.snapshot)
            if save:
                host._save_settings(plan.settings, snapshot=plan.snapshot, preserve_deferred=False)
    except BaseException:
        rollback_reload(plan)
        raise

    plan.closed = True
    host._settings = plan.settings
    if unblock is not None:
        unblock()
    host._pet_snapshot = plan.snapshot
    if isinstance(host.settings_store, SettingsStore):
        host.settings_store.pet_snapshot = plan.snapshot
    try:
        try:
            plan.publish_resources()
        finally:
            plan.staged.close()
    except Exception:
        host.logger.exception("Could not publish committed render revisions")
        for target in plan.targets:
            host.render_resources.invalidate_revision(target.prepared.revision)
    for target, restart in zip(plan.targets, resume, strict=True):
        try:
            restart()
        except Exception:
            host.logger.exception("Could not restart playback for %s", target.pet.instance_id)
