"""AI 接入 · MCP 客户端配置与连通性检测对话框。"""

from __future__ import annotations

import threading

from .common import (
    QApplication,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QTimer,
    QVBoxLayout,
    QWidget,
    Qt,
)
from .widgets import QMessageBox
from mcp import bridge_client, configs


def _launcher_text(command: str, args: list[str]) -> str:
    parts = [f'"{command}"' if " " in command else command]
    for arg in args:
        parts.append(f'"{arg}"' if " " in arg else arg)
    return " ".join(parts)


class McpAccessDialog(QDialog):
    """Shows bridge status, per-client one-click config actions and a handshake test."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("AI 接入 · MCP 客户端配置")
        self.setMinimumSize(860, 600)
        self.resize(980, 680)
        self._rows_layout = None
        self._check_timer = None
        self._check_pending = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 14)
        layout.setSpacing(10)

        title = QLabel("MCP 客户端配置")
        title.setObjectName("sectionTitle")
        layout.addWidget(title)

        self.bridge_label = QLabel()
        self.bridge_label.setWordWrap(True)
        self.bridge_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.bridge_label)

        hint = QLabel(
            "权限说明：在登录页勾选“开启 AI 接入”并进入工作站后，AI 通过本机回环接口拥有与本软件相同的权限。"
            "写入客户端配置只会追加或更新 mcu-studio 条目，保留其他服务器和设置；客户端配置中不保存端口和令牌，程序重启后无需重配。"
        )
        hint.setObjectName("appSubtitle")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        self.launcher_label = QLabel()
        self.launcher_label.setObjectName("appSubtitle")
        self.launcher_label.setWordWrap(True)
        self.launcher_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.launcher_label)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        container = QWidget()
        self._rows_layout = QVBoxLayout(container)
        self._rows_layout.setContentsMargins(0, 0, 0, 0)
        self._rows_layout.setSpacing(8)
        scroll.setWidget(container)
        layout.addWidget(scroll, 1)

        self.status_label = QLabel()
        self.status_label.setWordWrap(True)
        self.status_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.status_label)

        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        self.btn_copy_generic = QPushButton("复制通用 JSON 配置")
        self.btn_copy_generic.setToolTip("复制适用于 mcpServers 根键的 JSON 片段，可粘贴到任意 MCP 客户端")
        self.btn_copy_generic.clicked.connect(self._copy_generic)
        buttons.addWidget(self.btn_copy_generic)
        self.btn_check = QPushButton("检测 MCP 连通性")
        self.btn_check.setToolTip("按当前启动命令启动一次 MCP 服务器，完成 initialize 和 tools/list 握手")
        self.btn_check.clicked.connect(self._check_connection)
        buttons.addWidget(self.btn_check)
        self.btn_refresh = QPushButton("刷新")
        self.btn_refresh.clicked.connect(self.refresh)
        buttons.addWidget(self.btn_refresh)
        buttons.addStretch()
        close_button = QPushButton("关闭")
        close_button.clicked.connect(self.accept)
        buttons.addWidget(close_button)
        layout.addLayout(buttons)

        self.refresh()

    # ------------------------------------------------------------------ rows

    def _clear_rows(self) -> None:
        while self._rows_layout.count():
            item = self._rows_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

    def _add_row(self, status: dict) -> None:
        state_text, state_color = {
            "installed": ("已写入", "#2e9d4f"),
            "new_file": ("可新建配置", "#3b82f6"),
            "available": ("可写入", "#3b82f6"),
            "missing": ("未检测到配置目录", "#8b949e"),
            "error": ("无法自动合并", "#ff6961"),
        }.get(status["state"], (status["state"], "#8b949e"))

        frame = QFrame()
        frame.setObjectName("heroPanel")
        outer = QHBoxLayout(frame)
        outer.setContentsMargins(12, 10, 12, 10)
        outer.setSpacing(12)

        info = QVBoxLayout()
        info.setSpacing(3)
        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        name = QLabel(status["label"])
        name.setStyleSheet("font-weight: 700; font-size: 14px;")
        title_row.addWidget(name)
        badge = QLabel(state_text)
        badge.setStyleSheet(f"color: {state_color}; font-weight: 600;")
        title_row.addWidget(badge)
        title_row.addStretch()
        info.addLayout(title_row)
        path_label = QLabel(status["path"])
        path_label.setObjectName("appSubtitle")
        path_label.setWordWrap(True)
        path_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        info.addWidget(path_label)
        if status.get("error"):
            error_label = QLabel(status["error"])
            error_label.setWordWrap(True)
            error_label.setStyleSheet("color: #ff6961; font-size: 12px;")
            info.addWidget(error_label)
        outer.addLayout(info, 1)

        actions = QHBoxLayout()
        actions.setSpacing(6)
        client_id = status["id"]
        label = status["label"]
        copy_button = QPushButton("复制配置")
        copy_button.setMinimumWidth(78)
        copy_button.clicked.connect(lambda _checked=False, cid=client_id: self._copy_client(cid))
        actions.addWidget(copy_button)
        install_button = QPushButton("更新" if status["installed"] else "写入")
        install_button.setMinimumWidth(72)
        if not status["installed"] and status["state"] in ("new_file", "available"):
            install_button.setObjectName("primaryButton")
        install_button.setEnabled(
            status["state"] in ("new_file", "available", "installed")
        )
        install_button.clicked.connect(
            lambda _checked=False, cid=client_id, name=label: self._install_client(cid, name)
        )
        actions.addWidget(install_button)
        remove_button = QPushButton("移除")
        remove_button.setMinimumWidth(64)
        remove_button.setEnabled(bool(status["installed"]))
        remove_button.clicked.connect(
            lambda _checked=False, cid=client_id, name=label: self._remove_client(cid, name)
        )
        actions.addWidget(remove_button)
        outer.addLayout(actions)
        self._rows_layout.addWidget(frame)

    def refresh(self) -> None:
        self._refresh_bridge_status()
        self._clear_rows()
        for status in configs.client_statuses():
            self._add_row(status)
        self._rows_layout.addStretch()

    def _refresh_bridge_status(self) -> None:
        command, args = configs.default_launcher()
        self.launcher_label.setText("当前写入的启动命令：" + _launcher_text(command, args))
        try:
            entries = bridge_client.list_instances()
        except Exception:  # noqa: BLE001
            entries = []
        if not entries:
            self.bridge_label.setText(
                "AI 接口状态：未运行。请先在登录页勾选“开启 AI 接入”并进入工作站；进入工作站后可从顶部“AI 接入”按钮再次打开本窗口。"
            )
            self.bridge_label.setStyleSheet("color: #ffb340; font-weight: 600;")
        elif len(entries) == 1:
            entry = entries[0]
            profile = f" · 配置档 {entry.get('profile_id')}" if entry.get("profile_id") is not None else ""
            self.bridge_label.setText(
                f"AI 接口状态：运行中 · {entry.get('url')} · PID {entry.get('pid')} · v{entry.get('version')}{profile}"
            )
            self.bridge_label.setStyleSheet("color: #2e9d4f; font-weight: 600;")
        else:
            lines = [
                f"PID {entry.get('pid')} · {entry.get('url')} · 配置档 {entry.get('profile_id')}"
                for entry in entries
            ]
            self.bridge_label.setText(
                "AI 接口状态：检测到多个运行窗口。请在客户端环境变量设置 "
                "MCU_BRIDGE_INSTANCE=<pid 或配置档 ID> 指定要操作的实例：\n" + "\n".join(lines)
            )
            self.bridge_label.setStyleSheet("color: #ffb340; font-weight: 600;")

    # --------------------------------------------------------------- actions

    def _set_status(self, text: str, error: bool = False) -> None:
        self.status_label.setText(text)
        self.status_label.setStyleSheet("color: #ff6961;" if error else "")

    def _copy_text(self, text: str, message: str) -> None:
        QApplication.clipboard().setText(text)
        self._set_status(message)

    def _copy_generic(self) -> None:
        self._copy_text(
            configs.generic_snippet(),
            "已复制通用 MCP JSON 配置，可粘贴到客户端的 mcpServers 配置中。",
        )

    def _copy_client(self, client_id: str) -> None:
        try:
            snippet = configs.config_snippet(client_id)
        except configs.ConfigError as exc:
            self._set_status(f"复制失败：{exc}", True)
            return
        label = next(
            (client["label"] for client in configs.client_definitions() if client["id"] == client_id),
            client_id,
        )
        self._copy_text(snippet, f"已复制 {label} 的 MCP 配置片段。")

    def _install_client(self, client_id: str, label: str) -> None:
        try:
            preview = configs.preview_install(client_id)
        except configs.ConfigError as exc:
            self._set_status(str(exc), True)
            return
        if preview["action"] == "unavailable":
            QMessageBox.information(
                self,
                "无法自动写入",
                f"{label}：{preview['message']}\n\n可点击“复制配置”手动添加。",
            )
            return
        if preview["action"] == "error":
            QMessageBox.warning(
                self,
                "无法自动写入",
                f"{label}：{preview['error']}\n\n可点击“复制配置”手动合并。",
            )
            return
        if preview["action"] == "unchanged":
            self._set_status(f"{label}：{preview['message']}")
            return
        action_text = "新建" if preview["action"] == "create" else "更新"
        prompt = (
            f"将{action_text}配置文件：\n{preview['path']}\n\n"
            f"{preview['message']}\n\n"
            f"条目：mcu-studio\n启动命令：{_launcher_text(preview['command'], preview['args'])}\n\n"
            "确认写入？"
        )
        answer = QMessageBox.question(
            self,
            "写入 MCP 配置",
            prompt,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            outcome = configs.install_client(client_id, expected_existing=preview["current_text"])
        except (configs.ConfigError, OSError) as exc:
            QMessageBox.warning(self, "写入失败", str(exc))
            self._set_status(f"写入失败：{exc}", True)
            self.refresh()
            return
        self._set_status(
            f"{label}：{outcome['message']} {outcome['path']}。如客户端已在运行，请刷新或重启客户端。"
        )
        self.refresh()

    def _remove_client(self, client_id: str, label: str) -> None:
        try:
            preview = configs.preview_remove(client_id)
        except configs.ConfigError as exc:
            self._set_status(str(exc), True)
            return
        if preview["action"] == "error":
            QMessageBox.warning(self, "无法自动移除", f"{label}：{preview['error']}")
            return
        if not preview.get("changed"):
            self._set_status(f"{label}：{preview['message']}")
            return
        prompt = (
            f"将从以下配置文件移除 mcu-studio 条目：\n{preview['path']}\n\n"
            f"{preview['message']}\n\n确认移除？"
        )
        answer = QMessageBox.question(
            self,
            "移除 MCP 配置",
            prompt,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            outcome = configs.remove_client(client_id, expected_existing=preview["current_text"])
        except (configs.ConfigError, OSError) as exc:
            QMessageBox.warning(self, "移除失败", str(exc))
            self._set_status(f"移除失败：{exc}", True)
            self.refresh()
            return
        self._set_status(f"{label}：{outcome['message']} {outcome['path']}")
        self.refresh()

    def _check_connection(self) -> None:
        if self._check_pending:
            return
        self._check_pending = True
        self.btn_check.setEnabled(False)
        self._set_status("正在启动 MCP 服务器并进行 initialize / tools/list 握手…")
        box: dict = {}

        def worker():
            try:
                box["result"] = configs.test_connection(timeout=10.0)
            except Exception as exc:  # noqa: BLE001
                box["result"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

        threading.Thread(target=worker, daemon=True, name="mcp-connection-check").start()
        if self._check_timer is not None:
            self._check_timer.stop()
        self._check_timer = QTimer(self)
        self._check_timer.setInterval(120)
        self._check_timer.timeout.connect(lambda: self._poll_check_result(box))
        self._check_timer.start()

    def _poll_check_result(self, box: dict) -> None:
        result = box.get("result")
        if result is None:
            return
        if self._check_timer is not None:
            self._check_timer.stop()
        self._check_pending = False
        self.btn_check.setEnabled(True)
        if result.get("ok"):
            server = result.get("server") or {}
            self._set_status(
                f"连通性正常：{server.get('name')} v{server.get('version')} "
                f"返回 {result.get('toolCount')} 个工具，握手耗时 {result.get('elapsedMs')} ms。"
            )
        else:
            self._set_status(
                f"连通性检测失败：{result.get('error')}。请确认启动命令可执行；打包版应为 Mcu_Studio.exe --mcp。",
                True,
            )
