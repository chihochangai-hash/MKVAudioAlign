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
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, QSettings, Qt, QThread, Signal
from PySide6.QtGui import QColor, QCursor, QFont, QPalette
from PySide6.QtWidgets import (
    QAbstractItemView,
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
    TrackInfo,
    align_files,
    apply_language_rule,
    apply_manual_tuning,
    apply_preset_rule,
    assign_dropped_files,
    band_score_text,
    build_audio_export_command,
    build_audio_output_path,
    build_mux_command,
    build_output_path,
    channel_label,
    checkpoint_summary_text,
    context_menu_command,
    find_ffmpeg,
    find_mkvmerge,
    formula_text,
    identify_media,
    is_commentary,
    language_display,
    language_key,
    offset_text,
    parse_progress,
    probe_audio_bitrate_kbps,
    probe_media_duration,
    probe_tool,
    quote_command,
    ratio_text,
    render_aligned_external,
    run_ffmpeg_export,
    run_mkvmerge,
    segment_summary_text,
    track_detail,
    track_marks,
    track_name_key,
    type_label,
    sample_range_label,
    validate_suffix,
)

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
    QLabel#title {{ font-size: 20px; font-weight: 700; }}
    QLabel#subtitle, QLabel#hint, QLabel#path {{ color: {muted}; }}
    QLabel#warning {{ color: #FF9500; }}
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
        padding: 4px 8px;
        color: {text};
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
        padding: 5px 11px;
        color: {text};
        font-weight: 600;
    }}
    QPushButton:hover {{ background: {hover}; }}
    QPushButton:disabled {{ color: {muted}; }}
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
        external: Path,
        track: AudioTrack,
        offset: float,
        ratio: float,
        output: Path,
        duration_s: float | None = None,
    ):
        super().__init__()
        self.ffmpeg = ffmpeg
        self.external = external
        self.track = track
        self.offset = offset
        self.ratio = ratio
        self.output = output
        self.duration_s = duration_s
        self.cancel_event = threading.Event()

    def cancel(self) -> None:
        self.cancel_event.set()

    def run(self) -> None:
        try:
            bitrate = probe_audio_bitrate_kbps(self.ffmpeg, self.external, self.track.ffmpeg_index)
            total_dur = self.duration_s
            if not (total_dur and total_dur > 0):
                total_dur = probe_media_duration(self.ffmpeg, self.external)
            if total_dur and total_dur > 0:
                total_dur = max(1.0, total_dur * self.ratio + self.offset)
            args = build_audio_export_command(
                self.ffmpeg,
                self.external,
                self.track,
                self.offset,
                self.ratio,
                self.output,
                bitrate_kbps=bitrate,
            )
            self.log.emit(quote_command(args))
            run_ffmpeg_export(args, total_duration=total_dur, on_progress=self.progress.emit, cancel=self.cancel_event)
        except Cancelled:
            _remove(self.output)
            self.failed.emit("已停止")
            return
        except Exception as exc:
            _remove(self.output)
            self.failed.emit(str(exc))
            return
        if not self.output.exists() or self.output.stat().st_size <= 0:
            _remove(self.output)
            self.failed.emit("ffmpeg 沒有寫出音軌檔案")
            return
        self.succeeded.emit(str(self.output))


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
    ):
        super().__init__(parent)
        self.setWindowTitle("重新組合 MKV — 確認並設定音軌／字幕名稱")
        self.resize(680, 520)
        self._movie_edits: list[tuple[int, str, QLineEdit]] = []
        self._external_original = external_track.name if external_track is not None else ""
        self._external_edit: QLineEdit | None = None
        self._external_lang_combo: QComboBox | None = None

        kept_ids = {t.id for t in movie_info.all_tracks if t.keep} if movie_info.all_tracks else None
        removed_count = sum(1 for t in movie_info.all_tracks if not t.keep)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 14)
        root.setSpacing(10)

        intro_lines = [
            f"將輸出至新檔（原始檔不會被修改）：\n{output}",
            "可在下方確認或修改各音軌（含對齊後新增的外部音軌）與字幕名稱；留空可清除原名稱。",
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
            kept_audio = any(t.type == "audio" and t.keep for t in movie_info.all_tracks) or (external_track is not None)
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
        audio_heading = QLabel("音軌名稱（原 MKV 保留音軌 & 新增外部音軌）")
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
            edit = self._add_track_row(audio_grid, row, f"原 MKV · {track.label()}", initial)
            self._movie_edits.append((track.track_id, track.name, edit))
            row += 1
        if external_track is not None:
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
        sub_heading = QLabel("字幕名稱（原 MKV 保留字幕）")
        sub_heading.setObjectName("section")
        sub_layout.addWidget(sub_heading)

        kept_subs = [
            sub for sub in movie_info.subtitles if (kept_ids is None or sub.track_id in kept_ids)
        ]
        if kept_subs:
            sub_grid = QGridLayout()
            sub_grid.setHorizontalSpacing(10)
            sub_grid.setVerticalSpacing(8)
            sub_grid.setColumnStretch(1, 1)
            for s_row, sub in enumerate(kept_subs):
                initial = movie_edits.get(sub.track_id, sub.name) if movie_edits is not None else sub.name
                edit = self._add_track_row(sub_grid, s_row, f"原 MKV · {sub.label()}", initial)
                self._movie_edits.append((sub.track_id, sub.name, edit))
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


class MainWindow(QMainWindow):
    def __init__(
        self,
        mkvmerge: str | None = None,
        ffmpeg: str | None = None,
        settings_path: str | None = None,
    ):
        super().__init__()
        _no_window_app_id()
        self.setWindowTitle("MKV 音軌對齊 & 軌道挑選")
        self.resize(1060, 940)
        self.setMinimumSize(880, 740)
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
        self.result: AlignResult | None = None
        self._auto_result: AlignResult | None = None
        self._syncing_manual: bool = False
        self.last_output: Path | None = None

        self._filling_tracks = False
        self._filling_table = False
        self.movie_track_edits: dict[int, str] = {}
        self.external_keep: bool = True
        self.external_name_override: str | None = None
        self.external_lang_override: str = ""
        self._table_external_edit: QLineEdit | None = None
        self._table_external_row: int = -1

        self._build()
        self._install_drop()
        self._refresh_tool_status()
        self._refresh_buttons()

    def _build(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(14, 12, 14, 10)
        root.setSpacing(8)

        header = QHBoxLayout()
        titles = QVBoxLayout()
        titles.setSpacing(2)
        title = QLabel("MKV 音軌對齊 & 軌道挑選")
        title.setObjectName("title")
        subtitle = QLabel(
            "拖進 MKV 可直接挑選保留的音軌與字幕並修改各軌名稱；也可拖進外部音軌，"
            "用背景音樂、低頻和音效找時間偏移與速度比（口白內容可不同，對上後念白會落在同一畫面時間）。"
        )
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
            "MKV 影片檔（參考音軌 & 軌道來源）",
            "拖入要處理的 MKV。若要對齊外部音軌，請在下方選一條參考音軌。",
            "movie",
            clearable=False,
        )
        (
            self.external_card,
            self.external_path_label,
            self.external_combo,
            self.external_note,
            self.clear_external_button,
        ) = self._card(
            "外部音軌（選用）",
            "要加入並自動對齊的新音軌（另一語言、配音或獨立音訊檔）。僅挑軌／改名時可留空。",
            "external",
            clearable=True,
        )
        cards.addWidget(self.movie_card, 1)
        cards.addWidget(self.external_card, 1)
        root.addLayout(cards)

        root.addWidget(self._build_sample_card())

        align_bar = QHBoxLayout()
        align_bar.setSpacing(8)
        self.start_button = QPushButton("開始對齊外部音軌")
        self.stop_button = QPushButton("停止")
        _role(self.start_button, "primary")
        self.start_button.clicked.connect(self.start_align)
        self.stop_button.clicked.connect(self.stop_work)
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setFormat("%p%")
        self.progress.setFixedWidth(180)
        self.status_label = QLabel("拖入 MKV 即可挑選軌道與改名；若同時放入外部音軌，按「開始對齊外部音軌」。")
        self.status_label.setWordWrap(True)
        align_bar.addWidget(self.start_button)
        align_bar.addWidget(self.stop_button)
        align_bar.addWidget(self.progress)
        align_bar.addWidget(self.status_label, 1)
        root.addLayout(align_bar)

        result_card = QFrame()
        result_card.setObjectName("card")
        result_layout = QGridLayout(result_card)
        result_layout.setContentsMargins(12, 8, 12, 8)
        result_layout.setHorizontalSpacing(10)
        result_layout.setVerticalSpacing(4)
        result_layout.setColumnStretch(1, 1)
        result_layout.setColumnStretch(3, 1)
        section = QLabel("對齊結果")
        section.setObjectName("section")
        result_layout.addWidget(section, 0, 0)
        self.warning_label = QLabel("")
        self.warning_label.setObjectName("warning")
        self.warning_label.setWordWrap(True)
        result_layout.addWidget(self.warning_label, 0, 1, 1, 3)

        self.offset_value = self._result_cell(result_layout, 1, 0, "時間偏移 offset")
        self.ratio_value = self._result_cell(result_layout, 1, 2, "速度比 ratio")
        self.window_value = self._result_cell(result_layout, 2, 0, "對齊區間")
        self.score_value = self._result_cell(result_layout, 2, 2, "重合分數")
        self.formula_value = self._result_cell(result_layout, 3, 0, "對應公式")
        self.band_value = self._result_cell(result_layout, 3, 2, "頻帶")

        result_layout.addWidget(QLabel("音效錨點"), 4, 0)
        self.checkpoint_value = QLabel("—")
        self.checkpoint_value.setWordWrap(True)
        self.checkpoint_value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        result_layout.addWidget(self.checkpoint_value, 4, 1, 1, 3)

        result_layout.addWidget(QLabel("手動微調"), 5, 0)
        manual_row = QHBoxLayout()
        manual_row.setSpacing(5)
        manual_row.addWidget(QLabel("延遲"))
        self.manual_delay_spin = QSpinBox()
        self.manual_delay_spin.setRange(-3_600_000, 3_600_000)
        self.manual_delay_spin.setSingleStep(10)
        self.manual_delay_spin.setSuffix(" ms")
        self.manual_delay_spin.setFixedWidth(115)
        self.manual_delay_spin.setToolTip("正值＝外部音軌延後播放；負值＝外部音軌提早播放")
        self.manual_delay_spin.valueChanged.connect(lambda *_: self._on_manual_spin_changed())
        manual_row.addWidget(self.manual_delay_spin)

        self._manual_nudge_btns: list[QPushButton] = []
        for delta, text in ((-100, "-100"), (-10, "-10"), (10, "+10"), (100, "+100")):
            nbtn = QPushButton(text)
            nbtn.setToolTip(f"延遲 {text} 毫秒")
            nbtn.clicked.connect(lambda _checked=False, d=delta: self.nudge_manual_delay(d))
            manual_row.addWidget(nbtn)
            self._manual_nudge_btns.append(nbtn)

        manual_row.addSpacing(6)
        manual_row.addWidget(QLabel("速度比"))
        self.manual_ratio_spin = QDoubleSpinBox()
        self.manual_ratio_spin.setDecimals(7)
        self.manual_ratio_spin.setRange(0.5000000, 2.0000000)
        self.manual_ratio_spin.setSingleStep(0.0000500)
        self.manual_ratio_spin.setValue(1.0000000)
        self.manual_ratio_spin.setFixedWidth(125)
        self.manual_ratio_spin.setToolTip("外部時間軸縮放比（>1 拉長變慢；<1 縮短變快）")
        self.manual_ratio_spin.valueChanged.connect(lambda *_: self._on_manual_spin_changed())
        manual_row.addWidget(self.manual_ratio_spin)

        self.manual_ratio_preset = QComboBox()
        for label_text, val in _RATIO_PRESETS:
            self.manual_ratio_preset.addItem(label_text, val)
        self.manual_ratio_preset.currentIndexChanged.connect(self._on_manual_preset_picked)
        manual_row.addWidget(self.manual_ratio_preset)

        self.apply_manual_btn = QPushButton("套用手動值")
        self.apply_manual_btn.setToolTip("直接使用目前手動設定的延遲與速度比作為對齊參數")
        self.apply_manual_btn.clicked.connect(self.apply_current_manual_values)
        self.reset_manual_btn = QPushButton("還原自動值")
        self.reset_manual_btn.setToolTip("放棄手動微調，還原回自動對齊算出的原始參數")
        self.reset_manual_btn.clicked.connect(self.reset_manual_tuning)
        manual_row.addWidget(self.apply_manual_btn)
        manual_row.addWidget(self.reset_manual_btn)
        manual_row.addStretch(1)
        result_layout.addLayout(manual_row, 5, 1, 1, 3)

        sync_label = QLabel("mkvmerge --sync")
        self.sync_edit = QLineEdit()
        self.sync_edit.setReadOnly(True)
        self.copy_button = QPushButton("複製")
        self.copy_button.clicked.connect(self.copy_sync)
        result_layout.addWidget(sync_label, 6, 0)
        sync_row = QHBoxLayout()
        sync_row.addWidget(self.sync_edit, 1)
        sync_row.addWidget(self.copy_button)
        result_layout.addLayout(sync_row, 6, 1, 1, 3)
        root.addWidget(result_card)

        # --- 軌道挑選與名稱設定區塊（整合 MKVTrackPicker 單檔功能）---
        tracks_card = QFrame()
        tracks_card.setObjectName("card")
        tracks_layout = QVBoxLayout(tracks_card)
        tracks_layout.setContentsMargins(12, 10, 12, 10)
        tracks_layout.setSpacing(6)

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

        filter_bar = QHBoxLayout()
        filter_bar.setSpacing(6)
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
        for btn in (
            self.preset_ja_zh_btn,
            self.preset_drop_west_btn,
            self.lang_rule_btn,
            self.drop_comm_btn,
            self.keep_all_btn,
            self.reset_names_btn,
        ):
            filter_bar.addWidget(btn)
        filter_bar.addWidget(self.keep_forced_check)
        filter_bar.addStretch(1)
        tracks_layout.addLayout(filter_bar)

        self.track_table = QTableWidget(0, 7)
        self.track_table.setHorizontalHeaderLabels(
            ["保留", "類型", "ID", "語系", "名稱（可直接修改）", "格式 / 資訊", "標記"]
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
        t_header.setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        t_header.setSectionResizeMode(6, QHeaderView.ResizeMode.ResizeToContents)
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
            "將外部音軌按對齊後的偏移與速度比重新存成原本的音軌格式（如 .ac3 / .aac / .m4a / .flac / .wav / .mp3），不修改原檔"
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
        self.log.setMinimumHeight(85)
        self.log.setMaximumHeight(130)
        root.addWidget(self.log)
        self._clear_result()

    def _card(self, title: str, hint: str, side: str, *, clearable: bool):
        card = QFrame()
        card.setObjectName("card")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(5)
        heading = QLabel(title)
        heading.setObjectName("section")
        hint_label = QLabel(hint)
        hint_label.setObjectName("hint")
        hint_label.setWordWrap(True)
        path_label = QLabel("尚未選擇")
        path_label.setObjectName("path")
        path_label.setWordWrap(True)
        combo = QComboBox()
        combo.setEnabled(False)
        combo.currentIndexChanged.connect(lambda *_: self._on_track_changed(side))
        note = QLabel("")
        note.setWordWrap(True)
        note.setObjectName("warning")
        btn_row = QHBoxLayout()
        browse = QPushButton("瀏覽…")
        browse.clicked.connect(lambda: self.browse(side))
        btn_row.addWidget(browse)
        clear_btn: QPushButton | None = None
        if clearable:
            clear_btn = QPushButton("清除")
            clear_btn.setEnabled(False)
            clear_btn.clicked.connect(self.clear_external)
            btn_row.addWidget(clear_btn)
        btn_row.addStretch(1)
        layout.addWidget(heading)
        layout.addWidget(hint_label)
        layout.addWidget(path_label)
        layout.addWidget(combo)
        if side == "external":
            meta_row = QHBoxLayout()
            meta_row.setSpacing(6)
            meta_row.addWidget(QLabel("合併名稱"))
            self.external_name_edit = QLineEdit()
            self.external_name_edit.setPlaceholderText("如：國語配音、台灣配音、粵語（可隨時改）")
            self.external_name_edit.setEnabled(False)
            self.external_name_edit.textChanged.connect(self._on_card_external_name_edited)
            meta_row.addWidget(self.external_name_edit, 1)
            meta_row.addWidget(QLabel("語系"))
            self.external_lang_combo = QComboBox()
            for code, display in _EXTERNAL_LANG_CHOICES:
                self.external_lang_combo.addItem(display, code)
            self.external_lang_combo.setEnabled(False)
            self.external_lang_combo.currentIndexChanged.connect(self._on_card_external_lang_changed)
            meta_row.addWidget(self.external_lang_combo)
            layout.addLayout(meta_row)
        layout.addWidget(note)
        layout.addLayout(btn_row)
        return card, path_label, combo, note, clear_btn

    def _build_sample_card(self) -> QFrame:
        card = QFrame()
        card.setObjectName("card")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(6)

        title = QLabel("取樣範圍")
        title.setObjectName("section")
        hint = QLabel(
            "片頭若是片廠廣告，把起點填到正片開始之後。參考影片和外部音軌可以各填各的。"
            "比對區間直接填幾分幾秒；這次只比這一段，不會先用較短的開頭就結束。"
        )
        hint.setObjectName("hint")
        hint.setWordWrap(True)
        layout.addWidget(title)
        layout.addWidget(hint)

        start_row = QHBoxLayout()
        start_row.setSpacing(6)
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
        self.sample_hint = QLabel("")
        self.sample_hint.setObjectName("warning")
        length_row.addWidget(self.sample_hint)
        length_row.addStretch(1)
        layout.addLayout(length_row)

        self.hard_align_check = QCheckBox("艱困比對模式")
        self.hard_align_check.setToolTip(
            "從起點比到音軌結尾，給短區間對不準時用。會比較久，也比較吃記憶體。片頭廣告仍可用上面的起點跳過。"
        )
        saved_hard = str(self.settings.value("hard_align", "false") or "false").lower() in {"1", "true", "yes"}
        self.hard_align_check.setChecked(saved_hard)
        self.hard_align_check.toggled.connect(self._on_hard_align_toggled)
        layout.addWidget(self.hard_align_check)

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
            return
        _start_mkv, _start_ext, length = self.sample_span()
        if length < 8:
            self.sample_hint.setText("比對區間至少要 8 秒。")
        else:
            self.sample_hint.setText("")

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

    def _result_cell(self, layout: QGridLayout, row: int, col: int, name: str) -> QLabel:
        layout.addWidget(QLabel(name), row, col)
        value = QLabel("—")
        value.setWordWrap(True)
        value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(value, row, col + 1)
        return value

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
        else:
            caption = "選擇外部音軌"
            kind = "音訊 (*.wav *.flac *.mp3 *.m4a *.aac *.ac3 *.eac3 *.dts *.mka *.ogg *.opus *.mkv);;所有檔案 (*.*)"
        picked, _used = QFileDialog.getOpenFileName(self, caption, "", kind)
        if picked:
            self.take_paths([picked], side)

    def clear_external(self) -> None:
        if self._running():
            return
        self.tokens["external"] += 1
        self.paths["external"] = None
        self.infos["external"] = None
        self.external_keep = True
        self.external_name_override = None
        self.external_lang_override = ""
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
        if self.suffix_edit.text().strip() == "_aligned":
            self.suffix_edit.setText("_kept")
        self._clear_result()
        self._rebuild_track_table()
        self._refresh_buttons()

    def take_paths(self, paths, target: str = "auto") -> None:
        if self._running():
            self._append("工作進行中，這次拖放先略過。")
            return
        assignment = assign_dropped_files(paths, target)
        for ignored in assignment.ignored:
            self._append(f"略過 {ignored}")
        if assignment.movie is not None:
            self._set_side("movie", assignment.movie)
        if assignment.external is not None:
            self._set_side("external", assignment.external)
        if assignment.movie is None and assignment.external is None and not assignment.ignored:
            self._append("沒有收到檔案。")

    def _set_side(self, side: str, path: Path) -> None:
        self.paths[side] = path
        self.infos[side] = None
        if side == "movie":
            self.movie_track_edits.clear()
        else:
            self.external_keep = True
            self.external_name_override = None
            self.external_lang_override = ""
            self.external_name_edit.blockSignals(True)
            self.external_name_edit.clear()
            self.external_name_edit.blockSignals(False)
            self.external_name_edit.setEnabled(False)
            self.external_lang_combo.blockSignals(True)
            self.external_lang_combo.setCurrentIndex(0)
            self.external_lang_combo.blockSignals(False)
            self.external_lang_combo.setEnabled(False)
            if self.suffix_edit.text().strip() == "_kept":
                self.suffix_edit.setText("_aligned")
        label = self.movie_path_label if side == "movie" else self.external_path_label
        combo = self.movie_combo if side == "movie" else self.external_combo
        note = self.movie_note if side == "movie" else self.external_note
        label.setText(path.name)
        label.setToolTip(str(path))
        combo.clear()
        combo.setEnabled(False)
        note.setText("讀取軌道…")
        self._clear_result()
        self._rebuild_track_table()
        self.tokens[side] += 1
        token = self.tokens[side]
        worker = IdentifyWorker(side, token, self.mkvmerge, path)
        worker.succeeded.connect(self._on_identified)
        worker.failed.connect(self._on_identify_failed)
        self._keep(worker)
        worker.start()
        self._refresh_buttons()

    def apply_media(self, side: str, info: MediaInfo) -> None:
        """測試或已有辨識結果時直接填入，不再呼叫 mkvmerge。"""
        self.paths[side] = info.path
        self.infos[side] = info
        self._init_side_edits(side, info)
        self._show_info(side, info)
        self._rebuild_track_table()
        self._refresh_buttons()

    def _init_side_edits(self, side: str, info: MediaInfo) -> None:
        if side == "movie":
            self.movie_track_edits = {t.id: t.name for t in info.all_tracks}
            if self.paths.get("external") is None and self.suffix_edit.text().strip() == "_aligned":
                self.suffix_edit.setText("_kept")
        else:
            self.external_keep = True
            self.external_name_override = None
            if self.suffix_edit.text().strip() == "_kept":
                self.suffix_edit.setText("_aligned")

    def _on_identified(self, side: str, token: int, info: object) -> None:
        if token != self.tokens.get(side):
            return
        if not isinstance(info, MediaInfo):
            return
        self.infos[side] = info
        self._init_side_edits(side, info)
        self._show_info(side, info)
        self._rebuild_track_table()
        duration = f"{info.duration_s / 60:.1f} 分鐘" if info.duration_s else "長度未知"
        sub_part = f"、{len(info.subtitles)} 條字幕" if info.subtitles else ""
        self._append(f"{info.path.name}：{len(info.tracks)} 條音軌{sub_part}，{duration}")
        self._refresh_buttons()

    def _on_identify_failed(self, side: str, token: int, message: str) -> None:
        if token != self.tokens.get(side):
            return
        note = self.movie_note if side == "movie" else self.external_note
        note.setText(message)
        self._append(message)
        self._rebuild_track_table()
        self._refresh_buttons()

    def _show_info(self, side: str, info: MediaInfo) -> None:
        label = self.movie_path_label if side == "movie" else self.external_path_label
        combo = self.movie_combo if side == "movie" else self.external_combo
        note = self.movie_note if side == "movie" else self.external_note
        label.setText(info.path.name)
        label.setToolTip(str(info.path))
        self._filling_tracks = True
        combo.blockSignals(True)
        try:
            combo.clear()
            for index, track in enumerate(info.tracks):
                combo.addItem(track.label(), index)
            if info.tracks:
                default = next((i for i, track in enumerate(info.tracks) if track.default), 0)
                combo.setCurrentIndex(default)
        finally:
            combo.blockSignals(False)
            self._filling_tracks = False
        combo.setEnabled(bool(info.tracks))
        if side == "external":
            ext_sel = self._selected("external")
            self.external_name_override = ext_sel.name if ext_sel is not None else None
            self.external_name_edit.blockSignals(True)
            self.external_name_edit.setText(ext_sel.name if ext_sel is not None else "")
            self.external_name_edit.blockSignals(False)
            self.external_name_edit.setEnabled(ext_sel is not None)
            self.external_lang_combo.blockSignals(True)
            self.external_lang_combo.setCurrentIndex(0)
            self.external_lang_combo.blockSignals(False)
            self.external_lang_combo.setEnabled(ext_sel is not None)
            self.external_lang_override = ""
        note.setText("" if info.tracks else "此檔案沒有音軌")

    def _on_track_changed(self, side: str = "") -> None:
        if self._filling_tracks:
            return
        if side == "external":
            ext_sel = self._selected("external")
            self.external_name_override = ext_sel.name if ext_sel is not None else None
            self.external_name_edit.blockSignals(True)
            self.external_name_edit.setText(ext_sel.name if ext_sel is not None else "")
            self.external_name_edit.blockSignals(False)
            self._rebuild_track_table()
        if self.result is not None:
            self._clear_result()
            self.status_label.setText("音軌改了，請重新對齊。")
        self._rebuild_track_table()

    def _selected(self, side: str) -> AudioTrack | None:
        info = self.infos.get(side)
        combo = self.movie_combo if side == "movie" else self.external_combo
        if info is None or combo.currentIndex() < 0:
            return None
        index = combo.currentData()
        if index is None or index >= len(info.tracks):
            return None
        return info.tracks[int(index)]

    # --- 軌道挑選與名稱編輯表格 ---

    def _rebuild_track_table(self) -> None:
        movie_info = self.infos.get("movie")
        ext_track = self._selected("external")
        self._filling_table = True
        self._table_external_edit = None
        self._table_external_row = -1
        self.track_table.blockSignals(True)
        try:
            self.track_table.setRowCount(0)
            if movie_info is None and ext_track is None:
                self._refresh_track_summary()
                return

            movie_tracks = movie_info.all_tracks if movie_info is not None else []
            # 把「★ 新增外部音軌」排在原 MKV 的影片／音軌後面、所有字幕軌前面，一目了然不必往下捲過一堆字幕
            entries: list[tuple[str, object]] = []
            ext_placed = False
            for track in movie_tracks:
                if not ext_placed and ext_track is not None and track.type not in {"video", "audio"}:
                    entries.append(("external", ext_track))
                    ext_placed = True
                entries.append(("movie", track))
            if not ext_placed and ext_track is not None:
                entries.append(("external", ext_track))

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
                        (6, QTableWidgetItem(track_marks(track) or "—")),
                    ]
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
                else:
                    assert isinstance(obj, AudioTrack)
                    self._table_external_row = row
                    echeck = QTableWidgetItem()
                    echeck.setFlags(
                        Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsSelectable
                    )
                    echeck.setCheckState(Qt.CheckState.Checked if self.external_keep else Qt.CheckState.Unchecked)
                    echeck.setData(Qt.ItemDataRole.UserRole, ("external", obj.track_id))
                    self.track_table.setItem(row, 0, echeck)

                    eff_lang = self.external_lang_override or obj.language
                    ext_key = language_key(eff_lang, eff_lang if "-" in eff_lang else "")
                    ext_detail_parts = [
                        p
                        for p in (
                            obj.codec,
                            channel_label(obj.channels) if obj.channels else "",
                        )
                        if p
                    ]
                    if obj.sample_rate:
                        hz = float(obj.sample_rate)
                        ext_detail_parts.append(f"{hz / 1000:g} kHz" if hz >= 1000 else f"{hz:g} Hz")
                    if self.result is not None and self.result.accepted:
                        prefix = "手動微調" if self.result.manual_adjusted else "已對齊"
                        if self.result.piecewise and len(self.result.segments) >= 2:
                            ext_mark = f"{prefix} 分段 {len(self.result.segments)} 段"
                        else:
                            ext_mark = f"{prefix} --sync {self.result.sync}"
                    elif self.result is not None:
                        ext_mark = "對齊未通過"
                    else:
                        ext_mark = "待對齊"

                    type_item = QTableWidgetItem("★ 新增外部音軌")
                    type_item.setForeground(QColor("#0A84FF"))
                    ecells = [
                        (1, type_item),
                        (2, QTableWidgetItem(f"外部 #{obj.track_id}")),
                        (3, QTableWidgetItem(language_display(ext_key))),
                        (5, QTableWidgetItem(" · ".join(ext_detail_parts) or "—")),
                        (6, QTableWidgetItem(ext_mark)),
                    ]
                    for col, item in ecells:
                        item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                        self.track_table.setItem(row, col, item)

                    ext_name = obj.name if self.external_name_override is None else self.external_name_override
                    eedit = QLineEdit(ext_name)
                    eedit.setPlaceholderText("輸入合併後的新音軌名稱（如：國語配音）")
                    self._update_edit_tooltip(eedit, obj.name, ext_name)
                    eedit.textChanged.connect(
                        lambda text, orig=obj.name, widget=eedit: self._on_external_name_edited(orig, text, widget)
                    )
                    self._table_external_edit = eedit
                    self.track_table.setCellWidget(row, 4, eedit)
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

    def _on_external_name_edited(self, original: str, text: str, widget: QLineEdit) -> None:
        self.external_name_override = text
        self._update_edit_tooltip(widget, original, text)
        if self.external_name_edit.text() != text:
            self.external_name_edit.blockSignals(True)
            self.external_name_edit.setText(text)
            self.external_name_edit.blockSignals(False)
        self._refresh_track_summary()
        self._refresh_buttons()

    def _on_card_external_name_edited(self, text: str) -> None:
        self.external_name_override = text
        ext = self._selected("external")
        orig = ext.name if ext is not None else ""
        if self._table_external_edit is not None and self._table_external_edit.text() != text:
            self._table_external_edit.blockSignals(True)
            self._table_external_edit.setText(text)
            self._table_external_edit.blockSignals(False)
            self._update_edit_tooltip(self._table_external_edit, orig, text)
        self._refresh_track_summary()
        self._refresh_buttons()

    def _on_card_external_lang_changed(self) -> None:
        self.external_lang_override = str(self.external_lang_combo.currentData() or "")
        if self._table_external_row >= 0:
            ext = self._selected("external")
            eff_lang = self.external_lang_override or (ext.language if ext is not None else "")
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
        origin, track_id = tag
        checked = item.checkState() == Qt.CheckState.Checked
        movie_info = self.infos.get("movie")
        if origin == "movie" and movie_info is not None:
            for track in movie_info.all_tracks:
                if track.id == track_id:
                    track.keep = checked
                    break
        elif origin == "external":
            self.external_keep = checked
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
        ext_track = self._selected("external")
        if ext_track is None or self.external_name_override is None:
            return None
        new_name = self.external_name_override.strip()
        if new_name != (ext_track.name or "").strip():
            return new_name
        return None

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
        bits = []
        if v_total:
            bits.append(f"影片 {v_kept}/{v_total}")
        bits.append(f"原音軌 {a_kept}/{a_total}")
        if self._selected("external") is not None and self.external_keep:
            bits.append("+ 外部音軌 1")
        if s_total:
            bits.append(f"字幕 {s_kept}/{s_total}")
        renamed_count = len(self._changed_movie_track_names()) + (
            1 if (self._selected("external") is not None and self.external_keep and self._changed_external_track_name() is not None) else 0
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
        if self._selected("external") is not None:
            self.external_keep = True
        self._rebuild_track_table()
        self._refresh_buttons()

    def reset_track_names(self) -> None:
        movie_info = self.infos.get("movie")
        if movie_info is not None:
            self.movie_track_edits = {t.id: t.name for t in movie_info.all_tracks}
        ext = self._selected("external")
        self.external_name_override = ext.name if ext is not None else None
        self.external_lang_override = ""
        self.external_name_edit.blockSignals(True)
        self.external_name_edit.setText(ext.name if ext is not None else "")
        self.external_name_edit.blockSignals(False)
        self.external_lang_combo.blockSignals(True)
        self.external_lang_combo.setCurrentIndex(0)
        self.external_lang_combo.blockSignals(False)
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

    def start_align(self) -> None:
        movie = self.paths.get("movie")
        external = self.paths.get("external")
        movie_track = self._selected("movie")
        external_track = self._selected("external")
        movie_info = self.infos.get("movie")
        external_info = self.infos.get("external")
        if movie is None or external is None or movie_track is None or external_track is None:
            self._append("請先放入 MKV 和外部音軌。")
            return
        if not probe_tool(self.ffmpeg):
            QMessageBox.warning(
                self,
                "找不到 ffmpeg",
                f"找不到可用的 ffmpeg：{self.ffmpeg}\n請點右上角「設定（執行檔路徑）」指定 ffmpeg.exe。",
            )
            return
        start_mkv, start_ext, length = self.sample_span()
        hard = self.hard_align_check.isChecked()
        if not hard and length < 8:
            self.status_label.setText("比對區間至少要 8 秒。")
            self._append("比對區間至少要 8 秒。請填分鐘和秒，或按 1／5／10／30／60 分。")
            return
        short = self._sample_too_short(start_mkv, start_ext, movie_info, external_info)
        if short:
            self.status_label.setText(short)
            self._append(short)
            return
        self._clear_result()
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
        if self.align_worker is not None and self.align_worker.isRunning():
            self.align_worker.cancel()
            self.status_label.setText("正在停止…")
        if self.mux_worker is not None and self.mux_worker.isRunning():
            self.mux_worker.cancel()
            self.status_label.setText("正在停止…")
        if self.export_worker is not None and self.export_worker.isRunning():
            self.export_worker.cancel()
            self.status_label.setText("正在停止…")

    def _on_status(self, percent: int, message: str, log_it: bool) -> None:
        self.progress.setValue(percent)
        self.status_label.setText(message)
        if log_it:
            self._append(message)

    def _on_aligned(self, result: object) -> None:
        if isinstance(result, AlignResult):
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
        self._refresh_buttons()

    def _on_align_failed(self, message: str) -> None:
        self.status_label.setText(message)
        self._append(message)
        self._refresh_buttons()

    def show_result(self, result: AlignResult) -> None:
        self._auto_result = result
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
        self._render_result(result, scroll_to_ext=True)

    def _render_result(self, result: AlignResult, *, scroll_to_ext: bool = False) -> None:
        self.result = result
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
            if result.manual_adjusted:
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

    def apply_current_manual_values(self) -> None:
        if self._running():
            return
        ext_track = self._selected("external")
        track_id = ext_track.track_id if ext_track is not None else 0
        offset = self.manual_delay_spin.value() / 1000.0
        ratio = self.manual_ratio_spin.value()
        try:
            tuned = apply_manual_tuning(self._auto_result, offset, ratio, track_id, is_manual=True)
        except AlignError as exc:
            self.warning_label.setText(str(exc))
            return
        self._render_result(tuned)

    def reset_manual_tuning(self) -> None:
        if self._auto_result is None or self._running():
            return
        self.show_result(self._auto_result)

    def _clear_result(self) -> None:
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
        self.sync_edit.clear()
        self.warning_label.setText("")
        self.progress.setValue(0)
        self._refresh_buttons()

    def copy_sync(self) -> None:
        text = self.sync_edit.text().strip()
        if not text:
            return
        QApplication.clipboard().setText(text)
        self.statusBar().showMessage("已複製 mkvmerge 參數", 3000)

    # --- 重新組合與另存 MKV ---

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

        has_ext_file = self.paths.get("external") is not None
        include_ext = has_ext_file and self.external_keep
        if include_ext:
            if self.result is None or not self.result.accepted or self._selected("external") is None:
                return False
            return True

        # 未加入外部音軌：純單檔挑軌／改名模式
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

        include_ext = self.paths.get("external") is not None and self.external_keep
        external = self.paths.get("external") if include_ext else None
        ext_track = self._selected("external") if include_ext else None
        result = self.result

        try:
            suffix = validate_suffix(self.suffix_edit.text())
            output = build_output_path(movie, suffix)
        except AlignError as exc:
            QMessageBox.warning(self, "MKV 音軌對齊 & 軌道挑選", str(exc))
            return

        dialog = MuxDialog(
            output,
            movie_info,
            ext_track if include_ext else None,
            self,
            movie_edits=self.movie_track_edits,
            external_name=self.external_name_override if include_ext else None,
            external_language=self.external_lang_override if include_ext else "",
            sync_text=f"--sync {result.sync}" if (include_ext and result is not None) else "",
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return

        # 將對話框內的最新名稱與外部音軌語系同步回主畫面
        for tid, text in dialog.all_movie_edits().items():
            self.movie_track_edits[tid] = text
        if include_ext:
            raw_ext = dialog.raw_external_edit()
            if raw_ext is not None:
                self.external_name_override = raw_ext
                self.external_name_edit.blockSignals(True)
                self.external_name_edit.setText(raw_ext)
                self.external_name_edit.blockSignals(False)
            chosen_lang = dialog.external_language()
            self.external_lang_override = chosen_lang
            lang_idx = next(
                (i for i, (code, _) in enumerate(_EXTERNAL_LANG_CHOICES) if code == chosen_lang),
                0,
            )
            self.external_lang_combo.blockSignals(True)
            self.external_lang_combo.setCurrentIndex(lang_idx)
            self.external_lang_combo.blockSignals(False)
        self._rebuild_track_table()

        try:
            command = build_mux_command(
                self.mkvmerge,
                movie,
                external,
                ext_track.track_id if ext_track is not None else None,
                result.offset if (include_ext and result is not None) else 0.0,
                result.ratio if (include_ext and result is not None) else 1.0,
                output,
                movie_track_names=dialog.movie_track_names(),
                external_track_name=dialog.external_track_name() if include_ext else None,
                movie_tracks=movie_info.all_tracks,
                external_language=(dialog.external_language() or None) if include_ext else None,
            )
        except AlignError as exc:
            QMessageBox.warning(self, "MKV 音軌對齊 & 軌道挑選", str(exc))
            return

        self.settings.setValue("suffix", suffix)
        prepare = None
        if (
            include_ext
            and result is not None
            and result.piecewise
            and len(result.segments) >= 2
            and external is not None
            and ext_track is not None
        ):
            segments = list(result.segments)
            source = external
            source_track = ext_track.track_id
            names = dialog.movie_track_names()
            ext_name = dialog.external_track_name()
            ext_lang = dialog.external_language() or None
            movie_tracks = movie_info.all_tracks

            def prepare(work: str, cancel: threading.Event, log) -> list[str]:
                log("正在依共同音效錨點寫入分段時間戳…")
                aligned = render_aligned_external(
                    self.mkvmerge,
                    source,
                    source_track,
                    segments,
                    Path(work),
                    cancel=cancel,
                )
                built = build_mux_command(
                    self.mkvmerge,
                    movie,
                    aligned,
                    0,
                    0.0,
                    1.0,
                    output,
                    movie_track_names=names,
                    external_track_name=ext_name,
                    movie_tracks=movie_tracks,
                    external_language=ext_lang,
                )
                log(quote_command(built))
                return built

            self._append(segment_summary_text(result))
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

    def _can_save_audio(self) -> bool:
        if self._running():
            return False
        if self.paths.get("external") is None or self._selected("external") is None:
            return False
        if self.result is None or not self.result.accepted:
            return False
        try:
            validate_suffix(self.suffix_edit.text())
        except AlignError:
            return False
        return True

    def save_aligned_audio(self) -> None:
        if not self._can_save_audio():
            return
        if not probe_tool(self.ffmpeg):
            QMessageBox.warning(
                self,
                "找不到 ffmpeg",
                f"找不到可用的 ffmpeg：{self.ffmpeg}\n請點右上角「設定（執行檔路徑）」指定 ffmpeg.exe。",
            )
            return
        external = self.paths.get("external")
        ext_track = self._selected("external")
        ext_info = self.infos.get("external")
        result = self.result
        assert external is not None and ext_track is not None and result is not None
        try:
            suffix = validate_suffix(self.suffix_edit.text())
            output = build_audio_output_path(external, ext_track, suffix)
        except AlignError as exc:
            QMessageBox.warning(self, "另存對齊後原音軌", str(exc))
            return

        msg = (
            f"將外部音軌按 MKV 對齊後的時間重新輸出成原音軌格式（{output.suffix}）：\n"
            f"{output}\n\n"
            f"• 時間偏移：{offset_text(result.offset)}\n"
            f"• 速度比：{ratio_text(result.ratio, result.ratio_num, result.ratio_den)}\n"
            f"原始檔案不會被修改，確定要開始輸出嗎？"
        )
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
            external,
            ext_track,
            result.offset,
            result.ratio,
            output,
            duration_s=None if ext_info is None else ext_info.duration_s,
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
        return align_busy or mux_busy or export_busy

    def _refresh_buttons(self) -> None:
        if not hasattr(self, "start_button"):
            return
        running = self._running()
        has_movie = self.infos.get("movie") is not None
        ready = (
            self._selected("movie") is not None
            and self._selected("external") is not None
            and not running
        )
        self.start_button.setEnabled(ready)
        self.stop_button.setEnabled(running)
        if self.clear_external_button is not None:
            self.clear_external_button.setEnabled(self.paths.get("external") is not None and not running)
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
        can_manual = (self._selected("external") is not None or self.result is not None) and not running
        self.manual_delay_spin.setEnabled(can_manual)
        self.manual_ratio_spin.setEnabled(can_manual)
        self.manual_ratio_preset.setEnabled(can_manual)
        self.apply_manual_btn.setEnabled(can_manual)
        for nbtn in self._manual_nudge_btns:
            nbtn.setEnabled(can_manual)
        self.reset_manual_btn.setEnabled(
            can_manual and self._auto_result is not None and self.result is not None and self.result.manual_adjusted
        )
        if self.paths.get("external") is not None and self.external_keep:
            self.save_button.setText("加入外部音軌並另存 MKV")
        else:
            self.save_button.setText("重新組合並另存 MKV")
        self.save_audio_button.setEnabled(self._can_save_audio())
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
