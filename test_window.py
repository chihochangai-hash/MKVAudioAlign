"""視窗離屏測試。不開啟真實桌面。"""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtWidgets import QApplication, QComboBox, QLineEdit, QScrollArea

from align_logic import (
    AlignResult,
    AlignSegment,
    AudioTrack,
    CheckpointResult,
    MediaInfo,
    SubtitleTrack,
    TrackInfo,
)
from align_app import LanguageRuleDialog, MainWindow, MuxDialog, SettingsDialog

APP = QApplication.instance() or QApplication([])


def _track(track_id: int, language: str, name: str) -> AudioTrack:
    return AudioTrack(track_id, track_id, "AAC", language, name, 2, 48000, track_id == 0)


def _result(accepted: bool) -> AlignResult:
    return AlignResult(
        offset=1.25,
        ratio=25 / 24,
        score=0.66,
        prominence=0.2,
        window_seconds=300,
        accepted=accepted,
        overlap_seconds=280,
        band_scores={"low": 0.7, "high": 0.4, "flux": 0.5},
        speech_score=0.05,
        delay_ms=1250,
        ratio_num=25,
        ratio_den=24,
        sync="0:1250,25/24",
        notes=["前 1 分鐘沒有穩定重合，改比對前 5 分鐘。", "前 5 分鐘對上了。"],
        anchor_scores=(0.4, 0.4),
        reason="",
    )


class WindowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = tempfile.TemporaryDirectory()
        self.root = Path(self.folder.name)
        self.window = MainWindow(settings_path=str(self.root / "settings.ini"))

    def tearDown(self) -> None:
        self.window.close()
        self.window.deleteLater()
        APP.processEvents()
        self.folder.cleanup()

    def _wheel(self, widget, notches: int) -> None:
        center = widget.rect().center()
        event = QWheelEvent(
            QPointF(center),
            QPointF(widget.mapToGlobal(center)),
            QPoint(0, 0),
            QPoint(0, notches * 120),
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.NoScrollPhase,
            False,
        )
        QApplication.sendEvent(widget, event)
        APP.processEvents()

    def test_wheel_scrolls_page_without_changing_values(self) -> None:
        self.window.show()
        self.window.resize(1100, 460)
        APP.processEvents()
        scroll = self.window.findChild(QScrollArea, "pageScroll")
        assert scroll is not None
        self.assertLess(scroll.widget().sizeHint().height(), 980)
        spin = self.window.sample_len_min
        target = spin.lineEdit() if spin.lineEdit() is not None else spin
        spin.clearFocus()
        before = spin.value()
        bar = scroll.verticalScrollBar()
        self.assertGreater(bar.maximum(), bar.minimum())
        start = bar.value()
        self._wheel(target, -1)
        self.assertEqual(spin.value(), before)
        self.assertGreater(bar.value(), start)
        combo = self.window.manual_ratio_preset
        combo.setEnabled(True)
        combo.clearFocus()
        index = combo.currentIndex()
        self._wheel(combo, -1)
        self.assertEqual(combo.currentIndex(), index)
        spin.setFocus(Qt.FocusReason.MouseFocusReason)
        APP.processEvents()
        focused = spin.lineEdit() if spin.lineEdit() is not None else spin
        self._wheel(focused, 1)
        self.assertNotEqual(spin.value(), before)

    def test_subtitle_explains_dub_alignment(self) -> None:
        text = self.window.findChild(type(self.window.status_label), "subtitle")
        labels = [widget.text() for widget in self.window.findChildren(type(self.window.status_label))]
        blob = "\n".join(labels)
        self.assertIn("背景音樂", blob)
        self.assertIn("口白", blob)
        self.assertIsNotNone(text)

    def test_drop_assigns_mkv_and_audio(self) -> None:
        movie = self.root / "Movie.mkv"
        dub = self.root / "dub.wav"
        movie.write_bytes(b"")
        dub.write_bytes(b"")
        self.window.take_paths([dub, movie])
        self.assertEqual(self.window.paths["movie"], movie)
        self.assertEqual(self.window.paths["external"], dub)
        self.assertIn("Movie.mkv", self.window.movie_path_label.text())
        self.assertIn("dub.wav", self.window.external_path_label.text())

    def test_apply_media_enables_start_and_result(self) -> None:
        movie = self.root / "Movie.mkv"
        dub = self.root / "dub.wav"
        movie.write_bytes(b"")
        dub.write_bytes(b"")
        self.window.apply_media(
            "movie",
            MediaInfo(movie, [_track(0, "eng", "English"), _track(1, "jpn", "Japanese")], 120.0),
        )
        self.window.apply_media(
            "external",
            MediaInfo(dub, [_track(0, "chi", "中文")], 110.0),
        )
        self.assertTrue(self.window.start_button.isEnabled())
        self.assertEqual(self.window.movie_combo.count(), 2)
        self.assertIn("英語", self.window.movie_combo.itemText(0))
        self.assertIn("中文", self.window.external_combo.itemText(0))
        self.window.show_result(_result(True))
        self.assertIn("+1.250", self.window.offset_value.text())
        self.assertIn("25/24", self.window.ratio_value.text())
        self.assertIn("前 5 分鐘", self.window.window_value.text())
        self.assertIn("--sync 0:1250,25/24", self.window.sync_edit.text())
        self.assertIn("口白帶", self.window.band_value.text())
        self.assertTrue(self.window.save_button.isEnabled())
        self.assertTrue(self.window.save_audio_button.isEnabled())
        self.assertTrue(self.window.export_condition_button.isEnabled())
        self.window.show_result(_result(False))
        self.assertFalse(self.window.save_button.isEnabled())
        self.assertFalse(self.window.save_audio_button.isEnabled())
        self.assertFalse(self.window.export_condition_button.isEnabled())
        self.assertIn("沒有把握", self.window.warning_label.text())

    def test_piecewise_result_shows_each_span(self) -> None:
        result = _result(True)
        result.piecewise = True
        result.segments = [
            AlignSegment(0.0, 600.0, 1.25, 1.0, 1, 1),
            AlignSegment(600.0, 1200.0, 1.25, 25 / 24, 25, 24),
        ]
        self.window.show_result(result)
        self.assertIn("多區段", self.window.formula_value.text())
        self.assertIn("多區段", self.window.checkpoint_value.text())
        self.assertIn("共同音效錨點", self.window.checkpoint_value.text())
        self.assertIn("25/24", self.window.formula_value.text())
        self.assertIn("10:00", self.window.sync_edit.text())
        self.assertIn("分成 2 段", self.window.warning_label.text())

    def test_hard_align_uses_the_whole_span(self) -> None:
        self.assertFalse(self.window.hard_align_check.isChecked())
        self.assertTrue(self.window.sample_len_min.isEnabled())
        self.window.hard_align_check.setChecked(True)
        self.assertFalse(self.window.sample_len_min.isEnabled())
        self.assertFalse(self.window.sample_preset_buttons[10].isEnabled())
        self.assertIn("結尾", self.window.sample_hint.text())
        self.window.settings.sync()
        again = MainWindow(settings_path=str(self.root / "settings.ini"))
        try:
            self.assertTrue(again.hard_align_check.isChecked())
            self.assertFalse(again.sample_len_sec.isEnabled())
        finally:
            again.close()
            again.deleteLater()
            APP.processEvents()

    def test_sample_span_is_typed_and_presets_fill_it(self) -> None:
        self.assertEqual(self.window.sample_span(), (0.0, 0.0, 300.0))
        self.window.sample_preset_buttons[10].click()
        self.assertEqual(self.window.sample_len_min.value(), 10)
        self.assertEqual(self.window.sample_len_sec.value(), 0)
        self.window.sample_mkv_min.setValue(5)
        self.window.sample_mkv_sec.setValue(30)
        self.window.sample_ext_min.setValue(0)
        self.window.sample_ext_sec.setValue(0)
        self.window.sample_len_min.setValue(12)
        self.window.sample_len_sec.setValue(15)
        self.assertEqual(self.window.sample_span(), (330.0, 0.0, 735.0))
        self.assertEqual(self.window.sample_hint.text(), "")
        self.window.sample_len_min.setValue(0)
        self.window.sample_len_sec.setValue(3)
        self.assertIn("至少要 8 秒", self.window.sample_hint.text())
        self.window.settings.sync()
        again = MainWindow(settings_path=str(self.root / "settings.ini"))
        try:
            self.assertEqual(again.sample_mkv_min.value(), 5)
            self.assertEqual(again.sample_mkv_sec.value(), 30)
            self.assertEqual(again.sample_len_min.value(), 0)
            self.assertEqual(again.sample_len_sec.value(), 3)
        finally:
            again.close()
            again.deleteLater()
            APP.processEvents()

    def test_empty_file_reports_identify_error(self) -> None:
        movie = self.root / "empty.mkv"
        movie.write_bytes(b"not a real mkv")
        self.window.take_paths([movie], "movie")
        deadline = time.time() + 20
        while time.time() < deadline:
            APP.processEvents()
            if self.window.movie_note.text() and "讀取軌道" not in self.window.movie_note.text():
                break
            time.sleep(0.05)
        APP.processEvents()
        self.assertTrue(self.window.movie_note.text())
        self.assertNotIn("讀取軌道", self.window.movie_note.text())
        self.assertFalse(self.window.start_button.isEnabled())

    def test_mux_dialog_edits_audio_and_subtitle_names(self) -> None:
        movie = self.root / "Movie.mkv"
        output = self.root / "Movie_aligned.mkv"
        movie_info = MediaInfo(
            movie,
            [_track(0, "eng", "English"), _track(1, "jpn", "Japanese")],
            120.0,
            subtitles=[SubtitleTrack(2, "SubRip/SRT", "chi", "Old Sub", True)],
        )
        ext_track = _track(0, "chi", "Dub")
        dialog = MuxDialog(output, movie_info, ext_track, self.window)
        edits = dialog.findChildren(QLineEdit)
        self.assertEqual([e.text() for e in edits], ["English", "Japanese", "Dub", "Old Sub"])
        # 只改第 1 條音軌（清空）、外部音軌、以及字幕名稱；第 2 條音軌保持原樣
        edits[0].setText("")
        edits[2].setText("國語配音")
        edits[3].setText("繁體中文")
        self.assertEqual(dialog.movie_track_names(), {0: "", 2: "繁體中文"})
        self.assertEqual(dialog.external_track_name(), "國語配音")
        dialog.deleteLater()

    def test_single_mkv_track_picker_and_inline_rename(self) -> None:
        movie = self.root / "Anime.mkv"
        movie.write_bytes(b"")
        info = MediaInfo(
            movie,
            [_track(0, "eng", "English"), _track(1, "jpn", "Japanese")],
            120.0,
            subtitles=[
                SubtitleTrack(2, "SubRip/SRT", "eng", "English Sub", True),
                SubtitleTrack(3, "SubRip/SRT", "chi", "Traditional", False),
            ],
        )
        self.window.apply_media("movie", info)
        self.assertEqual(self.window.suffix_edit.text(), "_kept")
        # 尚未移除或改名時不啟用另存
        self.assertFalse(self.window.save_button.isEnabled())
        self.assertEqual(self.window.track_table.rowCount(), 4)

        # 套用「只留日語音軌 + 中文字幕」快篩
        self.window.apply_track_preset("ja-zh")
        kept = [t.id for t in info.all_tracks if t.keep]
        self.assertEqual(kept, [1, 3])
        self.assertTrue(self.window.save_button.isEnabled())

        # 直接在軌道表格的 QLineEdit 修改留下的音軌與字幕名稱
        jp_edit = self.window.track_table.cellWidget(1, 4)
        zh_edit = self.window.track_table.cellWidget(3, 4)
        assert isinstance(jp_edit, QLineEdit) and isinstance(zh_edit, QLineEdit)
        jp_edit.setText("日語原音")
        zh_edit.setText("繁體中文")
        self.assertEqual(self.window._changed_movie_track_names(), {1: "日語原音", 3: "繁體中文"})

    def test_language_rule_dialog_separates_same_lang_by_name(self) -> None:
        tracks = [
            TrackInfo(0, "audio", "AAC", language="chi", name="台灣配音"),
            TrackInfo(1, "audio", "AAC", language="chi", name="粵語配音"),
        ]
        dialog = LanguageRuleDialog(tracks, parent=self.window)
        dialog.mode_remove.setChecked(True)
        for idx in range(dialog.audio_names.count()):
            item = dialog.audio_names.item(idx)
            if "粵語配音" in item.text():
                item.setCheckState(dialog.audio_names.item(idx).checkState().__class__.Checked)
        dialog._apply_and_accept()
        self.assertTrue(tracks[0].keep)
        self.assertFalse(tracks[1].keep)
        dialog.deleteLater()

    def test_settings_dialog_probes_external_executables(self) -> None:
        dialog = SettingsDialog(self.window.mkvmerge, self.window.ffmpeg, self.window)
        self.assertEqual(dialog.mkvmerge_path(), self.window.mkvmerge)
        self.assertEqual(dialog.ffmpeg_path(), self.window.ffmpeg)
        self.assertIn("可用", dialog.mkvmerge_status.text())
        self.assertIn("可用", dialog.ffmpeg_status.text())
        dialog.deleteLater()

    def test_external_audio_rename_synced_between_card_table_and_mux_dialog(self) -> None:
        movie = self.root / "Movie.mkv"
        dub = self.root / "dub.wav"
        movie.write_bytes(b"")
        dub.write_bytes(b"")
        movie_info = MediaInfo(
            movie,
            [_track(0, "jpn", "Japanese")],
            120.0,
            subtitles=[
                SubtitleTrack(1, "SubRip/SRT", "chi", "Sub 1", True),
                SubtitleTrack(2, "SubRip/SRT", "eng", "Sub 2", False),
            ],
        )
        ext_info = MediaInfo(dub, [_track(0, "und", "")], 118.0)
        self.window.apply_media("movie", movie_info)
        self.window.apply_media("external", ext_info)
        self.window.show_result(_result(True))

        # 外部音軌在軌道表中必須緊接在原音軌之後（第 1 列，位於所有字幕第 2、3 列之前）
        self.assertEqual(self.window._table_external_row, 1)
        type_cell = self.window.track_table.item(1, 1)
        assert type_cell is not None
        self.assertIn("新增外部音軌", type_cell.text())

        # 在外部音軌卡片輸入合併名稱，軌道表中的 QLineEdit 會即時同步
        self.window.external_name_edit.setText("國語配音")
        table_ext_edit = self.window.track_table.cellWidget(1, 4)
        assert isinstance(table_ext_edit, QLineEdit)
        self.assertEqual(table_ext_edit.text(), "國語配音")

        # 反過來在軌道表修改外部音軌名稱，卡片與 MuxDialog 也會同步帶入
        table_ext_edit.setText("台灣國語配音")
        self.assertEqual(self.window.external_name_edit.text(), "台灣國語配音")
        self.assertEqual(self.window._changed_external_track_name(), "台灣國語配音")

        dialog = MuxDialog(
            self.root / "Movie_aligned.mkv",
            movie_info,
            ext_info.tracks[0],
            self.window,
            movie_edits=self.window.movie_track_edits,
            external_name=self.window.external_name_override,
            external_language="zh-Hant",
            sync_text="--sync 0:1250,25/24",
        )
        self.assertEqual(dialog.external_track_name(), "台灣國語配音")
        self.assertEqual(dialog.external_language(), "zh-Hant")
        dialog.deleteLater()

    def test_manual_fine_tuning_updates_sync_and_checkpoints_and_resets(self) -> None:
        movie = self.root / "Movie.mkv"
        dub = self.root / "dub.wav"
        movie.write_bytes(b"")
        dub.write_bytes(b"")
        self.window.apply_media("movie", MediaInfo(movie, [_track(0, "jpn", "JP")], 1200.0))
        self.window.apply_media("external", MediaInfo(dub, [_track(0, "chi", "ZH")], 1200.0))
        res = _result(True)
        res.checkpoints = [
            CheckpointResult("頭段", 50.0, 1.25 + (25 / 24) * 50.0, 0.72, 0.0, True),
            CheckpointResult("尾段", 1000.0, 1.25 + (25 / 24) * 1000.0, 0.75, 0.0, True),
        ]
        res.max_drift_ms = 0.0
        self.window.show_result(res)
        self.assertEqual(self.window.manual_delay_spin.value(), 1250)
        self.assertFalse(self.window.reset_manual_btn.isEnabled())

        # 微調延遲 +50ms（按鈕 -100 再 +100，並直接設 1300）與速度比改為 1.001 (1001/1000)
        self.window.nudge_manual_delay(50)
        self.assertEqual(self.window.manual_delay_spin.value(), 1300)
        self.assertIn("--sync 0:1300,25/24", self.window.sync_edit.text())
        self.assertIn("手動微調", self.window.offset_value.text())
        self.assertIn("-50ms", self.window.checkpoint_value.text())
        self.assertTrue(self.window.reset_manual_btn.isEnabled())

        self.window.manual_ratio_spin.setValue(1001 / 1000)
        self.assertIn("--sync 0:1300,1001/1000", self.window.sync_edit.text())

        # 按「還原自動值」應完整回到原始對齊結果
        self.window.reset_manual_tuning()
        self.assertEqual(self.window.manual_delay_spin.value(), 1250)
        self.assertIn("--sync 0:1250,25/24", self.window.sync_edit.text())
        self.assertNotIn("手動微調", self.window.offset_value.text())
        self.assertFalse(self.window.reset_manual_btn.isEnabled())

    def test_manual_analysis_buttons_need_both_tracks_and_keep_auto_result(self) -> None:
        self.assertEqual(self.window.check_manual_btn.text(), "檢查前中後")
        self.assertEqual(self.window.lock_ratio_btn.text(), "同速重算延遲")
        self.assertFalse(self.window.check_manual_btn.isEnabled())
        self.assertFalse(self.window.lock_ratio_btn.isEnabled())
        movie = self.root / "Movie.mkv"
        dub = self.root / "dub.wav"
        movie.write_bytes(b"")
        dub.write_bytes(b"")
        self.window.apply_media("movie", MediaInfo(movie, [_track(0, "jpn", "JP")], 1200.0))
        self.assertFalse(self.window.check_manual_btn.isEnabled())
        self.window.apply_media("external", MediaInfo(dub, [_track(0, "chi", "ZH")], 1200.0))
        self.assertTrue(self.window.check_manual_btn.isEnabled())
        self.assertTrue(self.window.lock_ratio_btn.isEnabled())

        res = _result(True)
        self.window.show_result(res)
        checked = _result(True)
        checked.manual_adjusted = True
        checked.checked_manual = True
        checked.checkpoints = [
            CheckpointResult("頭段", 40.0, 1.25 + (25 / 24) * 40.0, 0.8, 12.0, True),
            CheckpointResult("中段", 200.0, 1.25 + (25 / 24) * 200.0, 0.8, -8.0, True),
            CheckpointResult("尾段", 400.0, 1.25 + (25 / 24) * 400.0, 0.8, 30.0, True),
        ]
        self.window._sync_manual_spins(checked)
        self.window._render_result(checked)
        self.assertIn("這組數字沒有被改掉", self.window.status_label.text())
        self.assertIn("手動值波形檢查", self.window.checkpoint_value.text())
        self.assertIn("頭段差", self.window.checkpoint_value.text())
        self.assertEqual(self.window._auto_result.delay_ms, 1250)
        self.assertFalse(self.window._auto_result.checked_manual)
        self.window.reset_manual_tuning()
        self.assertEqual(self.window.manual_delay_spin.value(), 1250)
        self.assertNotIn("手動微調", self.window.offset_value.text())

        locked = _result(True)
        locked.ratio = 1.0
        locked.ratio_num = 1
        locked.ratio_den = 1
        locked.offset = 0.5
        locked.delay_ms = 500
        locked.sync = "0:500,1/1"
        locked.manual_adjusted = True
        locked.checked_manual = True
        locked.ratio_locked = True
        locked.checkpoints = list(checked.checkpoints)
        self.window._render_result(locked)
        self.assertIn("速度比已固定為 1", self.window.status_label.text())
        self.assertIn("前中後的時間差", self.window.status_label.text())
        self.assertEqual(self.window._auto_result.delay_ms, 1250)

        rejected = _result(False)
        rejected.ratio_locked = True
        rejected.checked_manual = True
        self.window._render_result(rejected)
        self.assertIn("沒有把握", self.window.warning_label.text())
        self.assertNotIn("速度比已固定為 1", self.window.status_label.text())

    def test_multi_external_sources_same_mkv_realign_and_subtitle_sync(self) -> None:
        movie = self.root / "Movie.mkv"
        other_mkv = self.root / "Other.mkv"
        dub_ac3 = self.root / "dub.ac3"
        ext_srt = self.root / "zh.srt"
        for p in (movie, other_mkv, dub_ac3, ext_srt):
            p.write_bytes(b"")

        movie_info = MediaInfo(
            movie,
            [_track(0, "jpn", "Japanese"), _track(1, "chi", "Old Dub")],
            120.0,
            subtitles=[SubtitleTrack(2, "SubRip/SRT", "chi", "Orig Sub", True)],
        )
        other_info = MediaInfo(
            other_mkv,
            [_track(0, "yue", "Cantonese")],
            120.0,
            subtitles=[SubtitleTrack(1, "SubRip/SRT", "chi", "Other Sub", False)],
        )
        dub_info = MediaInfo(dub_ac3, [_track(0, "chi", "Mandarin")], 120.0)

        self.window.apply_media("movie", movie_info)
        src1 = self.window.add_external_media(dub_info)
        src2 = self.window.add_external_media(other_info)
        src3 = self.window.add_current_movie_as_source()
        assert src3 is not None

        self.assertEqual(len(self.window.external_sources), 3)
        self.assertEqual(self.window.external_list.count(), 3)
        # 原 MKV 內軌自動避開參考音軌 #0，選到 #1
        self.assertEqual(src3.selected_track().track_id, 1)  # type: ignore[union-attr]
        self.assertTrue(self.window.start_button.isEnabled())
        # Other.mkv 內含的字幕應自動掛載並跟隨 src2
        self.assertEqual(len(self.window.external_subtitles), 1)
        self.assertEqual(self.window.external_subtitles[0].source_uid, src2.uid)

        # 再加入獨立外部字幕 zh.srt，預設跟隨目前選中的 src3，我們改為跟隨 src1
        esub = self.window.add_external_subtitle(
            ext_srt, SubtitleTrack(0, "SubRip/SRT", "chi", "ZH SRT", False), source_uid=src1.uid
        )
        self.assertEqual(len(self.window.external_subtitles), 2)

        # 尚未全部對齊時不能另存
        self.assertFalse(self.window._can_save())

        # 分別設定 src1 與 src2 的對齊結果，並取消勾選未對齊的 src3
        self.window.external_list.setCurrentRow(0)
        res1 = _result(True)
        self.window.show_result(res1)
        self.window.external_list.setCurrentRow(1)
        res2 = _result(True)
        res2.offset = -0.5
        res2.delay_ms = -500
        res2.ratio = 1.0
        res2.ratio_num = 1
        res2.ratio_den = 1
        res2.sync = "0:-500"
        self.window.show_result(res2)

        # 切換回 src1 應還原 src1 的 +1.250 秒顯示
        self.window.external_list.setCurrentRow(0)
        self.assertIn("+1.250", self.window.offset_value.text())
        self.window.external_list.setCurrentRow(1)
        self.assertIn("-0.500", self.window.offset_value.text())

        # 取消保留 src3 後，src1、src2 與跟隨它們的兩條字幕皆已對齊，應可另存
        src3.keep = False
        self.window._refresh_buttons()
        self.assertTrue(self.window._can_save())

        # 驗證 MuxDialog 多音軌 + 多字幕同步顯示與回傳結果
        dialog = MuxDialog(
            self.root / "Movie_aligned.mkv",
            movie_info,
            None,
            self.window,
            movie_edits=self.window.movie_track_edits,
            external_sources=[src1, src2],
            external_subtitles=[
                (self.window.external_subtitles[0], "套用 Other.mkv (-500ms, 1/1)"),
                (esub, "套用 dub.ac3 (+1250ms, 25/24)"),
            ],
            movie_sub_sync_labels={2: "套用 dub.ac3 (+1250ms, 25/24)"},
        )
        self.assertEqual(len(dialog.external_results()), 2)
        self.assertEqual(len(dialog.subtitle_results()), 2)
        dialog.deleteLater()

    def test_same_file_checkbox_and_apply_card_sync_in_track_table(self) -> None:
        from PySide6.QtCore import Qt

        movie = self.root / "Movie.mkv"
        dub2 = self.root / "dub2.ac3"
        movie.write_bytes(b"")
        dub2.write_bytes(b"")
        movie_info = MediaInfo(
            movie,
            [_track(0, "jpn", "JP"), _track(1, "chi", "TW"), _track(2, "yue", "HK")],
            120.0,
            subtitles=[SubtitleTrack(3, "SubRip/SRT", "chi", "ZH Sub", True)],
        )
        self.window.apply_media("movie", movie_info)
        self.assertTrue(self.window.same_file_realign_check.isEnabled())
        self.assertFalse(self.window.same_file_realign_check.isChecked())
        self.assertEqual(self.window.track_table.rowCount(), 4)

        # 勾選「同檔內音軌重新對齊」：自動列出非參考內軌 #1 與 #2 供勾選，且下方軌道表不新增重複音軌（仍為 4 列）
        self.window.same_file_realign_check.setChecked(True)
        self.assertEqual(len(self.window.external_sources), 2)
        src1, src2_in = self.window.external_sources
        self.assertTrue(src1.in_place and src2_in.in_place)
        self.assertEqual(src1.selected_track().track_id, 1)  # type: ignore[union-attr]
        self.assertEqual(src2_in.selected_track().track_id, 2)  # type: ignore[union-attr]
        self.assertEqual(self.window.track_table.rowCount(), 4)
        self.assertEqual(self.window.movie_track_sync_source.get(1), src1.uid)
        self.assertEqual(self.window.movie_track_sync_source.get(2), src2_in.uid)
        self.assertTrue(self.window.start_button.isEnabled())

        # 在右側清單取消勾選同檔內軌 #2：解除原軌 #2 綁定，只對齊 #1 即可另存
        self.window.external_list.item(1).setCheckState(Qt.CheckState.Unchecked)
        self.assertFalse(src2_in.realign_selected)
        self.assertIsNone(self.window.movie_track_sync_source.get(2))

        # 對齊來源 #1（同檔 #1）完成後即可直接另存，且原軌 #1 後方直接帶上新參數
        self.window.external_list.setCurrentRow(0)
        self.window.show_result(_result(True))
        self.assertTrue(self.window._can_save())
        row_movie_a1_combo = self.window.track_table.cellWidget(1, 6)
        assert isinstance(row_movie_a1_combo, QComboBox)
        self.assertIn("來源 #1", row_movie_a1_combo.currentText())
        self.assertIn("+1250ms", row_movie_a1_combo.currentText())

        # 原軌 #2 也可直接從後方選單套用「來源 #1」的對齊數據
        row_movie_a2_combo = self.window.track_table.cellWidget(2, 6)
        assert isinstance(row_movie_a2_combo, QComboBox)
        idx_a2 = next(
            i for i in range(row_movie_a2_combo.count()) if row_movie_a2_combo.itemData(i) == src1.uid
        )
        row_movie_a2_combo.setCurrentIndex(idx_a2)
        self.assertEqual(self.window.movie_track_sync_source.get(2), src1.uid)

        # 再加入外部檔案 dub2.ac3（來源 #3，未自行對齊），讓它借用來源 #1 的對齊數據
        ext_src = self.window.add_external_media(MediaInfo(dub2, [_track(0, "chi", "Dub2")], 120.0))
        self.assertEqual(self.window.track_table.rowCount(), 5)  # 4 原軌 + 1 外部音軌（不含同檔重對齊列）
        self.assertFalse(self.window._can_save())
        row_ext = self.window._table_ext_rows[ext_src.uid]
        row_ext_combo = self.window.track_table.cellWidget(row_ext, 6)
        assert isinstance(row_ext_combo, QComboBox)
        idx_ext = next(
            i for i in range(row_ext_combo.count()) if row_ext_combo.itemData(i) == src1.uid
        )
        row_ext_combo.setCurrentIndex(idx_ext)
        self.assertEqual(ext_src.sync_source_uid, src1.uid)
        resolved = self.window._resolve_external_audio_sync(ext_src)
        assert resolved is not None
        self.assertAlmostEqual(resolved[0], 1.25, places=4)
        self.assertTrue(self.window._can_save())

        # 取消勾選「同檔內音軌重新對齊」應移除所有同檔來源並清除指向它們的綁定，只保留外部 dub2.ac3
        self.window.same_file_realign_check.setChecked(False)
        self.assertEqual(len(self.window.external_sources), 1)
        self.assertEqual(self.window.external_sources[0].uid, ext_src.uid)
        self.assertIsNone(self.window.movie_track_sync_source.get(1))
        self.assertIsNone(self.window.movie_track_sync_source.get(2))
        self.assertIsNone(ext_src.sync_source_uid)


    def _three_track_window(self):
        movie = self.root / "Movie.mkv"
        movie.write_bytes(b"")
        movie_info = MediaInfo(
            movie,
            [_track(0, "jpn", "JP"), _track(1, "chi", "TW"), _track(2, "yue", "HK")],
            120.0,
            subtitles=[SubtitleTrack(3, "SubRip/SRT", "chi", "ZH Sub", True)],
        )
        self.window.apply_media("movie", movie_info)
        self.window.same_file_realign_check.setChecked(True)
        return movie_info

    def test_same_file_checks_survive_reference_change(self) -> None:
        from PySide6.QtCore import Qt

        self._three_track_window()
        w = self.window
        self.assertEqual([s.selected_track().track_id for s in w.external_sources], [1, 2])  # type: ignore[union-attr]
        w.external_list.item(1).setCheckState(Qt.CheckState.Unchecked)  # 取消勾選 #2
        # 把左側參考音軌改成 #1：清單改列 #0、#2，#2 仍是未勾選，#0 預設勾選，舊結果清除
        w.external_sources[0].result = _result(True)
        w.movie_combo.setCurrentIndex(1)
        self.assertEqual([s.selected_track().track_id for s in w.external_sources], [0, 2])  # type: ignore[union-attr]
        self.assertEqual([s.realign_selected for s in w.external_sources], [True, False])
        self.assertTrue(all(s.result is None for s in w.external_sources))
        self.assertEqual(w.movie_track_sync_source.get(0), w.external_sources[0].uid)
        self.assertIsNone(w.movie_track_sync_source.get(2))
        self.assertIn("參考音軌（左）", w.reference_label.text())
        self.assertIn("#1", w.reference_label.text())
        # 改回 #0：#1 勾選、#2 仍未勾選
        w.movie_combo.setCurrentIndex(0)
        self.assertEqual([s.realign_selected for s in w.external_sources], [True, False])
        self.assertEqual([s.selected_track().track_id for s in w.external_sources], [1, 2])  # type: ignore[union-attr]

    def test_same_file_realign_overwrites_alignment_data(self) -> None:
        self._three_track_window()
        w = self.window
        src1, src2 = w.external_sources
        # 先前曾手動讓原軌 #1 套用「來源 #2」的數據
        res_old = _result(True)
        res_old.offset, res_old.delay_ms, res_old.sync = -0.5, -500, "2:-500,25/24"
        src2.result = res_old
        w.movie_track_sync_source[1] = src2.uid
        src1.sync_source_uid = src2.uid
        # 重新對齊 #1 完成：原軌 #1 改回使用自己的新數據
        res_new = _result(True)
        w._aligning_ext_uid = src1.uid
        w._on_aligned(res_new)
        self.assertEqual(w.movie_track_sync_source.get(1), src1.uid)
        self.assertIsNone(src1.sync_source_uid)
        resolved = w._resolve_subtitle_sync(w.movie_track_sync_source.get(1))
        assert resolved is not None
        self.assertAlmostEqual(resolved[0], 1.25, places=4)
        combo = w.track_table.cellWidget(1, 6)
        assert isinstance(combo, QComboBox)
        self.assertIn("+1250ms", combo.currentText())
        # 第二次重新對齊 → 同一條音軌的數據被新結果覆蓋
        res_again = _result(True)
        res_again.offset, res_again.delay_ms, res_again.sync = 0.4, 400, "1:400,25/24"
        w._aligning_ext_uid = src1.uid
        w._on_aligned(res_again)
        combo = w.track_table.cellWidget(1, 6)
        assert isinstance(combo, QComboBox)
        self.assertIn("+400ms", combo.currentText())
        self.assertNotIn("+1250ms", combo.currentText())

    def test_single_align_button_runs_checked_same_file_tracks(self) -> None:
        from PySide6.QtCore import Qt

        self._three_track_window()
        w = self.window
        self.assertFalse(hasattr(w, "align_all_button"))
        started: list[int] = []
        w._start_align_source = lambda src: started.append(src.uid)  # type: ignore[method-assign]
        self.assertEqual(w.start_button.text(), "對齊（2）")
        self.assertTrue(w.start_button.isEnabled())
        w.external_list.item(0).setCheckState(Qt.CheckState.Unchecked)
        self.assertEqual(w.start_button.text(), "對齊（1）")
        w.start_align_all()
        self.assertEqual(started, [w.external_sources[1].uid])
        self.assertEqual(w._align_queue, [])
        # 全不選：按鈕停用，直接呼叫也不會開始
        started.clear()
        w._set_all_in_place(False)
        self.assertFalse(w.start_button.isEnabled())
        self.assertEqual(w.start_button.text(), "對齊")
        w.start_align_all()
        self.assertEqual(started, [])
        self.assertIn("勾選", w.status_label.text())
        # 全選後兩條依序排隊，並寫下參考音軌說明
        w._set_all_in_place(True)
        w.start_align_all()
        self.assertEqual(started, [w.external_sources[0].uid])
        self.assertEqual(w._align_queue, [w.external_sources[1].uid])
        self.assertIn("同檔內音軌對齊：以", w.log.toPlainText())
        self.assertTrue(w._in_place_run)

    def test_single_align_button_includes_external_and_checked_same_file_tracks(self) -> None:
        from PySide6.QtCore import Qt

        self._three_track_window()
        w = self.window
        started: list[int] = []
        w._start_align_source = lambda src: started.append(src.uid)  # type: ignore[method-assign]
        dub = self.root / "dub.ac3"
        dub.write_bytes(b"")
        ext = w.add_external_media(MediaInfo(dub, [_track(0, "chi", "Dub")], 120.0))
        # 2 條同檔內音軌 + 1 條外部
        self.assertEqual(w.start_button.text(), "對齊（3）")
        # 取消勾選同檔內軌 #1：只剩同檔 #2 + 外部
        w.external_list.item(0).setCheckState(Qt.CheckState.Unchecked)
        self.assertEqual(w.start_button.text(), "對齊（2）")
        w.start_align_all()
        self.assertEqual(started, [w.external_sources[1].uid])
        self.assertEqual(w._align_queue, [ext.uid])

    def test_loading_another_movie_drops_stale_same_file_sources(self) -> None:
        self._three_track_window()
        w = self.window
        self.assertEqual(len(w.external_sources), 2)
        other = self.root / "Other.mkv"
        other.write_bytes(b"")
        w.apply_media("movie", MediaInfo(other, [_track(0, "jpn", "A"), _track(1, "chi", "B")], 60.0))
        self.assertEqual(w.external_sources, [])
        self.assertFalse(w.same_file_realign_check.isChecked())
        self.assertEqual(w.movie_track_sync_source, {})

    def test_in_place_summary_lists_each_track(self) -> None:
        self._three_track_window()
        w = self.window
        src1, src2 = w.external_sources
        src1.result = _result(True)
        bad = _result(False)
        src2.result = bad
        w._in_place_run = True
        w._report_in_place_summary()
        log = w.log.toPlainText()
        self.assertIn("#1：延遲 +1250 ms", log)
        self.assertIn("#2：沒有穩定重合", log)
        self.assertIn("1 條成功", w.status_label.text())
        self.assertIn("1 條未通過", w.status_label.text())
        self.assertFalse(w._in_place_run)

    def test_right_panel_widgets_exist_and_do_not_force_width(self) -> None:
        w = self.window
        self.assertTrue(w.external_card.minimumSizeHint().width() < 520)
        self.assertTrue(w.movie_card.minimumSizeHint().width() < 420)
        self.assertEqual(w.reference_label.text(), "參考音軌（左）：尚未載入 MKV")


if __name__ == "__main__":
    unittest.main()
