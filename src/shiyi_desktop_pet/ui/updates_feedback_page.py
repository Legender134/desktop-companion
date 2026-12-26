"""Dedicated control-room page for auto-updates and user feedback."""

from __future__ import annotations

from dataclasses import replace
import logging
import re

from PySide6.QtCore import QSize, Qt, QUrl
from PySide6.QtGui import QDesktopServices, QIcon
from PySide6.QtWidgets import QFrame, QLineEdit, QPlainTextEdit

from ..diagnostic_redaction import redact_draft_credentials
from ..feedback_service import FEEDBACK_CATEGORIES, MAX_FEEDBACK_CHARS
from ..menu_controller import MenuCommand
from ..pet_store_service import PetStoreTaskState
from ..product import PRODUCT_NAME, PRODUCT_VERSION
from ..resource_locator import resource_path
from ..update_service import _validate_http_url, format_size
from .hub_pages import DownloadProgress, HubPage
from .widgets import (
    ElidedLabel, FlowLayout, SegmentedPill, SpiritPillButton, TIER_NAMES, ToggleSwitch, column, label, row,
    set_label_role, surface, tier_tooltip,
)


def _pack_details(text, role="caption"):
    # Break unusually long fields from a remote manifest without losing any text.
    wrapped = re.sub(r"\S{24}(?=\S)", lambda match: match[0] + "\u200b", text)
    details = label(wrapped, role, wrap=True)
    details.setAccessibleName(text)
    return details


def updater_signature(updater):
    if updater is None:
        return None
    snap = updater.snapshot
    if snap.phase != "downloading":
        return snap
    # The message also contains the formatted byte counts and percentage.
    return (snap.phase, snap.release, snap.current_version, snap.downloaded_path,
            snap.checked_at, snap.silent_error, snap.update_mode, snap.delta_download_bytes,
            snap.delta_changed_count, snap.delta_deleted_count)


