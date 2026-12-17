"""MKV 音軌對齊與軌道挑選。

以 MKV 音軌對齊為主，整合單檔軌道挑選與各音軌／字幕改名功能：
- 可單獨拖入 MKV：直接勾選要保留或移除的音軌與字幕、套用語系快篩、修改各軌名稱並另存。
- 可同時拖入 MKV 與外部音軌：依背景音樂、低頻與音效找時間偏移與速度比（口白可不同），
  對齊後在同一個軌道表中一併挑選軌道、設定新舊音軌與字幕名稱，一次封裝輸出。

啟動：雙擊 啟動.bat，或
  pythonw align_app.py
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, QSettings, QSize, Qt, QThread, Signal
from PySide6.QtGui import QColor, QCursor, QFont, QPalette
from PySide6.QtWidgets import (
    QAbstractItemView,
    QAbstractScrollArea,
    QAbstractSpinBox,
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from align_logic import (
    AlignError,
    AlignResult,
    AudioTrack,
    Cancelled,
    MediaInfo,
    MuxExternalInput,
    MuxSubtitleInput,
    SUBTITLE_EXT,
    SubtitleTrack,
    TrackInfo,
    align_files,
    align_files_fixed_ratio,
    apply_language_rule,
    apply_manual_tuning,
    apply_preset_rule,
    assign_dropped_files,
    band_score_text,
    build_mux_command,
    build_output_path,
    channel_label,
    checkpoint_summary_text,
    collect_external_paths,
    context_menu_command,
    find_ffmpeg,
    find_mkvmerge,
    formula_text,
    identify_media,
    is_commentary,
    measure_manual_alignment,
    minimize_locked_offset,
    language_display,
    language_key,
    export_aligned_audio,
    offset_text,
    parse_progress,
    plan_aligned_audio,
    probe_tool,
    quote_command,
    ratio_text,
    render_aligned_external,
    run_mkvmerge,
    segment_summary_text,
    track_detail,
    track_marks,
    track_name_key,
    type_label,
    sample_range_label,
    validate_suffix,
    write_condition_file,
)

APP_VERSION = "1.2"
CONTEXT_KEY = r"Software\Classes\SystemFileAssociations\.mkv\shell\MKVAudioAlign"
_EXTERNAL_LANG_CHOICES: tuple[tuple[str, str], ...] = (
    ("", "保留原語系"),
    ("zh-Hant", "zh-Hant · 繁體中文／國語"),
    ("chi", "chi · 中文"),
    ("yue", "yue · 粵語"),
    ("nan", "nan · 台語／閩南語"),
    ("zh-Hans", "zh-Hans · 簡體中文"),
    ("jpn", "jpn · 日語"),
    ("eng", "eng · 英語"),
    ("kor", "kor · 韓語"),
    ("fre", "fre · 法語"),
    ("spa", "spa · 西班牙語"),
    ("ger", "ger · 德語"),
)
_RATIO_PRESETS: tuple[tuple[str, float | None], ...] = (
    ("常用幀率比…", None),
    ("1/1（同速 1.0000000）", 1.0),
    ("1001/1000（24→23.976 拉長）", 1001 / 1000),
    ("1000/1001（23.976→24 縮短）", 1000 / 1001),
    ("25/24（25→24 PAL轉電影）", 25 / 24),
    ("24/25（24→25 電影轉PAL）", 24 / 25),
    ("25025/24000（25→23.976）", 25025 / 24000),
    ("960/1001（23.976→25）", 960 / 1001),
)


def _script_path() -> Path:
    return Path(__file__).resolve()


def _pythonw_path() -> Path:
    exe = Path(sys.executable)
    if exe.name.lower() in {"python.exe", "pythonw.exe"}:
        candidate = exe.with_name("pythonw.exe")
        if candidate.exists():
            return candidate
    bundled = Path(r"C:\Program Files\Python314\pythonw.exe")
    if bundled.exists():
        return bundled
    return exe


def _no_window_app_id() -> None:
    if sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("MKVAudioAlign.App")
    except (AttributeError, OSError):
        return


def _is_dark() -> bool:
    hints = QApplication.styleHints()
    scheme = hints.colorScheme()
    if scheme == Qt.ColorScheme.Dark:
        return True
    if scheme == Qt.ColorScheme.Light:
        return False
    color = QApplication.palette().color(QPalette.ColorRole.Window)
    return color.lightness() < 128


def build_style(dark: bool) -> str:
    if dark:
        bg, card, text, muted, line, field, hover, alt = (
            "#1c1c1e",
            "#2c2c2e",
            "#f2f2f7",
            "#8e8e93",
            "#3a3a3c",
            "#1c1c1e",
            "#3a3a3c",
            "#242426",
        )
        accent, accent_hover = "#0A84FF", "#0066CC"
    else:
        bg, card, text, muted, line, field, hover, alt = (
            "#f2f2f7",
            "#ffffff",
            "#1c1c1e",
            "#6e6e73",
            "#d1d1d6",
            "#ffffff",
            "#e5e5ea",
            "#f8f8fb",
        )
        accent, accent_hover = "#007AFF", "#0056b3"
    return f"""
    QWidget {{
        background: {bg};
        color: {text};
        font-family: "Microsoft JhengHei UI";
        font-size: 13px;
    }}
    QMainWindow, QStatusBar {{ background: {bg}; color: {text}; }}
    QLabel, QCheckBox, QRadioButton {{ background: transparent; }}
    QLabel#title {{ font-size: 16px; font-weight: 700; }}
    QLabel#subtitle, QLabel#hint, QLabel#path {{ color: {muted}; }}
    QLabel#warning {{ color: #FF9500; }}
    QFrame#subcard {{
        background: {alt};
        border: 1px solid {line};
        border-radius: 10px;
    }}
    QListWidget::item {{ padding: 3px 4px; }}
    QCheckBox::indicator {{
        width: 16px;
        height: 16px;
        border: 1px solid {muted};
        border-radius: 4px;
        background: {field};
    }}
    QCheckBox::indicator:checked {{
        background: {accent};
        border: 1px solid {accent};
    }}
    QLabel#ok {{ color: #34C759; }}
    QLabel#section {{ font-weight: 700; }}
    QFrame#card {{
        background: {card};
        border: 1px solid {line};
        border-radius: 14px;
    }}
    QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox, QPlainTextEdit, QListWidget, QTableWidget {{
        background: {field};
        border: 1px solid {line};
        border-radius: 8px;
        padding: 2px 6px;
        color: {text};
    }}
    QPlainTextEdit[empty="true"] {{
        background: transparent;
        border: none;
        padding: 0px;
    }}
    QLineEdit[invalid="true"] {{
        border: 1px solid #FF3B30;
    }}
    QTableWidget {{
        padding: 0px;
        alternate-background-color: {alt};
        gridline-color: {line};
    }}
    QHeaderView::section {{
        background: {card};
        color: {muted};
        border: none;
        border-bottom: 1px solid {line};
        padding: 5px 8px;
        font-weight: 600;
    }}
    QTableWidget QLineEdit {{
        border-radius: 5px;
        padding: 2px 6px;
        margin: 2px;
    }}
    QComboBox QAbstractItemView {{
        background: {card};
        color: {text};
        selection-background-color: {accent};
        selection-color: white;
    }}
    QPushButton {{
        background: transparent;
        border: 1px solid {line};
        border-radius: 8px;
        padding: 3px 9px;
        color: {text};
        font-weight: 600;
    }}
    QPushButton:hover {{ background: {hover}; }}
    QPushButton:disabled {{ color: {muted}; }}
    QPushButton[sampleOn="true"] {{
        background: {accent};
        border: none;
        color: white;
    }}
    QPushButton[sampleOn="true"]:hover {{ background: {accent_hover}; }}
    QPushButton[role="primary"] {{
        background: {accent};
        border: none;
        color: white;
    }}
    QPushButton[role="primary"]:hover {{ background: {accent_hover}; }}
    QPushButton[role="primary"]:disabled {{ background: {line}; color: {muted}; }}
    QProgressBar {{
        border: none;
        border-radius: 6px;
        background: {line};
        text-align: center;
        color: {text};
        min-height: 16px;
    }}
    QProgressBar::chunk {{ background: {accent}; border-radius: 6px; }}
    QToolTip, QMessageBox, QMessageBox QLabel {{
        background: {card};
        color: {text};
    }}
    QStatusBar {{ color: {muted}; }}
    """


def _role(button: QPushButton, role: str) -> None:
    button.setProperty("role", role)
    button.style().unpolish(button)
    button.style().polish(button)


def _read_context_command() -> str | None:
    if sys.platform != "win32":
        return None
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, CONTEXT_KEY + r"\command") as key:
            value, _kind = winreg.QueryValueEx(key, "")
            return str(value)
    except OSError:
        return None


def _expected_context_command() -> str:
    if getattr(sys, "frozen", False):
        exe = Path(sys.executable).resolve()
        return f'"{exe}" "%1"'
    return context_menu_command(_pythonw_path(), _script_path())


def _context_icon_path() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve()
    return _pythonw_path()


def _install_context_menu() -> None:
    if sys.platform != "win32":
        return
    import winreg

    command = _expected_context_command()
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, CONTEXT_KEY) as key:
        winreg.SetValueEx(key, "", 0, winreg.REG_SZ, "用 MKV 音軌對齊與挑軌開啟")
        winreg.SetValueEx(key, "Icon", 0, winreg.REG_SZ, f'"{_context_icon_path()}",0')
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, CONTEXT_KEY + r"\command") as key:
        winreg.SetValueEx(key, "", 0, winreg.REG_SZ, command)


def _remove_context_menu() -> None:
    if sys.platform != "win32":
        return
    import winreg

    for sub in (CONTEXT_KEY + r"\command", CONTEXT_KEY):
        try:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, sub)
        except OSError:
            pass


class ElidedLabel(QLabel):
    """單行標籤：放不下時用「…」省略中間，不會把整張卡片撐寬；完整文字用 text() 取得。"""

    def __init__(self, text: str = "", parent: QWidget | None = None):
        super().__init__(parent)
        self._full = ""
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setText(text)

    def setText(self, text: str) -> None:  # noqa: N802 - Qt 命名
        self._full = text or ""
        self._apply()

    def text(self) -> str:
        return self._full

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._apply()

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return QSize(24, super().minimumSizeHint().height())

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(160, super().sizeHint().height())

    def _apply(self) -> None:
        width = max(12, self.width() - 2)
        shown = self.fontMetrics().elidedText(self._full, Qt.TextElideMode.ElideMiddle, width)
        QLabel.setText(self, shown)
        if shown != self._full and not self.toolTip():
            self.setToolTip(self._full)


class FittingText(QPlainTextEdit):
    """可選取的結果文字。跟著內容變高，超過上限就在框裡捲動，不把下面的軌道表擠出畫面。"""

    def __init__(self, min_height: int, max_height: int, parent: QWidget | None = None):
        super().__init__(parent)
        self._min_h = int(min_height)
        self._max_h = int(max_height)
        self._fitting = False
        self.setReadOnly(True)
        self.setTabChangesFocus(True)
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(self._min_h)
        font = QFont("Microsoft JhengHei UI")
        font.setStyleHint(QFont.StyleHint.SansSerif)
        font.setPointSize(10)
        self.setFont(font)

    def text(self) -> str:
        return self.toPlainText()

    def setText(self, text: str) -> None:  # noqa: N802
        shown = text or ""
        self.setPlainText(shown)
        self.setProperty("empty", "true" if shown.strip() in {"", "—"} else "false")
        self.style().unpolish(self)
        self.style().polish(self)
        self._fit()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._fit()

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(240, self._min_h)

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return QSize(80, self._min_h)

    def _fit(self) -> None:
        if self._fitting:
            return
        width = self.viewport().width()
        if width < 40:
            return
        self._fitting = True
        try:
            self.document().setTextWidth(width)
            # QPlainTextEdit 的文件高度是行數，不是像素。
            lines = max(1, int(round(self.document().size().height())))
            pixels = lines * self.fontMetrics().lineSpacing() + self.frameWidth() * 2 + 12
            height = int(min(self._max_h, max(self._min_h, pixels)))
            if abs(self.height() - height) > 1:
                self.setFixedHeight(height)
        finally:
            self._fitting = False


class DropFilter(QObject):
    def __init__(self, callback):
        super().__init__()
        self.callback = callback

    def eventFilter(self, watched, event):
        if event.type() in {QEvent.Type.DragEnter, QEvent.Type.DragMove}:
            if event.mimeData().hasUrls():
                event.acceptProposedAction()
                return True
        if event.type() == QEvent.Type.Drop and event.mimeData().hasUrls():
            paths = [url.toLocalFile() for url in event.mimeData().urls() if url.isLocalFile()]
            if paths:
                self.callback(paths)
                event.acceptProposedAction()
                return True
        return False


class _WheelGuard(QObject):
    """滾輪只捲動畫面。下拉選單和數字框要先點一下取得焦點，才接受滾輪改值。"""

    def eventFilter(self, watched, event) -> bool:
        if event.type() != QEvent.Type.Wheel:
            return False
        target = self._value_widget(watched)
        if target is None:
            return False
        if target.hasFocus():
            if watched is not target:
                target.wheelEvent(event)
                return True
            return False
        if target.focusPolicy() == Qt.FocusPolicy.WheelFocus:
            target.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._scroll_parent(target, event)
        return True

    @staticmethod
    def _value_widget(watched) -> QWidget | None:
        if isinstance(watched, (QComboBox, QAbstractSpinBox)):
            return watched
        if isinstance(watched, QWidget):
            parent = watched.parentWidget()
            if isinstance(parent, (QComboBox, QAbstractSpinBox)):
                return parent
        return None

    @staticmethod
    def _scroll_parent(widget: QWidget, event) -> None:
        pixel_y = event.pixelDelta().y()
        angle_y = event.angleDelta().y() or event.angleDelta().x()
        if pixel_y == 0 and angle_y == 0:
            return
        parent = widget.parentWidget()
        while parent is not None:
            if isinstance(parent, QAbstractScrollArea):
                bar = parent.verticalScrollBar()
                if bar is not None and bar.maximum() > bar.minimum():
                    if pixel_y:
                        pixels = pixel_y
                    else:
                        lines = max(1, QApplication.wheelScrollLines())
                        pixels = int(round(angle_y / 120.0 * lines * widget.fontMetrics().lineSpacing()))
                    bar.setValue(bar.value() - pixels)
                    return
            parent = parent.parentWidget()


def _install_wheel_guard() -> None:
    app = QApplication.instance()
    if app is None or getattr(app, "_mkv_wheel_guard", None) is not None:
        return
    guard = _WheelGuard(app)
    app.installEventFilter(guard)
    app._mkv_wheel_guard = guard  # type: ignore[attr-defined]


class IdentifyWorker(QThread):
    succeeded = Signal(str, int, object)
    failed = Signal(str, int, str)

    def __init__(self, side: str, token: int, mkvmerge: str, path: Path):
        super().__init__()
        self.side = side
        self.token = token
        self.mkvmerge = mkvmerge
        self.path = path

    def run(self) -> None:
        try:
            info = identify_media(self.mkvmerge, self.path)
        except Exception as exc:
            self.failed.emit(self.side, self.token, str(exc))
            return
        self.succeeded.emit(self.side, self.token, info)


class AlignWorker(QThread):
    status = Signal(int, str, bool)
    succeeded = Signal(object)
    failed = Signal(str)

    def __init__(self, **kwargs):
        super().__init__()
        self.kwargs = kwargs
        self.cancel_event = threading.Event()

    def cancel(self) -> None:
        self.cancel_event.set()

    def run(self) -> None:
        try:
            result = align_files(**self.kwargs, on_status=self._status, cancel=self.cancel_event)
        except Cancelled:
            self.failed.emit("已停止")
            return
        except Exception as exc:
            self.failed.emit(str(exc))
            return
        self.succeeded.emit(result)

    def _status(self, percent: int, message: str, log_it: bool) -> None:
        self.status.emit(int(percent), message, bool(log_it))


class MuxWorker(QThread):
    progress = Signal(int)
    log = Signal(str)
    succeeded = Signal(str)
    failed = Signal(str)

    def __init__(self, args: list[str], output: Path, prepare=None):
        super().__init__()
        self.args = args
        self.output = output
        self.prepare = prepare
        self.cancel_event = threading.Event()

    def cancel(self) -> None:
        self.cancel_event.set()

    def run(self) -> None:
        temp: tempfile.TemporaryDirectory[str] | None = None
        try:
            args = self.args
            if self.prepare is not None:
                temp = tempfile.TemporaryDirectory(prefix="mkv-align-")
                args = self.prepare(temp.name, self.cancel_event, self.log.emit)
            run_mkvmerge(args, self._on_line, self.cancel_event)
        except Cancelled:
            _remove(self.output)
            self.failed.emit("已停止")
            return
        except Exception as exc:
            _remove(self.output)
            self.failed.emit(str(exc))
            return
        finally:
            if temp is not None:
                temp.cleanup()
        if not self.output.exists() or self.output.stat().st_size <= 0:
            _remove(self.output)
            self.failed.emit("mkvmerge 沒有寫出檔案")
            return
        self.succeeded.emit(str(self.output))

    def _on_line(self, line: str) -> None:
        percent = parse_progress(line)
        if percent is not None:
            self.progress.emit(percent)
            return
        if line.strip():
            self.log.emit(line.strip())


def _remove(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        return


class AudioExportWorker(QThread):
    progress = Signal(int)
    log = Signal(str)
    succeeded = Signal(str)
    failed = Signal(str)

    def __init__(
        self,
        ffmpeg: str,
        mkvmerge: str,
        external: Path,
        track: AudioTrack,
        result: AlignResult,
        suffix: str,
    ):
        super().__init__()
        self.ffmpeg = ffmpeg
        self.mkvmerge = mkvmerge
        self.external = external
        self.track = track
        self.result = result
        self.suffix = suffix
        self.output: Path | None = None
        self.cancel_event = threading.Event()

    def cancel(self) -> None:
        self.cancel_event.set()

    def run(self) -> None:
        output: Path | None = None
        try:
            output = export_aligned_audio(
                self.external,
                self.track,
                self.result,
                self.suffix,
                mkvmerge=self.mkvmerge,
                ffmpeg=self.ffmpeg,
                cancel=self.cancel_event,
                on_progress=self.progress.emit,
                on_log=self.log.emit,
            )
            self.output = output
        except Cancelled:
            if output is not None:
                _remove(output)
            self.failed.emit("已停止")
            return
        except Exception as exc:
            if output is not None:
                _remove(output)
            self.failed.emit(str(exc))
            return
        if not output.exists() or output.stat().st_size <= 0:
            _remove(output)
            self.failed.emit("沒有寫出音軌檔案")
            return
        self.succeeded.emit(str(output))


class ManualAnalysisWorker(QThread):
    """檢查手動值，或把速度比鎖成指定值後重算延遲。不會改自動對齊留下的結果。"""

    status = Signal(int, str, bool)
    succeeded = Signal(object)
    failed = Signal(str)

    def __init__(self, kind: str, **kwargs):
        super().__init__()
        self.kind = kind
        self.kwargs = kwargs
        self.cancel_event = threading.Event()

    def cancel(self) -> None:
        self.cancel_event.set()

    def run(self) -> None:
        try:
            if self.kind == "lock-ratio":
                result = self._lock_ratio()
            else:
                result = measure_manual_alignment(
                    **self.kwargs,
                    on_status=self._status,
                    cancel=self.cancel_event,
                )
        except Cancelled:
            self.failed.emit("已停止")
            return
        except Exception as exc:
            self.failed.emit(str(exc))
            return
        self.succeeded.emit(result)

    def _lock_ratio(self) -> AlignResult:
        locked = align_files_fixed_ratio(
            **self.kwargs,
            on_status=self._status,
            cancel=self.cancel_event,
        )
        if not locked.accepted:
            return locked
        try:
            checked = measure_manual_alignment(
                ffmpeg=self.kwargs["ffmpeg"],
                movie=self.kwargs["movie"],
                movie_audio_index=self.kwargs["movie_track"].ffmpeg_index,
                external=self.kwargs["external"],
                external_audio_index=self.kwargs["external_track"].ffmpeg_index,
                track_id=self.kwargs["external_track"].track_id,
                offset=locked.offset,
                ratio=locked.ratio,
                movie_duration=self.kwargs.get("movie_duration"),
                external_duration=self.kwargs.get("external_duration"),
                start_mkv=float(self.kwargs.get("start_mkv") or 0.0),
                start_ext=float(self.kwargs.get("start_ext") or 0.0),
                base=locked,
                on_status=self._status,
                cancel=self.cancel_event,
            )
        except AlignError as exc:
            locked.notes.append(str(exc))
            return locked
        checked.ratio_locked = True
        return minimize_locked_offset(checked, self.kwargs["external_track"].track_id)

    def _status(self, percent: int, message: str, log_it: bool) -> None:
        self.status.emit(int(percent), message, bool(log_it))


class SettingsDialog(QDialog):
    """外部執行檔路徑（mkvmerge.exe、ffmpeg.exe）與檔案總管右鍵選單設定。"""

    def __init__(self, mkvmerge: str, ffmpeg: str, parent: QWidget | None = None):
        super().__init__(parent)
        self.setWindowTitle("設定 — 外部執行檔路徑")
        self.resize(660, 380)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 14)
        root.setSpacing(12)

        intro = QLabel(
            "本程式需要外部執行檔來讀取／封裝 MKV 與解碼音軌波形。若未安裝在預設位置或系統 PATH，請在此指定路徑："
        )
        intro.setWordWrap(True)
        root.addWidget(intro)

        tools_card = QFrame()
        tools_card.setObjectName("card")
        grid = QGridLayout(tools_card)
        grid.setContentsMargins(14, 12, 14, 12)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(8)
        grid.setColumnStretch(1, 1)

        mkv_title = QLabel("mkvmerge.exe（必要：讀取軌道、挑軌、改名與重新封裝 MKV，來自 MKVToolNix）")
        mkv_title.setObjectName("section")
        grid.addWidget(mkv_title, 0, 0, 1, 4)

        grid.addWidget(QLabel("路徑"), 1, 0)
        self.mkvmerge_edit = QLineEdit(mkvmerge)
        self.mkvmerge_edit.setPlaceholderText(r"C:\Program Files\MKVToolNix\mkvmerge.exe")
        self.mkvmerge_edit.textChanged.connect(self._refresh_probes)
        grid.addWidget(self.mkvmerge_edit, 1, 1)
        mkv_browse = QPushButton("瀏覽…")
        mkv_browse.clicked.connect(self._browse_mkvmerge)
        mkv_auto = QPushButton("自動偵測")
        mkv_auto.clicked.connect(lambda: self.mkvmerge_edit.setText(find_mkvmerge("")))
        grid.addWidget(mkv_browse, 1, 2)
        grid.addWidget(mkv_auto, 1, 3)

        self.mkvmerge_status = QLabel("")
        self.mkvmerge_status.setWordWrap(True)
        grid.addWidget(self.mkvmerge_status, 2, 1, 1, 3)

        ff_title = QLabel("ffmpeg.exe（對齊外部音軌時必要：解碼音訊波形；僅挑軌／改名時可不裝）")
        ff_title.setObjectName("section")
        grid.addWidget(ff_title, 3, 0, 1, 4)

        grid.addWidget(QLabel("路徑"), 4, 0)
        self.ffmpeg_edit = QLineEdit(ffmpeg)
        self.ffmpeg_edit.setPlaceholderText(r"ffmpeg 或 C:\ffmpeg\bin\ffmpeg.exe")
        self.ffmpeg_edit.textChanged.connect(self._refresh_probes)
        grid.addWidget(self.ffmpeg_edit, 4, 1)
        ff_browse = QPushButton("瀏覽…")
        ff_browse.clicked.connect(self._browse_ffmpeg)
        ff_auto = QPushButton("自動偵測")
        ff_auto.clicked.connect(lambda: self.ffmpeg_edit.setText(find_ffmpeg("")))
        grid.addWidget(ff_browse, 4, 2)
        grid.addWidget(ff_auto, 4, 3)

        self.ffmpeg_status = QLabel("")
        self.ffmpeg_status.setWordWrap(True)
        grid.addWidget(self.ffmpeg_status, 5, 1, 1, 3)
        root.addWidget(tools_card)

        if sys.platform == "win32":
            ctx_card = QFrame()
            ctx_card.setObjectName("card")
            ctx_row = QHBoxLayout(ctx_card)
            ctx_row.setContentsMargins(14, 10, 14, 10)
            self.context_status = QLabel("")
            self.context_btn = QPushButton("")
            self.context_btn.clicked.connect(self._toggle_context)
            ctx_row.addWidget(QLabel("檔案總管 .mkv 右鍵選單："))
            ctx_row.addWidget(self.context_status, 1)
            ctx_row.addWidget(self.context_btn)
            root.addWidget(ctx_card)
            self._refresh_context()

        root.addStretch(1)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        cancel_btn = QPushButton("取消")
        cancel_btn.clicked.connect(self.reject)
        save_btn = QPushButton("儲存設定")
        _role(save_btn, "primary")
        save_btn.setDefault(True)
        save_btn.clicked.connect(self.accept)
        buttons.addWidget(cancel_btn)
        buttons.addWidget(save_btn)
        root.addLayout(buttons)

        self._refresh_probes()

    def _browse_mkvmerge(self) -> None:
        cur = self.mkvmerge_edit.text().strip()
        start = str(Path(cur).parent) if cur and Path(cur).parent.exists() else r"C:\Program Files"
        picked, _ = QFileDialog.getOpenFileName(
            self, "選擇 mkvmerge.exe", start, "mkvmerge (mkvmerge.exe);;執行檔 (*.exe);;所有檔案 (*.*)"
        )
        if picked:
            self.mkvmerge_edit.setText(picked)

    def _browse_ffmpeg(self) -> None:
        cur = self.ffmpeg_edit.text().strip()
        start = str(Path(cur).parent) if cur and Path(cur).parent.exists() else ""
        picked, _ = QFileDialog.getOpenFileName(
            self, "選擇 ffmpeg.exe", start, "ffmpeg (ffmpeg.exe);;執行檔 (*.exe);;所有檔案 (*.*)"
        )
        if picked:
            self.ffmpeg_edit.setText(picked)

    def _refresh_probes(self) -> None:
        mkv_ver = probe_tool(self.mkvmerge_edit.text().strip())
        if mkv_ver:
            self.mkvmerge_status.setText(f"可用：{mkv_ver}")
            self.mkvmerge_status.setObjectName("ok")
        else:
            self.mkvmerge_status.setText("找不到可用的 mkvmerge.exe，請指定正確路徑或安裝 MKVToolNix。")
            self.mkvmerge_status.setObjectName("warning")
        self.mkvmerge_status.style().unpolish(self.mkvmerge_status)
        self.mkvmerge_status.style().polish(self.mkvmerge_status)

        ff_ver = probe_tool(self.ffmpeg_edit.text().strip())
        if ff_ver:
            self.ffmpeg_status.setText(f"可用：{ff_ver}")
            self.ffmpeg_status.setObjectName("ok")
        else:
            self.ffmpeg_status.setText("找不到可用的 ffmpeg.exe，將無法執行外部音軌波形對齊。")
            self.ffmpeg_status.setObjectName("warning")
        self.ffmpeg_status.style().unpolish(self.ffmpeg_status)
        self.ffmpeg_status.style().polish(self.ffmpeg_status)

    def _refresh_context(self) -> None:
        expected = _expected_context_command()
        current = _read_context_command()
        if current == expected:
            self.context_status.setText("已啟用")
            self.context_btn.setText("從右鍵選單移除")
        elif current:
            self.context_status.setText("已存在但指向舊路徑")
            self.context_btn.setText("更新右鍵選單")
        else:
            self.context_status.setText("尚未加入")
            self.context_btn.setText("加入右鍵選單")

    def _toggle_context(self) -> None:
        expected = _expected_context_command()
        try:
            if _read_context_command() == expected:
                _remove_context_menu()
            else:
                _install_context_menu()
        except OSError as exc:
            QMessageBox.warning(self, "右鍵選單", str(exc))
        self._refresh_context()

    def mkvmerge_path(self) -> str:
        return self.mkvmerge_edit.text().strip()

    def ffmpeg_path(self) -> str:
        return self.ffmpeg_edit.text().strip()


class LanguageRuleDialog(QDialog):
    """單檔語系與軌道說明快速篩選對話框（整合自 MKVTrackPicker）。"""

    def __init__(self, tracks: list[TrackInfo], keep_forced: bool = True, parent: QWidget | None = None):
        super().__init__(parent)
        self.setWindowTitle("依語系與軌道說明篩選")
        self.resize(680, 480)
        self.tracks = tracks

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 14)
        root.setSpacing(10)

        hint = QLabel(
            "勾選語系或軌道名稱說明後按「套用」。當多條軌道都是同一語系（例如都是 chi），"
            "可改勾下方的說明來區分台灣配音、粵語或繁簡字幕。影片軌不受影響。"
        )
        hint.setObjectName("hint")
        hint.setWordWrap(True)
        root.addWidget(hint)

        mode_row = QHBoxLayout()
        self.mode_keep = QRadioButton("只保留勾選的")
        self.mode_remove = QRadioButton("移除勾選的")
        self.mode_remove.setChecked(True)
        group = QButtonGroup(self)
        group.addButton(self.mode_keep)
        group.addButton(self.mode_remove)
        mode_row.addWidget(self.mode_keep)
        mode_row.addWidget(self.mode_remove)
        mode_row.addStretch(1)
        self.keep_forced = QCheckBox("仍保留強制字幕")
        self.keep_forced.setChecked(keep_forced)
        self.drop_commentary = QCheckBox("另外移除評論音軌")
        mode_row.addWidget(self.keep_forced)
        mode_row.addWidget(self.drop_commentary)
        root.addLayout(mode_row)

        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(6)
        self.audio_langs = self._populate_langs("audio")
        self.sub_langs = self._populate_langs("subtitles")
        self.audio_names = self._populate_names("audio")
        self.sub_names = self._populate_names("subtitles")
        grid.addWidget(QLabel("音軌語系"), 0, 0)
        grid.addWidget(QLabel("字幕語系"), 0, 1)
        grid.addWidget(self.audio_langs, 1, 0)
        grid.addWidget(self.sub_langs, 1, 1)
        grid.addWidget(QLabel("音軌名稱／說明"), 2, 0)
        grid.addWidget(QLabel("字幕名稱／說明"), 2, 1)
        grid.addWidget(self.audio_names, 3, 0)
        grid.addWidget(self.sub_names, 3, 1)
        root.addLayout(grid, 1)

        buttons = QHBoxLayout()
        all_on = QPushButton("全選語系")
        all_on.clicked.connect(lambda: self._set_all(True))
        all_off = QPushButton("全不選")
        all_off.clicked.connect(lambda: self._set_all(False))
        buttons.addWidget(all_on)
        buttons.addWidget(all_off)
        buttons.addStretch(1)
        cancel_btn = QPushButton("取消")
        cancel_btn.clicked.connect(self.reject)
        apply_btn = QPushButton("套用篩選")
        _role(apply_btn, "primary")
        apply_btn.setDefault(True)
        apply_btn.clicked.connect(self._apply_and_accept)
        buttons.addWidget(cancel_btn)
        buttons.addWidget(apply_btn)
        root.addLayout(buttons)

    def _populate_langs(self, kind: str) -> QListWidget:
        widget = QListWidget()
        counts: dict[str, int] = {}
        for track in self.tracks:
            if track.type == kind:
                counts[track.key] = counts.get(track.key, 0) + 1
        for key, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
            item = QListWidgetItem(f"{language_display(key)}（{count} 軌）")
            item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Unchecked)
            item.setData(Qt.ItemDataRole.UserRole, key)
            widget.addItem(item)
        return widget

    def _populate_names(self, kind: str) -> QListWidget:
        widget = QListWidget()
        counts: dict[str, tuple[str, int]] = {}
        for track in self.tracks:
            if track.type == kind:
                nkey = track_name_key(track.name)
                label = (track.name or "").strip() or "（無名稱）"
                prev_label, prev_count = counts.get(nkey, (label, 0))
                counts[nkey] = (prev_label, prev_count + 1)
        for nkey, (label, count) in sorted(counts.items(), key=lambda kv: (-kv[1][1], kv[1][0])):
            item = QListWidgetItem(f"{label}（{count} 軌）")
            item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Unchecked)
            item.setData(Qt.ItemDataRole.UserRole, nkey)
            widget.addItem(item)
        return widget

    def _set_all(self, checked: bool) -> None:
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        for widget in (self.audio_langs, self.sub_langs):
            for idx in range(widget.count()):
                widget.item(idx).setCheckState(state)
        if not checked:
            for widget in (self.audio_names, self.sub_names):
                for idx in range(widget.count()):
                    widget.item(idx).setCheckState(Qt.CheckState.Unchecked)

    @staticmethod
    def _checked_set(widget: QListWidget) -> set[str]:
        picked: set[str] = set()
        for idx in range(widget.count()):
            item = widget.item(idx)
            if item.checkState() == Qt.CheckState.Checked:
                picked.add(str(item.data(Qt.ItemDataRole.UserRole)))
        return picked

    def _apply_and_accept(self) -> None:
        apply_language_rule(
            self.tracks,
            audio_keys=self._checked_set(self.audio_langs),
            subtitle_keys=self._checked_set(self.sub_langs),
            audio_names=self._checked_set(self.audio_names),
            subtitle_names=self._checked_set(self.sub_names),
            mode="keep" if self.mode_keep.isChecked() else "remove",
            drop_commentary=self.drop_commentary.isChecked(),
            keep_forced_subs=self.keep_forced.isChecked(),
        )
        self.accept()


@dataclass
class ExternalSource:
    """右側待對齊／待合併的單一音軌來源（可是獨立音訊檔、其他 MKV 或目標 MKV 本身）。"""

    uid: int
    path: Path
    info: MediaInfo | None = None
    track_index: int = 0
    keep: bool = True
    name_override: str | None = None
    lang_override: str = ""
    result: AlignResult | None = None
    auto_result: AlignResult | None = None
    note: str = ""
    token: int = 0
    sync_source_uid: int | None = None  # None=使用自身對齊結果；-1=維持原時間；>0=套用指定來源卡片的對齊數據
    in_place: bool = False  # True=同檔內音軌原地重對齊（不於下方軌道表新增重複列，直接帶入原軌參數）
    realign_selected: bool = True  # in_place 模式下是否勾選要重新對齊此內軌

    def selected_track(self) -> AudioTrack | None:
        if self.info is None or not self.info.tracks:
            return None
        idx = max(0, min(self.track_index, len(self.info.tracks) - 1))
        return self.info.tracks[idx]

    def effective_name(self) -> str:
        track = self.selected_track()
        if self.name_override is not None:
            return self.name_override
        return track.name if track is not None else ""

    def changed_name(self) -> str | None:
        track = self.selected_track()
        if track is None or self.name_override is None:
            return None
        new_name = self.name_override.strip()
        if new_name != (track.name or "").strip():
            return new_name
        return None


@dataclass
class ExternalSubtitle:
    """額外加入的字幕軌（來自獨立字幕檔或其他 MKV），可選擇套用任一對齊音軌的 offset 與 ratio。"""

    uid: int
    path: Path
    track: SubtitleTrack
    source_uid: int | None = None
    keep: bool = True
    name_override: str | None = None
    lang_override: str = ""

    def effective_name(self) -> str:
        return self.track.name if self.name_override is None else self.name_override

    def changed_name(self) -> str | None:
        if self.name_override is None:
            return None
        new_name = self.name_override.strip()
        if new_name != (self.track.name or "").strip():
            return new_name
        return None


class MuxDialog(QDialog):
    """在寫入新 MKV 前確認輸出路徑，並可一併設定原 MKV 音軌、新增外部音軌與字幕的名稱。"""

    def __init__(
        self,
        output: Path,
        movie_info: MediaInfo,
        external_track: AudioTrack | None = None,
        parent: QWidget | None = None,
        *,
        movie_edits: dict[int, str] | None = None,
        external_name: str | None = None,
        external_language: str = "",
        sync_text: str = "",
        external_sources: list[ExternalSource] | None = None,
        external_subtitles: list[tuple[ExternalSubtitle, str]] | None = None,
        movie_sub_sync_labels: dict[int, str] | None = None,
    ):
        super().__init__(parent)
        self.setWindowTitle("重新組合 MKV — 確認並設定音軌／字幕名稱")
        self.resize(700, 540)
        self._movie_edits: list[tuple[int, str, QLineEdit]] = []
        self._external_original = external_track.name if external_track is not None else ""
        self._external_edit: QLineEdit | None = None
        self._external_lang_combo: QComboBox | None = None
        self._external_rows: list[tuple[int, str, QLineEdit, QComboBox]] = []
        self._external_sub_rows: list[tuple[int, str, QLineEdit, QComboBox]] = []

        kept_ids = {t.id for t in movie_info.all_tracks if t.keep} if movie_info.all_tracks else None
        removed_count = sum(1 for t in movie_info.all_tracks if not t.keep)
        multi_sources = [s for s in (external_sources or []) if s.selected_track() is not None]
        has_external_audio = bool(multi_sources) or (external_track is not None)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 14)
        root.setSpacing(10)

        intro_lines = [
            f"將輸出至新檔（原始檔不會被修改）：\n{output}",
            "可在下方確認或修改各音軌（含對齊後新增的音軌）與字幕名稱；留空可清除原名稱。",
        ]
        if removed_count:
            intro_lines.append(f"• 已取消勾選的 {removed_count} 條原軌道將會移除（不顯示於下方）。")
        intro = QLabel("\n".join(intro_lines))
        intro.setWordWrap(True)
        root.addWidget(intro)

        warnings: list[str] = []
        if movie_info.all_tracks:
            has_video = any(t.type == "video" for t in movie_info.all_tracks)
            kept_video = any(t.type == "video" and t.keep for t in movie_info.all_tracks)
            if has_video and not kept_video:
                warnings.append("⚠ 影片軌已被取消勾選，輸出檔將沒有畫面！")
            kept_audio = any(t.type == "audio" and t.keep for t in movie_info.all_tracks) or has_external_audio
            if not kept_audio:
                warnings.append("⚠ 所有音軌都已被取消勾選，輸出檔將沒有聲音！")
        if warnings:
            warn_lbl = QLabel("\n".join(warnings))
            warn_lbl.setObjectName("warning")
            warn_lbl.setWordWrap(True)
            root.addWidget(warn_lbl)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        container = QWidget()
        body = QVBoxLayout(container)
        body.setContentsMargins(0, 0, 6, 0)
        body.setSpacing(12)

        audio_card = QFrame()
        audio_card.setObjectName("card")
        audio_layout = QVBoxLayout(audio_card)
        audio_layout.setContentsMargins(14, 12, 14, 12)
        audio_layout.setSpacing(8)
        audio_heading = QLabel("音軌名稱（原 MKV 保留音軌 & 新增對齊音軌）")
        audio_heading.setObjectName("section")
        audio_layout.addWidget(audio_heading)

        audio_grid = QGridLayout()
        audio_grid.setHorizontalSpacing(10)
        audio_grid.setVerticalSpacing(8)
        audio_grid.setColumnStretch(1, 1)
        row = 0
        for track in movie_info.tracks:
            if kept_ids is not None and track.track_id not in kept_ids:
                continue
            initial = movie_edits.get(track.track_id, track.name) if movie_edits is not None else track.name
            a_lbl = f"原 MKV · {track.label()}"
            if movie_sub_sync_labels and track.track_id in movie_sub_sync_labels:
                a_lbl += f"（{movie_sub_sync_labels[track.track_id]}）"
            edit = self._add_track_row(audio_grid, row, a_lbl, initial)
            self._movie_edits.append((track.track_id, track.name, edit))
            row += 1
        if multi_sources:
            for idx_src, src in enumerate(multi_sources):
                src_track = src.selected_track()
                assert src_track is not None
                ext_label = f"★ 新增音軌 {idx_src + 1} · {src.path.name} · {src_track.label()}"
                if src.result is not None:
                    if src.result.piecewise and len(src.result.segments) >= 2 and not src.result.manual_adjusted:
                        ext_label += f"（分段 {len(src.result.segments)} 段）"
                    else:
                        ext_label += f"（--sync {src.result.sync}）"
                lbl = QLabel(ext_label)
                lbl.setWordWrap(True)
                ext_edit = QLineEdit(src.effective_name())
                ext_edit.setPlaceholderText("輸入合併後的音軌名稱（例如：國語配音）")
                lang_combo = QComboBox()
                for code, display in _EXTERNAL_LANG_CHOICES:
                    lang_combo.addItem(display, code)
                lidx = next(
                    (i for i, (code, _) in enumerate(_EXTERNAL_LANG_CHOICES) if code == src.lang_override),
                    0,
                )
                lang_combo.setCurrentIndex(lidx)
                ext_box = QHBoxLayout()
                ext_box.setSpacing(6)
                ext_box.addWidget(ext_edit, 1)
                ext_box.addWidget(lang_combo)
                audio_grid.addWidget(lbl, row, 0)
                audio_grid.addLayout(ext_box, row, 1)
                self._external_rows.append((src.uid, src_track.name, ext_edit, lang_combo))
                if self._external_edit is None:
                    self._external_original = src_track.name
                    self._external_edit = ext_edit
                    self._external_lang_combo = lang_combo
                row += 1
        elif external_track is not None:
            ext_label = f"★ 新增外部音軌 · {external_track.label()}"
            if sync_text:
                ext_label += f"（{sync_text}）"
            ext_init = external_track.name if external_name is None else external_name
            lbl = QLabel(ext_label)
            lbl.setWordWrap(True)
            ext_edit = QLineEdit(ext_init)
            ext_edit.setPlaceholderText("輸入合併後的音軌名稱（例如：國語配音）")
            lang_combo = QComboBox()
            for code, display in _EXTERNAL_LANG_CHOICES:
                lang_combo.addItem(display, code)
            idx = next((i for i, (code, _) in enumerate(_EXTERNAL_LANG_CHOICES) if code == external_language), 0)
            lang_combo.setCurrentIndex(idx)
            ext_box = QHBoxLayout()
            ext_box.setSpacing(6)
            ext_box.addWidget(ext_edit, 1)
            ext_box.addWidget(lang_combo)
            audio_grid.addWidget(lbl, row, 0)
            audio_grid.addLayout(ext_box, row, 1)
            self._external_edit = ext_edit
            self._external_lang_combo = lang_combo
            row += 1
        if row == 0:
            none_audio = QLabel("沒有保留任何音軌")
            none_audio.setObjectName("hint")
            audio_layout.addWidget(none_audio)
        else:
            audio_layout.addLayout(audio_grid)
        body.addWidget(audio_card)

        sub_card = QFrame()
        sub_card.setObjectName("card")
        sub_layout = QVBoxLayout(sub_card)
        sub_layout.setContentsMargins(14, 12, 14, 12)
        sub_layout.setSpacing(8)
        sub_heading = QLabel("字幕名稱（原 MKV 保留字幕 & 新增外部字幕）")
        sub_heading.setObjectName("section")
        sub_layout.addWidget(sub_heading)

        kept_subs = [
            sub for sub in movie_info.subtitles if (kept_ids is None or sub.track_id in kept_ids)
        ]
        ext_subs = list(external_subtitles or [])
        if kept_subs or ext_subs:
            sub_grid = QGridLayout()
            sub_grid.setHorizontalSpacing(10)
            sub_grid.setVerticalSpacing(8)
            sub_grid.setColumnStretch(1, 1)
            s_row = 0
            for sub in kept_subs:
                initial = movie_edits.get(sub.track_id, sub.name) if movie_edits is not None else sub.name
                sub_lbl = f"原 MKV · {sub.label()}"
                if movie_sub_sync_labels and sub.track_id in movie_sub_sync_labels:
                    sub_lbl += f"（{movie_sub_sync_labels[sub.track_id]}）"
                edit = self._add_track_row(sub_grid, s_row, sub_lbl, initial)
                self._movie_edits.append((sub.track_id, sub.name, edit))
                s_row += 1
            for idx_esub, (esub, esub_sync) in enumerate(ext_subs):
                elbl_text = f"★ 新增字幕 {idx_esub + 1} · {esub.path.name} · {esub.track.label()}"
                if esub_sync:
                    elbl_text += f"（{esub_sync}）"
                elbl = QLabel(elbl_text)
                elbl.setWordWrap(True)
                eedit = QLineEdit(esub.effective_name())
                eedit.setPlaceholderText("輸入合併後的字幕名稱（例如：繁體中文）")
                elcombo = QComboBox()
                for code, display in _EXTERNAL_LANG_CHOICES:
                    elcombo.addItem(display, code)
                lidx = next(
                    (i for i, (code, _) in enumerate(_EXTERNAL_LANG_CHOICES) if code == esub.lang_override),
                    0,
                )
                elcombo.setCurrentIndex(lidx)
                ebox = QHBoxLayout()
                ebox.setSpacing(6)
                ebox.addWidget(eedit, 1)
                ebox.addWidget(elcombo)
                sub_grid.addWidget(elbl, s_row, 0)
                sub_grid.addLayout(ebox, s_row, 1)
                self._external_sub_rows.append((esub.uid, esub.track.name, eedit, elcombo))
                s_row += 1
            sub_layout.addLayout(sub_grid)
        else:
            empty_msg = "此 MKV 沒有內含字幕軌" if not movie_info.subtitles else "沒有保留任何字幕軌"
            empty_sub = QLabel(empty_msg)
            empty_sub.setObjectName("hint")
            sub_layout.addWidget(empty_sub)
        body.addWidget(sub_card)
        body.addStretch(1)

        scroll.setWidget(container)
        root.addWidget(scroll, 1)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        cancel_btn = QPushButton("取消")
        cancel_btn.clicked.connect(self.reject)
        ok_btn = QPushButton("確定組合並另存")
        _role(ok_btn, "primary")
        ok_btn.setDefault(True)
        ok_btn.clicked.connect(self.accept)
        buttons.addWidget(cancel_btn)
        buttons.addWidget(ok_btn)
        root.addLayout(buttons)

    def _add_track_row(self, grid: QGridLayout, row: int, label_text: str, name: str) -> QLineEdit:
        label = QLabel(label_text)
        label.setWordWrap(True)
        edit = QLineEdit(name)
        edit.setPlaceholderText("留空表示不設定名稱")
        grid.addWidget(label, row, 0)
        grid.addWidget(edit, row, 1)
        return edit

    def all_movie_edits(self) -> dict[int, str]:
        return {track_id: edit.text() for track_id, _orig, edit in self._movie_edits}

    def raw_external_edit(self) -> str | None:
        return self._external_edit.text() if self._external_edit is not None else None

    def external_language(self) -> str:
        if self._external_lang_combo is None:
            return ""
        return str(self._external_lang_combo.currentData() or "")

    def movie_track_names(self) -> dict[int, str]:
        changed: dict[int, str] = {}
        for track_id, original, edit in self._movie_edits:
            new_name = edit.text().strip()
            if new_name != original.strip():
                changed[track_id] = new_name
        return changed

    def external_track_name(self) -> str | None:
        if self._external_edit is None:
            return None
        new_name = self._external_edit.text().strip()
        if new_name != self._external_original.strip():
            return new_name
        return None

    def external_results(self) -> list[tuple[int, str, str | None, str]]:
        """回傳每條外部音軌的 (uid, raw_text, changed_name_or_none, language_code)。"""
        out: list[tuple[int, str, str | None, str]] = []
        for uid, orig, edit, lang_combo in self._external_rows:
            raw = edit.text()
            stripped = raw.strip()
            changed = stripped if stripped != (orig or "").strip() else None
            lang = str(lang_combo.currentData() or "")
            out.append((uid, raw, changed, lang))
        return out

    def subtitle_results(self) -> list[tuple[int, str, str | None, str]]:
        """回傳每條外部字幕的 (uid, raw_text, changed_name_or_none, language_code)。"""
        out: list[tuple[int, str, str | None, str]] = []
        for uid, orig, edit, lang_combo in self._external_sub_rows:
            raw = edit.text()
            stripped = raw.strip()
            changed = stripped if stripped != (orig or "").strip() else None
            lang = str(lang_combo.currentData() or "")
            out.append((uid, raw, changed, lang))
        return out


class MainWindow(QMainWindow):
    def __init__(
        self,
        mkvmerge: str | None = None,
        ffmpeg: str | None = None,
        settings_path: str | None = None,
    ):
        super().__init__()
        _no_window_app_id()
        _install_wheel_guard()
        self.setWindowTitle(f"MKV 音軌對齊 & 軌道挑選 v{APP_VERSION}")
        self.resize(1140, 860)
        self.setMinimumSize(800, 560)
        if settings_path:
            self.settings = QSettings(settings_path, QSettings.Format.IniFormat)
        else:
            self.settings = QSettings("MKVAudioAlign", "MKVAudioAlign")

        saved_mkv = str(self.settings.value("mkvmerge", "") or "")
        saved_ff = str(self.settings.value("ffmpeg", "") or "")
        self.mkvmerge = mkvmerge or find_mkvmerge(saved_mkv)
        self.ffmpeg = ffmpeg or find_ffmpeg(saved_ff)

        self.paths: dict[str, Path | None] = {"movie": None, "external": None}
        self.infos: dict[str, MediaInfo | None] = {"movie": None, "external": None}
        self.tokens = {"movie": 0, "external": 0}
        self.workers: list[QThread] = []
        self.align_worker: AlignWorker | None = None
        self.mux_worker: MuxWorker | None = None
        self.export_worker: AudioExportWorker | None = None
        self.analysis_worker: ManualAnalysisWorker | None = None
        self.result: AlignResult | None = None
        self._auto_result: AlignResult | None = None
        self._syncing_manual: bool = False
        self.last_output: Path | None = None

        self._filling_tracks = False
        self._filling_table = False
        self._syncing_ext_list = False
        self._syncing_same_file_check = False
        self._in_place_checked: dict[int, bool] = {}  # 同檔內音軌：記住每條音軌的勾選狀態（以軌道 ID 為鍵）
        self.movie_track_edits: dict[int, str] = {}
        self.movie_track_sync_source: dict[int, int | None] = {}
        self.movie_sub_sync_source = self.movie_track_sync_source  # 相容別名
        self.external_sources: list[ExternalSource] = []
        self.external_subtitles: list[ExternalSubtitle] = []
        self._active_ext_uid: int | None = None
        self._next_ext_uid: int = 1
        self._next_sub_uid: int = 1
        self._sub_tokens: dict[int, int] = {}
        self._align_queue: list[int] = []
        self._aligning_ext_uid: int | None = None
        self._in_place_run: bool = False
        self.external_keep: bool = True
        self.external_name_override: str | None = None
        self.external_lang_override: str = ""
        self._table_external_edit: QLineEdit | None = None
        self._table_external_row: int = -1
        self._table_ext_edits: dict[int, QLineEdit] = {}
        self._table_ext_rows: dict[int, int] = {}

        self._build()
        self._install_drop()
        self._refresh_tool_status()
        self._refresh_buttons()

    def _build(self) -> None:
        # 整個畫面放進捲動區：視窗不夠高時出現捲軸，而不是把各區塊擠在一起、文字疊住。
        scroll = QScrollArea()
        scroll.setObjectName("pageScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        central = QWidget()
        central.setMinimumWidth(820)
        scroll.setWidget(central)
        self.setCentralWidget(scroll)
        root = QVBoxLayout(central)
        root.setContentsMargins(10, 8, 10, 6)
        root.setSpacing(6)

        header = QHBoxLayout()
        header.setSpacing(8)
        titles = QVBoxLayout()
        titles.setSpacing(0)
        title = QLabel("MKV 音軌對齊 & 軌道挑選")
        title.setObjectName("title")
        subtitle = QLabel("拖進 MKV 挑軌道改名；外部音軌用背景音樂與音效對齊（口白不同也行）。")
        subtitle.setObjectName("subtitle")
        subtitle.setWordWrap(True)
        titles.addWidget(title)
        titles.addWidget(subtitle)
        header.addLayout(titles, 1)

        self.settings_button = QPushButton("設定（執行檔路徑）")
        self.settings_button.setToolTip("設定 mkvmerge.exe、ffmpeg.exe 的執行檔路徑與檔案總管右鍵選單")
        self.settings_button.clicked.connect(self.open_settings)
        header.addWidget(self.settings_button, 0, Qt.AlignmentFlag.AlignTop)
        root.addLayout(header)

        cards = QHBoxLayout()
        cards.setSpacing(10)
        self.movie_card, self.movie_path_label, self.movie_combo, self.movie_note, _m_btns = self._card(
            "參考 MKV（左）",
            "選一條參考音軌，其他音軌都以它為準。",
            "movie",
            clearable=False,
        )
        (
            self.external_card,
            self.external_path_label,
            self.external_combo,
            self.external_note,
            self.clear_external_button,
        ) = self._build_source_card()
        cards.addWidget(self.movie_card, 2)
        cards.addWidget(self.external_card, 3)
        root.addLayout(cards)

        sample_card = self._build_sample_card()
        align_bar = QHBoxLayout()
        align_bar.setSpacing(6)
        self.start_button = QPushButton("對齊")
        self.start_button.setToolTip(
            "依序對齊右側清單裡的全部音軌來源（外部音訊／其他 MKV），以及同檔內有勾選的音軌，\n"
            "全部以左側選的參考音軌為準。括號內是這次會對齊的條數。"
        )
        self.stop_button = QPushButton("停止")
        _role(self.start_button, "primary")
        self.start_button.clicked.connect(self.start_align_all)
        self.stop_button.clicked.connect(self.stop_work)
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setFormat("%p%")
        self.progress.setFixedHeight(22)
        self.status_label = QLabel("拖入 MKV 即可挑選軌道與改名；右側可加入外部音軌，或勾選同檔內音軌重新對齊。")
        self.status_label.setWordWrap(True)
        align_bar.addWidget(self.start_button)
        align_bar.addWidget(self.stop_button)
        align_bar.addWidget(self.progress, 1)
        sample_card.layout().addLayout(align_bar)
        sample_card.layout().addWidget(self.status_label)
        root.addWidget(sample_card)

        result_card = QFrame()
        result_card.setObjectName("card")
        result_layout = QGridLayout(result_card)
        result_layout.setContentsMargins(10, 6, 10, 6)
        result_layout.setHorizontalSpacing(8)
        result_layout.setVerticalSpacing(3)
        result_layout.setColumnStretch(1, 2)
        result_layout.setColumnStretch(3, 2)
        result_layout.setColumnStretch(5, 3)
        section = QLabel("對齊結果")
        section.setObjectName("section")
        result_layout.addWidget(section, 0, 0)
        self.warning_label = QLabel("")
        self.warning_label.setObjectName("warning")
        self.warning_label.setWordWrap(True)
        result_layout.addWidget(self.warning_label, 0, 1, 1, 5)

        self.offset_value = self._result_cell(result_layout, 1, 0, "時間偏移", "正值表示外部音軌延後。這就是 mkvmerge 的 delay。")
        self.ratio_value = self._result_cell(result_layout, 1, 2, "速度比", "大於 1 會把外部音軌的時間軸拉長。")
        self.window_value = self._result_cell(result_layout, 1, 4, "對齊區間")
        self.score_value = self._result_cell(result_layout, 2, 0, "重合分數")
        self.band_value = self._result_cell(result_layout, 2, 2, "頻帶", span=3)
        pair = QHBoxLayout()
        pair.setSpacing(8)
        formula_row, self.formula_value = self._fit_row("對應公式", 34, 64)
        anchor_row, self.checkpoint_value = self._fit_row("音效錨點", 34, 72)
        pair.addLayout(formula_row, 1)
        pair.addLayout(anchor_row, 1)
        result_layout.addLayout(pair, 3, 0, 1, 6)

        _manual_label = QLabel("手動微調")
        _manual_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        result_layout.addWidget(_manual_label, 4, 0, Qt.AlignmentFlag.AlignTop)
        manual_box = QVBoxLayout()
        manual_box.setSpacing(3)
        manual_row = QHBoxLayout()
        manual_row.setSpacing(4)
        manual_row.addWidget(QLabel("延遲"))
        self.manual_delay_spin = QSpinBox()
        self.manual_delay_spin.setRange(-3_600_000, 3_600_000)
        self.manual_delay_spin.setSingleStep(10)
        self.manual_delay_spin.setSuffix(" ms")
        self.manual_delay_spin.setFixedWidth(115)
        self.manual_delay_spin.setToolTip("正值＝外部音軌延後播放；負值＝提早。改了延遲或速度比，分段會取消，整軌回到同一組。")
        self.manual_delay_spin.valueChanged.connect(lambda *_: self._on_manual_spin_changed())
        manual_row.addWidget(self.manual_delay_spin)

        self._manual_nudge_btns: list[QPushButton] = []
        for delta, text in ((-100, "-100"), (-10, "-10"), (10, "+10"), (100, "+100")):
            nbtn = QPushButton(text)
            nbtn.setToolTip(f"延遲 {text} 毫秒")
            nbtn.clicked.connect(lambda _checked=False, d=delta: self.nudge_manual_delay(d))
            manual_row.addWidget(nbtn)
            self._manual_nudge_btns.append(nbtn)

        manual_row.addSpacing(10)
        manual_row.addWidget(QLabel("速度比"))
        self.manual_ratio_spin = QDoubleSpinBox()
        self.manual_ratio_spin.setDecimals(7)
        self.manual_ratio_spin.setRange(0.5000000, 2.0000000)
        self.manual_ratio_spin.setSingleStep(0.0000500)
        self.manual_ratio_spin.setValue(1.0000000)
        self.manual_ratio_spin.setFixedWidth(118)
        self.manual_ratio_spin.setToolTip("外部時間軸縮放比（>1 拉長變慢；<1 縮短變快）")
        self.manual_ratio_spin.valueChanged.connect(lambda *_: self._on_manual_spin_changed())
        manual_row.addWidget(self.manual_ratio_spin)
        self.manual_ratio_preset = QComboBox()
        self.manual_ratio_preset.setMinimumWidth(128)
        for label_text, val in _RATIO_PRESETS:
            self.manual_ratio_preset.addItem(label_text, val)
        self.manual_ratio_preset.currentIndexChanged.connect(self._on_manual_preset_picked)
        manual_row.addWidget(self.manual_ratio_preset, 1)
        manual_row2 = QHBoxLayout()
        manual_row2.setSpacing(4)
        self.apply_manual_btn = QPushButton("套用手動值")
        self.apply_manual_btn.setToolTip("直接使用目前手動設定的延遲與速度比作為對齊參數")
        self.apply_manual_btn.clicked.connect(self.apply_current_manual_values)
        self.reset_manual_btn = QPushButton("還原自動值")
        self.reset_manual_btn.setToolTip("放棄手動微調，還原回自動對齊算出的原始參數")
        self.reset_manual_btn.clicked.connect(self.reset_manual_tuning)
        manual_row2.addWidget(self.apply_manual_btn)
        manual_row2.addWidget(self.reset_manual_btn)
        self.check_manual_btn = QPushButton("檢查前中後")
        self.check_manual_btn.setToolTip(
            "用目前打的延遲和速度比，比對前段、中段、尾段的波形，列出每段差幾毫秒。不會改你打的數字。"
        )
        self.check_manual_btn.clicked.connect(self.start_manual_check)
        self.lock_ratio_btn = QPushButton("同速重算延遲")
        self.lock_ratio_btn.setToolTip(
            "把速度比強制設成 1。先在取樣範圍找延遲，再用前、中、尾的波形把延遲收到最大時間差最小。速度比維持 1，不重新編碼，音高不變。"
        )
        self.lock_ratio_btn.clicked.connect(self.start_lock_ratio)
        manual_row2.addWidget(self.check_manual_btn)
        manual_row2.addWidget(self.lock_ratio_btn)
        manual_row2.addStretch(1)
        manual_box.addLayout(manual_row)
        manual_box.addLayout(manual_row2)
        result_layout.addLayout(manual_box, 4, 1, 1, 5)

        sync_label = QLabel("寫入參數")
        sync_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        sync_label.setToolTip("一整段時是 mkvmerge --sync。分成多段時，另存會依各段改時間戳。")
        result_layout.addWidget(sync_label, 5, 0, Qt.AlignmentFlag.AlignTop)
        self.sync_edit = FittingText(34, 72)
        self.sync_edit.setText("—")
        self.sync_edit.setToolTip(sync_label.toolTip())
        self.copy_button = QPushButton("複製")
        self.copy_button.setToolTip("複製這格的寫入參數")
        self.copy_button.clicked.connect(self.copy_sync)
        self.export_condition_button = QPushButton("匯出對齊條件")
        self.export_condition_button.setToolTip(
            "把目前的偏移、速度比（多段時含各段）存成條件檔。批次工具可匯入，也可以在那裡自己輸入同一組數字。"
        )
        self.export_condition_button.clicked.connect(self.export_condition)
        sync_row = QHBoxLayout()
        sync_row.setSpacing(8)
        sync_row.addWidget(self.sync_edit, 1)
        sync_row.addWidget(self.copy_button, 0, Qt.AlignmentFlag.AlignTop)
        sync_row.addWidget(self.export_condition_button, 0, Qt.AlignmentFlag.AlignTop)
        result_layout.addLayout(sync_row, 5, 1, 1, 5)
        root.addWidget(result_card)

        # --- 軌道挑選與名稱設定區塊（整合 MKVTrackPicker 單檔功能）---
        tracks_card = QFrame()
        tracks_card.setObjectName("card")
        tracks_card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        tracks_layout = QVBoxLayout(tracks_card)
        tracks_layout.setContentsMargins(10, 6, 10, 6)
        tracks_layout.setSpacing(4)

        tracks_top = QHBoxLayout()
        tracks_title = QLabel("MKV 軌道挑選與音軌／字幕名稱設定")
        tracks_title.setObjectName("section")
        self.track_summary_label = QLabel("尚未載入 MKV。")
        self.track_summary_label.setObjectName("hint")
        self.track_summary_label.setWordWrap(True)
        tracks_top.addWidget(tracks_title)
        tracks_top.addSpacing(8)
        tracks_top.addWidget(self.track_summary_label, 1)
        tracks_layout.addLayout(tracks_top)

        filter_bar = QGridLayout()
        filter_bar.setHorizontalSpacing(6)
        filter_bar.setVerticalSpacing(4)
        self.preset_ja_zh_btn = QPushButton("只留日語音軌 + 中文字幕")
        self.preset_ja_zh_btn.setToolTip("保留日語音軌與所有中文字幕（繁／簡／粵等），取消其他語系")
        self.preset_ja_zh_btn.clicked.connect(lambda: self.apply_track_preset("ja-zh"))
        self.preset_drop_west_btn = QPushButton("移除英 / 西 / 法")
        self.preset_drop_west_btn.setToolTip("取消勾選英、西、法語的音軌與字幕")
        self.preset_drop_west_btn.clicked.connect(lambda: self.apply_track_preset("drop-western"))
        self.lang_rule_btn = QPushButton("語系與說明篩選…")
        self.lang_rule_btn.clicked.connect(self.open_language_filter)
        self.drop_comm_btn = QPushButton("移除評論音軌")
        self.drop_comm_btn.clicked.connect(self.drop_commentary_tracks)
        self.keep_all_btn = QPushButton("全部保留")
        self.keep_all_btn.clicked.connect(self.keep_all_tracks)
        self.reset_names_btn = QPushButton("還原原名稱")
        self.reset_names_btn.clicked.connect(self.reset_track_names)
        self.keep_forced_check = QCheckBox("篩選時保留強制字幕")
        self.keep_forced_check.setChecked(True)
        # 兩排：左邊快篩、右邊整理；視窗變窄時按鈕不會被截字
        for col, btn in enumerate((self.preset_ja_zh_btn, self.preset_drop_west_btn, self.lang_rule_btn)):
            filter_bar.addWidget(btn, 0, col)
        for col, btn in enumerate((self.drop_comm_btn, self.keep_all_btn, self.reset_names_btn)):
            filter_bar.addWidget(btn, 1, col)
        filter_bar.addWidget(self.keep_forced_check, 1, 3)
        filter_bar.setColumnStretch(4, 1)
        tracks_layout.addLayout(filter_bar)

        self.track_table = QTableWidget(0, 7)
        self.track_table.setHorizontalHeaderLabels(
            ["保留", "類型", "ID", "語系", "名稱（可直接修改）", "格式 / 資訊", "標記 / 套用對齊數據"]
        )
        self.track_table.verticalHeader().setVisible(False)
        self.track_table.setAlternatingRowColors(True)
        self.track_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.track_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.track_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        t_header = self.track_table.horizontalHeader()
        t_header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        t_header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        t_header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        t_header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        t_header.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        t_header.setSectionResizeMode(5, QHeaderView.ResizeMode.Interactive)
        t_header.setSectionResizeMode(6, QHeaderView.ResizeMode.Interactive)
        t_header.setMinimumSectionSize(36)
        self.track_table.setColumnWidth(5, 190)
        self.track_table.setColumnWidth(6, 270)
        t_header.setStretchLastSection(False)
        self.track_table.setMinimumHeight(140)
        self.track_table.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)
        self.track_table.setToolTip("「標記 / 套用對齊數據」欄可選擇該軌要套用哪一組對齊數據（offset 與速度比）；同檔內音軌對齊後會自動套用新數據。")
        self.track_table.itemChanged.connect(self._on_table_check_changed)
        tracks_layout.addWidget(self.track_table, 1)

        save_bar = QHBoxLayout()
        save_bar.setSpacing(8)
        save_bar.addWidget(QLabel("輸出後綴"))
        saved_suffix = str(self.settings.value("suffix", "_aligned") or "_aligned")
        self.suffix_edit = QLineEdit(saved_suffix)
        self.suffix_edit.setFixedWidth(120)
        self.suffix_edit.setToolTip("加在原檔名後面、.mkv 前面，確保絕不覆蓋原檔")
        self.suffix_edit.textChanged.connect(self._on_suffix_changed)
        save_bar.addWidget(self.suffix_edit)
        self.suffix_error = QLabel("")
        self.suffix_error.setObjectName("warning")
        save_bar.addWidget(self.suffix_error)
        self.allow_same_check = QCheckBox("無變更也另存")
        self.allow_same_check.setToolTip("未加入外部音軌、也未移除或改名任何軌道時，仍允許另存新檔")
        self.allow_same_check.toggled.connect(lambda *_: self._refresh_buttons())
        save_bar.addWidget(self.allow_same_check)
        save_bar.addStretch(1)
        self.reveal_output_btn = QPushButton("顯示輸出檔")
        self.reveal_output_btn.setEnabled(False)
        self.reveal_output_btn.clicked.connect(self._reveal_last_output)
        save_bar.addWidget(self.reveal_output_btn)
        self.save_audio_button = QPushButton("另存對齊後原音軌")
        self.save_audio_button.setToolTip(
            "跟批次音軌對齊同一套無損方式另存：不重新編碼原音訊。M4A 往後移會補靜音封包，沒有時間戳的格式存成 .mka。不修改原檔。"
        )
        self.save_audio_button.clicked.connect(self.save_aligned_audio)
        save_bar.addWidget(self.save_audio_button)
        self.save_button = QPushButton("重新組合並另存 MKV")
        _role(self.save_button, "primary")
        self.save_button.clicked.connect(self.save_aligned)
        save_bar.addWidget(self.save_button)
        tracks_layout.addLayout(save_bar)

        root.addWidget(tracks_card, 2)

        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setPlaceholderText("記錄")
        self.log.setFixedHeight(68)
        self.log.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        root.addWidget(self.log)
        self._clear_result()

    def _card(self, title: str, hint: str, side: str, *, clearable: bool):
        """左側「參考 MKV」卡片：挑選要當對齊基準的參考音軌。"""
        card = QFrame()
        card.setObjectName("card")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(10, 6, 10, 6)
        layout.setSpacing(4)
        heading = QLabel(title)
        heading.setObjectName("section")
        heading.setToolTip(hint)
        path_label = ElidedLabel("尚未選擇")
        path_label.setObjectName("path")
        combo = QComboBox()
        combo.setEnabled(False)
        combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        combo.setMinimumContentsLength(18)
        combo.setToolTip("參考音軌：右側要對齊的音軌，都會以這一條的時間軸為準")
        combo.currentIndexChanged.connect(lambda *_: self._on_track_changed(side))
        note = QLabel("")
        note.setWordWrap(True)
        note.setObjectName("warning")
        btn_row = QHBoxLayout()
        browse = QPushButton("瀏覽…")
        browse.clicked.connect(lambda: self.browse(side))
        btn_row.addWidget(browse)
        btn_row.addStretch(1)
        layout.addWidget(heading)
        layout.addWidget(path_label)
        layout.addWidget(combo)
        layout.addWidget(note)
        layout.addLayout(btn_row)
        layout.addStretch(1)
        return card, path_label, combo, note, None

    def _build_source_card(self):
        """右側「待對齊音軌」卡片：同檔內音軌（勾選）＋外部音訊／其他 MKV 來源。"""
        card = QFrame()
        card.setObjectName("card")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(10, 6, 10, 6)
        layout.setSpacing(4)

        heading = QLabel("待對齊音軌")
        heading.setObjectName("section")
        heading.setToolTip("拖入外部音訊或其他 MKV 加入清單；或在下方勾選本檔其他音軌重新對齊。")
        layout.addWidget(heading)

        group = QFrame()
        group.setObjectName("subcard")
        group_layout = QVBoxLayout(group)
        group_layout.setContentsMargins(8, 4, 8, 4)
        group_layout.setSpacing(2)
        self.same_file_realign_check = QCheckBox("同檔內音軌重新對齊")
        self.same_file_realign_check.setToolTip(
            "以左側選的參考音軌為基準，把同一個 MKV 內其他音軌重新對齊。\n"
            "勾選要重新對齊的音軌後按「對齊」，新的偏移與速度比會直接覆蓋該音軌原本的對齊數據，\n"
            "不會在下方新增重複音軌。"
        )
        self.same_file_realign_check.setEnabled(False)
        self.same_file_realign_check.toggled.connect(self._on_same_file_realign_toggled)
        self.reference_label = ElidedLabel("參考音軌（左）：—")
        self.reference_label.setObjectName("hint")
        group_layout.addWidget(self.same_file_realign_check)
        group_layout.addWidget(self.reference_label)
        tools_row = QHBoxLayout()
        tools_row.setContentsMargins(0, 0, 0, 0)
        tools_row.setSpacing(6)
        self.in_place_all_btn = QPushButton("全選")
        self.in_place_none_btn = QPushButton("全不選")
        self.in_place_all_btn.clicked.connect(lambda: self._set_all_in_place(True))
        self.in_place_none_btn.clicked.connect(lambda: self._set_all_in_place(False))
        tools_hint = ElidedLabel("勾選的音軌會重新對齊，並覆蓋它原本的對齊數據")
        tools_hint.setObjectName("hint")
        tools_row.addWidget(self.in_place_all_btn)
        tools_row.addWidget(self.in_place_none_btn)
        tools_row.addWidget(tools_hint, 1)
        self.in_place_tools = QWidget()
        self.in_place_tools.setLayout(tools_row)
        self.in_place_tools.setVisible(False)
        group_layout.addWidget(self.in_place_tools)
        layout.addWidget(group)

        self.external_list = QListWidget()
        self.external_list.setMinimumHeight(56)
        self.external_list.setMaximumHeight(96)
        self.external_list.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.external_list.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.external_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.external_list.setWordWrap(False)
        self.external_list.setToolTip("點選項目可查看對齊結果；同檔內音軌前面的勾選框＝要重新對齊")
        self.external_list.currentRowChanged.connect(self._on_external_list_row_changed)
        self.external_list.itemChanged.connect(self._on_external_list_item_changed)
        layout.addWidget(self.external_list, 1)

        # 目前選中來源的細節（同檔內音軌的名稱與語系直接在下方軌道表修改，所以不顯示）
        self.source_detail = QWidget()
        grid = QGridLayout(self.source_detail)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(6)
        grid.setVerticalSpacing(4)
        path_label = ElidedLabel("尚未選擇")
        path_label.setObjectName("path")
        combo = QComboBox()
        combo.setEnabled(False)
        combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        combo.setMinimumContentsLength(18)
        combo.currentIndexChanged.connect(lambda *_: self._on_track_changed("external"))
        self.external_name_edit = QLineEdit()
        self.external_name_edit.setPlaceholderText("合併後名稱，如：國語配音")
        self.external_name_edit.setToolTip("合併進 MKV 後的音軌名稱，如：國語配音、台灣配音、粵語（可隨時改）")
        self.external_name_edit.setEnabled(False)
        self.external_name_edit.textChanged.connect(self._on_card_external_name_edited)
        self.external_lang_combo = QComboBox()
        for code, display in _EXTERNAL_LANG_CHOICES:
            self.external_lang_combo.addItem(display, code)
        self.external_lang_combo.setEnabled(False)
        self.external_lang_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.external_lang_combo.setMinimumContentsLength(8)
        self.external_lang_combo.view().setMinimumWidth(230)
        self.external_lang_combo.currentIndexChanged.connect(self._on_card_external_lang_changed)
        grid.addWidget(QLabel("檔案"), 0, 0)
        grid.addWidget(path_label, 0, 1, 1, 3)
        grid.addWidget(QLabel("音軌"), 1, 0)
        grid.addWidget(combo, 1, 1, 1, 3)
        grid.addWidget(QLabel("名稱"), 2, 0)
        grid.addWidget(self.external_name_edit, 2, 1)
        grid.addWidget(QLabel("語系"), 2, 2)
        grid.addWidget(self.external_lang_combo, 2, 3)
        grid.setColumnStretch(1, 3)
        grid.setColumnStretch(3, 2)
        self.source_detail.setVisible(False)
        layout.addWidget(self.source_detail)

        note = QLabel("")
        note.setWordWrap(True)
        note.setObjectName("warning")
        layout.addWidget(note)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(6)
        self.add_external_button = QPushButton("＋ 音軌 / MKV")
        self.add_external_button.setToolTip("新增一個或多個外部音軌、其他 MKV 或字幕檔")
        self.add_external_button.clicked.connect(lambda: self.browse("external"))
        self.add_movie_as_source_button = QPushButton("＋ 內軌副本")
        self.add_movie_as_source_button.setToolTip(
            "把本 MKV 的另一條音軌複製一份加入清單，對齊後會「新增」成一條額外音軌（原音軌保留）。\n"
            "若只想直接重新對齊原音軌，請改用上方「同檔內音軌重新對齊」。"
        )
        self.add_movie_as_source_button.setEnabled(False)
        self.add_movie_as_source_button.clicked.connect(self.add_current_movie_as_source)
        self.add_subtitle_button = QPushButton("＋ 字幕")
        self.add_subtitle_button.setToolTip("新增外部字幕檔（.srt/.ass/.sup/.mks 等），可套用對齊後的偏移與速度比一起合併")
        self.add_subtitle_button.clicked.connect(self.browse_subtitles)
        self.remove_external_button = QPushButton("移除")
        self.remove_external_button.setToolTip("從清單移除目前選中的音軌來源")
        self.remove_external_button.setEnabled(False)
        self.remove_external_button.clicked.connect(self.remove_active_external)
        clear_btn = QPushButton("清空")
        clear_btn.setEnabled(False)
        clear_btn.clicked.connect(self.clear_external)
        for btn in (
            self.add_external_button,
            self.add_movie_as_source_button,
            self.add_subtitle_button,
            self.remove_external_button,
            clear_btn,
        ):
            btn_row.addWidget(btn)
        btn_row.addStretch(1)
        layout.addLayout(btn_row)
        return card, path_label, combo, note, clear_btn

    def _build_sample_card(self) -> QFrame:
        card = QFrame()
        card.setObjectName("card")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(10, 6, 10, 6)
        layout.setSpacing(4)

        start_row = QHBoxLayout()
        start_row.setSpacing(6)
        title = QLabel("取樣範圍")
        title.setObjectName("section")
        title.setToolTip("片頭有廣告時，參考和外部可以各填各的起點。比對區間只聽這一段；分鐘按鈕只是把數字填上。")
        start_row.addWidget(title)
        start_row.addWidget(QLabel("參考起點"))
        mkv_min, mkv_sec = self._load_clock("sample_mkv_min", "sample_mkv_sec", 0, 0)
        self.sample_mkv_min = self._clock_spin(999, " 分", "參考音軌從第幾分鐘之後開始取樣")
        self.sample_mkv_sec = self._clock_spin(59, " 秒", "參考音軌的秒數，0–59")
        self.sample_mkv_min.setValue(mkv_min)
        self.sample_mkv_sec.setValue(mkv_sec)
        start_row.addWidget(self.sample_mkv_min)
        start_row.addWidget(self.sample_mkv_sec)
        start_row.addSpacing(12)
        start_row.addWidget(QLabel("外部起點"))
        ext_min, ext_sec = self._load_clock("sample_ext_min", "sample_ext_sec", 0, 0)
        self.sample_ext_min = self._clock_spin(999, " 分", "外部音軌從第幾分鐘之後開始取樣")
        self.sample_ext_sec = self._clock_spin(59, " 秒", "外部音軌的秒數，0–59")
        self.sample_ext_min.setValue(ext_min)
        self.sample_ext_sec.setValue(ext_sec)
        start_row.addWidget(self.sample_ext_min)
        start_row.addWidget(self.sample_ext_sec)
        start_row.addStretch(1)
        layout.addLayout(start_row)

        length_row = QHBoxLayout()
        length_row.setSpacing(6)
        length_row.addWidget(QLabel("比對區間"))
        len_min, len_sec = self._load_clock("sample_len_min", "sample_len_sec", 5, 0)
        self.sample_len_min = self._clock_spin(999, " 分", "這次要比對幾分鐘。可直接輸入，不必用下面的按鈕。")
        self.sample_len_sec = self._clock_spin(59, " 秒", "比對區間的秒數，0–59")
        self.sample_len_min.setValue(len_min)
        self.sample_len_sec.setValue(len_sec)
        length_row.addWidget(self.sample_len_min)
        length_row.addWidget(self.sample_len_sec)
        length_row.addSpacing(8)
        self.sample_preset_buttons: dict[int, QPushButton] = {}
        for minutes in (1, 5, 10, 30, 60):
            button = QPushButton(f"{minutes} 分")
            button.setObjectName(f"samplePreset{minutes}")
            button.setToolTip(f"把比對區間填成 {minutes} 分 0 秒")
            button.clicked.connect(lambda _checked=False, m=minutes: self.set_sample_length(m))
            length_row.addWidget(button)
            self.sample_preset_buttons[minutes] = button
        length_row.addSpacing(8)
        self.hard_align_check = QCheckBox("艱困比對模式")
        self.hard_align_check.setToolTip(
            "從起點比到音軌結尾，給短區間對不準時用。會比較久，也比較吃記憶體。片頭廣告仍可用上面的起點跳過。"
        )
        saved_hard = str(self.settings.value("hard_align", "false") or "false").lower() in {"1", "true", "yes"}
        self.hard_align_check.setChecked(saved_hard)
        self.hard_align_check.toggled.connect(self._on_hard_align_toggled)
        length_row.addWidget(self.hard_align_check)
        length_row.addStretch(1)
        layout.addLayout(length_row)
        self.sample_hint = QLabel("")
        self.sample_hint.setObjectName("warning")
        self.sample_hint.setWordWrap(True)
        layout.addWidget(self.sample_hint)

        for spin in (
            self.sample_mkv_min,
            self.sample_mkv_sec,
            self.sample_ext_min,
            self.sample_ext_sec,
            self.sample_len_min,
            self.sample_len_sec,
        ):
            spin.valueChanged.connect(self._save_sample_span)
        self._apply_hard_align_ui()
        return card

    def _clock_spin(self, maximum: int, suffix: str, tooltip: str) -> QSpinBox:
        spin = QSpinBox()
        spin.setRange(0, maximum)
        spin.setSuffix(suffix)
        spin.setFixedWidth(92 if maximum > 59 else 78)
        spin.setToolTip(tooltip)
        spin.setAccelerated(True)
        return spin

    def _load_clock(self, key_min: str, key_sec: str, default_min: int, default_sec: int) -> tuple[int, int]:
        def _as_int(value: object, default: int, upper: int) -> int:
            try:
                number = int(float(value))  # type: ignore[arg-type]
            except (TypeError, ValueError):
                return default
            return max(0, min(upper, number))

        minutes = _as_int(self.settings.value(key_min, default_min), default_min, 999)
        seconds = _as_int(self.settings.value(key_sec, default_sec), default_sec, 59)
        return minutes, seconds

    def sample_span(self) -> tuple[float, float, float]:
        start_mkv = self.sample_mkv_min.value() * 60 + self.sample_mkv_sec.value()
        start_ext = self.sample_ext_min.value() * 60 + self.sample_ext_sec.value()
        length = self.sample_len_min.value() * 60 + self.sample_len_sec.value()
        return float(start_mkv), float(start_ext), float(length)

    def set_sample_length(self, minutes: int) -> None:
        self.sample_len_min.setValue(int(minutes))
        self.sample_len_sec.setValue(0)

    def _save_sample_span(self, *_args: object) -> None:
        self.settings.setValue("sample_mkv_min", self.sample_mkv_min.value())
        self.settings.setValue("sample_mkv_sec", self.sample_mkv_sec.value())
        self.settings.setValue("sample_ext_min", self.sample_ext_min.value())
        self.settings.setValue("sample_ext_sec", self.sample_ext_sec.value())
        self.settings.setValue("sample_len_min", self.sample_len_min.value())
        self.settings.setValue("sample_len_sec", self.sample_len_sec.value())
        self.settings.sync()
        self._refresh_sample_hint()

    def _on_hard_align_toggled(self, checked: bool) -> None:
        self.settings.setValue("hard_align", bool(checked))
        self.settings.sync()
        self._apply_hard_align_ui()

    def _apply_hard_align_ui(self) -> None:
        hard = self.hard_align_check.isChecked()
        for widget in (self.sample_len_min, self.sample_len_sec, *self.sample_preset_buttons.values()):
            widget.setEnabled(not hard)
        self._refresh_sample_hint()

    def _refresh_sample_hint(self) -> None:
        if self.hard_align_check.isChecked():
            self.sample_hint.setText("會從起點聽到結尾，比對區間這時不用填。")
        else:
            _start_mkv, _start_ext, length = self.sample_span()
            if length < 8:
                self.sample_hint.setText("比對區間至少要 8 秒。")
            else:
                self.sample_hint.setText("")
        self.sample_hint.setVisible(bool(self.sample_hint.text()))
        self._mark_sample_presets()

    def _mark_sample_presets(self) -> None:
        hard = self.hard_align_check.isChecked()
        minutes = self.sample_len_min.value()
        seconds = self.sample_len_sec.value()
        for value, button in self.sample_preset_buttons.items():
            on = (not hard) and seconds == 0 and minutes == value
            button.setProperty("sampleOn", "true" if on else "false")
            button.style().unpolish(button)
            button.style().polish(button)

    def _sample_too_short(
        self,
        start_mkv: float,
        start_ext: float,
        movie_info: MediaInfo | None,
        external_info: MediaInfo | None,
    ) -> str:
        if movie_info is not None and movie_info.duration_s and movie_info.duration_s > 0:
            if movie_info.duration_s - start_mkv < 8:
                return "參考音軌從這個起點之後剩下不到 8 秒，請把參考起點往前移。"
        if external_info is not None and external_info.duration_s and external_info.duration_s > 0:
            if external_info.duration_s - start_ext < 8:
                return "外部音軌從這個起點之後剩下不到 8 秒，請把外部起點往前移。"
        return ""

    def _result_cell(
        self,
        layout: QGridLayout,
        row: int,
        col: int,
        name: str,
        tooltip: str = "",
        span: int = 1,
    ) -> QLabel:
        label = QLabel(name)
        label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        if tooltip:
            label.setToolTip(tooltip)
        layout.addWidget(label, row, col, Qt.AlignmentFlag.AlignTop)
        value = QLabel("—")
        value.setWordWrap(True)
        value.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        if span > 1:
            layout.addWidget(value, row, col + 1, 1, span)
        else:
            layout.addWidget(value, row, col + 1)
        return value

    def _fit_row(self, name: str, min_height: int, max_height: int) -> tuple[QHBoxLayout, FittingText]:
        row = QHBoxLayout()
        row.setSpacing(6)
        label = QLabel(name)
        label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        value = FittingText(min_height, max_height)
        value.setText("—")
        row.addWidget(label, 0, Qt.AlignmentFlag.AlignTop)
        row.addWidget(value, 1)
        return row, value

    def _refresh_tool_status(self) -> None:
        mkv_ver = probe_tool(self.mkvmerge)
        ff_ver = probe_tool(self.ffmpeg)
        bits: list[str] = []
        bits.append(mkv_ver if mkv_ver else "未找到 mkvmerge（請按右上角「設定」指定路徑）")
        bits.append(ff_ver if ff_ver else "未找到 ffmpeg（對齊外部音軌前請按「設定」指定路徑）")
        self.statusBar().showMessage(" · ".join(bits))

    def open_settings(self) -> None:
        dialog = SettingsDialog(self.mkvmerge, self.ffmpeg, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        self.mkvmerge = dialog.mkvmerge_path() or find_mkvmerge("")
        self.ffmpeg = dialog.ffmpeg_path() or find_ffmpeg("")
        self.settings.setValue("mkvmerge", self.mkvmerge)
        self.settings.setValue("ffmpeg", self.ffmpeg)
        self._refresh_tool_status()
        self._append(f"已更新工具路徑：mkvmerge={self.mkvmerge}，ffmpeg={self.ffmpeg}")
        self._refresh_buttons()

    def _install_drop(self) -> None:
        filt = DropFilter(self._dropped)
        self._drop_filter = filt
        self.installEventFilter(filt)
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(filt)

    def _dropped(self, paths: list[str]) -> None:
        target = self._target_at(QCursor.pos())
        self.take_paths(paths, target)

    def _target_at(self, global_pos) -> str:
        for side, card in (("movie", self.movie_card), ("external", self.external_card)):
            if card.rect().contains(card.mapFromGlobal(global_pos)):
                return side
        return "auto"

    def browse(self, side: str) -> None:
        if self._running():
            self._append("工作進行中，先停止再換檔。")
            return
        if side == "movie":
            caption = "選擇 MKV"
            kind = "影片 (*.mkv *.mk3d *.mks *.mp4 *.m4v *.mov);;所有檔案 (*.*)"
            picked, _used = QFileDialog.getOpenFileName(self, caption, "", kind)
            if picked:
                self.take_paths([picked], "movie")
        else:
            caption = "新增外部音軌、MKV 或字幕（可複選）"
            kind = (
                "音訊 / MKV / 字幕 (*.wav *.flac *.mp3 *.m4a *.aac *.ac3 *.eac3 *.dts *.mka *.ogg *.opus "
                "*.mkv *.mk3d *.mp4 *.m4v *.mov *.srt *.ass *.ssa *.sup *.mks *.vtt);;所有檔案 (*.*)"
            )
            picked_list, _used = QFileDialog.getOpenFileNames(self, caption, "", kind)
            if picked_list:
                self.take_paths(picked_list, "external")

    def browse_subtitles(self) -> None:
        if self._running():
            self._append("工作進行中，先停止再新增字幕。")
            return
        caption = "新增外部字幕（可複選）"
        kind = "字幕 (*.srt *.ass *.ssa *.sup *.sub *.idx *.vtt *.mks *.mkv);;所有檔案 (*.*)"
        picked_list, _used = QFileDialog.getOpenFileNames(self, caption, "", kind)
        for picked in picked_list:
            self.add_subtitle_path(Path(picked))

    # --- 多來源外部音軌／字幕管理 ---

    def _active_source(self) -> ExternalSource | None:
        if self._active_ext_uid is not None:
            for src in self.external_sources:
                if src.uid == self._active_ext_uid:
                    return src
        if self.external_sources:
            self._active_ext_uid = self.external_sources[0].uid
            return self.external_sources[0]
        return None

    def _source_by_uid(self, uid: int | None) -> ExternalSource | None:
        if uid is None:
            return None
        for src in self.external_sources:
            if src.uid == uid:
                return src
        return None

    def _source_number(self, uid: int) -> int:
        for idx, src in enumerate(self.external_sources, start=1):
            if src.uid == uid:
                return idx
        return 0

    def _is_same_as_movie(self, path: Path) -> bool:
        movie_path = self.paths.get("movie")
        if movie_path is None:
            return False
        try:
            return path.resolve() == movie_path.resolve()
        except OSError:
            return str(path) == str(movie_path)

    def _sync_same_file_checkbox(self) -> None:
        if not hasattr(self, "same_file_realign_check"):
            return
        has_in_place = any(s.in_place for s in self.external_sources)
        self._syncing_same_file_check = True
        try:
            self.same_file_realign_check.setChecked(has_in_place)
        finally:
            self._syncing_same_file_check = False

    def _clear_in_place_sources(self) -> None:
        in_place_uids = {s.uid for s in self.external_sources if s.in_place}
        if not in_place_uids:
            return
        self.external_sources = [s for s in self.external_sources if not s.in_place]
        for tid, suid in list(self.movie_track_sync_source.items()):
            if suid in in_place_uids:
                self.movie_track_sync_source[tid] = None
        for esub in self.external_subtitles:
            if esub.source_uid in in_place_uids:
                esub.source_uid = None
        for s in self.external_sources:
            if s.sync_source_uid in in_place_uids:
                s.sync_source_uid = None
        if self._active_ext_uid in in_place_uids:
            self._active_ext_uid = self.external_sources[0].uid if self.external_sources else None

    def _populate_in_place_sources(self) -> list[ExternalSource]:
        """以左側參考音軌為準，把同檔內其他音軌列在右側清單供勾選重新對齊（記住各軌的勾選狀態）。"""
        movie_info = self.infos.get("movie")
        if movie_info is None or len(movie_info.tracks) < 2:
            self._append("目標 MKV 需至少有 2 條音軌，才能進行同檔內音軌重新對齊。")
            return []
        ref_track = self._selected("movie")
        ref_tid = ref_track.track_id if ref_track is not None else movie_info.tracks[0].track_id
        for old in self.external_sources:
            old_track = old.selected_track()
            if old.in_place and old_track is not None:
                self._in_place_checked[old_track.track_id] = old.realign_selected
        self._clear_in_place_sources()
        created: list[ExternalSource] = []
        for idx, track in enumerate(movie_info.tracks):
            if track.track_id == ref_tid:
                continue
            uid = self._next_ext_uid
            self._next_ext_uid += 1
            checked = self._in_place_checked.get(track.track_id, True)
            src = ExternalSource(
                uid=uid,
                path=movie_info.path,
                info=movie_info,
                track_index=idx,
                keep=False,
                name_override=track.name,
                in_place=True,
                realign_selected=checked,
            )
            self.external_sources.append(src)
            if checked:
                self.movie_track_sync_source[track.track_id] = src.uid
            created.append(src)
        if created:
            self._active_ext_uid = created[0].uid
            if self.suffix_edit.text().strip() == "_kept":
                self.suffix_edit.setText("_aligned")
            ref_text = ref_track.label() if ref_track is not None else f"#{ref_tid}"
            self._append(
                f"同檔內音軌對齊：以 {ref_text} 為參考，列出其他 {len(created)} 條音軌。"
                "勾選要重新對齊的音軌後，按「對齊」。"
            )
        return created

    def _apply_in_place_check(self, src: ExternalSource, checked: bool) -> None:
        """同檔內音軌的勾選：勾選＝要重新對齊並把結果套用到原音軌；取消＝該音軌維持原本時間。"""
        src.realign_selected = checked
        track = src.selected_track()
        if track is None:
            return
        self._in_place_checked[track.track_id] = checked
        if checked:
            self.movie_track_sync_source[track.track_id] = src.uid
        elif self.movie_track_sync_source.get(track.track_id) == src.uid:
            self.movie_track_sync_source[track.track_id] = None

    def _set_all_in_place(self, checked: bool) -> None:
        if self._running():
            return
        for src in self.external_sources:
            if src.in_place:
                self._apply_in_place_check(src, checked)
        self._refresh_external_list()
        self._rebuild_track_table()
        self._refresh_buttons()

    def _refresh_reference_label(self) -> None:
        if not hasattr(self, "reference_label"):
            return
        ref = self._selected("movie")
        self.reference_label.setText(f"參考音軌（左）：{ref.label()}" if ref is not None else "參考音軌（左）：尚未載入 MKV")

    def _on_same_file_realign_toggled(self, checked: bool) -> None:
        if self._syncing_same_file_check or self._running():
            return
        if checked:
            created = self._populate_in_place_sources()
            if not created:
                self._sync_same_file_checkbox()
                return
            self._refresh_external_list()
            self._sync_active_source_ui()
            self._rebuild_track_table()
            self._refresh_buttons()
        else:
            self._clear_in_place_sources()
            if not self.external_sources and not self.external_subtitles and self.suffix_edit.text().strip() == "_aligned":
                self.suffix_edit.setText("_kept")
            self._refresh_external_list()
            self._sync_active_source_ui()
            self._rebuild_track_table()
            self._refresh_buttons()

    def _sync_legacy_external_attrs(self) -> None:
        src = self._active_source()
        if src is None:
            self.paths["external"] = None
            self.infos["external"] = None
            self.external_keep = True
            self.external_name_override = None
            self.external_lang_override = ""
            self.result = None
            self._auto_result = None
        else:
            self.paths["external"] = src.path
            self.infos["external"] = src.info
            self.external_keep = src.keep
            self.external_name_override = src.name_override
            self.external_lang_override = src.lang_override
            self.result = src.result
            self._auto_result = src.auto_result

    def _source_status_badge(self, src: ExternalSource) -> str:
        if src.info is None:
            return src.note or "讀取中…"
        if not src.info.tracks:
            return "無音軌"
        if self._aligning_ext_uid == src.uid and self._running():
            return "對齊中…"
        res = src.result
        if res is not None and res.accepted:
            if res.manual_adjusted:
                return f"手動微調 {res.delay_ms:+d} ms"
            if res.piecewise and len(res.segments) >= 2:
                return f"已對齊（分段 {len(res.segments)} 段）"
            ratio = "" if (res.ratio_num == res.ratio_den) else f"，速度比 {res.ratio_num}/{res.ratio_den}"
            warn = "⚠ " if res.cut_mismatch else ""
            return f"{warn}已對齊 {res.delay_ms:+d} ms{ratio}"
        if res is not None:
            return "對齊未通過"
        return "待對齊"

    def _refresh_external_list(self) -> None:
        if not hasattr(self, "external_list"):
            return
        self._syncing_ext_list = True
        try:
            self.external_list.clear()
            selected_row = -1
            movie_path = self.paths.get("movie")
            for idx, src in enumerate(self.external_sources):
                track = src.selected_track()
                badge = self._source_status_badge(src)
                if src.in_place:
                    t_lbl = track.label() if track is not None else "（無音軌）"
                    label = f"{t_lbl} — {badge}"
                    item = QListWidgetItem(label)
                    item.setFlags(
                        Qt.ItemFlag.ItemIsEnabled
                        | Qt.ItemFlag.ItemIsSelectable
                        | Qt.ItemFlag.ItemIsUserCheckable
                    )
                    item.setCheckState(
                        Qt.CheckState.Checked if src.realign_selected else Qt.CheckState.Unchecked
                    )
                else:
                    same_mkv = self._is_same_as_movie(src.path)
                    prefix = "[同檔內軌] " if same_mkv else ""
                    t_tag = f"#{track.track_id}" if track is not None else ""
                    keep_mark = "✓" if src.keep else "○"
                    label = f"#{idx + 1} {keep_mark} {prefix}{src.path.name}"
                    if t_tag:
                        label += f" ({t_tag})"
                    label += f" — {badge}"
                    item = QListWidgetItem(label)
                item.setData(Qt.ItemDataRole.UserRole, src.uid)
                item.setToolTip(f"{label}\n{src.path}")
                self.external_list.addItem(item)
                if src.uid == self._active_ext_uid:
                    selected_row = idx
            if selected_row >= 0:
                self.external_list.setCurrentRow(selected_row)
        finally:
            self._syncing_ext_list = False
        self._sync_same_file_checkbox()
        self._refresh_reference_label()

    def _on_external_list_item_changed(self, item: QListWidgetItem) -> None:
        if self._syncing_ext_list:
            return
        uid = item.data(Qt.ItemDataRole.UserRole)
        if uid is None:
            return
        src = self._source_by_uid(int(uid))
        if src is None or not src.in_place:
            return
        checked = item.checkState() == Qt.CheckState.Checked
        if src.realign_selected == checked:
            return
        self._apply_in_place_check(src, checked)
        self._rebuild_track_table()
        self._refresh_buttons()

    def _on_external_list_row_changed(self, row: int) -> None:
        if self._syncing_ext_list or row < 0 or row >= len(self.external_sources):
            return
        src = self.external_sources[row]
        if src.uid == self._active_ext_uid:
            return
        self._active_ext_uid = src.uid
        self._sync_active_source_ui()
        self._rebuild_track_table()
        self._refresh_buttons()

    def _sync_active_source_ui(self) -> None:
        self._sync_legacy_external_attrs()
        src = self._active_source()
        if hasattr(self, "source_detail"):
            # 同檔內音軌的軌道固定、名稱與語系在下方軌道表改，所以不顯示來源細節
            self.source_detail.setVisible(src is not None and not src.in_place)
            self.in_place_tools.setVisible(any(s.in_place for s in self.external_sources))
        if src is None:
            self.external_path_label.setText("尚未選擇")
            self.external_path_label.setToolTip("")
            self.external_combo.blockSignals(True)
            self.external_combo.clear()
            self.external_combo.blockSignals(False)
            self.external_combo.setEnabled(False)
            self.external_name_edit.blockSignals(True)
            self.external_name_edit.clear()
            self.external_name_edit.blockSignals(False)
            self.external_name_edit.setEnabled(False)
            self.external_lang_combo.blockSignals(True)
            self.external_lang_combo.setCurrentIndex(0)
            self.external_lang_combo.blockSignals(False)
            self.external_lang_combo.setEnabled(False)
            self.external_note.setText("")
            self._clear_result_display_only()
            return

        self.external_path_label.setText(src.path.name)
        self.external_path_label.setToolTip(str(src.path))
        self._filling_tracks = True
        self.external_combo.blockSignals(True)
        try:
            self.external_combo.clear()
            if src.info is not None:
                for index, track in enumerate(src.info.tracks):
                    self.external_combo.addItem(track.label(), index)
                if src.info.tracks:
                    idx = max(0, min(src.track_index, len(src.info.tracks) - 1))
                    src.track_index = idx
                    self.external_combo.setCurrentIndex(idx)
        finally:
            self.external_combo.blockSignals(False)
            self._filling_tracks = False
        has_tracks = src.info is not None and bool(src.info.tracks)
        self.external_combo.setEnabled(has_tracks)

        self.external_name_edit.blockSignals(True)
        self.external_name_edit.setText(src.effective_name() if has_tracks else "")
        self.external_name_edit.blockSignals(False)
        self.external_name_edit.setEnabled(has_tracks)

        self.external_lang_combo.blockSignals(True)
        lidx = next(
            (i for i, (code, _) in enumerate(_EXTERNAL_LANG_CHOICES) if code == src.lang_override),
            0,
        )
        self.external_lang_combo.setCurrentIndex(lidx)
        self.external_lang_combo.blockSignals(False)
        self.external_lang_combo.setEnabled(has_tracks)

        if src.info is None:
            self.external_note.setText(src.note or "讀取軌道…")
        elif not src.info.tracks:
            self.external_note.setText("此檔案沒有音軌")
        else:
            self.external_note.setText(src.note)

        if src.result is not None:
            self._sync_manual_spins(src.result)
            self._render_result(src.result, scroll_to_ext=False, rebuild_table=False)
        else:
            self._clear_result_display_only()

    def add_external_path(
        self,
        path: Path,
        *,
        info: MediaInfo | None = None,
        preferred_track_index: int | None = None,
    ) -> ExternalSource:
        uid = self._next_ext_uid
        self._next_ext_uid += 1
        src = ExternalSource(uid=uid, path=Path(path), info=info, note="" if info is not None else "讀取軌道…")
        if info is not None and info.tracks:
            if preferred_track_index is not None and 0 <= preferred_track_index < len(info.tracks):
                src.track_index = preferred_track_index
            else:
                src.track_index = next((i for i, t in enumerate(info.tracks) if t.default), 0)
            sel = src.selected_track()
            src.name_override = sel.name if sel is not None else None
        self.external_sources.append(src)
        self._active_ext_uid = src.uid
        if self.suffix_edit.text().strip() == "_kept":
            self.suffix_edit.setText("_aligned")
        if info is not None:
            self._attach_source_subtitles(src, info)
            self._refresh_external_list()
            self._sync_active_source_ui()
            self._rebuild_track_table()
            self._refresh_buttons()
            return src
        src.token = 1
        self._refresh_external_list()
        self._sync_active_source_ui()
        self._rebuild_track_table()
        worker = IdentifyWorker(f"ext:{src.uid}", src.token, self.mkvmerge, src.path)
        worker.succeeded.connect(self._on_identified)
        worker.failed.connect(self._on_identify_failed)
        self._keep(worker)
        worker.start()
        self._refresh_buttons()
        return src

    def add_external_media(
        self,
        info: MediaInfo,
        *,
        preferred_track_index: int | None = None,
    ) -> ExternalSource:
        """直接新增一個已辨識的外部音軌／MKV 來源（供測試或重用原 MKV 資訊）。"""
        return self.add_external_path(info.path, info=info, preferred_track_index=preferred_track_index)

    def add_current_movie_as_source(self, *, auto_link_movie_track: bool = False) -> ExternalSource | None:
        if self._running():
            return None
        movie_info = self.infos.get("movie")
        if movie_info is None or not movie_info.tracks:
            self._append("請先載入含有音軌的目標 MKV。")
            return None
        cur_idx = self.movie_combo.currentData()
        pref = 0
        if len(movie_info.tracks) >= 2 and cur_idx is not None:
            pref = next((i for i in range(len(movie_info.tracks)) if i != int(cur_idx)), 0)
        src = self.add_external_path(movie_info.path, info=movie_info, preferred_track_index=pref)
        sel = src.selected_track()
        if auto_link_movie_track and sel is not None:
            # 同檔內音軌重對齊：預設直接把對齊數據套用到原 MKV 的對應音軌上，不重複新增一條音軌
            src.keep = False
            self.movie_track_sync_source[sel.track_id] = src.uid
            self._refresh_external_list()
            self._sync_active_source_ui()
            self._rebuild_track_table()
            self._refresh_buttons()
        sel_text = sel.label() if sel is not None else ""
        self._append(f"已將目標 MKV 加入右側音軌來源 #{self._source_number(src.uid)}：{movie_info.path.name}（預設選取 {sel_text}）")
        return src

    def _attach_source_subtitles(self, src: ExternalSource, info: MediaInfo) -> None:
        """當右側來源是另一個 MKV 且內含字幕軌時，自動掛載成外部字幕並預設跟隨該來源的對齊參數。"""
        if not info.subtitles:
            return
        movie_path = self.paths.get("movie")
        if movie_path is not None and src.path.resolve() == movie_path.resolve():
            return
        # 先清掉同一個 src.uid 舊有的自動掛載字幕
        self.external_subtitles = [s for s in self.external_subtitles if s.source_uid != src.uid or s.path != src.path]
        for sub in info.subtitles:
            self.add_external_subtitle(src.path, sub, source_uid=src.uid, keep=True, refresh=False)

    def add_subtitle_path(self, path: Path) -> None:
        p = Path(path)
        if not p.is_file():
            self._append(f"找不到字幕檔：{p}")
            return
        sub_req_id = self._next_sub_uid
        self._next_sub_uid += 1
        token = self._sub_tokens.get(sub_req_id, 0) + 1
        self._sub_tokens[sub_req_id] = token
        worker = IdentifyWorker(f"sub:{sub_req_id}", token, self.mkvmerge, p)
        worker.succeeded.connect(self._on_identified)
        worker.failed.connect(self._on_identify_failed)
        self._keep(worker)
        worker.start()

    def add_external_subtitle(
        self,
        path: Path,
        track: SubtitleTrack,
        *,
        source_uid: int | None = None,
        keep: bool = True,
        refresh: bool = True,
    ) -> ExternalSubtitle:
        uid = self._next_sub_uid
        self._next_sub_uid += 1
        if source_uid is None and self._active_source() is not None:
            source_uid = self._active_source().uid  # type: ignore[union-attr]
        esub = ExternalSubtitle(
            uid=uid,
            path=Path(path),
            track=track,
            source_uid=source_uid,
            keep=keep,
            name_override=track.name,
        )
        self.external_subtitles.append(esub)
        if self.suffix_edit.text().strip() == "_kept":
            self.suffix_edit.setText("_aligned")
        if refresh:
            self._rebuild_track_table()
            self._refresh_buttons()
        return esub

    def remove_active_external(self) -> None:
        if self._running():
            return
        src = self._active_source()
        if src is None:
            return
        removed_uid = src.uid
        idx = self.external_sources.index(src)
        self.external_sources.pop(idx)
        # 移除此來源自帶的字幕，並將指向此來源的其他字幕改為維持原時間
        self.external_subtitles = [
            s for s in self.external_subtitles if not (s.source_uid == removed_uid and s.path == src.path)
        ]
        for s in self.external_subtitles:
            if s.source_uid == removed_uid:
                s.source_uid = None
        for tid, suid in list(self.movie_track_sync_source.items()):
            if suid == removed_uid:
                self.movie_track_sync_source[tid] = None
        for other in self.external_sources:
            if other.sync_source_uid == removed_uid:
                other.sync_source_uid = None
        if self.external_sources:
            self._active_ext_uid = self.external_sources[min(idx, len(self.external_sources) - 1)].uid
        else:
            self._active_ext_uid = None
            if self.suffix_edit.text().strip() == "_aligned" and not self.external_subtitles:
                self.suffix_edit.setText("_kept")
        self._refresh_external_list()
        self._sync_active_source_ui()
        self._rebuild_track_table()
        self._refresh_buttons()

    def clear_external(self) -> None:
        if self._running():
            return
        self.tokens["external"] += 1
        self.external_sources.clear()
        self.external_subtitles.clear()
        self.movie_sub_sync_source.clear()
        self._active_ext_uid = None
        self._align_queue.clear()
        self._aligning_ext_uid = None
        if self.suffix_edit.text().strip() == "_aligned":
            self.suffix_edit.setText("_kept")
        self._refresh_external_list()
        self._sync_active_source_ui()
        self._rebuild_track_table()
        self._refresh_buttons()

    def take_paths(self, paths, target: str = "auto") -> None:
        if self._running():
            self._append("工作進行中，這次拖放先略過。")
            return
        if target == "external":
            files, ignored = collect_external_paths(paths)
            for ig in ignored:
                self._append(f"略過 {ig}")
            for path in files:
                if path.suffix.lower() in SUBTITLE_EXT:
                    self.add_subtitle_path(path)
                else:
                    self.add_external_path(path)
            if not files and not ignored:
                self._append("沒有收到檔案。")
            return

        if target == "auto" and self.paths.get("movie") is not None:
            files, ignored = collect_external_paths(paths)
            for ig in ignored:
                self._append(f"略過 {ig}")
            for path in files:
                if path.suffix.lower() in SUBTITLE_EXT:
                    self.add_subtitle_path(path)
                else:
                    self.add_external_path(path)
            if not files and not ignored:
                self._append("沒有收到檔案。")
            return

        assignment = assign_dropped_files(paths, target)
        extra_paths: list[Path] = []
        if target == "auto" and assignment.movie is not None and assignment.ignored:
            for cand in list(assignment.ignored):
                if cand.is_file() and cand != assignment.movie and cand != assignment.external:
                    extra_paths.append(cand)
                    assignment.ignored.remove(cand)
        for ignored in assignment.ignored:
            self._append(f"略過 {ignored}")
        if assignment.movie is not None:
            self._set_side("movie", assignment.movie)
        if assignment.external is not None:
            if assignment.external.suffix.lower() in SUBTITLE_EXT:
                self.add_subtitle_path(assignment.external)
            else:
                self.add_external_path(assignment.external)
        for extra in extra_paths:
            if extra.suffix.lower() in SUBTITLE_EXT:
                self.add_subtitle_path(extra)
            else:
                self.add_external_path(extra)
        if assignment.movie is None and assignment.external is None and not extra_paths and not assignment.ignored:
            self._append("沒有收到檔案。")

    def _set_side(self, side: str, path: Path) -> None:
        if side == "external":
            self.add_external_path(path)
            return
        self.paths["movie"] = path
        self.infos["movie"] = None
        self.movie_track_edits.clear()
        self.movie_sub_sync_source.clear()
        # 換目標 MKV 時清空所有來源的舊對齊結果
        for src in self.external_sources:
            src.result = None
            src.auto_result = None
        self.movie_path_label.setText(path.name)
        self.movie_path_label.setToolTip(str(path))
        self.movie_combo.clear()
        self.movie_combo.setEnabled(False)
        self.movie_note.setText("讀取軌道…")
        self._refresh_external_list()
        self._sync_active_source_ui()
        self._rebuild_track_table()
        self.tokens["movie"] += 1
        token = self.tokens["movie"]
        worker = IdentifyWorker("movie", token, self.mkvmerge, path)
        worker.succeeded.connect(self._on_identified)
        worker.failed.connect(self._on_identify_failed)
        self._keep(worker)
        worker.start()
        self._refresh_buttons()

    def apply_media(self, side: str, info: MediaInfo) -> None:
        """測試或已有辨識結果時直接填入，不再呼叫 mkvmerge。"""
        if side == "movie":
            self.paths["movie"] = info.path
            self.infos["movie"] = info
            self._init_side_edits("movie", info)
            self._show_info("movie", info)
            self._rebuild_track_table()
            self._refresh_buttons()
            return
        active = self._active_source()
        if active is None:
            self.add_external_path(info.path, info=info)
        else:
            active.path = info.path
            active.info = info
            active.note = ""
            active.result = None
            active.auto_result = None
            if info.tracks:
                active.track_index = next((i for i, t in enumerate(info.tracks) if t.default), 0)
                sel = active.selected_track()
                active.name_override = sel.name if sel is not None else None
            else:
                active.track_index = 0
                active.name_override = None
            active.lang_override = ""
            if self.suffix_edit.text().strip() == "_kept":
                self.suffix_edit.setText("_aligned")
            self._attach_source_subtitles(active, info)
            self._refresh_external_list()
            self._sync_active_source_ui()
            self._rebuild_track_table()
            self._refresh_buttons()

    def _init_side_edits(self, side: str, info: MediaInfo) -> None:
        if side == "movie":
            self.movie_track_edits = {t.id: t.name for t in info.all_tracks}
            if any(s.in_place for s in self.external_sources):
                # 換了新的 MKV：舊檔的同檔內音軌清單已失效，一併移除（避免拿舊檔對新參考音軌）
                self._clear_in_place_sources()
                self._in_place_checked.clear()
                self._refresh_external_list()
                self._sync_active_source_ui()
            self.movie_sub_sync_source.clear()
            if not self.external_sources and not self.external_subtitles and self.suffix_edit.text().strip() == "_aligned":
                self.suffix_edit.setText("_kept")

    def _on_identified(self, side: str, token: int, info: object) -> None:
        if not isinstance(info, MediaInfo):
            return
        if side == "movie":
            if token != self.tokens.get("movie"):
                return
            self.infos["movie"] = info
            self._init_side_edits("movie", info)
            self._show_info("movie", info)
            self._rebuild_track_table()
            duration = f"{info.duration_s / 60:.1f} 分鐘" if info.duration_s else "長度未知"
            sub_part = f"、{len(info.subtitles)} 條字幕" if info.subtitles else ""
            self._append(f"{info.path.name}：{len(info.tracks)} 條音軌{sub_part}，{duration}")
            self._refresh_buttons()
            return
        if side.startswith("ext:"):
            uid = int(side.split(":", 1)[1])
            src = self._source_by_uid(uid)
            if src is None or token != src.token:
                return
            src.info = info
            src.note = ""
            if info.tracks:
                src.track_index = next((i for i, t in enumerate(info.tracks) if t.default), 0)
                sel = src.selected_track()
                src.name_override = sel.name if sel is not None else None
                self._attach_source_subtitles(src, info)
            elif info.subtitles:
                # 拖入的檔案其實只有字幕軌（例如 .mks 或純字幕 MKV）：轉成外部字幕並移除空的音軌來源
                self.external_sources = [s for s in self.external_sources if s.uid != src.uid]
                if self._active_ext_uid == src.uid:
                    self._active_ext_uid = self.external_sources[0].uid if self.external_sources else None
                for sub in info.subtitles:
                    self.add_external_subtitle(info.path, sub, refresh=False)
                self._append(f"{info.path.name}：偵測到 {len(info.subtitles)} 條字幕，已加入字幕清單。")
            else:
                src.note = "此檔案沒有音軌"
            self._refresh_external_list()
            self._sync_active_source_ui()
            self._rebuild_track_table()
            duration = f"{info.duration_s / 60:.1f} 分鐘" if info.duration_s else "長度未知"
            sub_part = f"、{len(info.subtitles)} 條字幕" if info.subtitles else ""
            if info.tracks:
                self._append(f"{info.path.name}：{len(info.tracks)} 條音軌{sub_part}，{duration}")
            self._refresh_buttons()
            return
        if side.startswith("sub:"):
            req_id = int(side.split(":", 1)[1])
            if token != self._sub_tokens.get(req_id):
                return
            if not info.subtitles:
                self._append(f"{info.path.name}：沒有偵測到字幕軌。")
                return
            for sub in info.subtitles:
                self.add_external_subtitle(info.path, sub, refresh=False)
            self._append(f"已新增外部字幕 {info.path.name}（{len(info.subtitles)} 軌）")
            self._rebuild_track_table()
            self._refresh_buttons()

    def _on_identify_failed(self, side: str, token: int, message: str) -> None:
        if side == "movie":
            if token != self.tokens.get("movie"):
                return
            self.movie_note.setText(message)
            self._append(message)
            self._rebuild_track_table()
            self._refresh_buttons()
            return
        if side.startswith("ext:"):
            uid = int(side.split(":", 1)[1])
            src = self._source_by_uid(uid)
            if src is None or token != src.token:
                return
            src.note = message
            self._refresh_external_list()
            self._sync_active_source_ui()
            self._append(message)
            self._rebuild_track_table()
            self._refresh_buttons()
            return
        if side.startswith("sub:"):
            self._append(f"讀取字幕失敗：{message}")

    def _show_info(self, side: str, info: MediaInfo) -> None:
        if side != "movie":
            self._sync_active_source_ui()
            return
        self.movie_path_label.setText(info.path.name)
        self.movie_path_label.setToolTip(str(info.path))
        self._filling_tracks = True
        self.movie_combo.blockSignals(True)
        try:
            self.movie_combo.clear()
            for index, track in enumerate(info.tracks):
                self.movie_combo.addItem(track.label(), index)
            if info.tracks:
                default = next((i for i, track in enumerate(info.tracks) if track.default), 0)
                self.movie_combo.setCurrentIndex(default)
        finally:
            self.movie_combo.blockSignals(False)
            self._filling_tracks = False
        self.movie_combo.setEnabled(bool(info.tracks))
        self.movie_note.setText("" if info.tracks else "此檔案沒有音軌")

    def _on_track_changed(self, side: str = "") -> None:
        if self._filling_tracks:
            return
        if side == "external":
            src = self._active_source()
            if src is not None and src.in_place:
                return
            if src is not None:
                old_track = src.selected_track()
                data = self.external_combo.currentData()
                if data is not None:
                    src.track_index = int(data)
                ext_sel = src.selected_track()
                # 若此來源為同檔內軌且原軌原本自動綁定到此來源，換軌時同步移轉綁定
                if (
                    self._is_same_as_movie(src.path)
                    and not src.keep
                    and old_track is not None
                    and ext_sel is not None
                    and old_track.track_id != ext_sel.track_id
                    and self.movie_track_sync_source.get(old_track.track_id) == src.uid
                ):
                    self.movie_track_sync_source[old_track.track_id] = None
                    self.movie_track_sync_source[ext_sel.track_id] = src.uid
                src.name_override = ext_sel.name if ext_sel is not None else None
                src.result = None
                src.auto_result = None
                self._refresh_external_list()
                self._sync_active_source_ui()
                self.status_label.setText("音軌改了，請重新對齊。")
        elif side == "movie":
            any_had = any(s.result is not None for s in self.external_sources)
            had_in_place = any(s.in_place for s in self.external_sources)
            for s in self.external_sources:
                s.result = None
                s.auto_result = None
            if had_in_place:
                self._populate_in_place_sources()
            self._refresh_external_list()
            self._sync_active_source_ui()
            if any_had:
                self.status_label.setText("參考音軌改了，舊的對齊結果已清除，請重新對齊。")
        self._rebuild_track_table()
        self._refresh_buttons()

    def _selected(self, side: str) -> AudioTrack | None:
        if side == "external":
            src = self._active_source()
            return src.selected_track() if src is not None else None
        info = self.infos.get("movie")
        if info is None or self.movie_combo.currentIndex() < 0:
            return None
        index = self.movie_combo.currentData()
        if index is None or index >= len(info.tracks):
            return None
        return info.tracks[int(index)]

    # --- 軌道挑選與名稱編輯表格 ---

    def _source_short_tag(self, src: ExternalSource) -> str:
        if src.result is not None and src.result.accepted:
            if src.result.piecewise and len(src.result.segments) >= 2 and not src.result.manual_adjusted:
                return f"分段 {len(src.result.segments)} 段"
            return f"{src.result.delay_ms:+d}ms, {src.result.ratio_num}/{src.result.ratio_den}"
        if src.result is not None:
            return "未通過"
        return "待對齊"

    def _source_display_title(self, src: ExternalSource) -> str:
        if src.in_place:
            tr = src.selected_track()
            return f"同檔 #{tr.track_id}" if tr is not None else src.path.name
        return src.path.name

    def _build_sub_sync_combo(self, current_source_uid: int | None, on_change) -> QComboBox:
        combo = QComboBox()
        combo.addItem("維持原時間", None)
        selected_idx = 0
        for idx, src in enumerate(self.external_sources, start=1):
            if src.selected_track() is None:
                continue
            tag = self._source_short_tag(src)
            combo.addItem(f"來源 #{idx} {self._source_display_title(src)} · {tag}", src.uid)
            if src.uid == current_source_uid:
                selected_idx = combo.count() - 1
        combo.setCurrentIndex(selected_idx)
        combo.setToolTip("選擇要套用哪一組對齊數據（offset 與速度比）")
        combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        combo.setMinimumContentsLength(14)
        combo.view().setMinimumWidth(340)
        combo.currentIndexChanged.connect(lambda _i, c=combo: on_change(c.currentData()))
        return combo

    def _build_ext_audio_sync_combo(self, src: ExternalSource, on_change) -> QComboBox:
        combo = QComboBox()
        self_num = self._source_number(src.uid)
        self_tag = self._source_short_tag(src)
        combo.addItem(f"來源 #{self_num} 自身 · {self_tag}", None)
        combo.addItem("維持原時間", -1)
        selected_idx = 1 if src.sync_source_uid == -1 else 0
        for idx, other in enumerate(self.external_sources, start=1):
            if other.uid == src.uid or other.selected_track() is None:
                continue
            tag = self._source_short_tag(other)
            combo.addItem(f"來源 #{idx} {self._source_display_title(other)} · {tag}", other.uid)
            if other.uid == src.sync_source_uid:
                selected_idx = combo.count() - 1
        combo.setCurrentIndex(selected_idx)
        combo.setToolTip("預設使用此來源本身的對齊結果，也可改為套用其他來源的對齊數據（offset 與速度比）")
        combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        combo.setMinimumContentsLength(14)
        combo.view().setMinimumWidth(340)
        combo.currentIndexChanged.connect(lambda _i, c=combo: on_change(c.currentData()))
        return combo

    def _on_movie_track_sync_changed(self, track_id: int, source_uid: int | None) -> None:
        self.movie_track_sync_source[track_id] = source_uid
        self._refresh_track_summary()
        self._refresh_buttons()

    def _on_ext_audio_sync_changed(self, ext_uid: int, sync_source_uid: int | None) -> None:
        src = self._source_by_uid(ext_uid)
        if src is not None:
            src.sync_source_uid = sync_source_uid
        self._refresh_track_summary()
        self._refresh_buttons()

    def _on_movie_sub_sync_changed(self, track_id: int, source_uid: int | None) -> None:
        self._on_movie_track_sync_changed(track_id, source_uid)

    def _on_ext_sub_sync_changed(self, sub_uid: int, source_uid: int | None) -> None:
        for esub in self.external_subtitles:
            if esub.uid == sub_uid:
                esub.source_uid = source_uid
                break
        self._refresh_track_summary()
        self._refresh_buttons()

    def _on_ext_sub_name_edited(self, sub_uid: int, original: str, text: str, widget: QLineEdit) -> None:
        for esub in self.external_subtitles:
            if esub.uid == sub_uid:
                esub.name_override = text
                break
        self._update_edit_tooltip(widget, original, text)
        self._refresh_track_summary()
        self._refresh_buttons()

    def _rebuild_track_table(self) -> None:
        movie_info = self.infos.get("movie")
        ready_sources = [s for s in self.external_sources if s.selected_track() is not None]
        # 同檔原地重對齊（in_place=True）不於下方軌道表新增重複音軌，參數直接帶在原 MKV 音軌後方
        extra_audio_sources = [s for s in ready_sources if not s.in_place]
        ext_subs = list(self.external_subtitles)
        self._filling_table = True
        self._table_external_edit = None
        self._table_external_row = -1
        self._table_ext_edits.clear()
        self._table_ext_rows.clear()
        self.track_table.blockSignals(True)
        try:
            self.track_table.setRowCount(0)
            if movie_info is None and not extra_audio_sources and not ext_subs:
                self._refresh_track_summary()
                return

            movie_tracks = movie_info.all_tracks if movie_info is not None else []
            # 把「★ 新增外部音軌」排在原 MKV 的影片／音軌後面、所有字幕軌前面；外部字幕排在所有原字幕之後
            entries: list[tuple[str, object]] = []
            ext_placed = False
            for track in movie_tracks:
                if not ext_placed and extra_audio_sources and track.type not in {"video", "audio"}:
                    for src in extra_audio_sources:
                        entries.append(("external", src))
                    ext_placed = True
                entries.append(("movie", track))
            if not ext_placed and extra_audio_sources:
                for src in extra_audio_sources:
                    entries.append(("external", src))
            for esub in ext_subs:
                entries.append(("ext_sub", esub))

            self.track_table.setRowCount(len(entries))

            for row, (origin, obj) in enumerate(entries):
                if origin == "movie":
                    assert isinstance(obj, TrackInfo)
                    track = obj
                    check = QTableWidgetItem()
                    check.setFlags(
                        Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsSelectable
                    )
                    check.setCheckState(Qt.CheckState.Checked if track.keep else Qt.CheckState.Unchecked)
                    check.setData(Qt.ItemDataRole.UserRole, ("movie", track.id))
                    self.track_table.setItem(row, 0, check)

                    lang_item = QTableWidgetItem(language_display(track.key))
                    lang_item.setToolTip(
                        f"language={track.language or '-'}  language_ietf={track.language_ietf or '-'}"
                    )
                    cells = [
                        (1, QTableWidgetItem(type_label(track.type))),
                        (2, QTableWidgetItem(f"#{track.id}")),
                        (3, lang_item),
                        (5, QTableWidgetItem(track_detail(track) or "—")),
                    ]
                    if track.type in {"audio", "subtitles"} and ready_sources:
                        sync_combo = self._build_sub_sync_combo(
                            self.movie_track_sync_source.get(track.id),
                            lambda suid, tid=track.id: self._on_movie_track_sync_changed(tid, suid),
                        )
                        self.track_table.setCellWidget(row, 6, sync_combo)
                    else:
                        cells.append((6, QTableWidgetItem(track_marks(track) or "—")))
                    for col, item in cells:
                        item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                        self.track_table.setItem(row, col, item)

                    current_name = self.movie_track_edits.get(track.id, track.name)
                    edit = QLineEdit(current_name)
                    edit.setPlaceholderText("留空表示無名稱")
                    self._update_edit_tooltip(edit, track.name, current_name)
                    edit.textChanged.connect(
                        lambda text, tid=track.id, orig=track.name, widget=edit: self._on_movie_name_edited(
                            tid, orig, text, widget
                        )
                    )
                    self.track_table.setCellWidget(row, 4, edit)
                elif origin == "external":
                    assert isinstance(obj, ExternalSource)
                    src = obj
                    ext_track = src.selected_track()
                    assert ext_track is not None
                    self._table_ext_rows[src.uid] = row
                    if src.uid == self._active_ext_uid:
                        self._table_external_row = row
                    echeck = QTableWidgetItem()
                    echeck.setFlags(
                        Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsSelectable
                    )
                    echeck.setCheckState(Qt.CheckState.Checked if src.keep else Qt.CheckState.Unchecked)
                    echeck.setData(Qt.ItemDataRole.UserRole, ("external", src.uid))
                    self.track_table.setItem(row, 0, echeck)

                    eff_lang = src.lang_override or ext_track.language
                    ext_key = language_key(eff_lang, eff_lang if "-" in eff_lang else "")
                    ext_detail_parts = [
                        p
                        for p in (
                            ext_track.codec,
                            channel_label(ext_track.channels) if ext_track.channels else "",
                        )
                        if p
                    ]
                    if ext_track.sample_rate:
                        hz = float(ext_track.sample_rate)
                        ext_detail_parts.append(f"{hz / 1000:g} kHz" if hz >= 1000 else f"{hz:g} Hz")
                    if src.result is not None and src.result.accepted:
                        prefix = "手動微調" if src.result.manual_adjusted else "已對齊"
                        if src.result.piecewise and len(src.result.segments) >= 2 and not src.result.manual_adjusted:
                            ext_mark = f"{prefix} 分段 {len(src.result.segments)} 段"
                        else:
                            ext_mark = f"{prefix} --sync {src.result.sync}"
                    elif src.result is not None:
                        ext_mark = "對齊未通過"
                    else:
                        ext_mark = "待對齊"

                    same_mkv = self._is_same_as_movie(src.path)
                    src_num = self._source_number(src.uid)
                    type_text = f"★ 新增外部音軌（同檔 #{src_num}）" if same_mkv else (
                        f"★ 新增外部音軌 #{src_num}" if len(ready_sources) > 1 else "★ 新增外部音軌"
                    )
                    type_item = QTableWidgetItem(type_text)
                    type_item.setForeground(QColor("#0A84FF"))
                    id_text = f"外部 #{ext_track.track_id}" if len(ready_sources) == 1 else f"#{ext_track.track_id} · {src.path.name}"
                    id_item = QTableWidgetItem(id_text)
                    id_item.setToolTip(str(src.path))
                    ecells = [
                        (1, type_item),
                        (2, id_item),
                        (3, QTableWidgetItem(language_display(ext_key))),
                        (5, QTableWidgetItem(" · ".join(ext_detail_parts) or "—")),
                    ]
                    for col, item in ecells:
                        item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                        self.track_table.setItem(row, col, item)
                    ext_sync_combo = self._build_ext_audio_sync_combo(
                        src,
                        lambda suid, uid=src.uid: self._on_ext_audio_sync_changed(uid, suid),
                    )
                    self.track_table.setCellWidget(row, 6, ext_sync_combo)

                    ext_name = src.effective_name()
                    eedit = QLineEdit(ext_name)
                    eedit.setPlaceholderText("輸入合併後的新音軌名稱（如：國語配音）")
                    self._update_edit_tooltip(eedit, ext_track.name, ext_name)
                    eedit.textChanged.connect(
                        lambda text, suid=src.uid, orig=ext_track.name, widget=eedit: self._on_external_name_edited(
                            suid, orig, text, widget
                        )
                    )
                    self._table_ext_edits[src.uid] = eedit
                    if src.uid == self._active_ext_uid:
                        self._table_external_edit = eedit
                    self.track_table.setCellWidget(row, 4, eedit)
                else:
                    assert isinstance(obj, ExternalSubtitle)
                    esub = obj
                    scheck = QTableWidgetItem()
                    scheck.setFlags(
                        Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsSelectable
                    )
                    scheck.setCheckState(Qt.CheckState.Checked if esub.keep else Qt.CheckState.Unchecked)
                    scheck.setData(Qt.ItemDataRole.UserRole, ("ext_sub", esub.uid))
                    self.track_table.setItem(row, 0, scheck)

                    eff_lang = esub.lang_override or esub.track.language
                    sub_key = language_key(eff_lang, eff_lang if "-" in eff_lang else "")
                    stype_item = QTableWidgetItem("★ 新增外部字幕")
                    stype_item.setForeground(QColor("#34C759"))
                    sid_item = QTableWidgetItem(f"#{esub.track.track_id} · {esub.path.name}")
                    sid_item.setToolTip(str(esub.path))
                    scells = [
                        (1, stype_item),
                        (2, sid_item),
                        (3, QTableWidgetItem(language_display(sub_key))),
                        (5, QTableWidgetItem(esub.track.codec or "—")),
                    ]
                    for col, item in scells:
                        item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                        self.track_table.setItem(row, col, item)

                    sedit = QLineEdit(esub.effective_name())
                    sedit.setPlaceholderText("輸入合併後的字幕名稱（如：繁體中文）")
                    self._update_edit_tooltip(sedit, esub.track.name, esub.effective_name())
                    sedit.textChanged.connect(
                        lambda text, uid=esub.uid, orig=esub.track.name, widget=sedit: self._on_ext_sub_name_edited(
                            uid, orig, text, widget
                        )
                    )
                    self.track_table.setCellWidget(row, 4, sedit)
                    sync_combo = self._build_sub_sync_combo(
                        esub.source_uid,
                        lambda suid, uid=esub.uid: self._on_ext_sub_sync_changed(uid, suid),
                    )
                    self.track_table.setCellWidget(row, 6, sync_combo)
        finally:
            self.track_table.blockSignals(False)
            self._filling_table = False
        self._refresh_track_summary()

    @staticmethod
    def _update_edit_tooltip(edit: QLineEdit, original: str, current: str) -> None:
        if current.strip() != (original or "").strip():
            edit.setToolTip(f"原名稱：{original or '（無名稱）'}")
        else:
            edit.setToolTip("")

    def _on_movie_name_edited(self, track_id: int, original: str, text: str, widget: QLineEdit) -> None:
        self.movie_track_edits[track_id] = text
        self._update_edit_tooltip(widget, original, text)
        self._refresh_track_summary()
        self._refresh_buttons()

    def _on_external_name_edited(self, source_uid: int, original: str, text: str, widget: QLineEdit) -> None:
        src = self._source_by_uid(source_uid)
        if src is not None:
            src.name_override = text
        self._update_edit_tooltip(widget, original, text)
        if source_uid == self._active_ext_uid:
            self.external_name_override = text
            if self.external_name_edit.text() != text:
                self.external_name_edit.blockSignals(True)
                self.external_name_edit.setText(text)
                self.external_name_edit.blockSignals(False)
        self._refresh_track_summary()
        self._refresh_buttons()

    def _on_card_external_name_edited(self, text: str) -> None:
        src = self._active_source()
        if src is not None:
            src.name_override = text
        self.external_name_override = text
        ext = src.selected_track() if src is not None else None
        orig = ext.name if ext is not None else ""
        if self._table_external_edit is not None and self._table_external_edit.text() != text:
            self._table_external_edit.blockSignals(True)
            self._table_external_edit.setText(text)
            self._table_external_edit.blockSignals(False)
            self._update_edit_tooltip(self._table_external_edit, orig, text)
        self._refresh_track_summary()
        self._refresh_buttons()

    def _on_card_external_lang_changed(self) -> None:
        lang = str(self.external_lang_combo.currentData() or "")
        src = self._active_source()
        if src is not None:
            src.lang_override = lang
        self.external_lang_override = lang
        if self._table_external_row >= 0:
            ext = src.selected_track() if src is not None else None
            eff_lang = lang or (ext.language if ext is not None else "")
            ext_key = language_key(eff_lang, eff_lang if "-" in eff_lang else "")
            lang_cell = self.track_table.item(self._table_external_row, 3)
            if lang_cell is not None:
                lang_cell.setText(language_display(ext_key))
        self._refresh_track_summary()
        self._refresh_buttons()

    def _on_table_check_changed(self, item: QTableWidgetItem) -> None:
        if self._filling_table or item.column() != 0:
            return
        tag = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(tag, tuple) or len(tag) != 2:
            return
        origin, ident = tag
        checked = item.checkState() == Qt.CheckState.Checked
        movie_info = self.infos.get("movie")
        if origin == "movie" and movie_info is not None:
            for track in movie_info.all_tracks:
                if track.id == ident:
                    track.keep = checked
                    break
        elif origin == "external":
            src = self._source_by_uid(int(ident))
            if src is not None:
                src.keep = checked
                if src.uid == self._active_ext_uid:
                    self.external_keep = checked
                self._refresh_external_list()
        elif origin == "ext_sub":
            for esub in self.external_subtitles:
                if esub.uid == int(ident):
                    esub.keep = checked
                    break
        self._refresh_track_summary()
        self._refresh_buttons()

    def _changed_movie_track_names(self) -> dict[int, str]:
        movie_info = self.infos.get("movie")
        if movie_info is None:
            return {}
        changed: dict[int, str] = {}
        for track in movie_info.all_tracks:
            if not track.keep:
                continue
            new_name = self.movie_track_edits.get(track.id, track.name).strip()
            if new_name != (track.name or "").strip():
                changed[track.id] = new_name
        return changed

    def _changed_external_track_name(self) -> str | None:
        src = self._active_source()
        if src is None:
            return None
        return src.changed_name()

    def _refresh_track_summary(self) -> None:
        movie_info = self.infos.get("movie")
        if movie_info is None:
            self.track_summary_label.setText("尚未載入 MKV。")
            return
        all_t = movie_info.all_tracks
        v_total = sum(1 for t in all_t if t.type == "video")
        v_kept = sum(1 for t in all_t if t.type == "video" and t.keep)
        a_total = sum(1 for t in all_t if t.type == "audio")
        a_kept = sum(1 for t in all_t if t.type == "audio" and t.keep)
        s_total = sum(1 for t in all_t if t.type == "subtitles")
        s_kept = sum(1 for t in all_t if t.type == "subtitles" and t.keep)
        ext_kept = self._kept_external_sources()
        ext_sub_kept = [s for s in self.external_subtitles if s.keep]
        bits = []
        if v_total:
            bits.append(f"影片 {v_kept}/{v_total}")
        bits.append(f"原音軌 {a_kept}/{a_total}")
        if ext_kept:
            bits.append(f"+ 外部音軌 {len(ext_kept)}")
        if s_total:
            bits.append(f"字幕 {s_kept}/{s_total}")
        if ext_sub_kept:
            bits.append(f"+ 外部字幕 {len(ext_sub_kept)}")
        renamed_count = (
            len(self._changed_movie_track_names())
            + sum(1 for s in ext_kept if s.changed_name() is not None)
            + sum(1 for s in ext_sub_kept if s.changed_name() is not None)
        )
        if renamed_count:
            bits.append(f"已改名 {renamed_count} 軌")
        try:
            suffix = validate_suffix(self.suffix_edit.text())
            out_name = build_output_path(movie_info.path, suffix).name
            bits.append(f"輸出：{out_name}")
        except AlignError:
            pass
        self.track_summary_label.setText(" · ".join(bits))

    def apply_track_preset(self, preset: str) -> None:
        movie_info = self.infos.get("movie")
        if movie_info is None or self._running():
            return
        apply_preset_rule(
            movie_info.all_tracks,
            preset,
            keep_forced_subs=self.keep_forced_check.isChecked(),
        )
        self._rebuild_track_table()
        self._refresh_buttons()

    def open_language_filter(self) -> None:
        movie_info = self.infos.get("movie")
        if movie_info is None or self._running():
            return
        dialog = LanguageRuleDialog(
            movie_info.all_tracks,
            keep_forced=self.keep_forced_check.isChecked(),
            parent=self,
        )
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._rebuild_track_table()
            self._refresh_buttons()

    def drop_commentary_tracks(self) -> None:
        movie_info = self.infos.get("movie")
        if movie_info is None or self._running():
            return
        for track in movie_info.all_tracks:
            if track.type == "audio" and is_commentary(track):
                track.keep = False
        self._rebuild_track_table()
        self._refresh_buttons()

    def keep_all_tracks(self) -> None:
        movie_info = self.infos.get("movie")
        if movie_info is None or self._running():
            return
        for track in movie_info.all_tracks:
            track.keep = True
        for src in self.external_sources:
            if not src.in_place:
                src.keep = True
        for esub in self.external_subtitles:
            esub.keep = True
        self._sync_legacy_external_attrs()
        self._refresh_external_list()
        self._rebuild_track_table()
        self._refresh_buttons()

    def reset_track_names(self) -> None:
        movie_info = self.infos.get("movie")
        if movie_info is not None:
            self.movie_track_edits = {t.id: t.name for t in movie_info.all_tracks}
        for src in self.external_sources:
            ext = src.selected_track()
            src.name_override = ext.name if ext is not None else None
            src.lang_override = ""
        for esub in self.external_subtitles:
            esub.name_override = esub.track.name
            esub.lang_override = ""
        self._sync_active_source_ui()
        self._rebuild_track_table()
        self._refresh_buttons()

    def _on_suffix_changed(self) -> None:
        try:
            validate_suffix(self.suffix_edit.text())
            self.suffix_edit.setProperty("invalid", "false")
            self.suffix_error.setText("")
        except AlignError as exc:
            self.suffix_edit.setProperty("invalid", "true")
            self.suffix_error.setText(str(exc))
        self.suffix_edit.style().unpolish(self.suffix_edit)
        self.suffix_edit.style().polish(self.suffix_edit)
        self._refresh_track_summary()
        self._refresh_buttons()

    # --- 外部音軌對齊 ---

    def _alignable_sources(self) -> list[ExternalSource]:
        """右側會被對齊的來源：外部來源全部，同檔內音軌只取有勾選的。"""
        return [
            s
            for s in self.external_sources
            if s.selected_track() is not None and (not s.in_place or s.realign_selected)
        ]

    def _start_queue(self, ready: list[ExternalSource]) -> None:
        self._align_queue = [s.uid for s in ready[1:]]
        first = ready[0]
        self._active_ext_uid = first.uid
        self._refresh_external_list()
        self._sync_active_source_ui()
        self._start_align_source(first)

    def start_align_all(self) -> None:
        """依序把右側全部外部來源，與同檔內勾選的音軌，對齊到左側參考音軌。"""
        if self._running():
            return
        ready = self._alignable_sources()
        if not ready:
            if any(s.in_place for s in self.external_sources):
                self.status_label.setText("請先勾選要重新對齊的同檔內音軌。")
                self._append("請先在右側清單勾選要重新對齊的同檔內音軌。")
            else:
                self._append("請先放入 MKV 和外部音軌。")
            return
        in_place_count = sum(1 for s in ready if s.in_place)
        self._in_place_run = in_place_count > 0
        ref = self._selected("movie")
        if self._in_place_run and ref is not None:
            self._append(f"同檔內音軌對齊：以 {ref.label()} 為參考，重新對齊 {in_place_count} 條音軌。")
        self._start_queue(ready)

    def _report_in_place_summary(self) -> None:
        """同檔內音軌全部對完後，彙整每條音軌的新對齊數據。"""
        if not self._in_place_run:
            return
        self._in_place_run = False
        lines: list[str] = []
        ok = bad = 0
        for src in self.external_sources:
            if not (src.in_place and src.realign_selected):
                continue
            track = src.selected_track()
            res = src.result
            if track is None or res is None:
                continue
            if res.accepted:
                ok += 1
                ratio = "" if res.ratio_num == res.ratio_den else f"，速度比 {res.ratio_num}/{res.ratio_den}"
                warn = "（⚠ 部分區段有剪輯差異，請抽查）" if res.cut_mismatch else ""
                lines.append(f"  #{track.track_id}：延遲 {res.delay_ms:+d} ms{ratio}{warn}")
            else:
                bad += 1
                lines.append(f"  #{track.track_id}：沒有穩定重合，未套用")
        if not lines:
            return
        self._append("同檔內音軌對齊結果（已覆蓋各音軌的對齊數據）：\n" + "\n".join(lines))
        msg = f"同檔內音軌對齊完成：{ok} 條成功"
        if bad:
            msg += f"、{bad} 條未通過（請取消勾選，或在上方手動微調後套用）"
        self.status_label.setText(msg + "。")

    def _start_align_source(self, src: ExternalSource) -> None:
        movie = self.paths.get("movie")
        movie_track = self._selected("movie")
        movie_info = self.infos.get("movie")
        external = src.path
        external_track = src.selected_track()
        external_info = src.info
        if movie is None or external_track is None or movie_track is None:
            self._append("請先放入 MKV 和外部音軌。")
            self._align_queue.clear()
            return
        if not probe_tool(self.ffmpeg):
            QMessageBox.warning(
                self,
                "找不到 ffmpeg",
                f"找不到可用的 ffmpeg：{self.ffmpeg}\n請點右上角「設定（執行檔路徑）」指定 ffmpeg.exe。",
            )
            self._align_queue.clear()
            return
        start_mkv, start_ext, length = self.sample_span()
        hard = self.hard_align_check.isChecked()
        if not hard and length < 8:
            self.status_label.setText("比對區間至少要 8 秒。")
            self._append("比對區間至少要 8 秒。請填分鐘和秒，或按 1／5／10／30／60 分。")
            self._align_queue.clear()
            return
        short = self._sample_too_short(start_mkv, start_ext, movie_info, external_info)
        if short:
            self.status_label.setText(short)
            self._append(short)
            self._align_queue.clear()
            return
        src.result = None
        src.auto_result = None
        self._aligning_ext_uid = src.uid
        self._active_ext_uid = src.uid
        self._refresh_external_list()
        self._sync_active_source_ui()
        self._append(f"=== 對齊來源：{external.name} ({external_track.label()}) ===")
        self._append("依低頻、高頻音效、瞬態和立體聲側邊對齊。口白頻段只作參考。")
        if hard:
            self._append("艱困比對：從起點比到音軌結尾。解碼整段會比較久，也比較吃記憶體。")
        else:
            self._append(f"比對範圍：{sample_range_label(length, start_mkv, start_ext)}。")
        self._append(f"MKV 音軌 {movie_track.label()}")
        self._append(f"外部音軌 {external_track.label()}")
        worker = AlignWorker(
            movie=movie,
            movie_track=movie_track,
            external=external,
            external_track=external_track,
            ffmpeg=self.ffmpeg,
            movie_duration=None if movie_info is None else movie_info.duration_s,
            external_duration=None if external_info is None else external_info.duration_s,
            start_mkv=start_mkv,
            start_ext=start_ext,
            windows=None if hard else [length],
            full_span=hard,
        )
        worker.status.connect(self._on_status)
        worker.succeeded.connect(self._on_aligned)
        worker.failed.connect(self._on_align_failed)
        self.align_worker = worker
        self._keep(worker)
        self._refresh_buttons()
        worker.start()

    def stop_work(self) -> None:
        self._align_queue.clear()
        if self.align_worker is not None and self.align_worker.isRunning():
            self.align_worker.cancel()
            self.status_label.setText("正在停止…")
        if self.mux_worker is not None and self.mux_worker.isRunning():
            self.mux_worker.cancel()
            self.status_label.setText("正在停止…")
        if self.export_worker is not None and self.export_worker.isRunning():
            self.export_worker.cancel()
            self.status_label.setText("正在停止…")
        if self.analysis_worker is not None and self.analysis_worker.isRunning():
            self.analysis_worker.cancel()
            self.status_label.setText("正在停止…")

    def _on_status(self, percent: int, message: str, log_it: bool) -> None:
        self.progress.setValue(percent)
        self.status_label.setText(message)
        if log_it:
            self._append(message)

    def _advance_align_queue(self) -> None:
        while self._align_queue:
            next_uid = self._align_queue.pop(0)
            nxt = self._source_by_uid(next_uid)
            if nxt is not None and nxt.selected_track() is not None:
                self._start_align_source(nxt)
                return

    def _on_aligned(self, result: object) -> None:
        target_uid = self._aligning_ext_uid
        self._aligning_ext_uid = None
        if isinstance(result, AlignResult):
            src = self._source_by_uid(target_uid)
            if src is not None:
                src.auto_result = result
                src.result = result
                if src.in_place:
                    # 重新對齊＝覆蓋：原音軌改用這次的新數據，並放棄先前手動指定的其他來源數據
                    src.sync_source_uid = None
                    in_track = src.selected_track()
                    if in_track is not None and src.realign_selected:
                        self.movie_track_sync_source[in_track.track_id] = src.uid
                if self._active_ext_uid == src.uid:
                    self.show_result(result)
                else:
                    self._refresh_external_list()
                    self._rebuild_track_table()
            else:
                self.show_result(result)
            for note in result.notes:
                self._append(note)
            if result.checkpoints:
                self._append(checkpoint_summary_text(result))
            if result.piecewise and len(result.segments) >= 2:
                self._append("另存會按上面各段寫入時間戳。")
            else:
                self._append(formula_text(result.offset, result.ratio))
                self._append(f"--sync {result.sync}")
        self.progress.setValue(100 if isinstance(result, AlignResult) and result.accepted else self.progress.value())
        if self._align_queue:
            self._advance_align_queue()
        else:
            self._refresh_buttons()
            self._report_in_place_summary()

    def _on_align_failed(self, message: str) -> None:
        self._aligning_ext_uid = None
        self._in_place_run = False
        self._align_queue.clear()
        self.status_label.setText(message)
        self._append(message)
        self._refresh_buttons()

    def _sync_manual_spins(self, result: AlignResult) -> None:
        self._syncing_manual = True
        try:
            self.manual_delay_spin.blockSignals(True)
            self.manual_ratio_spin.blockSignals(True)
            self.manual_delay_spin.setValue(int(result.delay_ms))
            self.manual_ratio_spin.setValue(float(result.ratio))
        finally:
            self.manual_delay_spin.blockSignals(False)
            self.manual_ratio_spin.blockSignals(False)
            self._syncing_manual = False

    def show_result(self, result: AlignResult) -> None:
        src = self._active_source()
        if src is not None:
            src.auto_result = result
            src.result = result
        self._auto_result = result
        self._sync_manual_spins(result)
        self._refresh_external_list()
        self._render_result(result, scroll_to_ext=True)

    def _render_result(
        self,
        result: AlignResult,
        *,
        scroll_to_ext: bool = False,
        rebuild_table: bool = True,
    ) -> None:
        self.result = result
        src = self._active_source()
        if src is not None:
            src.result = result
        tag = " [手動微調]" if result.manual_adjusted else ""
        self.offset_value.setText(offset_text(result.offset) + tag)
        self.ratio_value.setText(ratio_text(result.ratio, result.ratio_num, result.ratio_den) + tag)
        self.window_value.setText(
            "手動設定"
            if (result.manual_adjusted and result.window_seconds <= 0)
            else sample_range_label(
                result.window_seconds,
                result.sample_start_mkv,
                result.sample_start_ext,
                full_span=result.full_span,
            )
        )
        self.score_value.setText(
            "手動設定" if (result.manual_adjusted and result.window_seconds <= 0) else f"{result.score:.2f}，突出度 {result.prominence:.2f}"
        )
        if result.piecewise and len(result.segments) >= 2:
            self.formula_value.setText(segment_summary_text(result))
        else:
            self.formula_value.setText(formula_text(result.offset, result.ratio))
        self.band_value.setText(
            "—" if (result.manual_adjusted and not result.band_scores) else band_score_text(result.band_scores, result.speech_score)
        )
        self.checkpoint_value.setText(
            "—" if (result.manual_adjusted and not result.checkpoints and result.window_seconds <= 0) else checkpoint_summary_text(result)
        )
        if result.piecewise and len(result.segments) >= 2 and not result.manual_adjusted:
            self.sync_edit.setText(segment_summary_text(result))
        else:
            self.sync_edit.setText(f"--sync {result.sync}")
        if result.accepted:
            notes: list[str] = []
            if result.piecewise and len(result.segments) >= 2 and not result.manual_adjusted:
                notes.append(
                    f"已鎖定三個音效點往後比對，偏差超過 40ms 的地方分成 {len(result.segments)} 段，每段的偏移和速度比寫在下方。"
                )
            if result.cut_mismatch:
                notes.append("有錨點落差很大，兩邊可能是不同剪輯版本（增減片段）。")
            self.warning_label.setText("".join(notes))
            if result.ratio_locked and result.checked_manual:
                self.status_label.setText(
                    "速度比已固定為 1，並依前、中、尾把延遲收到最大時間差最小。前中後的時間差寫在音效錨點。"
                )
            elif result.checked_manual:
                self.status_label.setText("已用目前的手動值比對前、中、尾。這組數字沒有被改掉。")
            elif result.ratio_locked:
                self.status_label.setText("速度比已固定為 1，並依取樣範圍重算延遲。")
            elif result.manual_adjusted:
                self.status_label.setText("已套用手動微調參數。可在下方確認軌道與名稱後另存。")
            elif result.piecewise and len(result.segments) >= 2:
                self.status_label.setText(
                    "對齊完成。音效點偏差超過 40ms 的地方已分成多段。可直接另存；若改上面的延遲或速度比，會改回整軌同一組。"
                )
            else:
                self.status_label.setText("對齊完成。可在上方微調參數，或於下方挑選軌道與改名後另存。")
        else:
            reason = result.reason or "沒有穩定重合"
            self.warning_label.setText(
                f"沒有把握（{reason}）。這組數字只是目前最好的候選；若確認要用可按「套用手動值」或直接微調。"
            )
            self.status_label.setText("沒有穩定重合。")
        self._refresh_external_list()
        if rebuild_table:
            self._rebuild_track_table()
        if scroll_to_ext and result.accepted and self._table_external_row >= 0:
            ext_item = self.track_table.item(self._table_external_row, 1)
            if ext_item is not None:
                self.track_table.scrollToItem(ext_item)
        self._refresh_buttons()

    def nudge_manual_delay(self, delta_ms: int) -> None:
        self.manual_delay_spin.setValue(self.manual_delay_spin.value() + int(delta_ms))

    def _on_manual_preset_picked(self, index: int) -> None:
        if index <= 0:
            return
        val = self.manual_ratio_preset.itemData(index)
        self.manual_ratio_preset.blockSignals(True)
        self.manual_ratio_preset.setCurrentIndex(0)
        self.manual_ratio_preset.blockSignals(False)
        if isinstance(val, (int, float)):
            self.manual_ratio_spin.setValue(float(val))
            self.apply_current_manual_values()

    def _on_manual_spin_changed(self) -> None:
        if self._syncing_manual:
            return
        self.apply_current_manual_values()

    def _manual_base(self) -> AlignResult | None:
        src = self._active_source()
        if src is not None:
            return src.result if src.result is not None else src.auto_result
        return self.result if self.result is not None else self._auto_result

    def apply_current_manual_values(self) -> None:
        if self._running():
            return
        src = self._active_source()
        ext_track = src.selected_track() if src is not None else None
        track_id = ext_track.track_id if ext_track is not None else 0
        offset = self.manual_delay_spin.value() / 1000.0
        ratio = float(self.manual_ratio_spin.value())
        base = self._manual_base()
        try:
            tuned = apply_manual_tuning(base, offset, ratio, track_id, is_manual=True)
        except AlignError as exc:
            self.warning_label.setText(str(exc))
            return
        changed = (
            base is None
            or abs(base.offset - offset) > 5e-4
            or abs(base.ratio - ratio) > 5e-7
        )
        if src is not None:
            src.result = tuned
        self._render_result(tuned)
        if tuned.accepted and tuned.checked_manual and changed:
            self.status_label.setText("已套用手動微調參數。前中後的時間差已按新的數字重算。")

    def reset_manual_tuning(self) -> None:
        src = self._active_source()
        base_auto = src.auto_result if src is not None else self._auto_result
        if base_auto is None or self._running():
            return
        self.show_result(base_auto)

    def _analysis_tracks(self) -> tuple[Path, AudioTrack, ExternalSource, Path, AudioTrack] | None:
        movie = self.paths.get("movie")
        movie_track = self._selected("movie")
        src = self._active_source()
        external_track = src.selected_track() if src is not None else None
        external = None if src is None else src.path
        if movie is None or movie_track is None or src is None or external is None or external_track is None:
            self._append("請先放入參考音軌和外部音軌。")
            return None
        if not probe_tool(self.ffmpeg):
            QMessageBox.warning(
                self,
                "找不到 ffmpeg",
                f"找不到可用的 ffmpeg：{self.ffmpeg}\n請點右上角「設定（執行檔路徑）」指定 ffmpeg.exe。",
            )
            return None
        return movie, movie_track, src, external, external_track

    def start_manual_check(self) -> None:
        if self._running():
            return
        picked = self._analysis_tracks()
        if picked is None:
            return
        movie, movie_track, src, external, external_track = picked
        start_mkv, start_ext, _length = self.sample_span()
        movie_info = self.infos.get("movie")
        self.progress.setValue(0)
        self.status_label.setText("正在用手動值檢查前、中、尾…")
        self._append("用目前的手動延遲和速度比檢查前、中、尾，不會改這組數字。")
        worker = ManualAnalysisWorker(
            "check",
            ffmpeg=self.ffmpeg,
            movie=movie,
            movie_audio_index=movie_track.ffmpeg_index,
            external=external,
            external_audio_index=external_track.ffmpeg_index,
            track_id=external_track.track_id,
            offset=self.manual_delay_spin.value() / 1000.0,
            ratio=float(self.manual_ratio_spin.value()),
            movie_duration=None if movie_info is None else movie_info.duration_s,
            external_duration=None if src.info is None else src.info.duration_s,
            start_mkv=start_mkv,
            start_ext=start_ext,
            base=self._manual_base(),
        )
        self._start_analysis(worker)

    def start_lock_ratio(self) -> None:
        if self._running():
            return
        picked = self._analysis_tracks()
        if picked is None:
            return
        movie, movie_track, src, external, external_track = picked
        start_mkv, start_ext, length = self.sample_span()
        hard = self.hard_align_check.isChecked()
        if not hard and length < 8:
            self.status_label.setText("比對區間至少要 8 秒。")
            self._append("比對區間至少要 8 秒。請填分鐘和秒，或按 1／5／10／30／60 分。")
            return
        short = self._sample_too_short(start_mkv, start_ext, self.infos.get("movie"), src.info)
        if short:
            self.status_label.setText(short)
            self._append(short)
            return
        self.progress.setValue(0)
        self.status_label.setText("速度比固定為 1，正在重算延遲…")
        self._append("速度比固定為 1，依目前取樣範圍重算延遲，再檢查前、中、尾。")
        movie_info = self.infos.get("movie")
        worker = ManualAnalysisWorker(
            "lock-ratio",
            movie=movie,
            movie_track=movie_track,
            external=external,
            external_track=external_track,
            ffmpeg=self.ffmpeg,
            ratio=1.0,
            movie_duration=None if movie_info is None else movie_info.duration_s,
            external_duration=None if src.info is None else src.info.duration_s,
            start_mkv=start_mkv,
            start_ext=start_ext,
            windows=None if hard else [length],
            full_span=hard,
        )
        self._start_analysis(worker)

    def _start_analysis(self, worker: ManualAnalysisWorker) -> None:
        worker.status.connect(self._on_status)
        worker.succeeded.connect(self._on_analysis_done)
        worker.failed.connect(self._on_analysis_failed)
        self.analysis_worker = worker
        self._keep(worker)
        self._refresh_buttons()
        worker.start()

    def _on_analysis_done(self, result: object) -> None:
        if isinstance(result, AlignResult):
            src = self._active_source()
            if src is not None:
                src.result = result
            self._sync_manual_spins(result)
            self._render_result(result)
            for note in result.notes:
                self._append(note)
            if result.checkpoints and not result.checked_manual:
                self._append(checkpoint_summary_text(result))
        self._refresh_buttons()

    def _on_analysis_failed(self, message: str) -> None:
        self.status_label.setText(message)
        self._append(message)
        self._refresh_buttons()

    def _clear_result_display_only(self) -> None:
        self.result = None
        self._auto_result = None
        self._syncing_manual = True
        try:
            self.manual_delay_spin.blockSignals(True)
            self.manual_ratio_spin.blockSignals(True)
            self.manual_delay_spin.setValue(0)
            self.manual_ratio_spin.setValue(1.0)
        finally:
            self.manual_delay_spin.blockSignals(False)
            self.manual_ratio_spin.blockSignals(False)
            self._syncing_manual = False
        for label in (
            self.offset_value,
            self.ratio_value,
            self.window_value,
            self.score_value,
            self.formula_value,
            self.band_value,
            self.checkpoint_value,
        ):
            label.setText("—")
        self.sync_edit.setText("—")
        self.warning_label.setText("")
        self.progress.setValue(0)

    def _clear_result(self) -> None:
        src = self._active_source()
        if src is not None:
            src.result = None
            src.auto_result = None
        self._clear_result_display_only()
        self._refresh_external_list()
        self._refresh_buttons()

    def copy_sync(self) -> None:
        text = self.sync_edit.text().strip()
        if not text or text == "—":
            return
        QApplication.clipboard().setText(text)
        self.statusBar().showMessage("已複製 mkvmerge 參數", 3000)

    # --- 重新組合與另存 MKV ---

    def _kept_external_sources(self) -> list[ExternalSource]:
        return [s for s in self.external_sources if (not s.in_place) and s.keep and s.selected_track() is not None]

    def _kept_external_subtitles(self) -> list[ExternalSubtitle]:
        return [s for s in self.external_subtitles if s.keep]

    def _resolve_subtitle_sync(self, source_uid: int | None) -> tuple[float, float, str] | None:
        """回傳 (offset, ratio, label)。若 source_uid 指向尚未對齊通過的來源則回傳 None。"""
        if source_uid is None:
            return 0.0, 1.0, ""
        src = self._source_by_uid(source_uid)
        if src is None:
            return 0.0, 1.0, ""
        if src.result is None or not src.result.accepted:
            return None
        num = self._source_number(src.uid)
        return (
            src.result.offset,
            src.result.ratio,
            f"套用 來源 #{num} · {self._source_display_title(src)} ({src.result.delay_ms:+d}ms, {src.result.ratio_num}/{src.result.ratio_den})",
        )

    def _resolve_external_audio_sync(self, src: ExternalSource) -> tuple[float, float, AlignResult | None] | None:
        """回傳外部音軌要使用的 (offset, ratio, piecewise_result_or_none)。尚未對齊則回傳 None。"""
        if src.sync_source_uid == -1:
            return 0.0, 1.0, None
        if src.sync_source_uid is not None:
            donor = self._source_by_uid(src.sync_source_uid)
            if donor is None or donor.result is None or not donor.result.accepted:
                return None
            return donor.result.offset, donor.result.ratio, donor.result
        if src.result is None or not src.result.accepted:
            return None
        return src.result.offset, src.result.ratio, src.result

    def _can_save(self) -> bool:
        if self._running():
            return False
        movie = self.paths.get("movie")
        movie_info = self.infos.get("movie")
        if movie is None or movie_info is None or not movie_info.all_tracks:
            return False
        try:
            validate_suffix(self.suffix_edit.text())
        except AlignError:
            return False

        kept_ext = self._kept_external_sources()
        kept_esubs = self._kept_external_subtitles()

        for src in kept_ext:
            if self._resolve_external_audio_sync(src) is None:
                return False

        for esub in kept_esubs:
            if esub.source_uid is not None and self._resolve_subtitle_sync(esub.source_uid) is None:
                return False

        synced_movie_tracks = False
        for track in movie_info.all_tracks:
            if track.type in {"audio", "subtitles"} and track.keep:
                suid = self.movie_track_sync_source.get(track.id)
                if suid is not None:
                    if self._resolve_subtitle_sync(suid) is None:
                        return False
                    synced_movie_tracks = True

        if kept_ext or kept_esubs or synced_movie_tracks:
            return True

        # 未加入任何外部音軌或外部字幕：純單檔挑軌／改名模式
        kept_any = any(t.keep for t in movie_info.all_tracks)
        if not kept_any:
            return False
        dropped_any = any(not t.keep for t in movie_info.all_tracks)
        renamed_any = bool(self._changed_movie_track_names())
        return dropped_any or renamed_any or self.allow_same_check.isChecked()

    def save_aligned(self) -> None:
        if not self._can_save():
            return
        if not probe_tool(self.mkvmerge):
            QMessageBox.warning(
                self,
                "找不到 mkvmerge",
                f"找不到可用的 mkvmerge：{self.mkvmerge}\n請點右上角「設定（執行檔路徑）」指定 mkvmerge.exe。",
            )
            return
        movie = self.paths.get("movie")
        movie_info = self.infos.get("movie")
        assert movie is not None and movie_info is not None

        kept_ext = self._kept_external_sources()
        kept_esubs = self._kept_external_subtitles()

        try:
            suffix = validate_suffix(self.suffix_edit.text())
            output = build_output_path(movie, suffix)
        except AlignError as exc:
            QMessageBox.warning(self, "MKV 音軌對齊 & 軌道挑選", str(exc))
            return

        esub_dialog_items: list[tuple[ExternalSubtitle, str]] = []
        for esub in kept_esubs:
            resolved = self._resolve_subtitle_sync(esub.source_uid)
            label = resolved[2] if resolved is not None else ""
            esub_dialog_items.append((esub, label))

        movie_sub_sync_labels: dict[int, str] = {}
        movie_track_syncs: dict[int, tuple[float, float]] = {}
        for track in movie_info.all_tracks:
            if track.type in {"audio", "subtitles"} and track.keep:
                suid = self.movie_track_sync_source.get(track.id)
                if suid is not None:
                    resolved = self._resolve_subtitle_sync(suid)
                    if resolved is not None:
                        movie_track_syncs[track.id] = (resolved[0], resolved[1])
                        movie_sub_sync_labels[track.id] = resolved[2]

        dialog = MuxDialog(
            output,
            movie_info,
            None,
            self,
            movie_edits=self.movie_track_edits,
            external_sources=kept_ext,
            external_subtitles=esub_dialog_items,
            movie_sub_sync_labels=movie_sub_sync_labels,
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return

        # 將對話框內的最新名稱與語系同步回主畫面
        for tid, text in dialog.all_movie_edits().items():
            self.movie_track_edits[tid] = text
        ext_edit_map: dict[int, tuple[str | None, str | None]] = {}
        for uid, raw_text, changed_name, lang in dialog.external_results():
            src = self._source_by_uid(uid)
            if src is not None:
                src.name_override = raw_text
                src.lang_override = lang
            ext_edit_map[uid] = (changed_name, lang or None)
        sub_edit_map: dict[int, tuple[str | None, str | None]] = {}
        for uid, raw_text, changed_name, lang in dialog.subtitle_results():
            for esub in self.external_subtitles:
                if esub.uid == uid:
                    esub.name_override = raw_text
                    esub.lang_override = lang
                    break
            sub_edit_map[uid] = (changed_name, lang or None)
        self._sync_active_source_ui()
        self._rebuild_track_table()

        extra_externals: list[MuxExternalInput] = []
        piecewise_sources: list[tuple[int, ExternalSource, AlignResult]] = []
        for idx_s, src in enumerate(kept_ext):
            ext_track = src.selected_track()
            resolved_ext = self._resolve_external_audio_sync(src)
            assert ext_track is not None and resolved_ext is not None
            ext_offset, ext_ratio, eff_res = resolved_ext
            changed_name, chosen_lang = ext_edit_map.get(src.uid, (src.changed_name(), src.lang_override or None))
            extra_externals.append(
                MuxExternalInput(
                    path=src.path,
                    track_id=ext_track.track_id,
                    offset=ext_offset,
                    ratio=ext_ratio,
                    track_name=changed_name,
                    language=chosen_lang,
                )
            )
            if eff_res is not None and eff_res.piecewise and len(eff_res.segments) >= 2 and not eff_res.manual_adjusted:
                piecewise_sources.append((idx_s, src, eff_res))

        extra_subtitles: list[MuxSubtitleInput] = []
        for esub in kept_esubs:
            resolved = self._resolve_subtitle_sync(esub.source_uid)
            sub_offset, sub_ratio = (resolved[0], resolved[1]) if resolved is not None else (0.0, 1.0)
            changed_name, chosen_lang = sub_edit_map.get(esub.uid, (esub.changed_name(), esub.lang_override or None))
            extra_subtitles.append(
                MuxSubtitleInput(
                    path=esub.path,
                    track_id=esub.track.track_id,
                    offset=sub_offset,
                    ratio=sub_ratio,
                    track_name=changed_name,
                    language=chosen_lang,
                )
            )

        movie_names = dialog.movie_track_names()
        try:
            command = build_mux_command(
                self.mkvmerge,
                movie,
                output=output,
                movie_track_names=movie_names,
                movie_tracks=movie_info.all_tracks,
                extra_externals=extra_externals,
                extra_subtitles=extra_subtitles,
                movie_track_syncs=movie_track_syncs or None,
            )
        except AlignError as exc:
            QMessageBox.warning(self, "MKV 音軌對齊 & 軌道挑選", str(exc))
            return

        self.settings.setValue("suffix", suffix)
        prepare = None
        if piecewise_sources:
            movie_tracks = movie_info.all_tracks
            base_externals = list(extra_externals)
            base_subs = list(extra_subtitles)
            base_movie_syncs = dict(movie_track_syncs)
            pw_plan = [
                (
                    idx_s,
                    src.path,
                    src.selected_track().track_id,  # type: ignore[union-attr]
                    list(eff_res.segments),
                )
                for idx_s, src, eff_res in piecewise_sources
            ]

            def prepare(work: str, cancel: threading.Event, log) -> list[str]:
                patched = list(base_externals)
                for idx_s, src_path, src_tid, segs in pw_plan:
                    log(f"正在依共同音效錨點寫入分段時間戳：{src_path.name}…")
                    sub_dir = Path(work) / f"seg_{idx_s}"
                    aligned = render_aligned_external(
                        self.mkvmerge,
                        src_path,
                        src_tid,
                        segs,
                        sub_dir,
                        cancel=cancel,
                    )
                    old = patched[idx_s]
                    patched[idx_s] = MuxExternalInput(
                        path=aligned,
                        track_id=0,
                        offset=0.0,
                        ratio=1.0,
                        track_name=old.track_name,
                        language=old.language,
                    )
                built = build_mux_command(
                    self.mkvmerge,
                    movie,
                    output=output,
                    movie_track_names=movie_names,
                    movie_tracks=movie_tracks,
                    extra_externals=patched,
                    extra_subtitles=base_subs,
                    movie_track_syncs=base_movie_syncs or None,
                )
                log(quote_command(built))
                return built

            for _idx_s, _src, eff_res in piecewise_sources:
                self._append(segment_summary_text(eff_res))
        else:
            self._append(quote_command(command))
        worker = MuxWorker(command, output, prepare)
        worker.progress.connect(self.progress.setValue)
        worker.log.connect(self._append)
        worker.succeeded.connect(self._on_muxed)
        worker.failed.connect(self._on_align_failed)
        self.mux_worker = worker
        self._keep(worker)
        self._refresh_buttons()
        worker.start()

    def _can_export_condition(self) -> bool:
        if self._running():
            return False
        src = self._active_source()
        result = src.result if src is not None else self.result
        return result is not None and bool(result.accepted)

    def export_condition(self) -> None:
        if not self._can_export_condition():
            return
        src = self._active_source()
        result = src.result if src is not None and src.result is not None else self.result
        if result is None:
            return
        if src is not None:
            suggested = src.path.with_name(src.path.stem + ".align.json")
        else:
            suggested = Path.home() / "alignment.align.json"
        chosen, _selected = QFileDialog.getSaveFileName(
            self,
            "匯出對齊條件",
            str(suggested),
            "對齊條件 (*.align.json);;JSON (*.json)",
        )
        if not chosen:
            return
        dest = Path(chosen)
        if dest.suffix.lower() != ".json":
            dest = dest.with_suffix(".align.json")
        if src is not None:
            try:
                if dest.resolve() == src.path.resolve():
                    QMessageBox.warning(self, "匯出對齊條件", "條件檔不能覆蓋音軌本身")
                    return
            except OSError:
                pass
        try:
            write_condition_file(dest, result)
        except AlignError as exc:
            QMessageBox.warning(self, "匯出對齊條件", str(exc))
            return
        except OSError as exc:
            QMessageBox.warning(self, "匯出對齊條件", str(exc))
            return
        self._append(f"已匯出對齊條件 {dest}")
        self.status_label.setText(f"已匯出對齊條件 {dest.name}")

    def _can_save_audio(self) -> bool:
        if self._running():
            return False
        src = self._active_source()
        if src is None or src.selected_track() is None:
            return False
        if src.result is None or not src.result.accepted:
            return False
        try:
            validate_suffix(self.suffix_edit.text())
        except AlignError:
            return False
        return True

    def save_aligned_audio(self) -> None:
        if not self._can_save_audio():
            return
        if not probe_tool(self.mkvmerge):
            QMessageBox.warning(
                self,
                "找不到 mkvmerge",
                f"找不到可用的 mkvmerge：{self.mkvmerge}\n請點右上角「設定（執行檔路徑）」指定 mkvmerge.exe。",
            )
            return
        if not probe_tool(self.ffmpeg):
            QMessageBox.warning(
                self,
                "找不到 ffmpeg",
                f"找不到可用的 ffmpeg：{self.ffmpeg}\n請點右上角「設定（執行檔路徑）」指定 ffmpeg.exe。",
            )
            return
        src = self._active_source()
        assert src is not None
        external = src.path
        ext_track = src.selected_track()
        result = src.result
        assert ext_track is not None and result is not None
        try:
            suffix = validate_suffix(self.suffix_edit.text())
            output, note = plan_aligned_audio(
                external, ext_track, result, suffix, self.mkvmerge, self.ffmpeg
            )
        except AlignError as exc:
            QMessageBox.warning(self, "另存對齊後原音軌", str(exc))
            return

        lines = [
            "將用無損方式另存對齊後的音軌，不重新編碼原音訊：",
            str(output),
            "",
            f"• 來源：{external.name}（{ext_track.label()}）",
            f"• 時間偏移：{offset_text(result.offset)}",
            f"• 速度比：{ratio_text(result.ratio, result.ratio_num, result.ratio_den)}",
        ]
        if note:
            lines.append(f"• {note}")
        if result.piecewise and len(result.segments) >= 2 and not result.manual_adjusted:
            lines.append("• 多區段會逐段改時間戳。")
        lines.append("")
        lines.append("原始檔案不會被修改。速度比只改時間戳，音高會跟著變。")
        if output.suffix.lower() in {".m4a", ".m4b", ".mp4", ".mov"} and result.delay_ms > 0:
            lines.append("往後移會補上靜音封包，解碼後的波形才會跟著延遲。")
        msg = "\n".join(lines)
        answer = QMessageBox.question(
            self,
            "另存對齊後原音軌",
            msg,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        self.settings.setValue("suffix", suffix)
        self.progress.setValue(0)
        self.status_label.setText(f"正在輸出對齊後音軌 {output.name}…")
        worker = AudioExportWorker(
            self.ffmpeg,
            self.mkvmerge,
            external,
            ext_track,
            result,
            suffix,
        )
        worker.progress.connect(self.progress.setValue)
        worker.log.connect(self._append)
        worker.succeeded.connect(self._on_muxed)
        worker.failed.connect(self._on_align_failed)
        self.export_worker = worker
        self._keep(worker)
        self._refresh_buttons()
        worker.start()

    def _on_muxed(self, path: str) -> None:
        self.last_output = Path(path)
        self.progress.setValue(100)
        self.status_label.setText(f"已寫入 {path}")
        self._append(f"已寫入 {path}")
        self._refresh_track_summary()
        self._refresh_buttons()

    def _reveal_last_output(self) -> None:
        if self.last_output is None or not self.last_output.exists():
            self.statusBar().showMessage("找不到輸出檔案。", 3000)
            return
        if sys.platform == "win32":
            subprocess.Popen(["explorer", "/select,", str(self.last_output)])

    def _running(self) -> bool:
        align_busy = self.align_worker is not None and self.align_worker.isRunning()
        mux_busy = self.mux_worker is not None and self.mux_worker.isRunning()
        export_busy = self.export_worker is not None and self.export_worker.isRunning()
        analysis_busy = self.analysis_worker is not None and self.analysis_worker.isRunning()
        return align_busy or mux_busy or export_busy or analysis_busy

    def _refresh_buttons(self) -> None:
        if not hasattr(self, "start_button"):
            return
        running = self._running()
        has_movie = self.infos.get("movie") is not None
        movie_has_audio = self._selected("movie") is not None
        movie_info = self.infos.get("movie")
        movie_audio_count = len(movie_info.tracks) if movie_info is not None else 0
        alignable_count = len(self._alignable_sources())
        self.start_button.setEnabled(movie_has_audio and alignable_count >= 1 and not running)
        self.start_button.setText(f"對齊（{alignable_count}）" if alignable_count else "對齊")
        self._refresh_reference_label()
        self.stop_button.setEnabled(running)
        if hasattr(self, "add_external_button"):
            self.add_external_button.setEnabled(not running)
        if hasattr(self, "add_movie_as_source_button"):
            self.add_movie_as_source_button.setEnabled(movie_has_audio and not running)
        if hasattr(self, "same_file_realign_check"):
            self.same_file_realign_check.setEnabled(movie_audio_count >= 2 and not running)
        if hasattr(self, "add_subtitle_button"):
            self.add_subtitle_button.setEnabled(not running)
        if hasattr(self, "remove_external_button"):
            self.remove_external_button.setEnabled(self._active_source() is not None and not running)
        if self.clear_external_button is not None:
            self.clear_external_button.setEnabled((bool(self.external_sources) or bool(self.external_subtitles)) and not running)
        for btn in (
            self.preset_ja_zh_btn,
            self.preset_drop_west_btn,
            self.lang_rule_btn,
            self.drop_comm_btn,
            self.keep_all_btn,
            self.reset_names_btn,
        ):
            btn.setEnabled(has_movie and not running)
        self.reveal_output_btn.setEnabled(self.last_output is not None and self.last_output.exists())
        src = self._active_source()
        cur_auto = src.auto_result if src is not None else self._auto_result
        cur_res = src.result if src is not None else self.result
        can_manual = (self._selected("external") is not None or cur_res is not None) and not running
        self.manual_delay_spin.setEnabled(can_manual)
        self.manual_ratio_spin.setEnabled(can_manual)
        self.manual_ratio_preset.setEnabled(can_manual)
        self.apply_manual_btn.setEnabled(can_manual)
        for nbtn in self._manual_nudge_btns:
            nbtn.setEnabled(can_manual)
        self.reset_manual_btn.setEnabled(
            can_manual and cur_auto is not None and cur_res is not None and cur_res.manual_adjusted
        )
        if hasattr(self, "check_manual_btn"):
            can_analyze = movie_has_audio and self._selected("external") is not None and not running
            self.check_manual_btn.setEnabled(can_analyze)
            self.lock_ratio_btn.setEnabled(can_analyze)
        kept_ext = self._kept_external_sources()
        kept_esubs = self._kept_external_subtitles()
        if len(kept_ext) > 1:
            self.save_button.setText(f"合併 {len(kept_ext)} 條音軌並另存 MKV")
        elif kept_ext or kept_esubs:
            self.save_button.setText("加入外部軌道並另存 MKV")
        else:
            self.save_button.setText("重新組合並另存 MKV")
        self.save_audio_button.setEnabled(self._can_save_audio())
        if hasattr(self, "export_condition_button"):
            self.export_condition_button.setEnabled(self._can_export_condition())
        self.save_button.setEnabled(self._can_save())

    def _append(self, text: str) -> None:
        if text:
            self.log.appendPlainText(text)

    def _keep(self, worker: QThread) -> None:
        self.workers.append(worker)
        worker.finished.connect(lambda w=worker: self._drop_worker(w))

    def _drop_worker(self, worker: QThread) -> None:
        if worker in self.workers:
            self.workers.remove(worker)
        self._refresh_buttons()

    def closeEvent(self, event) -> None:
        app = QApplication.instance()
        if app is not None and getattr(self, "_drop_filter", None) is not None:
            app.removeEventFilter(self._drop_filter)
            self.removeEventFilter(self._drop_filter)
        if self.align_worker is not None:
            self.align_worker.cancel()
        if self.mux_worker is not None:
            self.mux_worker.cancel()
        if self.export_worker is not None:
            self.export_worker.cancel()
        if self.analysis_worker is not None:
            self.analysis_worker.cancel()
        for worker in list(self.workers):
            worker.wait(1500)
        event.accept()


def main() -> None:
    _no_window_app_id()
    app = QApplication(sys.argv)
    app.setFont(QFont("Microsoft JhengHei UI", 10))
    app.setStyleSheet(build_style(_is_dark()))
    window = MainWindow()
    if "--self-test" in sys.argv:
        import numpy as np
        from align_logic import extract_features

        extract_features(np.zeros((16000, 2), dtype=np.float64))
        window.close()
        sys.exit(0)
    window.show()
    cli_paths = [arg for arg in sys.argv[1:] if arg and not arg.startswith("-")]
    if cli_paths:
        window.take_paths(cli_paths)
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
