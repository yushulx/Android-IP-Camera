"""Qt user interface: a grid of camera tiles with overlays and snapshots."""

from __future__ import annotations

import math
import re
from datetime import datetime
from pathlib import Path

import numpy as np
from PySide6.QtCore import QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QAction,
    QColor,
    QFont,
    QImage,
    QPainter,
    QPalette,
    QPen,
    QTransform,
)
from PySide6.QtWidgets import (
    QGridLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QSizePolicy,
    QToolBar,
    QWidget,
)

from .discovery import DiscoveryResponder
from .server import MonitorServer
from .session import CameraSession, SessionSnapshot

SNAPSHOT_DIR = Path.home() / "Pictures" / "IPCamera"


def apply_dark_theme(app) -> None:
    app.setStyle("Fusion")
    palette = QPalette()
    palette.setColor(QPalette.ColorRole.Window, QColor(28, 28, 30))
    palette.setColor(QPalette.ColorRole.WindowText, QColor(222, 222, 222))
    palette.setColor(QPalette.ColorRole.Base, QColor(18, 18, 20))
    palette.setColor(QPalette.ColorRole.AlternateBase, QColor(40, 40, 44))
    palette.setColor(QPalette.ColorRole.Text, QColor(222, 222, 222))
    palette.setColor(QPalette.ColorRole.Button, QColor(48, 48, 52))
    palette.setColor(QPalette.ColorRole.ButtonText, QColor(222, 222, 222))
    palette.setColor(QPalette.ColorRole.Highlight, QColor(0, 120, 215))
    palette.setColor(QPalette.ColorRole.HighlightedText, QColor(255, 255, 255))
    app.setPalette(palette)


def array_to_qimage(array: np.ndarray) -> QImage:
    height, width = array.shape[:2]
    stride = int(array.strides[0])
    image = QImage(
        array.data, width, height, stride, QImage.Format.Format_RGB888
    )
    if image.isNull():
        image = QImage(
            array.tobytes(), width, height, width * 3, QImage.Format.Format_RGB888
        )
    return image


class CameraTile(QWidget):
    focus_requested = Signal(object)

    def __init__(self, session: CameraSession, parent: QWidget | None = None):
        super().__init__(parent)
        self.session = session
        self.setMinimumSize(160, 90)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._snapshot: SessionSnapshot | None = None
        self._image: QImage | None = None
        self._image_array: np.ndarray | None = None
        self._image_seq = -1
        self._mono = QFont("Consolas")
        if not self._mono.exactMatch():
            self._mono = QFont("Courier New")
        self._mono.setPointSize(9)
        self.refresh()

    def refresh(self) -> None:
        snapshot = self.session.snapshot()
        changed = self._snapshot is None or snapshot.frame_seq != self._snapshot.frame_seq
        self._snapshot = snapshot
        if changed:
            self.update()

    def current_image(self) -> QImage | None:
        return self._current_image()

    def _current_image(self) -> QImage | None:
        snapshot = self._snapshot
        if snapshot is None or snapshot.frame is None:
            return None
        if self._image_seq != snapshot.frame_seq or self._image is None:
            array = snapshot.frame
            self._image = array_to_qimage(array)
            self._image_array = array
            self._image_seq = snapshot.frame_seq
        return self._image

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt naming
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(10, 10, 12))
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        area = self.rect().adjusted(1, 1, -1, -1)
        snapshot = self._snapshot
        image = self._current_image()
        if image is not None and snapshot is not None:
            self._draw_frame(painter, image, snapshot.rotation, area)
        if snapshot is not None:
            self._draw_overlay(painter, snapshot, area)
        painter.setPen(QPen(QColor(70, 70, 74), 1))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(self.rect().adjusted(0, 0, -1, -1), 6, 6)

    def _draw_frame(
        self, painter: QPainter, image: QImage, rotation: int, area
    ) -> None:
        rotation %= 360
        display_w = image.height() if rotation in (90, 270) else image.width()
        display_h = image.width() if rotation in (90, 270) else image.height()
        if display_w <= 0 or display_h <= 0:
            return
        scale = min(area.width() / display_w, area.height() / display_h)
        painter.save()
        painter.translate(area.center())
        if rotation:
            painter.rotate(rotation)
        draw_w = image.width() * scale
        draw_h = image.height() * scale
        painter.drawImage(QRectF(-draw_w / 2, -draw_h / 2, draw_w, draw_h), image)
        painter.restore()

    def _draw_overlay(
        self, painter: QPainter, snapshot: SessionSnapshot, area
    ) -> None:
        lines = [snapshot.name]
        resolution = (
            f"{snapshot.width}x{snapshot.height}"
            if snapshot.width and snapshot.height
            else "no video"
        )
        lines.append(
            f"{snapshot.source}  {resolution}  {snapshot.fps:.1f} fps  "
            f"{snapshot.kbps:.0f} kbps"
        )
        if not snapshot.active:
            lines.append("SIGNAL LOST")
        elif snapshot.awaiting_keyframe:
            lines.append("waiting for keyframe")
        elif snapshot.lost_frames:
            lines.append(f"dropped frames: {snapshot.lost_frames}")
        painter.setFont(self._mono)
        metrics = painter.fontMetrics()
        box_width = max(metrics.horizontalAdvance(line) for line in lines) + 16
        line_height = metrics.height()
        box_height = line_height * len(lines) + 10
        x = area.left() + 8
        y = area.bottom() - box_height - 8
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(0, 0, 0, 165))
        painter.drawRoundedRect(QRectF(x, y, box_width, box_height), 4, 4)
        painter.setPen(QColor(235, 235, 235))
        text_y = y + 5 + metrics.ascent()
        for line in lines:
            painter.drawText(int(x + 8), int(text_y), line)
            text_y += line_height

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802 - Qt naming
        self.focus_requested.emit(self)
        event.accept()


