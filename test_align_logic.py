"""音軌對齊的邏輯測試。合成的中英配樂用來確認不會被口白帶偏。"""

from __future__ import annotations

import subprocess
import tempfile
import unittest
import wave
from pathlib import Path

import numpy as np

import align_logic
from align_logic import (
    SAMPLE_RATE,
    AlignError,
    AudioTrack,
    apply_preset_rule,
    assign_dropped_files,
    align_arrays,
    align_files,
    align_progressive_pcm,
    build_mux_command,
    build_output_path,
    find_ffmpeg,
    find_mkvmerge,
    identify_media,
    no_window_flags,
    pearson_xcorr,
    plan_windows,
    probe_tool,
    ratio_fraction,
    sync_argument,
    validate_suffix,
    window_label,
)


def _smooth(values: np.ndarray) -> np.ndarray:
    return np.convolve(values, np.ones(7) / 7.0, mode="same")


def synth_program(seconds: float, dialogue_shift: float, dialogue_seed: int, noise_seed: int) -> np.ndarray:
    """共享的低頻和音效，加上時間錯開、內容不同的口白。口白比較大聲。"""
    sr = SAMPLE_RATE
    count = int(seconds * sr)
    music = np.zeros(count, dtype=np.float64)
    for start_s in np.arange(0.2, seconds - 0.2, 0.55):
        start = int(start_s * sr)
        length = int(0.09 * sr)
        tt = np.arange(length) / sr
        music[start : start + length] += np.exp(-tt * 18.0) * np.sin(2 * np.pi * 70.0 * tt)
    for start_s in (1.3, 4.8, 9.2, 14.0, 18.7, 23.4, 29.1, 33.8, 39.5, 44.2, 48.6, 55.0, 63.0, 71.0, 82.0, 91.0):
        if start_s >= seconds - 0.3:
            continue
        start = int(start_s * sr)
        length = int(0.22 * sr)
        tt = np.arange(length) / sr
        music[start : start + length] += 1.6 * np.exp(-tt * 7.0) * np.sin(2 * np.pi * 52.0 * tt)
    rng = np.random.default_rng(noise_seed)
    left_high = np.zeros(count, dtype=np.float64)
    right_high = np.zeros(count, dtype=np.float64)
    clicks = (
        0.7, 2.4, 3.1, 6.6, 8.2, 11.5, 13.2, 16.8, 19.9, 22.1, 26.4, 28.0,
        31.7, 36.2, 38.8, 42.5, 46.1, 51.4, 57.2, 62.8, 68.4, 74.0, 81.5, 88.0, 96.0,
    )
    for index, start_s in enumerate(clicks):
        if start_s >= seconds - 0.05:
            continue
        start = int(start_s * sr)
        length = int(0.012 * sr)
        click = np.diff(rng.normal(0.0, 1.0, length), prepend=0.0)
        if index % 2 == 0:
            left_high[start : start + length] += 1.1 * click
            right_high[start : start + length] += 0.15 * click
        else:
            left_high[start : start + length] += 0.15 * click
            right_high[start : start + length] += 1.1 * click
    dialog = np.zeros(count, dtype=np.float64)
    voice_rng = np.random.default_rng(dialogue_seed)
    for start_s in np.array([2.0, 5.5, 8.0, 12.5, 17.0, 21.0, 27.0, 32.0, 37.5, 43.0, 49.0, 58.0, 66.0, 74.0, 86.0]) + dialogue_shift:
        if start_s < 0 or start_s >= seconds - 0.5:
            continue
        start = int(start_s * sr)
        length = int(0.48 * sr)
        tt = np.arange(length) / sr
        freq = 350.0 + voice_rng.random() * 1100.0
        env = np.hanning(length)
        voice = np.sin(2 * np.pi * freq * tt) + 0.7 * np.sin(2 * np.pi * freq * 1.7 * tt)
        dialog[start : start + length] += 5.0 * env * voice
        leak = 90.0 + voice_rng.random() * 70.0
        dialog[start : start + length] += 0.35 * env * np.sin(2 * np.pi * leak * tt)
    left = music + left_high + dialog + rng.normal(0.0, 0.01, count)
    right = music * 0.82 + right_high + dialog + rng.normal(0.0, 0.01, count)
    stereo = np.stack([left, right], axis=1)
    peak = float(np.max(np.abs(stereo)))
    if peak > 0:
        stereo /= peak
    return stereo.astype(np.float64)


