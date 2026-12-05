"""Dedicated control-room page for auto-updates and user feedback."""

from __future__ import annotations

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QFrame, QLineEdit, QPlainTextEdit, QProgressBar

from ..feedback_service import FEEDBACK_CATEGORIES, MAX_FEEDBACK_CHARS
from ..menu_controller import MenuCommand
from ..product import PRODUCT_NAME, PRODUCT_VERSION
from ..update_service import format_size
from .hub_pages import HubPage
from .widgets import SegmentedPill, ToggleSwitch, column, label, row


class UpdatesFeedbackPage(HubPage):
    """Manage automatic/manual updates, optional HD packs, and user feedback."""

    def __init__(self, hub):
        super().__init__(hub, "更新与反馈")
        self._updater = getattr(self.state.app, "updater", None)
        self._feedback = getattr(self.state.app, "feedback_client", None)
        self._hd_packs = getattr(self.state.app, "hd_packs", None)
        self._category = getattr(hub, "feedback_category", "bug")
        self._include_diagnostics = getattr(hub, "feedback_include_diagnostics", True)
        self._last_cleared_ticket = None
        self._hd_signature = None

        self._build_update_section()
        self._build_hd_packs_section()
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
        card, layout = self.group("高清高帧资源包", gap=8, accessory=self.refresh_hd_btn)
        card.setObjectName("hdPacksCard")
        layout.addWidget(
            label(
                "高清资源包源自 4K 原片（满帧 24 FPS + HiDPI 超清画质），可按需从杭州服务器选择性下载，随时与默认包自由切换。",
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

    def _refresh_hd_packs(self) -> None:
        if self._hd_packs is not None:
            self._hd_packs.refresh_catalog(silent=False)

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
        url = self._updater.snapshot.release.download_url
        if url:
            QDesktopServices.openUrl(QUrl(url))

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
            self.hd_status_label.setText("正在获取杭州服务器高清资源包清单…")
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
        # Include any locally installed HD packs even when offline
        pet_ids = list(entries_by_id.keys())
        for pet in self.state.snapshot.pets:
            if pet.pet_id not in entries_by_id and hd.is_installed(pet.pet_id):
                pet_ids.append(pet.pet_id)

        pack_rows = []
        store = self.hub.pet_store
        enabled_pets = self.state.settings.hd_pack_pets
        for pid in pet_ids:
            controller = hd
            task = hd.task_for(pid)
            if store is not None:
                store_task = store.task_for(pid)
                if store_task.tier == "hd" and store_task.phase in {"downloading", "extracting"}:
                    controller, task = store, store_task
            installed = hd.is_installed(pid)
            pack_rows.append((
                pid, entries_by_id.get(pid), installed, installed and pid in enabled_pets,
                hd.has_update(pid), task, controller,
            ))
        signature = (
            self.theme,
            tuple(pack_rows),
            hd.catalog_loaded,
            hd.catalog_loading,
        )
        if signature == self._hd_signature:
            return
        self._hd_signature = signature

        while self.hd_list_layout.count():
            item = self.hd_list_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.deleteLater()

        if not pet_ids:
            if not hd.catalog_loading and not hd.catalog_error:
                self.hd_list_layout.addWidget(
                    label("点击右上角“刷新列表”查看可用的高清高帧资源包。", "caption", wrap=True)
                )
            return

        for pid, entry, installed, using_hd, has_update, task, controller in pack_rows:
            pet_meta = self.state.snapshot.by_id(pid)
            display_name = (
                entry.display_name
                if entry is not None
                else (pet_meta.display_name if pet_meta is not None else pid)
            )
            updatable = installed and entry is not None and has_update and task.phase not in {
                "downloading", "extracting",
            }

            box = QFrame()
            box.setObjectName("releaseBox")
            inner = column(box, 10, 6)

            head = row(gap=8)
            head.addWidget(label(display_name, "heading"))
            status_text = (
                "下载中…"
                if task.phase == "downloading"
                else (
                    "安装中…"
                    if task.phase == "extracting"
                    else ("高清使用中" if using_hd else ("已下载 · 默认中" if installed else "未下载"))
                )
            )
            status_tag = label(status_text, "tag")
            status_tag.setObjectName(f"hdPackStatus_{pid}")
            head.addWidget(status_tag)
            if updatable:
                update_tag = label("有新版可更新", "accent")
                update_tag.setObjectName(f"updatesHdUpdateTag_{pid}")
                head.addWidget(update_tag)

            spec_parts = []
            if entry is not None:
                spec_parts.append(f"{entry.fps} FPS")
                if entry.resolution:
                    spec_parts.append(entry.resolution)
                if entry.size_bytes:
                    spec_parts.append(format_size(entry.size_bytes))
            elif installed:
                local_bytes = hd.installed_size_bytes(pid)
                if local_bytes:
                    spec_parts.append(f"本地已安装 {format_size(local_bytes)}")
            if spec_parts:
                head.addWidget(label(" · ".join(spec_parts), "caption"))
            head.addStretch()
            inner.addLayout(head)

            if entry is not None and entry.description:
                inner.addWidget(label(entry.description, "caption", wrap=True))

            if task.phase in {"downloading", "extracting"}:
                bar = QProgressBar()
                bar.setObjectName(f"hdPackProgress_{pid}")
                if task.phase == "downloading" and task.bytes_total > 0:
                    bar.setRange(0, 100)
                    bar.setValue(min(100, int(task.bytes_downloaded * 100 / task.bytes_total)))
                else:
                    bar.setRange(0, 0)
                inner.addWidget(bar)
                if task.message:
                    inner.addWidget(label(task.message, "caption", wrap=True))
            elif task.phase == "error" and task.message:
                inner.addWidget(label(task.message, "warning", wrap=True))

            actions = row(gap=8)
            if task.phase == "downloading":
                actions.addWidget(
                    self.button(
                        "取消下载",
                        lambda p=pid, owner=controller: owner.cancel_download(p),
                        name=f"hdPackCancel_{pid}",
                        role="quiet",
                    )
                )
            elif task.phase != "extracting":
                if installed:
                    if updatable:
                        size = format_size(entry.size_bytes)
                        suffix = f"（{size}）" if size else ""
                        actions.addWidget(
                            self.button(
                                f"更新高清包{suffix}",
                                lambda p=pid: hd.download_pack(p),
                                name=f"updatesHdUpdate_{pid}",
                                symbol="download",
                                role="primary",
                            )
                        )
                    if using_hd:
                        actions.addWidget(
                            self.button(
                                "切回默认包",
                                MenuCommand("hd_pack_mode", False, pid),
                                name=f"hdPackUseDefault_{pid}",
                            )
                        )
                    else:
                        actions.addWidget(
                            self.button(
                                "切换高清版",
                                MenuCommand("hd_pack_mode", True, pid),
                                name=f"hdPackUseHd_{pid}",
                                symbol="check",
                                role="" if updatable else "primary",
                            )
                        )
                    actions.addWidget(
                        self.button(
                            "删除高清包",
                            MenuCommand("hd_pack_remove", None, pid),
                            name=f"hdPackRemove_{pid}",
                            role="quiet",
                        )
                    )
                elif entry is not None:
                    actions.addWidget(
                        self.button(
                            "下载高清包",
                            lambda p=pid: hd.download_pack(p),
                            name=f"hdPackDownload_{pid}",
                            symbol="download",
                            role="primary",
                        )
                    )
            actions.addStretch()
            inner.addLayout(actions)
            self.hd_list_layout.addWidget(box)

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
