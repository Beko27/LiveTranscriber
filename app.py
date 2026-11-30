"""Live Transcriber - floating captions for whatever your PC is playing."""
import datetime
import html
import math
import os
import sys
import threading
import time
from pathlib import Path

from PySide6.QtCore import (QEasingCurve, QLockFile, QObject, QPoint, QPropertyAnimation, QRect,
                            QRectF, QSize, QStandardPaths, Qt, QTimer, Signal)
from PySide6.QtGui import (QAction, QColor, QCursor, QFont, QFontMetrics, QGuiApplication, QIcon,
                           QKeySequence, QPainter, QPainterPath, QPalette, QPen, QShortcut,
                           QTextBlockFormat, QTextCharFormat, QTextCursor, QTextDocument)
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDialog, QFileDialog,
                               QFormLayout, QHBoxLayout, QLabel, QLineEdit, QMenu, QMessageBox,
                               QProgressBar, QPushButton, QSlider, QSystemTrayIcon, QTextEdit,
                               QToolButton, QVBoxLayout, QWidget)

import engine
import summary
from engine import Engine, log

TITLE = "Live Transcriber"
STOPPED_MESSAGE = "Transcription off  ·  hover, then press play"
ACCENT = "#5aa9ff"
PARTIAL_COLOR = "#8ec5ff"
PAD_X, PAD_Y = 24, 14
REC_W = 74                     # width of the REC chip
PAD_R = REC_W + 22             # right padding of the caption text, so it never runs under the chip
IDLE_HEIGHT = 44
EDGE = 10                      # px at the left/right edge that resize the bar
MIN_WIDTH, MIN_FONT, MAX_FONT = 420, 12, 48

STATE_COLORS = {
    "loading": "#5aa9ff",
    "stopped": "#8a93a3",
    "listening": "#3ddc84",
    "paused": "#f5b942",
    "error": "#ff5d5d",
}

LANGUAGES = [
    ("Auto-detect", None), ("English", "en"), ("Filipino / Tagalog", "tl"), ("Japanese", "ja"),
    ("Korean", "ko"), ("Chinese", "zh"), ("Spanish", "es"), ("French", "fr"), ("German", "de"),
    ("Italian", "it"), ("Portuguese", "pt"), ("Russian", "ru"), ("Hindi", "hi"),
    ("Indonesian", "id"), ("Vietnamese", "vi"), ("Thai", "th"), ("Arabic", "ar"),
    ("Turkish", "tr"), ("Dutch", "nl"), ("Polish", "pl"), ("Ukrainian", "uk"),
]
MODELS = [   # label, model, download size
    ("Best accuracy", "large-v3-turbo", "1.6 GB"),
    ("Balanced", "medium", "1.5 GB"),
    ("Fastest", "small", "0.5 GB"),
]


def fmt_size(n):
    return f"{n / 1e9:.1f} GB" if n >= 1e9 else f"{n / 1e6:.0f} MB"

# Segoe Fluent Icons glyphs (built into Windows 11)
ICON_FONT = "Segoe Fluent Icons"
G_DOC = ""
G_STOP = ""
G_PAUSE, G_PLAY, G_SETTINGS, G_CLOSE = "", "", "", ""


# ---- start with Windows ---------------------------------------------------
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def autostart_enabled():
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            winreg.QueryValueEx(key, engine.APP_NAME)
            return True
    except OSError:
        return False


def set_autostart(on):
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if on:
            winreg.SetValueEx(key, engine.APP_NAME, 0, winreg.REG_SZ, f'"{sys.executable}"')
        else:
            try:
                winreg.DeleteValue(key, engine.APP_NAME)
            except OSError:
                pass


# ---- small widgets --------------------------------------------------------
class PulseDot(QWidget):
    """Status light; breathes while the app is working."""

    def __init__(self, parent):
        super().__init__(parent)
        self.setFixedSize(12, 12)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.color = QColor(STATE_COLORS["loading"])
        self.pulsing = True
        self.timer = QTimer(self, interval=40, timeout=self.update)
        self.timer.start()

    def set_state(self, state):
        self.color = QColor(STATE_COLORS[state])
        self.pulsing = state in ("loading", "listening")
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        level = 0.5 + 0.5 * math.sin(time.monotonic() * 3.0) if self.pulsing else 1.0
        halo = QColor(self.color)
        halo.setAlphaF(0.28 * level)
        p.setBrush(halo)
        p.drawEllipse(QRectF(0, 0, 12, 12))
        core = QColor(self.color)
        core.setAlphaF(0.55 + 0.45 * level)
        p.setBrush(core)
        p.drawEllipse(QRectF(3, 3, 6, 6))


class ToolBar(QWidget):
    """The three buttons that appear when the mouse is over the bar."""

    def __init__(self, parent, on_pause, on_history, on_settings, on_quit):
        super().__init__(parent)
        self.setAttribute(Qt.WA_StyledBackground)
        self.setObjectName("tools")
        self.setStyleSheet(f"""
            #tools {{ background: rgba(34, 36, 44, 235); border-radius: 11px; }}
            QToolButton {{ color: #e9ecf2; background: transparent; border: none;
                           border-radius: 8px; font-family: "{ICON_FONT}"; font-size: 14px; }}
            QToolButton:hover {{ background: rgba(255, 255, 255, 38); }}
            QToolButton#close:hover {{ background: #d9453c; color: white; }}
        """)
        row = QHBoxLayout(self)
        row.setContentsMargins(4, 4, 4, 4)
        row.setSpacing(2)
        self.pause = self._button(G_PLAY, "Start transcribing", on_pause)
        self.history = self._button(G_DOC, "Full transcript (everything said so far)", on_history)
        self.settings = self._button(G_SETTINGS, "Settings", on_settings)
        self.close_btn = self._button(G_CLOSE, "Quit Live Transcriber", on_quit)
        self.close_btn.setObjectName("close")
        for b in (self.pause, self.history, self.settings, self.close_btn):
            row.addWidget(b)
        self.adjustSize()

    def _button(self, glyph, tip, slot):
        b = QToolButton(self)
        b.setText(glyph)
        b.setToolTip(tip)
        b.setFixedSize(30, 28)
        b.setCursor(Qt.PointingHandCursor)
        b.setFocusPolicy(Qt.NoFocus)
        b.clicked.connect(slot)
        return b

    def set_running(self, running):
        self.pause.setText(G_STOP if running else G_PLAY)
        self.pause.setToolTip("Stop transcribing" if running else "Start transcribing")