class UpdatesFeedbackPage(HubPage):
    """Manage automatic/manual updates, optional HD packs, and user feedback."""

    def __init__(self, hub):
        super().__init__(hub, "更新与反馈")
        self.head.addWidget(self.button("存储设置", hub.open_storage_settings,
                                        name="updatesStorageLink", symbol="folder", role="quiet"))
        self._updater = getattr(self.state.app, "updater", None)
        self._feedback = getattr(self.state.app, "feedback_client", None)
        self._hd_packs = getattr(self.state.app, "hd_packs", None)
        self._addon_packs = getattr(self.state.app, "addon_packs", None)
        self._music_packs = getattr(self.state.app, "music_packs", None)
        self._pack_cards = {}
        self._update_signature = None

        self._build_update_section()
        self._build_hd_packs_section()
        self._build_addon_packs_section()
        self._build_music_packs_section()
        self._build_feedback_section()
        self._build_about_section()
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
        self.folder_error = label("无法打开更新目录，请检查目录权限后重试。", "error", wrap=True)
        self.folder_error.setObjectName("updatesFolderError")
        self.folder_error.hide()
        layout.addWidget(self.folder_error)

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

        self.update_progress_row = DownloadProgress("downloadProgress")
        self.download_progress = self.update_progress_row.bar
        self.update_progress_row.hide()
        rel_layout.addWidget(self.update_progress_row)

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
        card, layout = self.group("16:9 横幅大招扩展包", gap=6, accessory=self.refresh_addon_btn)
        card.setObjectName("addonPacksCard")
        self.addon_desc_label = label(
            "全屏 16:9 宽幅大招扩展包可按需下载，安装后立即生效，无需重启。",
            "caption",
            wrap=True,
        )
        layout.addWidget(self.addon_desc_label)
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
        card, layout = self.group("官方原声音乐包", gap=6, accessory=self.refresh_music_btn)
        card.setObjectName("musicPacksCard")
        self.music_desc_label = label(
            "独立下载原声曲库（不占安装包体积），安装后即可在动作与罗盘、奏乐形态随时点播；未下载时仍可导入本地曲目。",
            "caption",
            wrap=True,
        )
        layout.addWidget(self.music_desc_label)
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
                "遇到异常、想提新功能建议，或想许愿新的桌面灵伴？直接提交即可同步反馈给开发者。",
                "caption",
                wrap=True,
            )
        )

        layout.addWidget(label("反馈类型", "caption"))
        self.category_picker = SegmentedPill(
            FEEDBACK_CATEGORIES,
            self.hub.feedback_category,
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
        self.content_edit.setAccessibleName("反馈内容")
        self.content_edit.setPlaceholderText("请描述你遇到的问题、复现步骤，或希望新增的功能与灵伴想法…")
        self.content_edit.setMinimumHeight(104)
        self.content_edit.setMaximumHeight(168)
        self.content_edit.setPlainText(self.hub.feedback_content)
        self.content_edit.textChanged.connect(self._on_content_changed)
        layout.addWidget(self.content_edit)

        layout.addWidget(label("联系方式（选填）", "caption"))
        self.contact_edit = QLineEdit()
        self.contact_edit.setObjectName("feedbackContact")
        self.contact_edit.setAccessibleName("联系方式（选填）")
        self.contact_edit.setPlaceholderText("QQ / 微信 / 邮箱（选填，方便回访处理进展）")
        self.contact_edit.setText(self.hub.feedback_contact)
        self.contact_edit.textChanged.connect(self._on_contact_changed)
        layout.addWidget(self.contact_edit)

        diag_row = row()
        diag_words = column(gap=2)
        diag_words.addWidget(label("附带环境与近期运行日志"))
        diag_words.addWidget(
            label(
                "包含软件版本、Windows 系统信息、当前灵伴信息及脱敏日志片段，帮助更快定位问题。",
                "caption",
                wrap=True,
            )
        )
        diag_row.addLayout(diag_words, 1)
        self.diag_switch = ToggleSwitch(
            "附带环境与近期运行日志",
            self.hub.feedback_include_diagnostics,
            self.theme,
            self._toggle_diagnostics,
        )
        self.diag_switch.setObjectName("includeDiagnostics")
        diag_row.addWidget(self.diag_switch)
        layout.addLayout(diag_row)

        submit_bar = row(gap=10)
        self.feedback_status = label("", "info", wrap=True)
        self.feedback_status.setObjectName("feedbackStatus")
        submit_bar.addWidget(self.feedback_status, 1)
        self.diag_disclosure = label("", "caption")
        submit_bar.addWidget(self.diag_disclosure)
        self.submit_btn = self.button(
            "提交反馈",
            self._submit_feedback,
            name="submitFeedbackButton",
            symbol="feedback",
            role="primary",
        )
        submit_bar.addWidget(self.submit_btn)
        layout.addLayout(submit_bar)
        self.body.addWidget(card)
        self._on_content_changed()

    def _build_about_section(self) -> None:
        about = surface()
        self.about_card = about
        about.setObjectName("aboutCard")
        about_layout = column(about, 12, 6)
        identity = row(gap=10)
        mark = label("")
        mark.setPixmap(self.hub.windowIcon().pixmap(QSize(42, 42), self.devicePixelRatioF()))
        identity.addWidget(mark)
        brand = column(gap=2)
        brand.addWidget(label(f"{PRODUCT_NAME} v{PRODUCT_VERSION}", "heading"))
        self._about_badges = FlowLayout()
        self._about_pet_names = ()
        brand.addLayout(self._about_badges)
        self._sync_about_badges()
        identity.addLayout(brand, 1)
        about_layout.addLayout(identity)
        links = row()
        links.addWidget(self.button("打开灵伴目录", MenuCommand("open_pets_directory"), symbol="folder", role="quiet"))
        links.addWidget(self.button("第三方开源声明", self.hub.manager.open_notices, name="notices", symbol="book", role="quiet"))
        links.addStretch()
        about_layout.addLayout(links)
        self.body.addWidget(about)

    def _sync_about_badges(self) -> None:
        names = tuple(pet.display_name for pet in self.state.snapshot.pets)
        if names == getattr(self, "_about_pet_names", ()):
            return
        self._about_pet_names = names
        while self._about_badges.count():
            item = self._about_badges.takeAt(0)
            widget = item.widget() if item is not None else None
            if widget is not None:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()
        for name in names:
            self._about_badges.addWidget(ElidedLabel(name, "tag"))

    def _choose_category(self, value: str) -> None:
        if self.category_picker.isEnabled():
            self._save_feedback_edit("feedback_category", value)
        self.category_picker.set_current(self.hub.feedback_category)

    def _toggle_diagnostics(self) -> None:
        if self.diag_switch.isEnabled():
            self._save_feedback_edit("feedback_include_diagnostics", not self.hub.feedback_include_diagnostics)
        self.diag_switch.setChecked(self.hub.feedback_include_diagnostics)
        self.diag_disclosure.setText("将附带脱敏日志" if self.hub.feedback_include_diagnostics else "不含诊断日志")

    def _save_feedback_edit(self, field, value) -> None:
        hub = self.hub
        if hub.page is not self:
            return
        if field in ("feedback_content", "feedback_contact"):
            value = redact_draft_credentials(value)
        if getattr(hub, field) != value:
            setattr(hub, field, value)
            hub.feedback_revision += 1

    def _on_contact_changed(self, value: str) -> None:
        self._save_feedback_edit("feedback_contact", value)

    def _on_content_changed(self) -> None:
        value = self.content_edit.toPlainText()
        self._save_feedback_edit("feedback_content", value)
        length = len(value.strip())
        self.char_count.setText(f"{length} / {MAX_FEEDBACK_CHARS}")
        set_label_role(self.char_count, "error" if length > MAX_FEEDBACK_CHARS else "caption")
        if hasattr(self, "submit_btn"):
            busy = self._feedback is not None and self._feedback.snapshot.submitting
            self.submit_btn.setEnabled(not busy and bool(length))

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
        directory = self._updater.updates_dir
        try:
            directory.mkdir(parents=True, exist_ok=True)
            opened = QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory)))
        except OSError as exc:
            logging.getLogger(__name__).warning("Cannot open updates folder (%s)", type(exc).__name__)
            opened = False
        else:
            if not opened:
                logging.getLogger(__name__).warning("Desktop services declined the updates folder")
        self.folder_error.setVisible(not opened)

    def _open_download_url(self) -> None:
        if self._updater is None or self._updater.snapshot.release is None:
            return
        try:
            url = _validate_http_url(self._updater.snapshot.release.download_url)
        except ValueError:
            return
        if not self._updater.has_update or self._updater.snapshot.phase not in {"available", "error"}:
            return
        target = QUrl(url, QUrl.ParsingMode.StrictMode)
        if target.isValid() and target.scheme() in {"http", "https"} and target.host() and not target.userInfo():
            QDesktopServices.openUrl(target)

    def _submit_feedback(self) -> None:
        hub = self.hub
        if self._feedback is None or hub.page is not self or self._feedback.snapshot.submitting:
            return
        # Redacting a long credential can shorten the cached copy. Enforce the
        # same limit as the counter on the text the user actually sees.
        if len(self.content_edit.toPlainText().strip()) > MAX_FEEDBACK_CHARS:
            set_label_role(self.feedback_status, "error")
            self.feedback_status.setText(f"反馈内容不能超过 {MAX_FEEDBACK_CHARS} 字。")
            return
        revision = hub.feedback_revision
        if self._feedback.submit(
            category=hub.feedback_category,
            content=hub.feedback_content,
            contact=hub.feedback_contact,
            include_diagnostics=hub.feedback_include_diagnostics,
            pet_id=self.state.pet_id,
        ):
            hub.feedback_pending = revision

    def sync(self) -> None:
        if self.theme != self.hub.theme:
            self.theme = self.hub.theme
            for button in self.findChildren(SpiritPillButton):
                button.set_theme(self.theme)
            self.auto_check_switch.theme = self.theme
            self.diag_switch.theme = self.theme
            self.auto_check_switch.update()
            self.diag_switch.update()
        self.auto_check_switch.setChecked(bool(self.state.settings.auto_update_check_enabled))
        self.diag_switch.setChecked(self.hub.feedback_include_diagnostics)
        self.diag_disclosure.setText("将附带脱敏日志" if self.hub.feedback_include_diagnostics else "不含诊断日志")
        self._sync_update_section()
        self._sync_hd_packs_section()
        self._sync_addon_packs_section()
        self._sync_music_packs_section()
        self._sync_feedback_section()
        self._sync_about_badges()

    def _sync_update_section(self) -> None:
        if self._updater is None:
            return
        snap = self._updater.snapshot
        signature = updater_signature(self._updater)
        if snap.phase == "downloading" and signature == self._update_signature:
            self.update_message.setVisible(bool(snap.message and not snap.bytes_downloaded))
            if not snap.bytes_downloaded:
                self.update_message.setText(snap.message)
            self.update_progress_row.sync(snap, "增量补丁" if snap.update_mode == "delta" else "安装包")
            return
        self._update_signature = signature
        tag_map = {
            "idle": "待检查",
            "checking": "检查中…",
            "up_to_date": "已是最新",
            "available": "发现新版本",
            "downloading": "下载中…",
            "ready": "已下载就绪",
            "installing": "正在安装",
            "error": "检查失败",
        }
        self.update_status_tag.setText(tag_map.get(snap.phase, snap.phase))
        self.checked_at_label.setText(f"上次检查 {snap.checked_at}" if snap.checked_at else "")
        delta = snap.update_mode == "delta"
        self.check_btn.setEnabled(snap.phase not in {"checking", "downloading", "installing"}
                                  and not (delta and snap.phase == "ready"))
        self.install_btn.setEnabled(snap.phase == "ready" and self._updater.has_update)

        # Before the first byte the service may be verifying local files or
        # explaining a fallback from delta to a full installer.
        self.update_message.setVisible(snap.phase != "downloading" or bool(snap.message and not snap.bytes_downloaded))
        if snap.message:
            self.update_message.setText(snap.message)
        elif snap.phase == "idle":
            self.update_message.setText("点击右上角按钮可随时检查是否有新版本发布。")
        self.update_message.setProperty("role", "warning" if snap.phase == "error" else "caption")
        self.update_message.style().unpolish(self.update_message)
        self.update_message.style().polish(self.update_message)

        release = snap.release
        show_release = self._updater.has_update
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

        self.update_progress_row.setVisible(snap.phase == "downloading")
        if snap.phase == "downloading":
            self.update_progress_row.sync(snap, "增量补丁" if delta else "安装包")

        has_url = bool(release.download_url)
        self.download_btn.setText("下载增量更新" if delta else "下载更新")
        self.install_btn.setText("立即应用增量更新并重启" if delta else "立即安装更新")
        self.download_btn.setVisible(snap.phase in {"available", "error"} and (delta or has_url))
        self.cancel_download_btn.setVisible(snap.phase == "downloading")
        self.install_btn.setVisible(snap.phase in {"ready", "installing"})
        self.open_folder_btn.setVisible(snap.phase == "ready")
        self.browser_download_btn.setVisible(has_url and snap.phase in {"available", "error"})

    def _sync_hd_packs_section(self) -> None:
        if self._hd_packs is None:
            return
        hd = self._hd_packs
        self.refresh_hd_btn.setEnabled(not hd.catalog_loading)
        if hd.catalog_loading:
            self.hd_status_label.setText("正在获取云端资源包清单…")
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
        # A successful catalog refresh can remove a variant while its original
        # worker still owns the download and can be cancelled.
        active_store = store.active_pet_ids() if store else ()
        pet_ids = dict.fromkeys((*entries_by_id, *cloud, *local, *active_store, *hd.active_pet_ids()))
        busy_phases = {"downloading", "extracting"}
        other_tier_busy = "该灵伴的其他档位正在下载或安装，请等待任务结束。"
        shared_target_busy = "此安装目录已有下载或安装任务，请等待任务结束。"

        def shares_legacy_target(tier):
            root = store._root_for(tier)
            if root is None:
                return False
            if root == hd.hd_root:
                return True
            try:
                return root.resolve() == hd.hd_root.resolve()
            except (OSError, RuntimeError):
                return False

        pet_groups = []
        for pid in pet_ids:
            signature_rows = []
            pet = local.get(pid)
            store_entry = store.entry_for(pid) if store else None
            variants = store_entry.variants if store_entry else {}
            store_task = store.task_for(pid) if store else None
            store_busy = store_task is not None and store_task.phase in busy_phases
            legacy_task = hd.task_for(pid)
            legacy_busy = legacy_task.phase in busy_phases
            tier_items = []
            for tier in ("standard", "hd", "uhd"):
                legacy_installed = tier == "hd" and hd.is_installed(pid)
                store_tier_busy = store_busy and store_task.tier == tier
                legacy = tier == "hd" and not store_tier_busy and (
                    pid in entries_by_id or (legacy_installed and tier not in variants)
                    or legacy_busy
                )
                controller = hd if legacy else store
                installed = ((tier == "standard" and pet is not None and pet.is_bundled)
                             or legacy_installed or (store is not None and store.is_installed(pid, tier)))
                entry = hd.entry_for(pid) if legacy else variants.get(tier)
                active_task = store_tier_busy or (legacy and legacy_busy)
                if controller is None or (entry is None and not installed and not active_task):
                    continue
                task = legacy_task if legacy else store_task
                if not legacy and task.tier != tier:
                    task = PetStoreTaskState()
                conflict = ""
                if legacy and store_busy and shares_legacy_target(store_task.tier):
                    conflict = shared_target_busy
                elif not legacy:
                    if store_busy and not store_tier_busy:
                        conflict = other_tier_busy
                    elif legacy_busy and shares_legacy_target(tier):
                        conflict = shared_target_busy
                active_tier = pet.pack_tier if pet else None
                update = hd.has_update(pid) if legacy else store.has_update(pid, tier)
                row_details = (pid, tier, entry, installed, active_tier, update)
                tier_items.append((*row_details, task, controller, conflict))
                # Download progress already updates the existing widgets directly.
                sig_task = replace(task, bytes_downloaded=0, bytes_total=None, message="") if task.phase == "downloading" else task
                signature_rows.append((*row_details, sig_task, controller, conflict))
            if tier_items:
                display_name = (store_entry.display_name if store_entry else
                                pet.display_name if pet else
                                store_task.display_name if store_busy and store_task.display_name else
                                getattr(tier_items[0][2], "display_name", pid))
                signature = (display_name, bool(pet and pet.is_bundled), tuple(signature_rows))
                pet_groups.append((pid, signature, (pid, pet, display_name, tier_items)))
        empty = "" if hd.catalog_loading or hd.catalog_error else "点击右上角“刷新列表”查看可用的轻享 / 原画 / 母带资源包。"
        for inner, (pid, pet_meta, display_name, tier_items) in self._changed_cards(self.hd_list_layout, pet_groups, empty):
            active_tier = pet_meta.pack_tier if pet_meta is not None else None
            busy_item = next((t for t in tier_items if t[6].phase in busy_phases), None)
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

            update_tags = []
            for _pid, tier, entry, installed, _active, has_update, task, _ctrl, _conflict in tier_items:
                if installed and entry is not None and has_update and task.phase not in busy_phases:
                    update_tag = label(f"{TIER_NAMES[tier]}有新版", "accent")
                    update_tag.setObjectName(f"updates{tier.title()}UpdateTag_{pid}")
                    update_tags.append(update_tag)

            action_buttons = []
            progress_entries = []
            error_messages = []
            for _pid, tier, entry, installed, current_active, has_update, task, controller, conflict in tier_items:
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

                updatable = installed and entry is not None and has_update and task.phase not in busy_phases
                if task.phase in busy_phases:
                    progress_entries.append((controller, pid, tier, f"{prefix}Progress_{pid}"))
                    if task.phase == "downloading":
                        action_buttons.append(
                            self.button(
                                f"取消{tier_label}",
                                lambda p=pid, t=tier, owner=controller: self.cancel_task(owner, p, t),
                                name=f"{prefix}Cancel_{pid}",
                                role="quiet",
                            )
                        )
                    continue
                if task.phase == "error" and task.message:
                    error_messages.append(f"{tier_label}：{task.message}")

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
                            local_bytes=local_bytes, action_hint=conflict or f"点击更新{tier_label}资源包",
                            size_formatter=format_size,
                        )
                        upd_btn.setToolTip(upd_tip)
                        upd_btn.setAccessibleName(f"{display_name} · 更新{tier_label}")
                        upd_btn.setAccessibleDescription(upd_tip)
                        upd_btn.setEnabled(not conflict)
                        action_buttons.append(upd_btn)
                    use_btn = self.button(
                        tier_label,
                        MenuCommand("pack_tier_mode", tier, pid),
                        name=f"{prefix}Use{tier.title()}_{pid}",
                        symbol="check" if using else "",
                        checked=using,
                        role="",
                    )
                    use_btn.setEnabled(not using)
                    use_tip = tier_tooltip(
                        tier, entry, installed=True, active=using, has_update=updatable,
                        local_bytes=local_bytes,
                        action_hint="当前正在使用" if using else f"点击切换至{tier_label}",
                        size_formatter=format_size,
                    )
                    use_btn.setToolTip(use_tip)
                    use_btn.setAccessibleName(f"{display_name} · {tier_label}")
                    use_btn.setAccessibleDescription(use_tip)
                    action_buttons.append(use_btn)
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
                        if not self.hub.arm_store.is_armed(f"{prefix}Remove_{pid}"):
                            rm_btn.setAccessibleName(f"{display_name} · 删除{tier_label}")
                        rm_btn.setAccessibleDescription(rm_tip)
                        action_buttons.append(rm_btn)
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
                        action_hint=conflict or f"点击下载{tier_label}资源包",
                        size_formatter=format_size,
                    )
                    dl_btn.setToolTip(dl_tip)
                    dl_btn.setAccessibleName(f"{display_name} · 下载{tier_label}")
                    dl_btn.setAccessibleDescription(dl_tip)
                    dl_btn.setEnabled(not conflict)
                    action_buttons.append(dl_btn)

            inline_compact = not update_tags and len(action_buttons) <= 2 and not progress_entries and not error_messages
            head_row = row(gap=8)
            head_row.addWidget(ElidedLabel(display_name, "heading"), 1)
            head_row.addWidget(status_tag, 0, Qt.AlignmentFlag.AlignVCenter)
            if inline_compact:
                for btn in action_buttons:
                    head_row.addWidget(btn)
                inner.addLayout(head_row)
            else:
                inner.addLayout(head_row)
                if update_tags:
                    updates_flow = FlowLayout(spacing=6)
                    for tag_widget in update_tags:
                        updates_flow.addWidget(tag_widget)
                    inner.addLayout(updates_flow)
                for ctrl_obj, p_id, p_tier, p_name in progress_entries:
                    self.track_progress(ctrl_obj, p_id, p_tier, inner, p_name)
                for msg in error_messages:
                    inner.addWidget(_pack_details(msg, "warning"))
                if action_buttons:
                    actions = FlowLayout(spacing=6)
                    for btn in action_buttons:
                        actions.addWidget(btn)
                    inner.addLayout(actions)

    def _changed_cards(self, layout, rows, empty):
        """Keep unaffected cards, including their pending delete buttons.

        Build replacement cards before retiring the old ones so track_progress
        can move a running task to its new layout without replacing the bar.
        """
        previous = self._pack_cards.get(layout, {})
        current = self._pack_cards[layout] = {}
        if not rows and empty:
            rows = [(None, empty, None)]
        for index, (key, signature, data) in enumerate(rows):
            cached = previous.get(key)
            if cached is not None and cached[0] == signature:
                current[key] = previous.pop(key)
                widget = cached[1]
                if layout.indexOf(widget) != index:
                    layout.insertWidget(index, widget)
                continue
            if data is None:
                widget = label(empty, "caption", wrap=True)
            else:
                widget = QFrame()
                widget.setObjectName("releaseBox")
            current[key] = signature, widget
            layout.insertWidget(index, widget)
            if data is not None:
                yield column(widget, 10, 6), data
            # A reparented progress widget must be visible as soon as the
            # catalog callback returns, without waiting for a queued layout.
            widget.show()

        for _, widget in previous.values():
            for key, progress in tuple(self._progress_widgets.items()):
                if widget.isAncestorOf(progress):
                    del self._progress_widgets[key]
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
        self.addon_desc_label.setVisible(bool(entries or ctrl.catalog_loading or ctrl.catalog_error))
        local_pets = {pet.pet_id: pet for pet in self.state.snapshot.pets}
        rows = []
        for entry in entries:
            installed = ctrl.is_installed(entry.pet_id, entry.addon_id)
            has_update = ctrl.has_update(entry)
            task = ctrl.task_for(entry.pet_id, entry.addon_id)
            pet_present = entry.pet_id in local_pets
            t_sig = replace(task, bytes_downloaded=0, bytes_total=None, message="") if task.phase == "downloading" else task
            pet_name = local_pets[entry.pet_id].display_name if pet_present else entry.pet_id
            signature = (entry, installed, has_update, t_sig, pet_present, pet_name)
            rows.append((entry.key, signature, (entry, installed, has_update, task, pet_present, pet_name)))
        empty = "" if ctrl.catalog_loading or ctrl.catalog_error else "暂无可用扩展包 · 点击右上角“刷新列表”查看云端目录"
        for inner, data in self._changed_cards(self.addon_list_layout, rows, empty):
            entry, installed, has_update, task, pet_present, pet_name = data
            inner.addWidget(ElidedLabel(f"{pet_name} · {entry.display_name}", "heading"))
            status = FlowLayout(spacing=6)
            status_text = (
                "下载中…" if task.phase == "downloading"
                else ("安装中…" if task.phase == "extracting" else ("已启用" if installed else "未下载"))
            )
            tag = label(status_text, "tag")
            tag.setObjectName(f"addonPackStatus_{entry.pet_id}_{entry.addon_id}")
            status.addWidget(tag)
            if installed and has_update and task.phase not in {"downloading", "extracting"}:
                status.addWidget(label("有新版可更新", "accent"))
            inner.addLayout(status)
            spec_parts = []
            if entry.action_count:
                spec_parts.append(f"{entry.action_count} 个大招动作")
            if entry.resolution:
                spec_parts.append(entry.resolution)
            size_val = entry.size_bytes or ctrl.installed_size_bytes(entry.pet_id, entry.addon_id)
            if size_val:
                spec_parts.append(format_size(size_val))
            if spec_parts:
                specs = _pack_details(" · ".join(spec_parts))
                specs.setObjectName(f"addonPackSpecs_{entry.pet_id}_{entry.addon_id}")
                inner.addWidget(specs)

            if entry.description:
                inner.addWidget(_pack_details(entry.description))
            if not pet_present:
                inner.addWidget(_pack_details(f"提示：请先在灵伴馆下载「{pet_name}」基础包后再启用此扩展。"))

            if task.phase in {"downloading", "extracting"}:
                self.track_progress(ctrl, entry.key, "modular", inner,
                                    f"addonPackProgress_{entry.pet_id}_{entry.addon_id}")
            elif task.phase == "error" and task.message:
                inner.addWidget(_pack_details(task.message, "warning"))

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
                        upd_btn.setAccessibleName(f"更新 {pet_name} · {entry.display_name}")
                        actions.addWidget(upd_btn)
                    rm_btn = self.button(
                        "删除",
                        MenuCommand("addon_pack_remove", entry.addon_id, entry.pet_id),
                        name=f"addonPackRemove_{entry.pet_id}_{entry.addon_id}",
                        role="quiet",
                    )
                    rm_btn.setToolTip(f"删除本地扩展包「{entry.display_name}」（点击两次确认）")
                    if not self.hub.arm_store.is_armed(f"addonPackRemove_{entry.pet_id}_{entry.addon_id}"):
                        rm_btn.setAccessibleName(f"删除 {pet_name} · {entry.display_name}")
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
                    dl_btn.setAccessibleName(f"下载 {pet_name} · {entry.display_name}")
                    actions.addWidget(dl_btn)
            actions.addStretch()
            inner.addLayout(actions)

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
        self.music_desc_label.setVisible(bool(entries or ctrl.catalog_loading or ctrl.catalog_error))
        rows = []
        for entry in entries:
            installed = ctrl.is_installed(entry.pack_id)
            has_update = ctrl.has_update(entry)
            task = ctrl.task_for(entry.pack_id)
            t_sig = replace(task, bytes_downloaded=0, bytes_total=None, message="") if task.phase == "downloading" else task
            rows.append((entry.pack_id, (entry, installed, has_update, t_sig), (entry, installed, has_update, task)))
        empty = "" if ctrl.catalog_loading or ctrl.catalog_error else "暂无可用官方音乐包 · 未下载时仍可在动作页导入本地曲目"
        for inner, (entry, installed, has_update, task) in self._changed_cards(self.music_list_layout, rows, empty):
            inner.addWidget(ElidedLabel(entry.display_name, "heading"))
            status = FlowLayout(spacing=6)
            status_text = (
                "下载中…" if task.phase == "downloading"
                else ("安装中…" if task.phase == "extracting" else ("已下载" if installed else "未下载"))
            )
            tag = label(status_text, "tag")
            tag.setObjectName(f"musicPackStatus_{entry.pack_id}")
            status.addWidget(tag)
            if installed and has_update and task.phase not in {"downloading", "extracting"}:
                status.addWidget(label("有新版可更新", "accent"))
            inner.addLayout(status)
            spec_parts = []
            if entry.track_count:
                spec_parts.append(f"{entry.track_count} 首曲目")
            size_val = entry.size_bytes or ctrl.installed_size_bytes(entry.pack_id)
            if size_val:
                spec_parts.append(format_size(size_val))
            if spec_parts:
                specs = _pack_details(" · ".join(spec_parts))
                specs.setObjectName(f"musicPackSpecs_{entry.pack_id}")
                inner.addWidget(specs)

            if entry.description:
                inner.addWidget(_pack_details(entry.description))

            if task.phase in {"downloading", "extracting"}:
                self.track_progress(ctrl, entry.pack_id, "modular", inner, f"musicPackProgress_{entry.pack_id}")
            elif task.phase == "error" and task.message:
                inner.addWidget(_pack_details(task.message, "warning"))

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
                        upd_btn.setAccessibleName(f"更新 {entry.display_name}")
                        actions.addWidget(upd_btn)
                    rm_btn = self.button(
                        "删除",
                        MenuCommand("music_pack_remove", None, entry.pack_id),
                        name=f"musicPackRemove_{entry.pack_id}",
                        role="quiet",
                    )
                    rm_btn.setToolTip(f"删除本地音乐包「{entry.display_name}」（点击两次确认）")
                    if not self.hub.arm_store.is_armed(f"musicPackRemove_{entry.pack_id}"):
                        rm_btn.setAccessibleName(f"删除 {entry.display_name}")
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
                    dl_btn.setAccessibleName(f"下载 {entry.display_name}")
                    actions.addWidget(dl_btn)
            actions.addStretch()
            inner.addLayout(actions)

    def _sync_feedback_section(self) -> None:
        if self._feedback is None:
            return
        snap = self._feedback.snapshot
        busy = snap.submitting
        has_content = bool(self.content_edit.toPlainText().strip())
        self.submit_btn.setEnabled(not busy and has_content)
        self.submit_btn.setText("提交中…" if busy else "提交反馈")
        self.content_edit.setEnabled(not busy)
        self.contact_edit.setEnabled(not busy)
        self.category_picker.setEnabled(not busy)
        self.diag_switch.setEnabled(not busy)

        if snap.last_error:
            self.feedback_status.setText(snap.last_error)
            set_label_role(self.feedback_status, "error")
        else:
            self.feedback_status.setText(snap.last_message)
            set_label_role(self.feedback_status, "success" if snap.last_message else "info")