def warp_pcm(pcm: np.ndarray, offset: float, ratio: float) -> np.ndarray:
    """外部取樣 ext(t) = source(offset + ratio × t)。"""
    sr = SAMPLE_RATE
    remain = len(pcm) / sr - offset
    count = int(remain / ratio * sr)
    if count < sr:
        raise RuntimeError("warp 之後太短")
    src = offset * sr + ratio * np.arange(count)
    grid = np.arange(len(pcm))
    out = np.empty((count, pcm.shape[1]), dtype=np.float64)
    for channel in range(pcm.shape[1]):
        out[:, channel] = np.interp(src, grid, pcm[:, channel])
    return out


def write_wav(path: Path, pcm: np.ndarray, sr: int = SAMPLE_RATE) -> None:
    audio = np.asarray(pcm, dtype=np.float64)
    if audio.ndim == 1:
        audio = audio[:, None]
    clipped = np.clip(audio, -1.0, 1.0)
    ints = (clipped * 32767.0).astype(np.int16)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(ints.shape[1])
        handle.setsampwidth(2)
        handle.setframerate(sr)
        handle.writeframes(ints.reshape(-1).tobytes())


def _run(cmd: list[str]) -> None:
    proc = subprocess.run(cmd, capture_output=True, creationflags=no_window_flags())
    if proc.returncode != 0:
        raise AssertionError(proc.stderr.decode("utf-8", "replace") or proc.stdout.decode("utf-8", "replace"))


class PearsonTests(unittest.TestCase):
    def test_known_lags(self) -> None:
        rng = np.random.default_rng(0)
        reference = _smooth(rng.normal(size=4000))
        lags, scores = pearson_xcorr(reference, reference, 200)
        zero = int(np.where(lags == 0)[0][0])
        self.assertGreater(scores[zero], 0.99)
        self.assertEqual(int(lags[int(np.argmax(scores))]), 0)

        query = reference[80:]
        lags, scores = pearson_xcorr(reference, query, 200)
        self.assertEqual(int(lags[int(np.argmax(scores))]), 80)

        query = np.concatenate([np.zeros(40), reference])
        lags, scores = pearson_xcorr(reference, query, 200)
        self.assertEqual(int(lags[int(np.argmax(scores))]), -40)


