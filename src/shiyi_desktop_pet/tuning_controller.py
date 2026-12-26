"""Live per-pet settings edits shared by both control surfaces."""

from collections.abc import Mapping
from dataclasses import replace
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, Signal

from .settings import AppSettings, PetOverrides
from .tuning_catalog import TuningCatalog

if TYPE_CHECKING:
    from .app import DesktopPetApplication


class AppSettingsController(QObject):
    petOverridesChanged = Signal(str)
    settingsChanged = Signal()
    saveFailed = Signal(str)

    def __init__(self, app: "DesktopPetApplication"):
        super().__init__(app._host_root)
        self._app = app
        self._catalogs: dict[str, TuningCatalog] = {}
        self._dirty = False
        self.petOverridesChanged.connect(self._broadcast_overrides)

    def _broadcast_overrides(self, pet_id: str) -> None:
        for instance in self._app.instance_router.by_pet_id(pet_id):
            instance._on_pet_runtime_overrides_changed(pet_id)

    @property
    def settings(self) -> AppSettings:
        return self._app.settings

    def overrides(self, pet_id: str) -> PetOverrides:
        return self._app._settings.overrides_for(pet_id)

    def catalog(self, pet_id: str) -> TuningCatalog | None:
        pet = self._app._pet_snapshot.by_id(pet_id)
        if pet is None:
            self._catalogs.pop(pet_id, None)
            return None
        cached = self._catalogs.get(pet_id)
        if cached is None or cached.pet is not pet:
            cached = self._catalogs[pet_id] = TuningCatalog(pet)
        return cached

    def edit(
        self, pet_id: str, *, form_weights: Mapping[str, int | None] | None = None,
        action_weights: Mapping[str, int | None] | None = None,
        muted_actions: Mapping[str, bool] | None = None, defer: bool = False,
    ) -> None:
        catalog = self.catalog(pet_id)
        if catalog is None:
            return
        current = self.overrides(pet_id)

        def changed(original, edits):
            updated = original.copy()
            for key, value in (edits or {}).items():
                if value is None:
                    updated.pop(key, None)
                elif type(value) is int:
                    updated[key] = value
            return updated

        muted = set(current.muted_actions)
        for key, mute in (muted_actions or {}).items():
            if mute:
                muted.add(key)
            else:
                muted.discard(key)
        updated = PetOverrides(
            changed(current.form_weights, form_weights),
            changed(current.action_weights, action_weights),
            frozenset(muted),
        ).normalized(catalog, incomplete_addons=pet_id in self._app._pet_snapshot.incomplete_addon_pet_ids)
        self._apply(pet_id, updated, defer)

    def reset_pet(self, pet_id: str) -> None:
        self._apply(pet_id, PetOverrides(), False)

    def _apply(self, pet_id: str, updated: PetOverrides, defer: bool) -> None:
        if self._app._shut_down:
            return
        if updated != self.overrides(pet_id):
            all_pets = self._app._settings.pet_overrides.copy()
            if updated.count:
                all_pets[pet_id] = updated
            else:
                all_pets.pop(pet_id, None)
            self._app._settings = replace(self._app._settings, pet_overrides=all_pets)
            self._dirty = True
            self.petOverridesChanged.emit(pet_id)
        if self._dirty and not self._app._shut_down:
            if defer:
                self._app._schedule_save_settings()
            else:
                self.submit_deferred()

    def submit_deferred(self) -> None:
        """Submit the latest edit immediately, including on slider release."""
        if not self._dirty or self._app._shut_down:
            return
        if getattr(self._app, "_settings_writer", None) is None:
            self.flush()
            return
        self._app._settings_save_timer.stop()
        self._app._queue_settings()

    def flush(self) -> None:
        """Synchronous persistence barrier for explicit transactions."""
        if self._dirty and not self._app._shut_down:
            try:
                self._app._save_settings()
            except OSError as error:
                self._app.logger.warning("Could not save pet tuning: %s", error)
                self.saveFailed.emit(f"设置尚未保存 · {error}")

    def settings_saved(self) -> None:
        self._dirty = False
