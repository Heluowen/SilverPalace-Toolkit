"""展示层纯文本安全防护（R1）：全仓防 Qt AutoText HTML/富文本注入与安全 InfoBar/弹窗封装。"""

from __future__ import annotations

import html
from typing import Literal

from PySide6.QtCore import Qt
from PySide6.QtGui import Qt as QtGuiNamespace
from PySide6.QtWidgets import QLabel, QMessageBox, QWidget
from qfluentwidgets import InfoBar, InfoBarIcon, InfoBarPosition

InfoBarKind = Literal["success", "info", "warning", "error"]

_ICON_MAP: dict[InfoBarKind, InfoBarIcon] = {
    "success": InfoBarIcon.SUCCESS,
    "info": InfoBarIcon.INFORMATION,
    "warning": InfoBarIcon.WARNING,
    "error": InfoBarIcon.ERROR,
}


def escape_html_text(text: str) -> str:
    """对外部来源文本进行 HTML 实体转义（供需要 HTML 渲染的极少数场景安全使用）。"""
    return html.escape(text, quote=True)


def set_plain_tooltip(widget: QWidget, text: str) -> None:
    """设置强制按纯文本渲染的安全悬浮提示（防 Qt AutoText 富文本/HTML 注入，同时保留 &）。"""
    if not text:
        widget.setToolTip("")
        return
    widget.setToolTip(QtGuiNamespace.convertFromPlainText(text))


def make_plain_label(text: str = "", parent: QWidget | None = None) -> QLabel:
    """创建强制 Qt.TextFormat.PlainText 的 QLabel，杜绝 <b> / <img> 等富文本注入。"""
    label = QLabel(parent)
    label.setTextFormat(Qt.TextFormat.PlainText)
    if text:
        label.setText(text)
    return label


def enforce_plain_text_labels(root: QWidget) -> int:
    """递归将容器内所有 QLabel 锁定为 PlainText 模式，返回处理的标签数量。"""
    count = 0
    for lbl in root.findChildren(QLabel):
        lbl.setTextFormat(Qt.TextFormat.PlainText)
        count += 1
    return count


def show_safe_infobar(
    kind: InfoBarKind,
    *,
    title: str,
    content: str,
    parent: QWidget | None = None,
    duration: int = 2500,
    orient: Qt.Orientation = Qt.Orientation.Horizontal,
    is_closable: bool = True,
    position: InfoBarPosition = InfoBarPosition.TOP_RIGHT,
) -> InfoBar:
    """创建并展示强制 PlainText 的安全 InfoBar：在写入文本前即锁定纯文本格式，杜绝富文本解析。"""
    icon = _ICON_MAP[kind]
    bar = InfoBar(
        icon=icon,
        title="",
        content="",
        orient=orient,
        isClosable=is_closable,
        duration=duration,
        position=position,
        parent=parent,
    )
    bar.titleLabel.setTextFormat(Qt.TextFormat.PlainText)
    bar.contentLabel.setTextFormat(Qt.TextFormat.PlainText)
    bar.title = title
    bar.content = content
    bar.titleLabel.setText(title)
    bar.contentLabel.setText(content)
    # C4：qfluentwidgets.InfoBar 以空串构造时会隐藏 titleLabel/contentLabel，
    # 必须按真实文本显式恢复可见性并重新计算尺寸，避免所有弹窗沦为空白胶囊。
    bar.titleLabel.setVisible(bool(title))
    bar.contentLabel.setVisible(bool(content))
    adjust = getattr(bar, "_adjustText", None)
    if callable(adjust):
        adjust()
    bar.adjustSize()
    bar.show()
    return bar


class SafeInfoBar:
    """qfluentwidgets.InfoBar 安全替代品：所有标题与正文均强制 PlainText，免疫 HTML/富文本注入。"""

    @staticmethod
    def success(
        *,
        title: str,
        content: str,
        parent: QWidget | None = None,
        duration: int = 2500,
    ) -> InfoBar:
        return show_safe_infobar(
            "success", title=title, content=content, parent=parent, duration=duration
        )

    @staticmethod
    def info(
        *,
        title: str,
        content: str,
        parent: QWidget | None = None,
        duration: int = 2500,
    ) -> InfoBar:
        return show_safe_infobar(
            "info", title=title, content=content, parent=parent, duration=duration
        )

    @staticmethod
    def warning(
        *,
        title: str,
        content: str,
        parent: QWidget | None = None,
        duration: int = 3000,
    ) -> InfoBar:
        return show_safe_infobar(
            "warning", title=title, content=content, parent=parent, duration=duration
        )

    @staticmethod
    def error(
        *,
        title: str,
        content: str,
        parent: QWidget | None = None,
        duration: int = 4500,
    ) -> InfoBar:
        return show_safe_infobar(
            "error", title=title, content=content, parent=parent, duration=duration
        )


def ask_plain_question(
    parent: QWidget | None,
    title: str,
    text: str,
    *,
    default_yes: bool = False,
) -> bool:
    """弹出强制 PlainText 的确认对话框，防止动态导入名称触发 QMessageBox 富文本渲染。"""
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Question)
    box.setWindowTitle(title)
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setText(text)
    box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
    box.setDefaultButton(
        QMessageBox.StandardButton.Yes if default_yes else QMessageBox.StandardButton.No
    )
    return box.exec() == int(QMessageBox.StandardButton.Yes)


def show_plain_critical(
    parent: QWidget | None,
    title: str,
    text: str,
) -> None:
    """弹出强制 PlainText 的严重错误提示框，防止配置或异常消息触发富文本解析。"""
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Critical)
    box.setWindowTitle(title)
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setText(text)
    box.setStandardButtons(QMessageBox.StandardButton.Ok)
    box.exec()