class PlanTests(unittest.TestCase):
    def test_windows_grow_from_one_minute(self) -> None:
        self.assertEqual(plan_windows(None), [60.0, 300.0, 900.0, 1800.0, 3600.0])
        self.assertEqual(plan_windows(36), [36.0])
        self.assertEqual(plan_windows(400), [60.0, 300.0, 400.0])
        self.assertEqual(plan_windows(4000), [60.0, 300.0, 900.0, 1800.0, 3600.0])
        self.assertEqual(window_label(60), "前 1 分鐘")
        self.assertEqual(window_label(300), "前 5 分鐘")
        self.assertEqual(window_label(900), "前 15 分鐘")

    def test_ratio_fraction_and_sync(self) -> None:
        self.assertEqual(ratio_fraction(1.0), (1, 1))
        self.assertEqual(ratio_fraction(25 / 24), (25, 24))
        self.assertEqual(ratio_fraction(1001 / 1000), (1001, 1000))
        delay, num, den, sync = sync_argument(2, 1.25, 25 / 24)
        self.assertEqual((delay, num, den, sync), (1250, 25, 24, "2:1250,25/24"))
        delay, _num, _den, sync = sync_argument(0, -0.5, 1)
        self.assertEqual(sync, "0:-500,1/1")
        self.assertEqual(delay, -500)

    def test_output_never_replaces_source(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            movie = root / "Movie.mkv"
            movie.write_bytes(b"source")
            first = build_output_path(movie)
            self.assertEqual(first.name, "Movie_aligned.mkv")
            first.write_bytes(b"taken")
            second = build_output_path(movie)
            self.assertEqual(second.name, "Movie_aligned (2).mkv")
            self.assertNotEqual(second.resolve(), movie.resolve())

    def test_mux_command_targets_external_track(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            movie = root / "Movie.mkv"
            external = root / "dub.wav"
            output = root / "Movie_aligned.mkv"
            movie.write_bytes(b"m")
            external.write_bytes(b"e")
            command = build_mux_command(
                r"C:\Program Files\MKVToolNix\mkvmerge.exe",
                movie,
                external,
                0,
                1.5,
                1001 / 1000,
                output,
            )
            self.assertIn("--sync", command)
            self.assertIn("0:1500,1001/1000", command)
            self.assertEqual(command[command.index("-o") + 1], str(output))
            self.assertNotEqual(Path(command[command.index("-o") + 1]).resolve(), movie.resolve())
            with self.assertRaises(AlignError):
                build_mux_command("mkvmerge", movie, external, 0, 0.0, 1.0, movie)

    def test_mux_command_sets_track_names(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            movie = root / "Movie.mkv"
            external = root / "dub.wav"
            output = root / "Movie_aligned.mkv"
            movie.write_bytes(b"m")
            external.write_bytes(b"e")
            command = build_mux_command(
                "mkvmerge",
                movie,
                external,
                0,
                0.0,
                1.0,
                output,
                movie_track_names={0: "原音英語", 2: "繁體中文"},
                external_track_name="國語配音",
            )
            movie_idx = command.index(str(movie))
            ext_idx = command.index(str(external))
            self.assertLess(command.index("0:原音英語"), movie_idx)
            self.assertLess(command.index("2:繁體中文"), movie_idx)
            self.assertGreater(command.index("0:國語配音"), movie_idx)
            self.assertLess(command.index("0:國語配音"), ext_idx)

    def test_drop_assignment(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            movie = root / "Movie.mkv"
            dub = root / "dub.wav"
            other = root / "extra.mkv"
            movie.write_bytes(b"m")
            dub.write_bytes(b"d")
            other.write_bytes(b"o")
            auto = assign_dropped_files([dub, movie])
            self.assertEqual(auto.movie, movie)
            self.assertEqual(auto.external, dub)
            pair = assign_dropped_files([movie, other])
            self.assertEqual(pair.movie, movie)
            self.assertEqual(pair.external, other)
            external_card = assign_dropped_files([movie], "external")
            self.assertIsNone(external_card.movie)
            self.assertEqual(external_card.external, movie)
            movie_card = assign_dropped_files([dub], "movie")
            self.assertEqual(movie_card.movie, dub)
            self.assertIsNone(movie_card.external)
            missing = assign_dropped_files([root / "nope.mkv"])
            self.assertIsNone(missing.movie)
            self.assertEqual(missing.ignored, [root / "nope.mkv"])


class AlignTests(unittest.TestCase):
    def test_dub_locks_to_music_not_dialogue(self) -> None:
        english = synth_program(52, dialogue_shift=0.0, dialogue_seed=1, noise_seed=3)
        chinese = synth_program(52, dialogue_shift=0.40, dialogue_seed=9, noise_seed=3)
        external = warp_pcm(chinese, offset=1.8, ratio=1.0) * 1.7
        result = align_progressive_pcm(english, external, track_id=4)
        self.assertTrue(result.accepted, msg=repr(result))
        self.assertLess(abs(result.offset - 1.8), 0.05, msg=repr(result))
        self.assertLess(abs(result.ratio - 1.0), 0.002, msg=repr(result))
        self.assertIn("4:", result.sync)
        if result.speech_score is not None:
            self.assertLess(result.speech_score, result.score)

    def test_ratio_and_offset(self) -> None:
        english = synth_program(80, dialogue_shift=0.0, dialogue_seed=2, noise_seed=5)
        chinese = synth_program(80, dialogue_shift=0.35, dialogue_seed=8, noise_seed=5)
        ratio = 25 / 24
        external = warp_pcm(chinese, offset=0.7, ratio=ratio)
        result = align_progressive_pcm(english, external)
        self.assertTrue(result.accepted, msg=repr(result))
        self.assertLess(abs(result.offset - 0.7), 0.08, msg=repr(result))
        self.assertLess(abs(result.ratio - ratio), 0.002, msg=repr(result))
        self.assertEqual(result.ratio_num, 25)
        self.assertEqual(result.ratio_den, 24)

    def test_first_minute_miss_expands_window(self) -> None:
        sr = SAMPLE_RATE
        shared = synth_program(90, dialogue_shift=0.0, dialogue_seed=4, noise_seed=6)
        prefix = int(60 * sr)
        noise_a = np.random.default_rng(11).normal(0.0, 0.25, (prefix, 2))
        noise_b = np.random.default_rng(12).normal(0.0, 0.25, (prefix, 2))
        movie = np.concatenate([noise_a, shared], axis=0)
        external = np.concatenate([noise_b, shared * 0.8], axis=0)
        result = align_progressive_pcm(movie, external, windows=[60.0, 150.0])
        self.assertTrue(result.accepted, msg=repr(result))
        self.assertGreater(result.window_seconds, 60.0)
        self.assertLess(abs(result.offset), 0.05, msg=repr(result))
        self.assertTrue(any("前 1 分鐘沒有穩定重合" in note and "改比對" in note for note in result.notes), msg=result.notes)

    def test_unrelated_audio_is_rejected(self) -> None:
        rng = np.random.default_rng(21)
        movie = rng.normal(0.0, 0.2, (SAMPLE_RATE * 20, 2))
        external = rng.normal(0.0, 0.2, (SAMPLE_RATE * 20, 2))
        result = align_arrays(movie, external)
        self.assertFalse(result.accepted, msg=repr(result))
        self.assertLess(result.score, 0.3)

    def test_head_mid_tail_checkpoints_eliminate_late_drift(self) -> None:
        # 合成 240 秒全長雙語節目：只有微小非標準速率漂移 1.0028（前 1 分鐘僅差 168ms，但到尾段會漂移近 0.67 秒）
        english = np.vstack([
            synth_program(80, dialogue_shift=0.0, dialogue_seed=10, noise_seed=31),
            synth_program(80, dialogue_shift=0.0, dialogue_seed=11, noise_seed=32),
            synth_program(80, dialogue_shift=0.0, dialogue_seed=12, noise_seed=33),
        ])
        chinese = np.vstack([
            synth_program(80, dialogue_shift=0.35, dialogue_seed=20, noise_seed=31),
            synth_program(80, dialogue_shift=0.40, dialogue_seed=21, noise_seed=32),
            synth_program(80, dialogue_shift=0.25, dialogue_seed=22, noise_seed=33),
        ])
        true_offset = 1.40
        true_ratio = 1.0028
        external = warp_pcm(chinese, offset=true_offset, ratio=true_ratio)

        result = align_progressive_pcm(english, external)
        self.assertTrue(result.accepted, msg=repr(result))
        self.assertGreaterEqual(len(result.checkpoints), 3, msg=repr(result.checkpoints))
        # 驗證頭（t=10s）、中（t=110s）、尾（t=210s）的時間預測誤差都在 40ms 以內，不再越後面差越遠
        for t_check in (10.0, 110.0, 210.0):
            pred_mkv = result.offset + result.ratio * t_check
            true_mkv = true_offset + true_ratio * t_check
            self.assertLess(abs(pred_mkv - true_mkv), 0.040, msg=f"t={t_check}: err={pred_mkv - true_mkv:.4f}s")


class ToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ffmpeg = find_ffmpeg()
        self.mkvmerge = find_mkvmerge()
        if not Path(self.ffmpeg).is_file() or not Path(self.mkvmerge).is_file():
            self.skipTest("需要 ffmpeg 和 mkvmerge")
        self.folder = tempfile.TemporaryDirectory()
        self.root = Path(self.folder.name)

    def tearDown(self) -> None:
        self.folder.cleanup()

    def test_identify_duration_and_audio_order(self) -> None:
        target = self.root / "dual.mkv"
        _run(
            [
                self.ffmpeg, "-y",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=1:sample_rate=48000",
                "-f", "lavfi", "-i", "sine=frequency=660:duration=1:sample_rate=48000",
                "-map", "0:a", "-map", "1:a",
                "-c:a", "pcm_s16le",
                "-metadata:s:a:0", "language=eng",
                "-metadata:s:a:1", "language=chi",
                str(target),
            ]
        )
        info = identify_media(self.mkvmerge, target)
        self.assertEqual(len(info.tracks), 2)
        self.assertEqual(info.tracks[0].ffmpeg_index, 0)
        self.assertEqual(info.tracks[1].ffmpeg_index, 1)
        self.assertEqual(info.tracks[0].language, "eng")
        self.assertEqual(info.tracks[1].language, "chi")
        self.assertIsNotNone(info.duration_s)
        assert info.duration_s is not None
        self.assertGreater(info.duration_s, 0.5)
        self.assertLess(info.duration_s, 2.0)
        self.assertIn("英語", info.tracks[0].label())
        self.assertIn("中文", info.tracks[1].label())

    def test_decode_and_align_delay(self) -> None:
        english = synth_program(18, dialogue_shift=0.0, dialogue_seed=3, noise_seed=7)
        movie_path = self.root / "movie.wav"
        external_path = self.root / "dub.wav"
        write_wav(movie_path, english)
        write_wav(external_path, english[SAMPLE_RATE:])
        movie = identify_media(self.mkvmerge, movie_path)
        external = identify_media(self.mkvmerge, external_path)
        result = align_files(
            movie_path,
            movie.tracks[0],
            external_path,
            external.tracks[0],
            ffmpeg=self.ffmpeg,
            movie_duration=movie.duration_s,
            external_duration=external.duration_s,
        )
        self.assertTrue(result.accepted, msg=repr(result))
        self.assertLess(abs(result.offset - 1.0), 0.04, msg=repr(result))
        self.assertLess(abs(result.ratio - 1.0), 0.002, msg=repr(result))

    def test_mux_keeps_source_bytes(self) -> None:
        movie_path = self.root / "Movie.mkv"
        external_path = self.root / "dub.wav"
        _run(
            [
                self.ffmpeg, "-y",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=1:sample_rate=48000",
                "-c:a", "pcm_s16le",
                str(movie_path),
            ]
        )
        _run(
            [
                self.ffmpeg, "-y",
                "-f", "lavfi", "-i", "sine=frequency=880:duration=1:sample_rate=48000",
                "-c:a", "pcm_s16le",
                str(external_path),
            ]
        )
        before = movie_path.read_bytes()
        external = identify_media(self.mkvmerge, external_path)
        output = build_output_path(movie_path)
        command = build_mux_command(
            self.mkvmerge,
            movie_path,
            external_path,
            external.tracks[0].track_id,
            0.25,
            1.0,
            output,
        )
        align_logic.run_mkvmerge(command)
        self.assertEqual(movie_path.read_bytes(), before)
        self.assertTrue(output.exists())
        self.assertGreater(output.stat().st_size, 0)
        merged = identify_media(self.mkvmerge, output)
        self.assertEqual(len(merged.tracks), 2)
        self.assertNotEqual(output.resolve(), movie_path.resolve())

    def test_mux_renames_audio_and_subtitle_tracks(self) -> None:
        movie_path = self.root / "Movie.mkv"
        external_path = self.root / "dub.wav"
        srt_path = self.root / "sub.srt"
        srt_path.write_text("1\n00:00:00,000 --> 00:00:00,800\n測試字幕\n", encoding="utf-8")
        _run(
            [
                self.ffmpeg, "-y",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=1:sample_rate=48000",
                "-i", str(srt_path),
                "-map", "0:a", "-map", "1:s",
                "-c:a", "pcm_s16le",
                "-c:s", "srt",
                "-metadata:s:a:0", "language=eng",
                "-metadata:s:a:0", "title=Old Audio",
                "-metadata:s:s:0", "language=chi",
                "-metadata:s:s:0", "title=Old Sub",
                str(movie_path),
            ]
        )
        _run(
            [
                self.ffmpeg, "-y",
                "-f", "lavfi", "-i", "sine=frequency=880:duration=1:sample_rate=48000",
                "-c:a", "pcm_s16le",
                str(external_path),
            ]
        )
        movie_info = identify_media(self.mkvmerge, movie_path)
        self.assertEqual(len(movie_info.tracks), 1)
        self.assertEqual(len(movie_info.subtitles), 1)
        self.assertEqual(movie_info.tracks[0].name, "Old Audio")
        self.assertEqual(movie_info.subtitles[0].name, "Old Sub")

        external_info = identify_media(self.mkvmerge, external_path)
        output = build_output_path(movie_path)
        command = build_mux_command(
            self.mkvmerge,
            movie_path,
            external_path,
            external_info.tracks[0].track_id,
            0.0,
            1.0,
            output,
            movie_track_names={
                movie_info.tracks[0].track_id: "英語原音",
                movie_info.subtitles[0].track_id: "繁體中文",
            },
            external_track_name="國語配音",
        )
        align_logic.run_mkvmerge(command)
        merged = identify_media(self.mkvmerge, output)
        self.assertEqual([t.name for t in merged.tracks], ["英語原音", "國語配音"])
        self.assertEqual([s.name for s in merged.subtitles], ["繁體中文"])

    def test_single_mkv_track_pick_and_rename_without_external(self) -> None:
        movie_path = self.root / "Multi.mkv"
        srt_en = self.root / "en.srt"
        srt_zh = self.root / "zh.srt"
        srt_en.write_text("1\n00:00:00,000 --> 00:00:00,800\nHello\n", encoding="utf-8")
        srt_zh.write_text("1\n00:00:00,000 --> 00:00:00,800\n你好\n", encoding="utf-8")
        _run(
            [
                self.ffmpeg, "-y",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=1:sample_rate=48000",
                "-f", "lavfi", "-i", "sine=frequency=660:duration=1:sample_rate=48000",
                "-i", str(srt_en),
                "-i", str(srt_zh),
                "-map", "0:a", "-map", "1:a", "-map", "2:s", "-map", "3:s",
                "-c:a", "pcm_s16le", "-c:s", "srt",
                "-disposition:a:0", "default",
                "-disposition:a:1", "0",
                "-metadata:s:a:0", "language=eng",
                "-metadata:s:a:1", "language=jpn",
                "-metadata:s:s:0", "language=eng",
                "-metadata:s:s:1", "language=chi",
                str(movie_path),
            ]
        )
        info = identify_media(self.mkvmerge, movie_path)
        self.assertEqual(len(info.tracks), 2)
        self.assertEqual(len(info.subtitles), 2)
        apply_preset_rule(info.all_tracks, "ja-zh")

        jpn_audio_id = info.tracks[1].track_id
        zh_sub_id = info.subtitles[1].track_id
        output = build_output_path(movie_path, "_kept")
        command = build_mux_command(
            self.mkvmerge,
            movie_path,
            None,
            None,
            output=output,
            movie_track_names={jpn_audio_id: "日語原音", zh_sub_id: "繁體中文字幕"},
            movie_tracks=info.all_tracks,
        )
        align_logic.run_mkvmerge(command)
        merged = identify_media(self.mkvmerge, output)
        self.assertEqual(len(merged.tracks), 1)
        self.assertEqual(merged.tracks[0].language, "jpn")
        self.assertEqual(merged.tracks[0].name, "日語原音")
        # 原本預設的 eng 音軌被移除後，留下的 jpn 音軌應自動升為預設
        self.assertTrue(merged.tracks[0].default)
        self.assertEqual(len(merged.subtitles), 1)
        self.assertEqual(merged.subtitles[0].name, "繁體中文字幕")

    def test_probe_tool_and_validate_suffix(self) -> None:
        self.assertTrue(probe_tool(self.mkvmerge))
        self.assertTrue(probe_tool(self.ffmpeg))
        self.assertEqual(validate_suffix("_kept.mkv"), "_kept")
        with self.assertRaises(AlignError):
            validate_suffix("   ")
        with self.assertRaises(AlignError):
            validate_suffix("bad:name")

    def test_combined_align_pick_and_external_rename_with_language(self) -> None:
        movie_path = self.root / "Source.mkv"
        external_path = self.root / "dub.wav"
        srt_path = self.root / "sub.srt"
        srt_path.write_text("1\n00:00:00,000 --> 00:00:00,800\n字幕測試\n", encoding="utf-8")
        _run(
            [
                self.ffmpeg, "-y",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=1:sample_rate=48000",
                "-f", "lavfi", "-i", "sine=frequency=550:duration=1:sample_rate=48000",
                "-i", str(srt_path),
                "-map", "0:a", "-map", "1:a", "-map", "2:s",
                "-c:a", "pcm_s16le", "-c:s", "srt",
                "-metadata:s:a:0", "language=jpn",
                "-metadata:s:a:1", "language=spa",
                "-metadata:s:s:0", "language=chi",
                str(movie_path),
            ]
        )
        _run(
            [
                self.ffmpeg, "-y",
                "-f", "lavfi", "-i", "sine=frequency=880:duration=1:sample_rate=48000",
                "-c:a", "pcm_s16le",
                str(external_path),
            ]
        )
        movie_info = identify_media(self.mkvmerge, movie_path)
        ext_info = identify_media(self.mkvmerge, external_path)
        # 移除 spa 音軌，保留 jpn 音軌與 chi 字幕，並合併外部 dub.wav 改名為「台灣國語配音」且設定語系 zh-Hant
        for t in movie_info.all_tracks:
            if t.language == "spa":
                t.keep = False
        jpn_id = movie_info.tracks[0].track_id
        sub_id = movie_info.subtitles[0].track_id
        output = build_output_path(movie_path, "_aligned")
        command = build_mux_command(
            self.mkvmerge,
            movie_path,
            external_path,
            ext_info.tracks[0].track_id,
            0.12,
            1.0,
            output,
            movie_track_names={jpn_id: "日語原音", sub_id: "繁體字幕"},
            external_track_name="台灣國語配音",
            movie_tracks=movie_info.all_tracks,
            external_language="zh-Hant",
        )
        align_logic.run_mkvmerge(command)
        merged = identify_media(self.mkvmerge, output)
        self.assertEqual([t.name for t in merged.tracks], ["日語原音", "台灣國語配音"])
        self.assertEqual(merged.all_tracks[1].key, "zh-Hant")
        # 確認新增的外部音軌排在字幕軌前面
        self.assertEqual([t.type for t in merged.all_tracks], ["audio", "audio", "subtitles"])
        self.assertEqual([s.name for s in merged.subtitles], ["繁體字幕"])


class TrackLabelTests(unittest.TestCase):
    def test_label_uses_chinese_language(self) -> None:
        track = AudioTrack(1, 0, "AC-3", "jpn", "Commentary", 6, 48000, True)
        self.assertIn("日語", track.label())
        self.assertIn("預設", track.label())
        self.assertIn("6ch", track.label())


if __name__ == "__main__":
    unittest.main()
