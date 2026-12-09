"""Dedicated control-room page for auto-updates and user feedback."""

from __future__ import annotations

from dataclasses import replace

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QFrame, QLineEdit, QPlainTextEdit, QProgressBar

from ..feedback_service import FEEDBACK_CATEGORIES, MAX_FEEDBACK_CHARS
from ..menu_controller import MenuCommand
from ..pet_store_service import PetStoreTaskState
from ..product import PRODUCT_NAME, PRODUCT_VERSION
from ..update_service import _validate_http_url, format_size
from .hub_pages import HubPage
from .widgets import FlowLayout, SegmentedPill, TIER_NAMES, ToggleSwitch, column, label, row, tier_tooltip


class UpdatesFeedbackPage(HubPage):
    """Manage automatic/manual updates, optional HD packs, and user feedback."""

    def __init__(self, hub):
        super().__init__(hub, "更新与反馈")
        self._updater = getattr(self.state.app, "updater", None)
        self._feedback = getattr(self.state.app, "feedback_client", None)
        self._hd_packs = getattr(self.state.app, "hd_packs", None)
        self._addon_packs = getattr(self.state.app, "addon_packs", None)
        self._music_packs = getattr(self.state.app, "music_packs", None)
        self._category = getattr(hub, "feedback_category", "bug")
        self._include_diagnostics = getattr(hub, "feedback_include_diagnostics", True)
        self._last_cleared_ticket = None
        self._hd_signature = None
        self._addon_signature = None
        self._music_signature = None

        self._build_update_section()
        self._build_hd_packs_section()
        self._build_addon_packs_section()
        self._build_music_packs_section()
        self._build_feedback_section()
        self.body.addStretch()
        self.sync()

    def _build_update_section(self) -> None:
        self.check_btn = self.button(
            "立即检查更新",
            self._check_updates,
            name="checkUpdateButton",
            symbol="update",
            role="primary",
        )
        card, layout = self.group("软件更新", gap=8, accessory=self.check_btn)
        card.setObjectName("updateCard")

        meta = row(gap=8)
        meta.addWidget(label(f"{PRODUCT_NAME} v{PRODUCT_VERSION}", "accent"))
        self.update_status_tag = label("尚未检查", "tag")
        self.update_status_tag.setObjectName("updateStatusTag")
        meta.addWidget(self.update_status_tag)
        self.checked_at_label = label("", "caption")
        self.checked_at_label.setObjectName("updateCheckedAt")
        meta.addWidget(self.checked_at_label)
        meta.addStretch()
        layout.addLayout(meta)

        self.auto_check_switch = self.setting(
            layout,
            "启动时自动检测更新",
            "应用启动后在后台静默检查新版本，发现更新时通过托盘与徽标提醒。",
            "auto_update_check_enabled",
        )

        self.update_message = label("点击右上角按钮可随时检查是否有新版本发布。", "caption", wrap=True)
        self.update_message.setObjectName("updateMessage")
        layout.addWidget(self.update_message)

        self.release_box = QFrame()
        self.release_box.setObjectName("releaseBox")
        rel_layout = column(self.release_box, 10, 6)
        rel_head = row(gap=8)
        self.release_title = label("", "heading")
        self.release_title.setObjectName("releaseTitle")
        rel_head.addWidget(self.release_title)
        self.release_mandatory_tag = label("重要更新", "tag")
        self.release_mandatory_tag.hide()
        rel_head.addWidget(self.release_mandatory_tag)
        self.release_meta = label("", "caption")
        rel_head.addWidget(self.release_meta)
        rel_head.addStretch()
        rel_layout.addLayout(rel_head)

        self.release_notes = label("", wrap=True)
        self.release_notes.setObjectName("releaseNotes")
        self.release_notes.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        rel_layout.addWidget(self.release_notes)

        self.update_download_details = label("", "caption", wrap=True)
        self.update_download_details.setObjectName("updateDownloadDetails")
        rel_layout.addWidget(self.update_download_details)

        self.download_progress = QProgressBar()
        self.download_progress.setObjectName("downloadProgress")
        self.download_progress.setRange(0, 100)
        self.download_progress.hide()
        rel_layout.addWidget(self.download_progress)

        actions = row(gap=8)
        self.download_btn = self.button(
            "下载更新",
            self._download_update,
            name="downloadUpdateButton",
            symbol="download",
            role="primary",
        )
        self.cancel_download_btn = self.button(
            "取消下载",
            self._cancel_download,
            name="cancelDownloadButton",
            role="quiet",
        )
        self.install_btn = self.button(
            "立即安装更新",
            self._install_update,
            name="installUpdateButton",
            symbol="check",
            role="primary",
        )
        self.open_folder_btn = self.button(
            "打开安装包目录",
            self._open_updates_folder,
            name="openUpdatesFolderButton",
            symbol="folder",
            role="quiet",
        )
        self.browser_download_btn = self.button(
            "浏览器下载",
            self._open_download_url,
            name="openDownloadUrlButton",
            role="quiet",
        )
        actions.addWidget(self.download_btn)
        actions.addWidget(self.cancel_download_btn)
        actions.addWidget(self.install_btn)
        actions.addWidget(self.open_folder_btn)
        actions.addWidget(self.browser_download_btn)
        actions.addStretch()
        rel_layout.addLayout(actions)

        self.release_box.hide()
        layout.addWidget(self.release_box)
        self.body.addWidget(card)

    def _build_hd_packs_section(self) -> None:
        self.refresh_hd_btn = self.button(
            "刷新列表",
            self._refresh_hd_packs,
            name="refreshHdPacksButton",
            symbol="restore",
            role="quiet",
        )
        card, layout = self.group("角色资源包（轻享 / 原画 / 母带）", gap=8, accessory=self.refresh_hd_btn)
        card.setObjectName("hdPacksCard")
        layout.addWidget(
            label(
                "轻享（低帧轻量）、原画（24 帧高精）、母带（60 帧 4K 超分，支持 300% 缩放不糊）。悬停按钮查看完整规格与体积。",
                "caption",
                wrap=True,
            )
        )
        self.hd_status_label = label("", "caption", wrap=True)
        self.hd_status_label.setObjectName("hdPacksStatus")
        layout.addWidget(self.hd_status_label)
        self.hd_list_layout = column(gap=8)
        layout.addLayout(self.hd_list_layout)
        self.body.addWidget(card)

    def _build_addon_packs_section(self) -> None:
        self.refresh_addon_btn = self.button(
            "刷新列表",
            self._refresh_addon_packs,
            name="refreshAddonPacksButton",
            symbol="restore",
            role="quiet",
        )
        card, layout = self.group("16:9 横幅大招扩展包", gap=8, accessory=self.refresh_addon_btn)
        card.setObjectName("addonPacksCard")
        layout.addWidget(
            label(
                "将全屏 16:9 宽幅大招与多幕电影演出拆分为独立扩展包，按需下载，安装后无需重启立即生效。",
                "caption",
                wrap=True,
            )
        )
        self.addon_status_label = label("", "caption", wrap=True)
        self.addon_status_label.setObjectName("addonPacksStatus")
        layout.addWidget(self.addon_status_label)
        self.addon_list_layout = column(gap=8)
        layout.addLayout(self.addon_list_layout)
        self.body.addWidget(card)

    def _build_music_packs_section(self) -> None:
        self.refresh_music_btn = self.button(
            "刷新列表",
            self._refresh_music_packs,
            name="refreshMusicPacksButton",
            symbol="restore",
            role="quiet",
        )
        card, layout = self.group("官方原声音乐包", gap=8, accessory=self.refresh_music_btn)
        card.setObjectName("musicPacksCard")
        layout.addWidget(
            label(
                "独立下载原声曲库（不占安装包体积），安装后即可在动作与罗盘、宋玉古筝形态随时点播；未下载时仍可导入本地曲目。",
                "caption",
                wrap=True,
            )
        )
        self.music_status_label = label("", "caption", wrap=True)
        self.music_status_label.setObjectName("musicPacksStatus")
        layout.addWidget(self.music_status_label)
        self.music_list_layout = column(gap=8)
        layout.addLayout(self.music_list_layout)
        self.body.addWidget(card)

    def _refresh_hd_packs(self) -> None:
        if self._hd_packs is not None:
            self._hd_packs.refresh_catalog(silent=False)
        if self.hub.pet_store is not None:
            self.hub.pet_store.refresh_catalog()
        if self._addon_packs is not None:
            self._addon_packs.refresh_catalog(silent=False)
        if self._music_packs is not None:
            self._music_packs.refresh_catalog(silent=False)

    def _refresh_addon_packs(self) -> None:
        if self._addon_packs is not None:
            self._addon_packs.refresh_catalog(silent=False)

    def _refresh_music_packs(self) -> None:
        if self._music_packs is not None:
            self._music_packs.refresh_catalog(silent=False)

    def _build_feedback_section(self) -> None:
        card, layout = self.group("问题与建议反馈", gap=8)
        card.setObjectName("feedbackCard")
        layout.addWidget(
            label(
                "遇到异常、想提新功能建议，或想许愿新的桌面灵伴？直接提交即可同步记录到杭州服务器。",
                "caption",
                wrap=True,
            )
        )

        layout.addWidget(label("反馈类型", "caption"))
        self.category_picker = SegmentedPill(
            FEEDBACK_CATEGORIES,
            self._category,
            self._choose_category,
            key="feedback_category",
        )
        layout.addWidget(self.category_picker)

        content_head = row()
        content_head.addWidget(label("反馈内容", "caption"), 1)
        self.char_count = label(f"0 / {MAX_FEEDBACK_CHARS}", "caption")
        self.char_count.setObjectName("feedbackCharCount")
        content_head.addWidget(self.char_count)
        layout.addLayout(content_head)

        self.content_edit = QPlainTextEdit()
        self.content_edit.setObjectName("feedbackContent")
        self.content_edit.setPlaceholderText("请描述你遇到的问题、复现步骤，或希望新增的功能与灵伴想法…")
        self.content_edit.setMinimumHeight(104)
        self.content_edit.setMaximumHeight(168)
        self.content_edit.textChanged.connect(self._on_content_changed)
        layout.addWidget(self.content_edit)

        layout.addWidget(label("联系方式（选填）", "caption"))
        self.contact_edit = QLineEdit()
        self.contact_edit.setObjectName("feedbackContact")
        self.contact_edit.setMaxLength(200)
        self.contact_edit.setPlaceholderText("QQ / 微信 / 邮箱（选填，方便回访处理进展）")
        layout.addWidget(self.contact_edit)

        diag_row = row()
        diag_words = column(gap=2)
        diag_words.addWidget(label("附带环境与近期运行日志"))
        diag_words.addWidget(
            label(
                "包含软件版本、Windows 系统信息、当前灵伴 ID 及脱敏日志片段，帮助更快定位问题。",
                "caption",
                wrap=True,
            )
        )
        diag_row.addLayout(diag_words, 1)
        self.diag_switch = ToggleSwitch(
            "附带环境与近期运行日志",
            self._include_diagnostics,
            self.theme,
            self._toggle_diagnostics,
        )
        self.diag_switch.setObjectName("includeDiagnostics")
        diag_row.addWidget(self.diag_switch)
        layout.addLayout(diag_row)

        submit_bar = row(gap=10)
        self.submit_btn = self.button(
            "提交反馈",
            self._submit_feedback,
            name="submitFeedbackButton",
            symbol="feedback",
            role="primary",
        )
        submit_bar.addWidget(self.submit_btn)
        self.feedback_status = label("", "accent", wrap=True)
        self.feedback_status.setObjectName("feedbackStatus")
        submit_bar.addWidget(self.feedback_status, 1)
        layout.addLayout(submit_bar)
        self.body.addWidget(card)

    def _choose_category(self, value: str) -> None:
        self._category = value
        self.hub.feedback_category = value
        for button, (key, _) in zip(self.category_picker.buttons, FEEDBACK_CATEGORIES):
            button.setChecked(key == value)

    def _toggle_diagnostics(self) -> None:
        self._include_diagnostics = not self._include_diagnostics
        self.hub.feedback_include_diagnostics = self._include_diagnostics
        self.diag_switch.setChecked(self._include_diagnostics)

    def _on_content_changed(self) -> None:
        length = len(self.content_edit.toPlainText().strip())
        self.char_count.setText(f"{length} / {MAX_FEEDBACK_CHARS}")
        self.char_count.setProperty("role", "warning" if length > MAX_FEEDBACK_CHARS else "caption")
        self.char_count.style().unpolish(self.char_count)
        self.char_count.style().polish(self.char_count)

    def _check_updates(self) -> None:
        if self._updater is not None:
            self._updater.check_for_updates(silent=False)

    def _download_update(self) -> None:
        if self._updater is not None:
            self._updater.download_update()

    def _cancel_download(self) -> None:
        if self._updater is not None:
            self._updater.cancel_download()

    def _install_update(self) -> None:
        if self._updater is not None:
            self._updater.install_downloaded()

    def _open_updates_folder(self) -> None:
        if self._updater is None:
            return
        self._updater.updates_dir.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._updater.updates_dir)))

    def _open_download_url(self) -> None:
        if self._updater is None or self._updater.snapshot.release is None:
            return
        try:
            url = _validate_http_url(self._updater.snapshot.release.download_url)
        except ValueError:
            return
        target = QUrl(url, QUrl.ParsingMode.StrictMode)
        if target.isValid() and target.scheme() in {"http", "https"} and target.host() and not target.userInfo():
            QDesktopServices.openUrl(target)

    def _submit_feedback(self) -> None:
        if self._feedback is None:
            return
        self._feedback.submit(
            category=self._category,
            content=self.content_edit.toPlainText(),
            contact=self.contact_edit.text(),
            include_diagnostics=self._include_diagnostics,
            pet_id=self.state.pet_id,
        )

    def sync(self) -> None:
        if self.theme != self.hub.theme:
            self.theme = self.hub.theme
            self.auto_check_switch.theme = self.theme
            self.diag_switch.theme = self.theme
            self.auto_check_switch.update()
            self.diag_switch.update()
        self.auto_check_switch.setChecked(bool(self.state.settings.auto_update_check_enabled))
        self.diag_switch.setChecked(bool(self._include_diagnostics))
        self._sync_update_section()
        self._sync_hd_packs_section()
        self._sync_addon_packs_section()
        self._sync_music_packs_section()
        self._sync_feedback_section()

    def _sync_update_section(self) -> None:
        if self._updater is None:
            return
        snap = self._updater.snapshot
        tag_map = {
            "idle": "待检查",
            "checking": "检查中…",
            "up_to_date": "已是最新",
            "available": "发现新版本",
            "downloading": "下载中…",
            "ready": "已下载就绪",
            "error": "检查失败",
        }
        self.update_status_tag.setText(tag_map.get(snap.phase, snap.phase))
        self.checked_at_label.setText(f"上次检查 {snap.checked_at}" if snap.checked_at else "")
        delta = snap.update_mode == "delta"
        self.check_btn.setEnabled(snap.phase not in {"checking", "downloading"} and not (delta and snap.phase == "ready"))

        if snap.message:
            self.update_message.setText(snap.message)
        elif snap.phase == "idle":
            self.update_message.setText("点击右上角按钮可随时检查是否有新版本发布。")
        self.update_message.setProperty("role", "warning" if snap.phase == "error" else "caption")
        self.update_message.style().unpolish(self.update_message)
        self.update_message.style().polish(self.update_message)

        release = snap.release
        show_release = release is not None and snap.phase in {"available", "downloading", "ready"}
        if not show_release and release is not None and snap.phase == "error" and release.version != snap.current_version:
            show_release = True
        self.release_box.setVisible(show_release)
        if not show_release or release is None:
            return

        self.release_title.setText(f"新版本 v{release.version}")
        self.release_mandatory_tag.setVisible(bool(release.mandatory))
        meta_parts = []
        if release.size_bytes:
            meta_parts.append(format_size(release.size_bytes))
        if release.published_at:
            meta_parts.append(release.published_at[:10])
        self.release_meta.setText(" · ".join(meta_parts))
        self.release_notes.setText(release.notes or "暂无更新说明。")

        if delta:
            download_size = format_size(snap.delta_download_bytes) or "0 B"
            details = f"增量更新 · 预计下载 {download_size}"
            saved = release.size_bytes - snap.delta_download_bytes
            if saved > 0:
                details += f"（相比完整包 {format_size(release.size_bytes)} 节省约 {format_size(saved)}）"
            details += "。更新后自动清理旧文件和缓存。"
        else:
            details = "通过应用下载的安装包将在安装程序退出后自动清理。"
        self.update_download_details.setText(details)

        if snap.phase == "downloading":
            self.download_progress.show()
            if snap.bytes_total > 0:
                self.download_progress.setRange(0, 100)
                self.download_progress.setValue(min(100, int(snap.bytes_downloaded * 100 / snap.bytes_total)))
            else:
                self.download_progress.setRange(0, 0)
        else:
            self.download_progress.hide()

        has_url = bool(release.download_url)
        self.download_btn.setText("下载增量更新" if delta else "下载更新")
        self.install_btn.setText("立即应用增量更新并重启" if delta else "立即安装更新")
        self.download_btn.setVisible(snap.phase in {"available", "error"} and (delta or has_url))
        self.cancel_download_btn.setVisible(snap.phase == "downloading")
        self.install_btn.setVisible(snap.phase == "ready")
        self.open_folder_btn.setVisible(snap.phase == "ready")
        self.browser_download_btn.setVisible(has_url and snap.phase in {"available", "error"})

    def _sync_hd_packs_section(self) -> None:
        if self._hd_packs is None:
            return
        hd = self._hd_packs
        self.refresh_hd_btn.setEnabled(not hd.catalog_loading)
        if hd.catalog_loading:
            self.hd_status_label.setText("正在获取杭州服务器资源包清单…")
            self.hd_status_label.setProperty("role", "caption")
        elif hd.catalog_error:
            self.hd_status_label.setText(hd.catalog_error)
            self.hd_status_label.setProperty("role", "warning")
        else:
            self.hd_status_label.setText("")
            self.hd_status_label.setProperty("role", "caption")
        self.hd_status_label.setVisible(bool(self.hd_status_label.text()))
        self.hd_status_label.style().unpolish(self.hd_status_label)
        self.hd_status_label.style().polish(self.hd_status_label)

        entries_by_id = {entry.pet_id: entry for entry in hd.catalog}
        store = self.hub.pet_store
        cloud = {entry.pet_id: entry for entry in store.catalog} if store else {}
        local = {pet.pet_id: pet for pet in self.state.snapshot.pets}
        pet_ids = list(dict.fromkeys((*entries_by_id, *cloud, *local)))
        pet_groups = []
        signature_rows = []
        for pid in pet_ids:
            pet = local.get(pid)
            store_entry = store.entry_for(pid) if store else None
            variants = store_entry.variants if store_entry else {}
            store_task = store.task_for(pid) if store else None
            tier_items = []
            for tier in ("standard", "hd", "uhd"):
                legacy_installed = tier == "hd" and hd.is_installed(pid)
                store_busy = store_task and store_task.tier == tier and store_task.phase in {"downloading", "extracting"}
                legacy = tier == "hd" and not store_busy and (
                    pid in entries_by_id or (legacy_installed and tier not in variants)
                    or hd.task_for(pid).phase in {"downloading", "extracting"}
                )
                controller = hd if legacy else store
                installed = ((tier == "standard" and pet is not None and pet.is_bundled)
                             or legacy_installed or (store is not None and store.is_installed(pid, tier)))
                entry = hd.entry_for(pid) if legacy else variants.get(tier)
                if controller is None or (entry is None and not installed):
                    continue
                task = controller.task_for(pid)
                if controller is store and task.tier != tier:
                    task = PetStoreTaskState()
                active_tier = pet.pack_tier if pet else None
                update = hd.has_update(pid) if legacy else store.has_update(pid, tier)
                row_details = (pid, tier, entry, installed, active_tier, update)
                tier_items.append((*row_details, task, controller))
                # Download progress already updates the existing widgets directly.
                sig_task = replace(task, bytes_downloaded=0, bytes_total=0, message="") if task.phase == "downloading" else task
                signature_rows.append((*row_details, sig_task, controller))
            if tier_items:
                pet_groups.append((pid, pet, tier_items))
        signature = (self.theme, tuple(signature_rows), hd.catalog_loaded, hd.catalog_loading)
        if signature == self._hd_signature:
            return
        self._hd_signature = signature
        for key in [k for k in self._progress_widgets if k[0] in (hd, store)]:
            self._progress_widgets.pop(key, None)

        while self.hd_list_layout.count():
            item = self.hd_list_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()

        if not pet_groups:
            if not hd.catalog_loading and not hd.catalog_error:
                self.hd_list_layout.addWidget(
                    label("点击右上角“刷新列表”查看可用的轻享 / 原画 / 母带资源包。", "caption", wrap=True)
                )
            return

        for pid, pet_meta, tier_items in pet_groups:
            display_name = cloud[pid].display_name if pid in cloud else (
                pet_meta.display_name if pet_meta else getattr(tier_items[0][2], "display_name", pid)
            )
            box = QFrame()
            box.setObjectName("releaseBox")
            inner = column(box, 10, 6)

            head = row(gap=8)
            head.addWidget(label(display_name, "heading"))
            active_tier = pet_meta.pack_tier if pet_meta is not None else None
            busy_item = next((t for t in tier_items if t[6].phase in {"downloading", "extracting"}), None)
            if busy_item is not None:
                b_tier, b_task = busy_item[1], busy_item[6]
                b_label = TIER_NAMES[b_tier]
                status_text = f"{b_label}下载中…" if b_task.phase == "downloading" else f"{b_label}安装中…"
            elif active_tier in TIER_NAMES:
                status_text = f"{TIER_NAMES[active_tier]}使用中"
            elif any(t[3] for t in tier_items):
                status_text = "已下载"
            else:
                status_text = "未下载"
            status_tag = label(status_text, "tag")
            status_tag.setObjectName(f"petPackStatus_{pid}")
            head.addWidget(status_tag)
            for _pid, tier, entry, installed, _active, has_update, task, _ctrl in tier_items:
                if installed and entry is not None and has_update and task.phase not in {"downloading", "extracting"}:
                    update_tag = label(f"{TIER_NAMES[tier]}有新版", "accent")
                    update_tag.setObjectName(f"updates{tier.title()}UpdateTag_{pid}")
                    head.addWidget(update_tag)
            head.addStretch()
            inner.addLayout(head)

            actions = FlowLayout(spacing=6)
            for _pid, tier, entry, installed, current_active, has_update, task, controller in tier_items:
                tier_label = TIER_NAMES[tier]
                prefix = {"hd": "hdPack", "uhd": "uhdPack", "standard": "standardPack"}[tier]
                using = current_active == tier
                local_bytes = 0
                if installed:
                    local_bytes = (
                        hd.installed_size_bytes(pid)
                        if controller is hd
                        else (store.installed_size_bytes(pid, tier) if store is not None else 0)
                    )

                def download(p=pid, t=tier, owner=controller):
                    return owner.download_pack(p) if owner is hd else owner.download_variant(p, t)

                updatable = installed and entry is not None and has_update and task.phase not in {
                    "downloading", "extracting",
                }
                if task.phase in {"downloading", "extracting"}:
                    bar = QProgressBar()
                    bar.setObjectName(f"{prefix}Progress_{pid}")
                    inner.addWidget(bar)
                    message = label(task.message, "caption", wrap=True)
                    inner.addWidget(message)
                    self.track_progress(controller, pid, tier, bar, message)
                    if task.phase == "downloading":
                        actions.addWidget(
                            self.button(
                                f"取消{tier_label}",
                                lambda p=pid, t=tier, owner=controller: self.cancel_task(owner, p, t),
                                name=f"{prefix}Cancel_{pid}",
                                role="quiet",
                            )
                        )
                    continue
                if task.phase == "error" and task.message:
                    inner.addWidget(label(f"{tier_label}：{task.message}", "warning", wrap=True))

                if installed:
                    if updatable:
                        upd_btn = self.button(
                            f"更新{tier_label}",
                            download,
                            name=f"updates{tier.title()}Update_{pid}",
                            symbol="download",
                            role="primary",
                        )
                        upd_tip = tier_tooltip(
                            tier, entry, installed=True, active=using, has_update=True,
                            local_bytes=local_bytes, action_hint=f"点击更新{tier_label}资源包",
                            size_formatter=format_size,
                        )
                        upd_btn.setToolTip(upd_tip)
                        upd_btn.setAccessibleDescription(upd_tip)
                        actions.addWidget(upd_btn)
                    use_btn = self.button(
                        tier_label,
                        MenuCommand("pack_tier_mode", tier, pid),
                        name=f"{prefix}Use{tier.title()}_{pid}",
                        symbol="check" if using else "",
                        checked=using,
                        role="" if (using or updatable) else "",
                    )
                    use_btn.setEnabled(not using)
                    use_tip = tier_tooltip(
                        tier, entry, installed=True, active=using, has_update=updatable,
                        local_bytes=local_bytes,
                        action_hint="当前正在使用" if using else f"点击切换至{tier_label}",
                        size_formatter=format_size,
                    )
                    use_btn.setToolTip(use_tip)
                    use_btn.setAccessibleDescription(use_tip)
                    actions.addWidget(use_btn)
                    if tier != "standard" or not (pet_meta and pet_meta.is_bundled):
                        remove_cmd = (
                            MenuCommand("hd_pack_remove", None, pid)
                            if controller is hd
                            else MenuCommand("store_remove_variant", tier, pid)
                        )
                        rm_btn = self.button(f"删除{tier_label}", remove_cmd, name=f"{prefix}Remove_{pid}", role="quiet")
                        rm_tip = tier_tooltip(
                            tier, entry, installed=True, active=using, local_bytes=local_bytes,
                            action_hint=f"点击两次确认删除本地{tier_label}资源包",
                            size_formatter=format_size,
                        )
                        rm_btn.setToolTip(rm_tip)
                        rm_btn.setAccessibleDescription(rm_tip)
                        actions.addWidget(rm_btn)
                elif entry is not None:
                    dl_btn = self.button(
                        f"下载{tier_label}",
                        download,
                        name=f"{prefix}Download_{pid}",
                        symbol="download",
                        role="primary" if tier == "hd" else "",
                    )
                    dl_tip = tier_tooltip(
                        tier, entry, installed=False,
                        action_hint=f"点击下载{tier_label}资源包",
                        size_formatter=format_size,
                    )
                    dl_btn.setToolTip(dl_tip)
                    dl_btn.setAccessibleDescription(dl_tip)
                    actions.addWidget(dl_btn)
            inner.addLayout(actions)
            self.hd_list_layout.addWidget(box)

    @staticmethod
    def _clear_layout_widgets(layout) -> None:
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()

    def _sync_addon_packs_section(self) -> None:
        ctrl = self._addon_packs
        if ctrl is None:
            return
        self.refresh_addon_btn.setEnabled(not ctrl.catalog_loading)
        if ctrl.catalog_loading:
            self.addon_status_label.setText("正在获取横幅大招扩展包清单…")
            self.addon_status_label.setProperty("role", "caption")
        elif ctrl.catalog_error:
            self.addon_status_label.setText(ctrl.catalog_error)
            self.addon_status_label.setProperty("role", "warning")
        else:
            self.addon_status_label.setText("")
            self.addon_status_label.setProperty("role", "caption")
        self.addon_status_label.setVisible(bool(self.addon_status_label.text()))
        self.addon_status_label.style().unpolish(self.addon_status_label)
        self.addon_status_label.style().polish(self.addon_status_label)

        entries = ctrl.all_known_entries()
        local_pets = {pet.pet_id: pet for pet in self.state.snapshot.pets}
        rows = []
        sig_rows = []
        for entry in entries:
            installed = ctrl.is_installed(entry.pet_id, entry.addon_id)
            has_update = ctrl.has_update(entry)
            task = ctrl.task_for(entry.pet_id, entry.addon_id)
            pet_present = entry.pet_id in local_pets
            rows.append((entry, installed, has_update, task, pet_present))
            t_sig = replace(task, bytes_downloaded=0, bytes_total=0, message="") if task.phase == "downloading" else task
            sig_rows.append((entry, installed, has_update, t_sig, pet_present))
        sig = (self.theme, tuple(sig_rows), ctrl.catalog_loaded, ctrl.catalog_loading)
        if sig == self._addon_signature:
            return
        self._addon_signature = sig
        for k in [k for k in self._progress_widgets if k[0] is ctrl]:
            self._progress_widgets.pop(k, None)
        self._clear_layout_widgets(self.addon_list_layout)

        if not rows:
            if not ctrl.catalog_loading and not ctrl.catalog_error:
                self.addon_list_layout.addWidget(
                    label("暂无可用的横幅大招扩展包，点击右上角“刷新列表”查看云端目录。", "caption", wrap=True)
                )
            return

        for entry, installed, has_update, task, pet_present in rows:
            pet_meta = local_pets.get(entry.pet_id)
            pet_name = pet_meta.display_name if pet_meta is not None else entry.pet_id
            box = QFrame()
            box.setObjectName("releaseBox")
            inner = column(box, 10, 6)

            head = row(gap=8)
            head.addWidget(label(f"{pet_name} · {entry.display_name}", "heading"))
            status_text = (
                "下载中…" if task.phase == "downloading"
                else ("安装中…" if task.phase == "extracting" else ("已启用" if installed else "未下载"))
            )
            tag = label(status_text, "tag")
            tag.setObjectName(f"addonPackStatus_{entry.pet_id}_{entry.addon_id}")
            head.addWidget(tag)
            if installed and has_update and task.phase not in {"downloading", "extracting"}:
                head.addWidget(label("有新版可更新", "accent"))
            spec_parts = []
            if entry.action_count:
                spec_parts.append(f"{entry.action_count} 个大招动作")
            if entry.resolution:
                spec_parts.append(entry.resolution)
            size_val = entry.size_bytes or ctrl.installed_size_bytes(entry.pet_id, entry.addon_id)
            if size_val:
                spec_parts.append(format_size(size_val))
            if spec_parts:
                head.addWidget(label(" · ".join(spec_parts), "caption"))
            head.addStretch()
            inner.addLayout(head)

            if entry.description:
                inner.addWidget(label(entry.description, "caption", wrap=True))
            if not pet_present:
                inner.addWidget(label(f"提示：请先在灵伴馆下载「{pet_name}」基础包后再启用此扩展。", "caption", wrap=True))

            if task.phase in {"downloading", "extracting"}:
                bar = QProgressBar()
                bar.setObjectName(f"addonPackProgress_{entry.pet_id}_{entry.addon_id}")
                inner.addWidget(bar)
                msg = label(task.message, "caption", wrap=True)
                inner.addWidget(msg)
                self.track_progress(ctrl, entry.key, "modular", bar, msg)
            elif task.phase == "error" and task.message:
                inner.addWidget(label(task.message, "warning", wrap=True))

            actions = row(gap=8)
            if task.phase == "downloading":
                actions.addWidget(
                    self.button(
                        "取消下载",
                        lambda p=entry.pet_id, a=entry.addon_id: ctrl.cancel_download(p, a),
                        name=f"addonPackCancel_{entry.pet_id}_{entry.addon_id}",
                        role="quiet",
                    )
                )
            elif task.phase != "extracting":
                if installed:
                    if has_update and entry.download_url:
                        upd_btn = self.button(
                            "更新",
                            lambda p=entry.pet_id, a=entry.addon_id: ctrl.start_download(p, a),
                            name=f"addonPackUpdate_{entry.pet_id}_{entry.addon_id}",
                            symbol="download",
                            role="primary",
                        )
                        upd_btn.setToolTip(
                            f"更新「{entry.display_name}」"
                            + (f"（{format_size(entry.size_bytes)}）" if entry.size_bytes else "")
                        )
                        actions.addWidget(upd_btn)
                    rm_btn = self.button(
                        "删除",
                        MenuCommand("addon_pack_remove", entry.addon_id, entry.pet_id),
                        name=f"addonPackRemove_{entry.pet_id}_{entry.addon_id}",
                        role="quiet",
                    )
                    rm_btn.setToolTip(f"删除本地扩展包「{entry.display_name}」（点击两次确认）")
                    actions.addWidget(rm_btn)
                elif entry.download_url:
                    dl_btn = self.button(
                        "下载",
                        lambda p=entry.pet_id, a=entry.addon_id: ctrl.start_download(p, a),
                        name=f"addonPackDownload_{entry.pet_id}_{entry.addon_id}",
                        symbol="download",
                        role="primary",
                    )
                    dl_btn.setToolTip(
                        f"下载「{entry.display_name}」"
                        + (f"（{format_size(entry.size_bytes)}）" if entry.size_bytes else "")
                    )
                    actions.addWidget(dl_btn)
            actions.addStretch()
            inner.addLayout(actions)
            self.addon_list_layout.addWidget(box)

    def _sync_music_packs_section(self) -> None:
        ctrl = self._music_packs
        if ctrl is None:
            return
        self.refresh_music_btn.setEnabled(not ctrl.catalog_loading)
        if ctrl.catalog_loading:
            self.music_status_label.setText("正在获取官方音乐包清单…")
            self.music_status_label.setProperty("role", "caption")
        elif ctrl.catalog_error:
            self.music_status_label.setText(ctrl.catalog_error)
            self.music_status_label.setProperty("role", "warning")
        else:
            self.music_status_label.setText("")
            self.music_status_label.setProperty("role", "caption")
        self.music_status_label.setVisible(bool(self.music_status_label.text()))
        self.music_status_label.style().unpolish(self.music_status_label)
        self.music_status_label.style().polish(self.music_status_label)

        entries = ctrl.all_known_entries()
        rows = []
        sig_rows = []
        for entry in entries:
            installed = ctrl.is_installed(entry.pack_id)
            has_update = ctrl.has_update(entry)
            task = ctrl.task_for(entry.pack_id)
            rows.append((entry, installed, has_update, task))
            t_sig = replace(task, bytes_downloaded=0, bytes_total=0, message="") if task.phase == "downloading" else task
            sig_rows.append((entry, installed, has_update, t_sig))
        sig = (self.theme, tuple(sig_rows), ctrl.catalog_loaded, ctrl.catalog_loading)
        if sig == self._music_signature:
            return
        self._music_signature = sig
        for k in [k for k in self._progress_widgets if k[0] is ctrl]:
            self._progress_widgets.pop(k, None)
        self._clear_layout_widgets(self.music_list_layout)

        if not rows:
            if not ctrl.catalog_loading and not ctrl.catalog_error:
                self.music_list_layout.addWidget(
                    label("暂无可用的官方音乐包，点击右上角“刷新列表”查看云端目录。", "caption", wrap=True)
                )
            return

        for entry, installed, has_update, task in rows:
            box = QFrame()
            box.setObjectName("releaseBox")
            inner = column(box, 10, 6)

            head = row(gap=8)
            head.addWidget(label(entry.display_name, "heading"))
            status_text = (
                "下载中…" if task.phase == "downloading"
                else ("安装中…" if task.phase == "extracting" else ("已下载" if installed else "未下载"))
            )
            tag = label(status_text, "tag")
            tag.setObjectName(f"musicPackStatus_{entry.pack_id}")
            head.addWidget(tag)
            if installed and has_update and task.phase not in {"downloading", "extracting"}:
                head.addWidget(label("有新版可更新", "accent"))
            spec_parts = []
            if entry.track_count:
                spec_parts.append(f"{entry.track_count} 首曲目")
            size_val = entry.size_bytes or ctrl.installed_size_bytes(entry.pack_id)
            if size_val:
                spec_parts.append(format_size(size_val))
            if spec_parts:
                head.addWidget(label(" · ".join(spec_parts), "caption"))
            head.addStretch()
            inner.addLayout(head)

            if entry.description:
                inner.addWidget(label(entry.description, "caption", wrap=True))

            if task.phase in {"downloading", "extracting"}:
                bar = QProgressBar()
                bar.setObjectName(f"musicPackProgress_{entry.pack_id}")
                inner.addWidget(bar)
                msg = label(task.message, "caption", wrap=True)
                inner.addWidget(msg)
                self.track_progress(ctrl, entry.pack_id, "modular", bar, msg)
            elif task.phase == "error" and task.message:
                inner.addWidget(label(task.message, "warning", wrap=True))

            actions = row(gap=8)
            if task.phase == "downloading":
                actions.addWidget(
                    self.button(
                        "取消下载",
                        lambda p=entry.pack_id: ctrl.cancel_download(p),
                        name=f"musicPackCancel_{entry.pack_id}",
                        role="quiet",
                    )
                )
            elif task.phase != "extracting":
                if installed:
                    if has_update and entry.download_url:
                        upd_btn = self.button(
                            "更新",
                            lambda p=entry.pack_id: ctrl.start_download(p),
                            name=f"musicPackUpdate_{entry.pack_id}",
                            symbol="download",
                            role="primary",
                        )
                        upd_btn.setToolTip(
                            f"更新「{entry.display_name}」"
                            + (f"（{format_size(entry.size_bytes)}）" if entry.size_bytes else "")
                        )
                        actions.addWidget(upd_btn)
                    rm_btn = self.button(
                        "删除",
                        MenuCommand("music_pack_remove", None, entry.pack_id),
                        name=f"musicPackRemove_{entry.pack_id}",
                        role="quiet",
                    )
                    rm_btn.setToolTip(f"删除本地音乐包「{entry.display_name}」（点击两次确认）")
                    actions.addWidget(rm_btn)
                elif entry.download_url:
                    dl_btn = self.button(
                        "下载",
                        lambda p=entry.pack_id: ctrl.start_download(p),
                        name=f"musicPackDownload_{entry.pack_id}",
                        symbol="download",
                        role="primary",
                    )
                    dl_btn.setToolTip(
                        f"下载「{entry.display_name}」"
                        + (f"（{entry.track_count} 首 · {format_size(entry.size_bytes)}）" if entry.size_bytes else "")
                    )
                    actions.addWidget(dl_btn)
            actions.addStretch()
            inner.addLayout(actions)
            self.music_list_layout.addWidget(box)

    def _sync_feedback_section(self) -> None:
        if self._feedback is None:
            return
        snap = self._feedback.snapshot
        busy = snap.submitting
        self.submit_btn.setEnabled(not busy)
        self.submit_btn.setText("提交中…" if busy else "提交反馈")
        self.content_edit.setEnabled(not busy)
        self.contact_edit.setEnabled(not busy)
        if snap.last_ticket_id is not None and snap.last_ticket_id != self._last_cleared_ticket:
            self._last_cleared_ticket = snap.last_ticket_id
            self.content_edit.clear()

        if snap.last_error:
            self.feedback_status.setText(snap.last_error)
            self.feedback_status.setProperty("role", "warning")
        else:
            self.feedback_status.setText(snap.last_message)
            self.feedback_status.setProperty("role", "accent")
        self.feedback_status.style().unpolish(self.feedback_status)
        self.feedback_status.style().polish(self.feedback_status)