class RecButton(QWidget):
    """Always-visible REC chip: saves the captions to a text document while it is on."""

    def __init__(self, parent, on_click):
        super().__init__(parent)
        self.on_click = on_click
        self.active = False
        self.started = time.monotonic()
        self.hovered = False
        self.setFixedSize(REC_W, 26)
        self.setCursor(Qt.PointingHandCursor)
        self.timer = QTimer(self, interval=100, timeout=self.update)
        self.timer.start()
        self.set_active(False)

    def set_active(self, on):
        self.active = on
        self.started = time.monotonic()
        self.setToolTip("Recording the captions to a document. Click to stop and save."
                        if on else "Click to start saving the captions to a text document")
        self.update()

    def enterEvent(self, _):
        self.hovered = True
        self.update()

    def leaveEvent(self, _):
        self.hovered = False
        self.update()

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self.on_click()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        radius = rect.height() / 2
        lift = 22 if self.hovered else 0
        if self.active:
            p.setBrush(QColor(217, 69, 60, 70 + lift))
            p.setPen(QPen(QColor(255, 110, 100, 170), 1))
        else:
            p.setBrush(QColor(255, 255, 255, 24 + lift))
            p.setPen(QPen(QColor(255, 255, 255, 46), 1))
        p.drawRoundedRect(rect, radius, radius)

        dot = QRectF(10, (self.height() - 9) / 2, 9, 9)
        font = QFont("Segoe UI", 9)
        font.setWeight(QFont.DemiBold)
        p.setFont(font)
        if self.active:
            level = 0.5 + 0.5 * math.sin(time.monotonic() * 4.0)
            glow = QColor(255, 80, 70, int(70 * level))
            p.setPen(Qt.NoPen)
            p.setBrush(glow)
            p.drawEllipse(dot.adjusted(-3, -3, 3, 3))
            p.setBrush(QColor(255, 82, 72, int(170 + 85 * level)))
            p.drawEllipse(dot)
            secs = int(time.monotonic() - self.started)
            clock = f"{secs // 3600}:{secs % 3600 // 60:02d}:{secs % 60:02d}" if secs >= 3600 else f"{secs // 60}:{secs % 60:02d}"
            label = f"REC {clock}"
            p.setPen(QColor("#ffb8b0"))
        else:
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(QColor("#aeb4c0"), 1.4))
            p.drawEllipse(dot)
            label = "REC"
            p.setPen(QColor("#c9ced8"))
        p.drawText(QRectF(24, 0, self.width() - 28, self.height()), Qt.AlignVCenter | Qt.AlignLeft, label)


