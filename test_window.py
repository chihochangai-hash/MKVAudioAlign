"""視窗離屏測試。不開啟真實桌面。"""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QLineEdit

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
        self.window.show_result(_result(False))
        self.assertFalse(self.window.save_button.isEnabled())
        self.assertFalse(self.window.save_audio_button.isEnabled())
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


if __name__ == "__main__":
    unittest.main()