class MainWindow(QMainWindow):
    def __init__(
        self,
        server: MonitorServer,
        discovery: DiscoveryResponder | None = None,
    ):
        super().__init__()
        self._server = server
        self._discovery = discovery
        self._tiles: dict[str, CameraTile] = {}
        self._hidden: set[str] = set()
        self._focus_tile: CameraTile | None = None

        self.setWindowTitle("IP Camera Monitor")
        self.resize(1280, 720)
        self.setMinimumSize(800, 480)

        central = QWidget(self)
        self._grid = QGridLayout(central)
        self._grid.setContentsMargins(6, 6, 6, 6)
        self._grid.setSpacing(6)
        self.setCentralWidget(central)

        self._status_label = QLabel()
        self.statusBar().addWidget(self._status_label)

        toolbar = QToolBar("Main", self)
        toolbar.setMovable(False)
        self.addToolBar(toolbar)

        snapshot_action = QAction("Snapshot", self)
        snapshot_action.setShortcut("S")
        snapshot_action.setToolTip(
            "Save JPEG snapshots to Pictures/IPCamera (focused camera, or all)"
        )
        snapshot_action.triggered.connect(self._save_snapshots)
        toolbar.addAction(snapshot_action)

        fullscreen_action = QAction("Fullscreen", self)
        fullscreen_action.setShortcut("F11")
        fullscreen_action.setToolTip("Toggle fullscreen (F11)")
        fullscreen_action.triggered.connect(self._toggle_fullscreen)
        toolbar.addAction(fullscreen_action)

        clear_action = QAction("Remove Offline", self)
        clear_action.setToolTip(
            "Remove tiles for cameras that stopped streaming. "
            "Snapshot files are not deleted."
        )
        clear_action.triggered.connect(self._clear_offline)
        toolbar.addAction(clear_action)

        self._frame_timer = QTimer(self)
        self._frame_timer.setInterval(33)
        self._frame_timer.timeout.connect(self._on_frame_timer)
        self._frame_timer.start()

        self._sync_timer = QTimer(self)
        self._sync_timer.setInterval(500)
        self._sync_timer.timeout.connect(self._sync_sessions)
        self._sync_timer.start()

        self._status_timer = QTimer(self)
        self._status_timer.setInterval(1000)
        self._status_timer.timeout.connect(self._update_status)
        self._status_timer.start()

        self._sync_sessions()
        self._update_status()

    # -- session / tile management -----------------------------------------

    def _sync_sessions(self) -> None:
        changed = False
        sessions = sorted(self._server.sessions(), key=lambda item: item.key)
        for session in sessions:
            if session.key in self._hidden:
                if not session.snapshot().active:
                    continue
                self._hidden.discard(session.key)
            if session.key in self._tiles:
                continue
            tile = CameraTile(session)
            tile.focus_requested.connect(self._toggle_focus)
            self._tiles[session.key] = tile
            changed = True
        if changed:
            self._relayout()

    def _relayout(self) -> None:
        while self._grid.count():
            self._grid.takeAt(0)
        if self._focus_tile is not None:
            visible = [self._focus_tile]
        else:
            visible = list(self._tiles.values())
        for index, tile in enumerate(visible):
            tile.setVisible(True)
        for key, tile in self._tiles.items():
            if tile not in visible:
                tile.setVisible(False)
        if not visible:
            return
        columns = max(1, math.ceil(math.sqrt(len(visible))))
        for index, tile in enumerate(visible):
            self._grid.addWidget(tile, index // columns, index % columns)

    def _toggle_focus(self, tile: CameraTile) -> None:
        self._focus_tile = None if self._focus_tile is tile else tile
        self._relayout()

    def _clear_offline(self) -> None:
        removed = 0
        for key, tile in list(self._tiles.items()):
            snapshot = tile.session.snapshot()
            if snapshot.active:
                continue
            self._grid.removeWidget(tile)
            tile.setParent(None)
            tile.deleteLater()
            self._tiles.pop(key, None)
            self._hidden.add(key)
            removed += 1
            if self._focus_tile is tile:
                self._focus_tile = None
        self._relayout()
        self.statusBar().showMessage(
            f"Removed {removed} offline camera tile(s). Snapshots are unchanged.",
            4000,
        )

    # -- timers -------------------------------------------------------------

    def _on_frame_timer(self) -> None:
        for tile in self._tiles.values():
            if tile.isVisible():
                tile.refresh()

    def _update_status(self) -> None:
        total = len(self._tiles)
        active = sum(
            1 for tile in self._tiles.values() if tile.session.snapshot().active
        )
        discovery_port = self._discovery.port if self._discovery else "off"
        self._status_label.setText(
            f"UDP {self._server.port}   Discovery {discovery_port}   "
            f"{active}/{total} camera(s)   "
            "Double-click: focus   S: snapshot   F11: fullscreen"
        )

    # -- actions ------------------------------------------------------------

    def _save_snapshots(self) -> None:
        targets = (
            [self._focus_tile]
            if self._focus_tile is not None
            else list(self._tiles.values())
        )
        saved = 0
        SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
        for tile in targets:
            if tile is None:
                continue
            snapshot = tile.session.snapshot()
            image = tile.current_image()
            if image is None or image.isNull():
                continue
            if snapshot.rotation % 360:
                image = image.transformed(
                    QTransform().rotate(snapshot.rotation),
                    Qt.TransformationMode.SmoothTransformation,
                )
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            safe_ip = re.sub(r"[^0-9A-Za-z_.-]", "_", snapshot.source)
            path = SNAPSHOT_DIR / f"{safe_ip}_{stamp}.jpg"
            if image.save(str(path), "JPG", 90):
                saved += 1
        if saved == 0:
            QMessageBox.information(
                self, "Snapshot", "No video frame is available yet."
            )
            return
        self.statusBar().showMessage(
            f"Saved {saved} snapshot(s) to {SNAPSHOT_DIR}", 6000
        )
        QMessageBox.information(
            self,
            "Snapshot saved",
            f"Saved {saved} snapshot(s) to:\n{SNAPSHOT_DIR}",
        )

    def _toggle_fullscreen(self) -> None:
        if self.isFullScreen():
            self.showNormal()
        else:
            self.showFullScreen()

    # -- events -------------------------------------------------------------

    def keyPressEvent(self, event) -> None:  # noqa: N802 - Qt naming
        if event.key() == Qt.Key.Key_Escape:
            if self.isFullScreen():
                self.showNormal()
            elif self._focus_tile is not None:
                self._focus_tile = None
                self._relayout()
            else:
                super().keyPressEvent(event)
            return
        super().keyPressEvent(event)

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt naming
        self._server.stop()
        if self._discovery is not None:
            self._discovery.stop()
        super().closeEvent(event)