# ---- the caption bar ------------------------------------------------------
class CaptionBar(QWidget):
    """A small status pill while nothing is said; grows into a caption bar
    when there is speech. Drag to move, drag the side edges to resize,
    scroll to change the text size."""

    def __init__(self, cfg, ctl):
        super().__init__(None, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.cfg, self.ctl = cfg, ctl
        self.setWindowTitle(TITLE)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setMouseTracking(True)

        self.committed = self.partial = ""
        self.state, self.message = "loading", "Starting…"
        self.progress = None        # 0..1 while a model is downloading
        self.hover = False
        self.mode = None            # 'move' / 'resize' while a mouse button is down
        self.grab_offset = QPoint()

        self.clip = QWidget(self)
        self.clip.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.caption = QLabel(self.clip)
        self.caption.setTextFormat(Qt.RichText)
        self.caption.setWordWrap(True)
        self.caption.setAlignment(Qt.AlignLeft | Qt.AlignTop)

        self.dot = PulseDot(self)
        self.status = QLabel(self)
        self.status.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.status.setStyleSheet("color: #c9ced8;")
        self.status.setFont(QFont("Segoe UI", 10))

        self.tools = ToolBar(self, ctl.toggle_transcribing, ctl.open_history, ctl.open_settings, ctl.quit)
        self.tools.hide()
        self.rec = RecButton(self, ctl.toggle_recording)

        self.anim = QPropertyAnimation(self, b"geometry", self)
        self.anim.setDuration(110)
        self.anim.setEasingCurve(QEasingCurve.OutCubic)

        self.apply_font()
        pos = cfg.get("pos")
        if pos and any(s.geometry().contains(QPoint(pos[0], pos[1] - 10)) for s in QGuiApplication.screens()):
            self.cx, self.bottom = pos
        else:
            area = QGuiApplication.primaryScreen().availableGeometry()
            self.cx, self.bottom = area.center().x(), area.bottom() - 56
        self.refresh(animate=False)

    # -- content -----------------------------------------------------------
    @property
    def captioning(self):
        return bool(self.committed or self.partial)

    def apply_font(self):
        font = QFont("Segoe UI Variable Display")
        font.setPointSize(self.cfg["font_size"])
        font.setWeight(QFont.DemiBold)
        self.caption.setFont(font)

    def set_caption(self, committed, partial):
        self.committed, self.partial = committed, partial
        parts = []
        if committed:
            parts.append(f'<span style="color:#ffffff">{html.escape(committed)}</span>')
        if partial:
            parts.append(f'<span style="color:{PARTIAL_COLOR}">{html.escape(partial)}</span>')
        self.caption.setText(" ".join(parts))
        self.refresh()

    def set_recording(self, on):
        self.rec.set_active(on)

    def set_status(self, state, message, progress=None):
        self.state, self.message, self.progress = state, message, progress
        self.dot.set_state(state)
        self.tools.set_running(state != "stopped")
        self.refresh()

    # -- geometry ----------------------------------------------------------
    def _caption_metrics(self):
        inner = self.cfg["width"] - PAD_X - PAD_R
        text_h = self.caption.heightForWidth(inner)
        line = QFontMetrics(self.caption.font()).lineSpacing()
        return inner, text_h, min(text_h, line * self.cfg["max_lines"])

    def target_rect(self):
        if self.captioning:
            _, _, shown = self._caption_metrics()
            w, h = self.cfg["width"], shown + 2 * PAD_Y
        else:
            fm = QFontMetrics(self.status.font())
            text_w = min(fm.horizontalAdvance(self.message), 620)
            # fixed width while downloading so the pill doesn't twitch as numbers change
            w = max(190 if self.progress is None else 430, text_w + 12 + 10 + 2 * PAD_X) + REC_W
            h = IDLE_HEIGHT
        return QRect(int(self.cx - w / 2), int(self.bottom - h), int(w), int(h))

    def refresh(self, animate=True):
        target = self.target_rect()
        self.anim.stop()
        if animate and self.isVisible() and self.mode is None and target != self.geometry():
            self.anim.setStartValue(self.geometry())
            self.anim.setEndValue(target)
            self.anim.start()
        else:
            self.setGeometry(target)
        self.layout_children()
        self.update()

    def layout_children(self):
        w, h = self.width(), self.height()
        captioning = self.captioning
        self.clip.setVisible(captioning)
        show_tools = self.hover or self.mode is not None
        if captioning:
            inner, text_h, _ = self._caption_metrics()
            self.clip.setGeometry(PAD_X, PAD_Y, max(0, w - PAD_X - PAD_R), max(0, h - 2 * PAD_Y))
            # bottom-aligned, so the newest words are always the ones in view
            self.caption.setGeometry(0, self.clip.height() - text_h, inner, text_h)
            self.dot.hide()
            self.status.hide()
            self.rec.move(w - REC_W - 12, 9)
            self.tools.move(w - REC_W - 12 - self.tools.width() - 6, 7)
        else:
            usable = w - REC_W - 14          # the part of the pill left of the REC chip
            fm = QFontMetrics(self.status.font())
            text = fm.elidedText(self.message, Qt.ElideRight, 620)
            self.status.setText(text)
            self.status.adjustSize()
            row_w = 12 + 10 + self.status.width()
            x = (usable - row_w) // 2
            self.dot.move(x, (h - 12) // 2)
            self.status.move(x + 22, (h - self.status.height()) // 2 - 1)
            # on hover the buttons take the place of the status text
            self.dot.setVisible(not show_tools)
            self.status.setVisible(not show_tools)
            self.rec.move(w - REC_W - 10, (h - self.rec.height()) // 2)
            self.tools.move((usable - self.tools.width()) // 2, (h - self.tools.height()) // 2)
        self.tools.setVisible(show_tools)
        self.tools.raise_()
        self.rec.raise_()

    def resizeEvent(self, _):
        self.layout_children()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        radius = min(20.0, rect.height() / 2)
        path = QPainterPath()
        path.addRoundedRect(rect, radius, radius)
        p.fillPath(path, QColor(17, 18, 23, int(255 * self.cfg["opacity"])))
        if self.progress is not None and not self.captioning:
            # download progress: a track along the bottom of the pill
            p.save()
            p.setClipPath(path)
            track = QRectF(0, rect.bottom() - 3.5, rect.width(), 4)
            p.fillRect(track, QColor(255, 255, 255, 34))
            p.fillRect(QRectF(0, track.top(), rect.width() * self.progress, 4), QColor(ACCENT))
            p.restore()
        p.setPen(QPen(QColor(255, 255, 255, 30), 1))
        p.drawPath(path)

    # -- mouse -------------------------------------------------------------
    def _on_edge(self, x):
        return self.captioning and (x <= EDGE or x >= self.width() - EDGE)

    def enterEvent(self, _):
        self.hover = True
        self.layout_children()

    def leaveEvent(self, _):
        self.hover = False
        self.layout_children()

    def mousePressEvent(self, e):
        if e.button() != Qt.LeftButton:
            return
        self.anim.stop()
        pos = e.position().toPoint()
        self.mode = "resize" if self._on_edge(pos.x()) else "move"
        g = e.globalPosition().toPoint()
        self.grab_offset = QPoint(g.x() - self.cx, g.y() - self.bottom)

    def mouseMoveEvent(self, e):
        g = e.globalPosition().toPoint()
        if self.mode == "move":
            self.cx, self.bottom = g.x() - self.grab_offset.x(), g.y() - self.grab_offset.y()
            self.refresh(animate=False)
        elif self.mode == "resize":
            screen_w = self.screen().geometry().width()
            self.cfg["width"] = max(MIN_WIDTH, min(screen_w, 2 * abs(g.x() - self.cx)))
            self.refresh(animate=False)
        else:
            on_edge = self._on_edge(e.position().toPoint().x())
            self.setCursor(Qt.SizeHorCursor if on_edge else Qt.ArrowCursor)

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.LeftButton and self.mode:
            self.mode = None
            self.cfg["pos"] = [int(self.cx), int(self.bottom)]
            engine.save_config(self.cfg)
            self.layout_children()

    def wheelEvent(self, e):
        step = 1 if e.angleDelta().y() > 0 else -1
        self.ctl.update("font_size", max(MIN_FONT, min(MAX_FONT, self.cfg["font_size"] + step)))

    def contextMenuEvent(self, e):
        self.ctl.build_menu(for_tray=False).exec(e.globalPos())


# ---- full transcript window -----------------------------------------------
class TranscriptWindow(QWidget):
    """Everything captioned since the app opened, as a scrollable document.
    Follows the newest line, unless you scroll up to read."""

    def __init__(self, ctl):
        super().__init__(None, Qt.Window)
        self.ctl = ctl
        self.show_times = True
        self.setWindowTitle(f"{TITLE} - full transcript")
        self.setWindowIcon(ctl.icon)
        w, h = ctl.cfg.get("history_size") or (780, 680)
        self.resize(w, h)
        self.setStyleSheet("""
            QWidget { background: #14151a; color: #e9ecf2; }
            QTextEdit { border: none; selection-background-color: #3d79bd; }
            QPushButton { background: #23252d; border: 1px solid #343741; border-radius: 8px; padding: 6px 14px; }
            QPushButton:hover { background: #2d303a; }
            QPushButton#jump { background: #3d79bd; border: none; border-radius: 15px; padding: 6px 16px; }
            QPushButton#jump:hover { background: #4a89d0; }
            QPushButton#accent { background: #3d79bd; border: none; font-weight: 600; }
            QPushButton#accent:hover { background: #4a89d0; }
            QPushButton#step { padding: 6px 0; }
            QLineEdit { background: #1d1f26; border: 1px solid #343741; border-radius: 8px; padding: 6px 10px; }
            QLineEdit:focus { border: 1px solid #5aa9ff; }
        """)

        self.text = QTextEdit(self)
        self.text.setReadOnly(True)
        font = QFont("Segoe UI Variable Text", 13)
        self.text.setFont(font)
        self.text.document().setDocumentMargin(18)
        self.text.verticalScrollBar().valueChanged.connect(self._scrolled)

        self.fmt_time = QTextCharFormat()
        self.fmt_time.setForeground(QColor("#6f7888"))
        self.fmt_text = QTextCharFormat()
        self.fmt_text.setForeground(QColor("#f1f3f7"))
        self.fmt_live = QTextCharFormat()
        self.fmt_live.setForeground(QColor(PARTIAL_COLOR))
        self.block_fmt = QTextBlockFormat()
        self.block_fmt.setBottomMargin(9)
        self.block_fmt.setLineHeight(128, 1)     # proportional line spacing

        self.count = QLabel("")
        self.count.setStyleSheet("color: #8b93a1;")
        copy = QPushButton("Copy all")
        copy.clicked.connect(self.copy_all)
        save = QPushButton("Save as…")
        save.clicked.connect(self.save_as)
        clear = QPushButton("Clear")
        clear.clicked.connect(self.clear_all)
        self.times = QCheckBox("Times")
        self.times.setChecked(True)
        self.times.toggled.connect(self._set_times)
        self.on_top = QCheckBox("Keep on top")
        self.on_top.toggled.connect(self._set_on_top)

        self.summarize = QPushButton("Summarize meeting")
        self.summarize.setObjectName("accent")
        self.summarize.setToolTip("Write a short summary of this transcript with the local AI on this PC")
        self.summarize.clicked.connect(ctl.open_summary)

        bar = QHBoxLayout()
        bar.setContentsMargins(14, 12, 14, 6)
        bar.setSpacing(8)
        for b in (copy, save, clear):
            bar.addWidget(b)
        bar.addSpacing(10)
        bar.addWidget(self.times)
        bar.addWidget(self.on_top)
        bar.addStretch(1)
        bar.addWidget(self.count)
        bar.addWidget(self.summarize)

        # search
        self.matches = []            # one QTextCursor per hit
        self.current = -1
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search the transcript   (Ctrl+F)")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._search_changed)
        self.search.returnPressed.connect(self.next_match)
        QShortcut(QKeySequence("Shift+Return"), self.search, activated=self.prev_match).setContext(Qt.WidgetShortcut)
        QShortcut(QKeySequence("Ctrl+F"), self, activated=self.focus_search)
        QShortcut(QKeySequence("F3"), self, activated=self.next_match)
        QShortcut(QKeySequence("Shift+F3"), self, activated=self.prev_match)
        prev = QPushButton("↑")
        prev.setObjectName("step")
        prev.setFixedWidth(36)
        prev.setToolTip("Previous match (Shift+Enter)")
        prev.clicked.connect(self.prev_match)
        nxt = QPushButton("↓")
        nxt.setObjectName("step")
        nxt.setFixedWidth(36)
        nxt.setToolTip("Next match (Enter)")
        nxt.clicked.connect(self.next_match)
        self.hits = QLabel("")
        self.hits.setMinimumWidth(78)
        self.hits.setStyleSheet("color: #8b93a1;")
        find = QHBoxLayout()
        find.setContentsMargins(14, 0, 14, 8)
        find.setSpacing(8)
        find.addWidget(self.search, 1)
        find.addWidget(prev)
        find.addWidget(nxt)
        find.addWidget(self.hits)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        root.addLayout(bar)
        root.addLayout(find)
        root.addWidget(self.text, 1)

        self.jump = QPushButton("Jump to latest  ↓", self.text)
        self.jump.setObjectName("jump")
        self.jump.setCursor(Qt.PointingHandCursor)
        self.jump.clicked.connect(self.scroll_to_end)
        self.jump.hide()
        self.render_all()

    # -- content -----------------------------------------------------------
    def _new_block_cursor(self):
        cursor = QTextCursor(self.text.document())
        cursor.movePosition(QTextCursor.End)
        return cursor

    def _entry(self, cursor, stamp, line):
        if self.show_times:
            cursor.insertText(f"{stamp:%H:%M:%S}   ", self.fmt_time)
        cursor.insertText(line, self.fmt_text)

    def render_all(self):
        self.text.clear()
        cursor = self._new_block_cursor()
        cursor.setBlockFormat(self.block_fmt)
        for stamp, line in self.ctl.history:
            self._entry(cursor, stamp, line)
            cursor.insertBlock(self.block_fmt)
        self._update_count()
        self.set_partial(self.ctl.partial)
        self.scroll_to_end()
        self._refresh_matches()

    # -- search --------------------------------------------------------------
    def focus_search(self):
        self.search.setFocus()
        self.search.selectAll()

    def _find_all(self):
        query = self.search.text()
        found = []
        if query:
            doc = self.text.document()
            live = doc.lastBlock().position()            # the unfinished line at the bottom is skipped
            cursor = QTextCursor(doc)
            while len(found) < 3000:
                cursor = doc.find(query, cursor)
                if cursor.isNull() or cursor.selectionStart() >= live:
                    break
                found.append(QTextCursor(cursor))
        return found

    def _paint_matches(self):
        shades = []
        for i, cursor in enumerate(self.matches):
            fmt = QTextCharFormat()
            if i == self.current:
                fmt.setBackground(QColor("#e0a820"))
                fmt.setForeground(QColor("#14151a"))
            else:
                fmt.setBackground(QColor("#5c4d12"))
            sel = QTextEdit.ExtraSelection()
            sel.cursor, sel.format = cursor, fmt
            shades.append(sel)
        self.text.setExtraSelections(shades)
        if not self.search.text():
            self.hits.setText("")
        elif not self.matches:
            self.hits.setText("No matches")
        else:
            self.hits.setText(f"{self.current + 1} of {len(self.matches)}")

    def _refresh_matches(self):
        """New lines arrived (or the view was rebuilt): re-find hits, keep the current one."""
        keep = self.matches[self.current].selectionStart() if 0 <= self.current < len(self.matches) else None
        self.matches = self._find_all()
        self.current = -1
        if keep is not None:
            self.current = next((i for i, c in enumerate(self.matches) if c.selectionStart() == keep), -1)
        if self.current < 0 and self.matches:
            self.current = 0
        self._paint_matches()

    def _search_changed(self, _):
        self.matches = self._find_all()
        self.current = -1
        if self.matches:
            top = self.text.cursorForPosition(QPoint(0, 0)).position()      # first hit at or below the top of the view
            self.current = next((i for i, c in enumerate(self.matches) if c.selectionStart() >= top), 0)
            self._goto(self.current)
        else:
            self._paint_matches()

    def _goto(self, index):
        self.current = index
        cursor = QTextCursor(self.matches[index])
        cursor.setPosition(cursor.selectionStart())
        self.text.setTextCursor(cursor)
        self.text.ensureCursorVisible()
        self._paint_matches()

    def next_match(self):
        if self.matches:
            self._goto((self.current + 1) % len(self.matches))

    def prev_match(self):
        if self.matches:
            self._goto((self.current - 1) % len(self.matches))

    def _live_block(self):
        cursor = self._new_block_cursor()
        cursor.movePosition(QTextCursor.StartOfBlock)
        cursor.movePosition(QTextCursor.EndOfBlock, QTextCursor.KeepAnchor)
        cursor.removeSelectedText()
        return cursor

    def _following(self):
        bar = self.text.verticalScrollBar()
        return bar.value() >= bar.maximum() - 8

    def set_partial(self, text):
        follow = self._following()
        cursor = self._live_block()
        if text:
            if self.show_times:
                cursor.insertText(f"{datetime.datetime.now():%H:%M:%S}   ", self.fmt_time)
            cursor.insertText(text, self.fmt_live)
        if follow:
            self.scroll_to_end()

    def add_final(self, stamp, line):
        follow = self._following()
        cursor = self._live_block()
        self._entry(cursor, stamp, line)
        cursor.insertBlock(self.block_fmt)
        self._update_count()
        if self.search.text():
            self._refresh_matches()
        if follow:
            self.scroll_to_end()

    def _update_count(self):
        words = sum(len(line.split()) for _, line in self.ctl.history)
        self.count.setText(f"{len(self.ctl.history)} lines · {words} words")

    # -- scrolling -----------------------------------------------------------
    def scroll_to_end(self):
        bar = self.text.verticalScrollBar()
        bar.setValue(bar.maximum())
        self.jump.hide()

    def _scrolled(self, _):
        self.jump.setVisible(not self._following())
        self._place_jump()

    def _place_jump(self):
        self.jump.adjustSize()
        self.jump.move(self.text.viewport().width() - self.jump.width() - 24,
                       self.text.viewport().height() - self.jump.height() - 16)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._place_jump()

    def showEvent(self, e):
        super().showEvent(e)
        if not getattr(self, "_shown_once", False):
            self._shown_once = True
            QTimer.singleShot(0, self.scroll_to_end)     # the scroll range only exists after layout

    # -- buttons -------------------------------------------------------------
    def _plain(self):
        lines = []
        for stamp, line in self.ctl.history:
            lines.append(f"[{stamp:%H:%M:%S}] {line}" if self.show_times else line)
        return "\n".join(lines)

    def copy_all(self):
        QGuiApplication.clipboard().setText(self._plain())
        self.count.setText("Copied to clipboard")
        QTimer.singleShot(1800, self._update_count)

    def save_as(self):
        self.ctl.transcript_dir.mkdir(parents=True, exist_ok=True)
        start = str(self.ctl.transcript_dir / f"{datetime.datetime.now():%Y-%m-%d %H-%M} transcript.txt")
        path, _ = QFileDialog.getSaveFileName(self, "Save transcript", start, "Text document (*.txt)")
        if path:
            Path(path).write_text(self._plain() + "\n", encoding="utf-8")

    def clear_all(self):
        if not self.ctl.history:
            return
        answer = QMessageBox.question(self, TITLE, "Clear everything shown here?\n\n"
                                      "Transcripts already saved with REC are not touched.")
        if answer == QMessageBox.Yes:
            self.ctl.history.clear()
            self.render_all()

    def _set_times(self, on):
        self.show_times = on
        self.render_all()

    def _set_on_top(self, on):
        self.setWindowFlag(Qt.WindowStaysOnTopHint, on)
        self.show()

    def closeEvent(self, e):
        self.ctl.cfg["history_size"] = [self.width(), self.height()]
        engine.save_config(self.ctl.cfg)
        super().closeEvent(e)


# ---- meeting summary ------------------------------------------------------
class SummaryBridge(QObject):
    progress = Signal(str)
    done = Signal(str)
    failed = Signal(str)


class SummaryWindow(QWidget):
    """Writes a summary of the session with the local AI (Ollama) and shows it."""

    def __init__(self, ctl):
        super().__init__(None, Qt.Window)
        self.ctl = ctl
        self.markdown = ""
        self.cancelled = False
        self.busy = False
        self.setWindowTitle(f"{TITLE} - meeting summary")
        self.setWindowIcon(ctl.icon)
        self.resize(*(ctl.cfg.get("summary_size") or (720, 660)))
        self.setStyleSheet("""
            QWidget { background: #14151a; color: #e9ecf2; }
            QTextEdit { border: none; selection-background-color: #3d79bd; }
            QPushButton { background: #23252d; border: 1px solid #343741; border-radius: 8px; padding: 6px 14px; }
            QPushButton:hover { background: #2d303a; }
            QPushButton:disabled { color: #6a7080; }
            QProgressBar { border: none; background: #23252d; }
            QProgressBar::chunk { background: #5aa9ff; }
        """)

        self.status = QLabel("")
        self.status.setStyleSheet("color: #aab1be; font-size: 13px;")
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)                  # moving bar: the AI is working
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(4)
        self.view = QTextEdit()
        self.view.setReadOnly(True)
        self.view.setFont(QFont("Segoe UI Variable Text", 13))
        self.view.document().setDocumentMargin(20)
        self.view.document().setDefaultStyleSheet("h2 { color: #8ec5ff; } li { margin-bottom: 4px; }")

        self.copy = QPushButton("Copy")
        self.copy.clicked.connect(self.copy_text)
        self.save = QPushButton("Save as…")
        self.save.clicked.connect(self.save_as)
        self.again = QPushButton("Write again")
        self.again.setToolTip("Summarize again, including anything captioned since")
        self.again.clicked.connect(self.start)
        note = QLabel("Written by a local AI from automatic captions. It stays on this PC. "
                      "Check names, numbers and dates before you share it.")
        note.setWordWrap(True)
        note.setStyleSheet("color: #7d8594; font-size: 11px;")

        top = QHBoxLayout()
        top.setContentsMargins(18, 14, 18, 8)
        top.addWidget(self.status, 1)
        row = QHBoxLayout()
        row.setContentsMargins(18, 10, 18, 14)
        row.setSpacing(8)
        row.addWidget(note, 1)
        row.addWidget(self.again)
        row.addWidget(self.copy)
        row.addWidget(self.save)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        root.addLayout(top)
        root.addWidget(self.progress)
        root.addWidget(self.view, 1)
        root.addLayout(row)

        self.bridge = SummaryBridge(self)
        self.bridge.progress.connect(self.status.setText)
        self.bridge.done.connect(self._done)
        self.bridge.failed.connect(self._failed)

    def start(self):
        if self.busy:
            return
        self.busy, self.cancelled = True, False
        self.progress.show()
        self.view.clear()
        self.status.setText("Starting…")
        for b in (self.copy, self.save, self.again):
            b.setEnabled(False)
        threading.Thread(target=self._work, args=(list(self.ctl.history), dict(self.ctl.cfg)), daemon=True).start()

    def _send(self, signal, value):
        try:
            signal.emit(value)
        except RuntimeError:
            pass                                  # the window was closed while the AI was working

    def _work(self, history, cfg):
        try:
            text = summary.summarize(history, cfg, lambda m: self._send(self.bridge.progress, m), lambda: self.cancelled)
            self._send(self.bridge.done, text)
        except summary.Cancelled:
            pass
        except summary.SummaryError as e:
            self._send(self.bridge.failed, str(e))
        except Exception as e:
            log.exception("summary failed")
            self._send(self.bridge.failed, f"Something went wrong: {e}")

    def _finish(self):
        self.busy = False
        self.progress.hide()
        self.again.setEnabled(True)

    def _done(self, text):
        self._finish()
        self.markdown = text
        self.view.setMarkdown(text)
        first, last = self.ctl.history[0][0], self.ctl.history[-1][0]
        self.status.setText(f"Summary of {len(self.ctl.history)} lines  ·  {first:%H:%M} to {last:%H:%M}")
        self.copy.setEnabled(True)
        self.save.setEnabled(True)

    def _failed(self, message):
        self._finish()
        self.markdown = ""
        self.view.setPlainText(message)
        self.status.setText("Could not write the summary")

    def copy_text(self):
        QGuiApplication.clipboard().setText(self.markdown)
        self.status.setText("Copied to clipboard")

    def save_as(self):
        self.ctl.transcript_dir.mkdir(parents=True, exist_ok=True)
        start = str(self.ctl.transcript_dir / f"{datetime.datetime.now():%Y-%m-%d %H-%M} summary.md")
        path, _ = QFileDialog.getSaveFileName(self, "Save summary", start, "Markdown (*.md);;Text document (*.txt)")
        if path:
            Path(path).write_text(self.markdown + "\n", encoding="utf-8")
            self.status.setText(f"Saved: {Path(path).name}")

    def closeEvent(self, e):
        self.cancelled = True                     # stop between steps; the request in flight just finishes
        self.ctl.cfg["summary_size"] = [self.width(), self.height()]
        engine.save_config(self.ctl.cfg)
        super().closeEvent(e)


# ---- settings -------------------------------------------------------------
class SettingsDialog(QDialog):
    def __init__(self, ctl):
        super().__init__(None)
        self.ctl, cfg = ctl, ctl.cfg
        self.setWindowTitle(f"{TITLE} settings")
        self.setWindowFlag(Qt.WindowStaysOnTopHint)
        self.setMinimumWidth(440)
        self.setStyleSheet("""
            QLabel#head { font-size: 13px; font-weight: 600; color: #8ec5ff; margin-top: 8px; }
            QLabel#hint { color: #8b93a1; font-size: 11px; }
            QComboBox, QPushButton { min-height: 28px; padding: 0 10px; }
        """)

        root = QVBoxLayout(self)
        root.setContentsMargins(22, 14, 22, 18)
        root.setSpacing(8)

        # --- captions
        root.addWidget(self._head("Captions"))
        form = self._form(root)
        self.language = self._combo(LANGUAGES, cfg["language"])
        self.language.currentIndexChanged.connect(lambda: ctl.update("language", self.language.currentData()))
        form.addRow("Spoken language", self.language)

        self.translate = QCheckBox("Translate everything into English")
        self.translate.setChecked(cfg["task"] == "translate")
        self.translate.toggled.connect(lambda on: ctl.update("task", "translate" if on else "transcribe"))
        form.addRow("", self.translate)

        self.model = self._combo([(label, name) for label, name, _ in MODELS], cfg["model"])
        self.model.currentIndexChanged.connect(lambda: ctl.update("model", self.model.currentData()))
        form.addRow("Quality", self.model)

        storage = QHBoxLayout()
        self.storage = self._hint("")
        self.cleanup = QPushButton("Remove unused")
        self.cleanup.setToolTip("Delete downloaded speech models you are not using right now.\n"
                                "They download again if you pick them later.")
        self.cleanup.clicked.connect(self.remove_unused_models)
        storage.addWidget(self.storage, 1)
        storage.addWidget(self.cleanup)
        form.addRow("", storage)
        self.refresh_models()

        devices = [("Default speakers / headphones", None)] + [(d, d) for d in engine.list_output_devices()]
        self.device = self._combo(devices, cfg["audio_device"])
        self.device.currentIndexChanged.connect(lambda: ctl.update("audio_device", self.device.currentData()))
        form.addRow("Listen to", self.device)
        root.addWidget(self._hint("Captions come from the sound your PC plays - never from your microphone. "
                                  "With the default speakers, it follows Windows automatically when you "
                                  "switch to headphones or another output."))

        # --- look
        root.addWidget(self._head("Appearance"))
        form = self._form(root)
        form.addRow("Text size", self._slider("font_size", MIN_FONT, MAX_FONT, cfg["font_size"]))
        form.addRow("Lines shown", self._slider("max_lines", 1, 20, cfg["max_lines"]))
        form.addRow("Background", self._slider("opacity", 20, 100, round(cfg["opacity"] * 100), scale=0.01, suffix="%"))
        form.addRow("Clear after silence", self._slider("auto_clear_seconds", 2, 30, cfg["auto_clear_seconds"], suffix=" s"))

        # --- general
        root.addWidget(self._head("General"))
        root.addWidget(self._hint("To save captions to a text document, press the REC chip on the caption bar. "
                                  "It starts a new file each time."))

        self.launch = QCheckBox("Start transcribing as soon as the app opens")
        self.launch.setChecked(cfg["start_on_launch"])
        self.launch.toggled.connect(lambda on: ctl.update("start_on_launch", on))
        root.addWidget(self.launch)

        self.autostart = QCheckBox("Start with Windows")
        self.autostart.setChecked(autostart_enabled())
        self.autostart.setEnabled(engine.FROZEN)
        self.autostart.toggled.connect(set_autostart)
        root.addWidget(self.autostart)

        buttons = QHBoxLayout()
        folder = QPushButton("Open transcripts folder")
        folder.clicked.connect(ctl.open_transcripts)
        done = QPushButton("Done")
        done.setDefault(True)
        done.clicked.connect(self.close)
        buttons.addWidget(folder)
        buttons.addStretch(1)
        buttons.addWidget(done)
        root.addSpacing(10)
        root.addLayout(buttons)

    def refresh_models(self):
        """Show which models are on disk, what a switch would download, and the space used."""
        on_disk = engine.downloaded_models([name for _, name, _ in MODELS])
        for i, (label, name, size) in enumerate(MODELS):
            ready = engine.model_path_if_downloaded(name) is not None
            self.model.setItemText(i, f"{label}  ·  " + ("downloaded" if ready else f"{size} download"))
        in_use = engine.effective_model(self.ctl.cfg)
        self.unused = [n for n in on_disk if n != in_use]
        self.storage.setText(f"Speech models on disk: {fmt_size(sum(on_disk.values()))}")
        self.cleanup.setEnabled(bool(self.unused))

    def remove_unused_models(self):
        self.refresh_models()
        if not self.unused:
            return
        freed = engine.downloaded_models(self.unused)
        answer = QMessageBox.question(
            self, TITLE,
            f"Delete {len(freed)} speech model(s) you are not using and free {fmt_size(sum(freed.values()))}?\n\n"
            "The one in use is kept. Deleted models download again if you pick them later.")
        if answer == QMessageBox.Yes:
            try:
                engine.delete_models(self.unused)
            except Exception:
                log.exception("could not delete models")
            self.refresh_models()

    def _head(self, text):
        label = QLabel(text)
        label.setObjectName("head")
        return label

    def _hint(self, text):
        label = QLabel(text)
        label.setObjectName("hint")
        label.setWordWrap(True)
        return label

    def _form(self, root):
        form = QFormLayout()
        form.setHorizontalSpacing(18)
        form.setVerticalSpacing(8)
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        root.addLayout(form)
        return form

    def _combo(self, items, current):
        combo = QComboBox()
        for label, value in items:
            combo.addItem(label, value)
        index = combo.findData(current)
        combo.setCurrentIndex(max(0, index))
        return combo

    def _slider(self, key, low, high, value, scale=1, suffix=""):
        box = QWidget()
        row = QHBoxLayout(box)
        row.setContentsMargins(0, 0, 0, 0)
        slider = QSlider(Qt.Horizontal)
        slider.setRange(low, high)
        slider.setValue(value)
        label = QLabel(f"{value}{suffix}")
        label.setMinimumWidth(42)
        label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)

        def changed(v):
            label.setText(f"{v}{suffix}")
            self.ctl.update(key, round(v * scale, 2) if scale != 1 else v)

        slider.valueChanged.connect(changed)
        row.addWidget(slider, 1)
        row.addWidget(label)
        return box


# ---- controller -----------------------------------------------------------
class Bridge(QObject):
    event = Signal(int, str, str)    # engine generation, kind, text


class Controller:
    ENGINE_KEYS = {"model", "audio_device", "device"}

    def __init__(self, app):
        self.app = app
        self.cfg = engine.load_config()
        self.icon = QIcon(str(engine.RES_DIR / "icon.png"))
        app.setWindowIcon(self.icon)

        docs = QStandardPaths.writableLocation(QStandardPaths.DocumentsLocation)
        self.transcript_dir = Path(docs) / TITLE

        self.committed = self.partial = ""
        self.running = False
        self.history = []                # [(time, text)] of everything captioned this session
        self.history_win = None
        self.summary_win = None
        self.recording = False          # saving captions to a document (never on at launch)
        self.record_path = None          # file of the current / last recording
        self.status = ("stopped", STOPPED_MESSAGE)
        self.engine = None
        self.generation = 0
        self.device_name = ""
        self.settings = None

        self.bridge = Bridge()
        self.bridge.event.connect(self.on_event)

        self.clear_timer = QTimer(singleShot=True, timeout=self.auto_clear)
        self.bar = CaptionBar(self.cfg, self)
        self.bar.show()

        self.tray = QSystemTrayIcon(self.icon)
        self.tray.setToolTip(TITLE)
        self.tray_menu = None
        self.tray.activated.connect(self.on_tray)
        self.tray.messageClicked.connect(self.open_last_transcript)
        self.rebuild_tray_menu()
        self.tray.show()

        if self.cfg["start_on_launch"]:
            self.start_engine()
        else:
            self.show_status()

    # -- engine ------------------------------------------------------------
    def start_engine(self):
        """(Re)start capturing and transcribing."""
        if self.engine:
            self.engine.stop_flag.set()
        self.running = True
        self.generation += 1
        gen = self.generation
        self.engine = Engine(self.cfg, lambda kind, text: self.bridge.event.emit(gen, kind, text))
        self.clear_timer.stop()
        self.clear()                     # so the loading / download status is visible
        self.status = ("loading", "Starting…")
        self.show_status()
        self.rebuild_tray_menu()
        self.engine.start()

    def stop_engine(self):
        """Stop completely: no audio capture, and the speech model leaves the GPU."""
        if self.engine:
            self.engine.stop_flag.set()
        self.engine = None
        self.running = False
        self.generation += 1             # late events from the old engine are ignored
        self.clear_timer.stop()
        self.clear()
        self.status = ("stopped", STOPPED_MESSAGE)
        self.tray.setToolTip(f"{TITLE} - off")
        self.show_status()
        self.rebuild_tray_menu()

    def show_status(self):
        self.bar.set_status(*self.status)

    def on_event(self, gen, kind, text):
        if gen != self.generation:
            return                       # from an engine that has been replaced
        if kind == "listening":
            self.device_name = text
            self.tray.setToolTip(f"{TITLE}\nListening to {text}")
            self.status = ("listening", "Listening")
            self.show_status()
        elif kind == "switched":
            self.tray.showMessage(TITLE, f"Output changed. Now listening to:\n{text}", QSystemTrayIcon.Information, 3500)
        elif kind in ("loading", "error"):
            self.status = (kind, text)
            self.show_status()
            if self.settings:
                self.settings.refresh_models()
        elif kind == "download":
            done, total = (int(x) for x in text.split("|"))
            if total:
                message = f"Downloading speech model   {100 * done // total}%   ·   {fmt_size(done)} of {fmt_size(total)}"
                self.status = ("loading", message, min(1.0, done / total))
            else:
                self.status = ("loading", "Downloading speech model…", 0.0)
            self.show_status()
        elif kind == "partial":
            self.partial = text
            self.bar.set_caption(self.committed, self.partial)
            if self.history_win:
                self.history_win.set_partial(text)
            if text:
                self.restart_clear_timer()
        elif kind == "final":
            self.partial = ""
            if self.history_win:
                self.history_win.set_partial("")
            if text:
                self.write_transcript(text)
                self.history.append((datetime.datetime.now(), text))
                del self.history[:-20000]
                if self.history_win:
                    self.history_win.add_final(*self.history[-1])
                joined = f"{self.committed} {text}".strip()
                if len(joined) > 700:                      # only the tail is ever visible
                    joined = joined[-700:].split(" ", 1)[-1]
                self.committed = joined
                self.restart_clear_timer()
            self.bar.set_caption(self.committed, self.partial)

    def restart_clear_timer(self):
        self.clear_timer.start(int(self.cfg["auto_clear_seconds"] * 1000))

    def auto_clear(self):
        if self.partial:
            self.restart_clear_timer()
        else:
            self.clear()

    def clear(self):
        self.committed = self.partial = ""
        self.bar.set_caption("", "")
        if self.history_win:
            self.history_win.set_partial("")

    def write_transcript(self, text):
        if not self.recording or not self.record_path:
            return
        try:
            self.transcript_dir.mkdir(parents=True, exist_ok=True)
            now = datetime.datetime.now()
            new_file = not self.record_path.exists()
            with open(self.record_path, "a", encoding="utf-8") as f:
                if new_file:
                    f.write(f"Live Transcriber - {now:%A, %d %B %Y}\n\n")
                f.write(f"[{now:%H:%M:%S}] {text}\n")
        except Exception:
            log.exception("could not write transcript")

    def toggle_recording(self):
        """Start / stop saving the captions to a text document (independent of the captions)."""
        if self.recording:
            self.recording = False
            self.bar.set_recording(False)
            if self.record_path and self.record_path.exists():
                self.tray.showMessage(TITLE, f"Transcript saved:\n{self.record_path.name}\n(click to open)",
                                      QSystemTrayIcon.Information, 5000)
        else:
            now = datetime.datetime.now()
            self.record_path = self.transcript_dir / f"{now:%Y-%m-%d %H-%M-%S} transcript.txt"
            self.recording = True
            self.bar.set_recording(True)
            if not self.running:
                self.start_engine()          # nothing to record while the captions are off
        self.rebuild_tray_menu()

    # -- actions -----------------------------------------------------------
    def update(self, key, value):
        """Change one setting, save it and apply it right away."""
        if self.cfg.get(key) == value:
            return
        before = engine.effective_model(self.cfg)
        self.cfg[key] = value
        engine.save_config(self.cfg)
        if self.running and (key in self.ENGINE_KEYS or engine.effective_model(self.cfg) != before):
            self.start_engine()
        if key == "font_size":
            self.bar.apply_font()
        self.bar.refresh()

    def toggle_transcribing(self):
        if self.running:
            self.stop_engine()
        else:
            self.start_engine()

    def toggle_bar(self):
        self.bar.setVisible(not self.bar.isVisible())
        self.rebuild_tray_menu()

    def open_settings(self):
        if self.settings is None:
            self.settings = SettingsDialog(self)
            self.settings.finished.connect(lambda: setattr(self, "settings", None))
            self.settings.setAttribute(Qt.WA_DeleteOnClose)
        self.settings.show()
        self.settings.raise_()
        self.settings.activateWindow()

    def open_history(self):
        if self.history_win is None:
            self.history_win = TranscriptWindow(self)
            self.history_win.setAttribute(Qt.WA_DeleteOnClose)
            self.history_win.destroyed.connect(lambda: setattr(self, "history_win", None))
        self.history_win.show()
        self.history_win.raise_()
        self.history_win.activateWindow()

    def open_summary(self):
        if not self.history:
            QMessageBox.information(self.history_win, TITLE, "Nothing has been captioned yet.")
            return
        if self.running:
            box = QMessageBox(self.history_win)
            box.setWindowTitle(TITLE)
            box.setText("The summary needs the graphics card, which the live captions use too.\n\n"
                        "Stop the captions while it writes the summary? (You can start them again after.)")
            stop = box.addButton("Stop captions and summarize", QMessageBox.AcceptRole)
            box.addButton("Summarize anyway", QMessageBox.ActionRole)
            box.addButton(QMessageBox.Cancel)
            box.exec()
            if box.clickedButton() is stop:
                self.stop_engine()
            elif box.clickedButton() not in box.buttons()[:2]:
                return
        if self.summary_win is None:
            self.summary_win = SummaryWindow(self)
            self.summary_win.setAttribute(Qt.WA_DeleteOnClose)
            self.summary_win.destroyed.connect(lambda: setattr(self, "summary_win", None))
        self.summary_win.show()
        self.summary_win.raise_()
        self.summary_win.activateWindow()
        self.summary_win.start()

    def open_last_transcript(self):
        if self.record_path and self.record_path.exists():
            os.startfile(self.record_path)

    def open_transcripts(self):
        self.transcript_dir.mkdir(parents=True, exist_ok=True)
        os.startfile(self.transcript_dir)

    def quit(self):
        if self.engine:
            self.engine.stop_flag.set()
        self.tray.hide()
        for win in (self.history_win, self.summary_win):
            if win:
                win.close()
        self.app.quit()

    # -- menus -------------------------------------------------------------
    def build_menu(self, for_tray):
        menu = QMenu()
        menu.addAction("Stop transcribing" if self.running else "Start transcribing", self.toggle_transcribing)
        menu.addAction("Stop recording to document" if self.recording else "Start recording to document",
                       self.toggle_recording)
        menu.addAction("Full transcript window…", self.open_history)
        menu.addAction("Summarize meeting…", self.open_summary)
        menu.addAction("Clear text", self.clear)
        if for_tray:
            menu.addAction("Hide caption bar" if self.bar.isVisible() else "Show caption bar", self.toggle_bar)
        menu.addSeparator()
        menu.addAction("Settings…", self.open_settings)
        menu.addAction("Open last transcript", self.open_last_transcript).setEnabled(
            bool(self.record_path and self.record_path.exists()))
        menu.addAction("Open transcripts folder", self.open_transcripts)
        menu.addAction("Reconnect audio", self.start_engine).setEnabled(self.running)
        menu.addSeparator()
        menu.addAction("Quit", self.quit)
        return menu

    def rebuild_tray_menu(self):
        self.tray_menu = self.build_menu(for_tray=True)
        self.tray.setContextMenu(self.tray_menu)

    def on_tray(self, reason):
        if reason == QSystemTrayIcon.Trigger:
            self.toggle_bar()


def make_app():
    app = QApplication(sys.argv)
    app.setApplicationName(TITLE)
    app.setQuitOnLastWindowClosed(False)
    app.setStyle("Fusion")
    app.styleHints().setColorScheme(Qt.ColorScheme.Dark)
    palette = app.palette()
    palette.setColor(QPalette.Highlight, QColor(ACCENT))
    app.setPalette(palette)
    app.setFont(QFont("Segoe UI", 10))
    return app


def main():
    engine.add_cuda_dlls()
    app = make_app()

    lock = QLockFile(str(engine.DATA_DIR / "app.lock"))
    lock.setStaleLockTime(0)
    if not lock.tryLock(100):
        QMessageBox.information(None, TITLE, "Live Transcriber is already running.\n"
                                             "Look for its icon near the clock.")
        return 0

    controller = Controller(app)    # noqa: F841 - keeps everything alive
    return app.exec()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        log.exception("app crashed")
        raise
