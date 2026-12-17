"""音軌對齊的邏輯測試。合成的中英配樂用來確認不會被口白帶偏。"""

from __future__ import annotations

import hashlib
import json
import struct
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
    AlignResult,
    AlignSegment,
    AudioTrack,
    CheckpointResult,
    apply_manual_tuning,
    apply_preset_rule,
    assign_dropped_files,
    align_arrays,
    align_files,
    align_files_fixed_ratio,
    align_progressive_pcm,
    build_mux_command,
    build_output_path,
    export_aligned_audio,
    find_ffmpeg,
    find_mkvextract,
    find_mkvmerge,
    hard_span_length,
    build_anchor_segments,
    checkpoint_summary_text,
    condition_payload,
    write_condition_file,
    identify_media,
    map_ext_time,
    map_packet_ms,
    match_fixed_ratio,
    measure_manual_alignment,
    minimize_locked_offset,
    plan_checkpoints,
    plan_manual_checkpoints,
    walk_locked_points,
    no_window_flags,
    pearson_xcorr,
    lift_sample_offset,
    plan_aligned_audio,
    plan_windows,
    probe_tool,
    render_aligned_external,
    ratio_fraction,
    sample_range_label,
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


def _run(cmd: list[str], cwd: Path | None = None) -> None:
    proc = subprocess.run(
        cmd,
        capture_output=True,
        creationflags=no_window_flags(),
        cwd=None if cwd is None else str(cwd),
    )
    if proc.returncode != 0:
        raise AssertionError(proc.stderr.decode("utf-8", "replace") or proc.stdout.decode("utf-8", "replace"))


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _ffprobe_format(path: Path, key: str) -> float:
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", f"format={key}", "-of", "default=nw=1:nk=1", str(path)],
        capture_output=True,
        text=True,
        creationflags=no_window_flags(),
    )
    if proc.returncode != 0:
        raise AssertionError(proc.stderr.strip() or f"ffprobe {key}")
    return float(proc.stdout.strip())


def _accepted(delay_ms: int, ratio: float, *, piecewise: bool = False, segments: list | None = None) -> AlignResult:
    num, den = ratio_fraction(ratio)
    return AlignResult(
        offset=delay_ms / 1000.0,
        ratio=num / den,
        score=1.0,
        prominence=1.0,
        window_seconds=60.0,
        accepted=True,
        overlap_seconds=60.0,
        band_scores={},
        speech_score=None,
        delay_ms=delay_ms,
        ratio_num=num,
        ratio_den=den,
        sync=f"0:{delay_ms},{num}/{den}",
        notes=[],
        piecewise=piecewise,
        segments=list(segments or []),
    )


def _align_pcm(ffmpeg: str, path: Path, seconds: float) -> list[float]:
    proc = subprocess.run(
        [
            ffmpeg, "-v", "error", "-i", str(path), "-t", f"{seconds:.3f}",
            "-map", "0:a:0", "-af", "aresample=async=1:first_pts=0",
            "-ac", "1", "-ar", "16000", "-f", "f32le", "pipe:1",
        ],
        capture_output=True,
        creationflags=no_window_flags(),
    )
    if proc.returncode != 0:
        raise AssertionError(proc.stderr.decode("utf-8", "replace").strip() or "解碼失敗")
    count = len(proc.stdout) // 4
    return list(struct.unpack(f"<{count}f", proc.stdout[: count * 4]))


def _lag_ms(reference: list[float], haystack: list[float]) -> int:
    win = min(len(reference), 4800)
    if win < 200 or len(haystack) <= win:
        raise AssertionError("音訊太短，量不到時間差")
    best_lag = 0
    best = -1.0
    limit = len(haystack) - win
    for lag in range(0, limit + 1, 8):
        corr = _dot(reference, haystack, lag, win)
        if corr > best:
            best = corr
            best_lag = lag
    fine_lag = best_lag
    fine = best
    for lag in range(max(0, best_lag - 8), min(limit, best_lag + 8) + 1):
        corr = _dot(reference, haystack, lag, win)
        if corr > fine:
            fine = corr
            fine_lag = lag
    if fine < 0.8:
        raise AssertionError(f"波形對不上（相關 {fine:.3f}）")
    return round(fine_lag / 16.0)


def _dot(reference: list[float], haystack: list[float], lag: int, win: int) -> float:
    dot = left = right = 0.0
    for sample, other in zip(reference, haystack[lag:lag + win]):
        dot += sample * other
        left += sample * sample
        right += other * other
    return dot / ((left * right) ** 0.5 + 1e-12)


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

    def test_custom_start_and_interval(self) -> None:
        self.assertAlmostEqual(lift_sample_offset(0.2, 25 / 24, 300, 0), 300.2)
        self.assertAlmostEqual(lift_sample_offset(0, 25 / 24, 300, 300), 300 * (1 - 25 / 24))
        self.assertEqual(plan_windows(400, [600]), [400.0])
        self.assertEqual(plan_windows(400, [60, 600]), [60.0, 400.0])
        self.assertEqual(plan_windows(None, [600]), [600.0])
        self.assertEqual(sample_range_label(300, 0, 0), "前 5 分鐘")
        self.assertEqual(sample_range_label(600, 300, 0), "參考 5:00、外部 0:00 之後的 10 分鐘")
        self.assertEqual(sample_range_label(90, 330, 330), "5:30 之後的 1 分 30 秒")
        self.assertEqual(sample_range_label(5400, 0, 0, full_span=True), "艱困比對整段 90 分鐘")
        self.assertEqual(
            sample_range_label(5700, 300, 0, full_span=True),
            "艱困比對，參考 5:00、外部 0:00 之後的整段 95 分鐘",
        )
        self.assertEqual(hard_span_length(7200, 7000), 7000.0)
        self.assertEqual(hard_span_length(None, None), 24.0 * 3600.0)

    def test_manual_check_plan_is_head_mid_tail(self) -> None:
        self.assertEqual(plan_manual_checkpoints(20, 20, 0.0, 1.0), [])
        self.assertEqual(plan_checkpoints(60, 60, 0.0, 1.0), [])
        manual = plan_manual_checkpoints(600, 600, 0.0, 1.0, start_ext=30, start_mkv=180)
        self.assertEqual([item[0] for item in manual], ["頭段", "中段", "尾段"])
        self.assertNotIn("前中", [item[0] for item in manual])
        for _label, start, _probe in manual:
            self.assertGreaterEqual(start, 180.0)
        auto = plan_checkpoints(600, 600, 0.0, 1.0)
        self.assertIn("前中", [item[0] for item in auto])
        self.assertEqual(len(plan_checkpoints(4000, 4000, 0.0, 1.0)), 6)
        long_manual = plan_manual_checkpoints(4000, 4000, 0.0, 1.0)
        self.assertEqual([item[0] for item in long_manual], ["頭段", "中段", "尾段"])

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


def _anchor(label: str, ext: float, mkv: float, score: float = 0.8) -> CheckpointResult:
    return CheckpointResult(label, ext, mkv, score)


class AnchorTests(unittest.TestCase):
    def test_different_ratio_between_anchors(self) -> None:
        points = [
            _anchor("a", 120, 121.0),
            _anchor("b", 720, 721.0),
            _anchor("c", 1320, 1331.0),
        ]
        segments, piecewise = build_anchor_segments(points, offset=1.0, ratio=1.0, ext_duration=1400)
        self.assertTrue(piecewise)
        self.assertGreaterEqual(len(segments), 2)
        self.assertAlmostEqual(map_ext_time(segments, 120), 121.0, delta=0.03)
        self.assertAlmostEqual(map_ext_time(segments, 720), 721.0, delta=0.03)
        self.assertAlmostEqual(map_ext_time(segments, 1320), 1331.0, delta=0.03)
        self.assertGreater(max(seg.ratio for seg in segments) - min(seg.ratio for seg in segments), 0.01)
        mapped = map_packet_ms([0, 1000, 2000, 2000, 3000], segments)
        self.assertEqual(mapped, sorted(mapped))
        self.assertGreater(mapped[-1], mapped[0])

    def test_one_ratio_stays_a_single_sync(self) -> None:
        ratio = 1.0028
        offset = 1.4
        points = [
            _anchor("a", 30, offset + ratio * 30),
            _anchor("b", 110, offset + ratio * 110),
            _anchor("c", 210, offset + ratio * 210),
        ]
        _segments, piecewise = build_anchor_segments(points, offset=offset, ratio=ratio, ext_duration=240)
        self.assertFalse(piecewise)

    def test_cut_restarts_offset_at_next_anchor(self) -> None:
        points = [
            _anchor("a", 100, 101.0),
            _anchor("b", 400, 401.0),
            _anchor("c", 700, 721.0),
        ]
        segments, piecewise = build_anchor_segments(points, offset=1.0, ratio=1.0, ext_duration=800)
        self.assertTrue(piecewise)
        self.assertAlmostEqual(map_ext_time(segments, 400), 401.0, delta=0.03)
        self.assertAlmostEqual(map_ext_time(segments, 700), 721.0, delta=0.03)
        self.assertTrue(any(seg.cut for seg in segments))
        self.assertLess(max(seg.ratio for seg in segments), 1.05)


def _walk_result(points, segments, piecewise, offset, ratio):
    return align_logic.AlignResult(
        offset=offset,
        ratio=ratio,
        score=0.8,
        prominence=0.2,
        window_seconds=60.0,
        accepted=True,
        overlap_seconds=60.0,
        band_scores={},
        speech_score=None,
        delay_ms=0,
        ratio_num=1,
        ratio_den=1,
        sync="",
        notes=[],
        checkpoints=points,
        segments=segments if piecewise else [],
        piecewise=piecewise,
    )


class WalkTests(unittest.TestCase):
    def test_three_points_inside_40ms_stay_one_line(self) -> None:
        offset, ratio = 1.4, 1.0028
        times = [20.0, 70.0, 120.0, 170.0, 220.0]

        def measure(ext_time, _offset, _ratio, label):
            return CheckpointResult(label, ext_time, offset + ratio * ext_time, 0.8)

        fit = walk_locked_points(times, measure, offset=0.2, ratio=1.0, ext_duration=240.0)
        self.assertTrue(fit.locked)
        self.assertFalse(fit.piecewise)
        self.assertGreaterEqual(sum(1 for point in fit.points if point.label.startswith("鎖定")), 3)
        for moment in (10.0, 110.0, 210.0):
            predicted = fit.offset + fit.ratio * moment
            self.assertLess(abs(predicted - (offset + ratio * moment)), 0.040)
        text = checkpoint_summary_text(_walk_result(fit.points, fit.segments, fit.piecewise, fit.offset, fit.ratio))
        self.assertIn("共同音效錨點", text)
        self.assertIn("40ms", text)
        self.assertNotIn("多區段", text)

    def test_walk_relocks_three_points_after_40ms(self) -> None:
        def picture(ext_time: float) -> float:
            if ext_time < 100.0:
                return 2.0 + ext_time
            return 2.5 + (25.0 / 24.0) * ext_time

        times = [10.0, 50.0, 90.0, 130.0, 170.0, 210.0]

        def measure(ext_time, _offset, _ratio, label):
            return CheckpointResult(label, ext_time, picture(ext_time), 0.86)

        fit = walk_locked_points(times, measure, offset=2.0, ratio=1.0, ext_duration=240.0)
        self.assertTrue(fit.piecewise)
        self.assertGreaterEqual(len(fit.segments), 2)
        self.assertEqual(len(fit.segments[0].lock_times), 3)
        self.assertEqual(len(fit.segments[1].lock_times), 3)
        self.assertLess(max(fit.segments[0].lock_times), 100.0)
        self.assertGreater(min(fit.segments[1].lock_times), 100.0)
        self.assertLess(abs(map_ext_time(fit.segments, 30.0) - picture(30.0)), 0.040)
        self.assertLess(abs(map_ext_time(fit.segments, 171.0) - picture(171.0)), 0.040)
        self.assertGreater(abs(fit.segments[1].restart_ms), 40.0)
        shown = _walk_result(fit.points, fit.segments, fit.piecewise, fit.offset, fit.ratio)
        text = checkpoint_summary_text(shown)
        self.assertIn("多區段", text)
        self.assertIn("三個音效點", text)
        self.assertIn("偏差超過 40ms", text)
        self.assertIn("共同音效錨點", text)

    def test_walk_ignores_single_point_noise_and_refines_slope(self) -> None:
        # 模擬 90 分鐘影片：真實關係 -0.694 + 1.00046*t，每點有 ±18ms 雜訊，外加數個單點 ±180ms 離群值
        true_offset, true_ratio = -0.694, 1.00046
        rng = np.random.default_rng(42)
        times = [float(t) for t in range(40, 5400, 90)]
        noise = rng.uniform(-0.018, 0.018, size=len(times))
        # 插入 4 個單點雜訊尖峰（模擬配音干擾或重複節拍）
        for bad_idx, spike in ((5, 0.178), (15, -0.151), (30, -0.387), (45, 0.210)):
            noise[bad_idx] = spike
        noise_map = dict(zip(times, noise))

        def measure(ext_time, _offset, _ratio, label):
            return CheckpointResult(label, ext_time, true_offset + true_ratio * ext_time + noise_map[ext_time], 0.55)

        fit = walk_locked_points(times, measure, offset=-0.70, ratio=1.0, ext_duration=5500.0)
        self.assertTrue(fit.locked)
        self.assertFalse(fit.piecewise, msg=f"不應因單點雜訊切成多段: {fit.segments}")
        for moment in (60.0, 2700.0, 5300.0):
            err = abs((fit.offset + fit.ratio * moment) - (true_offset + true_ratio * moment))
            self.assertLess(err, 0.025, msg=f"t={moment}s err={err:.4f}s")

    def test_walk_keeps_stable_ratio_across_real_splice_cut(self) -> None:
        # 模擬 60 分鐘影片：前半段與後半段同為 1001/1000，但在第 30 分鐘有真實 0.85 秒剪輯跳變 + ±12ms 雜訊
        ratio = 1001.0 / 1000.0
        rng = np.random.default_rng(7)
        times = [float(t) for t in range(40, 3600, 90)]
        noise = dict(zip(times, rng.uniform(-0.012, 0.012, size=len(times))))

        def picture(t: float) -> float:
            off = -0.5 if t < 1800.0 else 0.35
            return off + ratio * t

        def measure(ext_time, _offset, _ratio, label):
            return CheckpointResult(label, ext_time, picture(ext_time) + noise[ext_time], 0.65)

        fit = walk_locked_points(times, measure, offset=-0.5, ratio=1.0, ext_duration=3650.0)
        self.assertTrue(fit.piecewise)
        self.assertEqual(len(fit.segments), 2, msg=f"應精準切成 2 段而非過度切碎: {fit.segments}")
        for seg in fit.segments:
            self.assertLess(abs(seg.ratio - ratio), 0.0005, msg=f"段速不應劇烈飄移: {seg}")
        self.assertLess(abs(map_ext_time(fit.segments, 900.0) - picture(900.0)), 0.025)
        self.assertLess(abs(map_ext_time(fit.segments, 2700.0) - picture(2700.0)), 0.025)


class AlignTests(unittest.TestCase):
    def test_fixed_ratio_keeps_unity_and_recovers_delay(self) -> None:
        movie = synth_program(48, dialogue_shift=0.0, dialogue_seed=4, noise_seed=9)
        external = warp_pcm(movie, offset=0.40, ratio=1.0)
        result = match_fixed_ratio(movie, external, 1.0, track_id=3)
        self.assertTrue(result.accepted, msg=repr(result))
        self.assertTrue(result.ratio_locked)
        self.assertTrue(result.manual_adjusted)
        self.assertAlmostEqual(result.ratio, 1.0, places=6)
        self.assertEqual((result.ratio_num, result.ratio_den), (1, 1))
        self.assertLess(abs(result.offset - 0.40), 0.05, msg=repr(result))
        self.assertIn("3:", result.sync)

    def test_locked_offset_minimizes_head_mid_tail_error(self) -> None:
        result = _accepted(400, 1.0)
        result.offset = 0.40
        result.ratio_locked = True
        result.checked_manual = True
        result.checkpoints = [
            CheckpointResult("頭段", 20.0, 20.400, 0.80),
            CheckpointResult("中段", 100.0, 100.480, 0.82),
            CheckpointResult("尾段", 200.0, 200.560, 0.70),
        ]
        fitted = minimize_locked_offset(result, 0)
        self.assertEqual(fitted.delay_ms, 480)
        self.assertAlmostEqual(fitted.offset, 0.480, places=3)
        self.assertEqual(fitted.ratio, 1.0)
        self.assertEqual((fitted.ratio_num, fitted.ratio_den), (1, 1))
        self.assertEqual(fitted.sync, "0:480,1/1")
        residuals = [cp.residual_ms for cp in fitted.checkpoints]
        self.assertAlmostEqual(residuals[0], -80.0, delta=1.0)
        self.assertAlmostEqual(residuals[1], 0.0, delta=1.0)
        self.assertAlmostEqual(residuals[2], 80.0, delta=1.0)
        self.assertLess(max(abs(value) for value in residuals), 160.0)
        self.assertTrue(fitted.ratio_locked)
        self.assertIn("最大時間差最小", " ".join(fitted.notes))

    def test_manual_tune_keeps_check_text_but_drops_ratio_lock(self) -> None:
        base = _accepted(400, 1.0)
        base.checked_manual = True
        base.ratio_locked = True
        base.checkpoints = [CheckpointResult("頭段", 40.0, 40.40, 0.8, 0.0, True)]
        tuned = apply_manual_tuning(base, 0.45, 1.0, 0)
        self.assertTrue(tuned.checked_manual)
        self.assertFalse(tuned.ratio_locked)
        text = checkpoint_summary_text(tuned)
        self.assertIn("手動值波形檢查", text)
        self.assertIn("-50ms", text)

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

    def test_manual_check_reports_residuals_without_changing_values(self) -> None:
        seconds = 50.0
        movie_pcm = synth_program(seconds, dialogue_shift=0.0, dialogue_seed=5, noise_seed=11)
        true_offset = 0.40
        external_pcm = warp_pcm(movie_pcm, offset=true_offset, ratio=1.0)
        movie_path = self.root / "movie-check.wav"
        ext_path = self.root / "dub-check.wav"
        write_wav(movie_path, movie_pcm)
        write_wav(ext_path, external_pcm)
        ext_duration = len(external_pcm) / SAMPLE_RATE
        good = measure_manual_alignment(
            ffmpeg=self.ffmpeg,
            movie=movie_path,
            movie_audio_index=0,
            external=ext_path,
            external_audio_index=0,
            track_id=0,
            offset=true_offset,
            ratio=1.0,
            movie_duration=seconds,
            external_duration=ext_duration,
        )
        self.assertTrue(good.checked_manual)
        self.assertFalse(good.ratio_locked)
        self.assertAlmostEqual(good.offset, true_offset, places=3)
        self.assertAlmostEqual(good.ratio, 1.0, places=6)
        self.assertEqual([cp.label for cp in good.checkpoints], ["頭段", "中段", "尾段"])
        for cp in good.checkpoints:
            self.assertLess(abs(cp.residual_ms), 40.0, msg=repr(cp))
        text = checkpoint_summary_text(good)
        self.assertIn("手動值波形檢查", text)
        self.assertNotIn("共同音效錨點", text)
        self.assertIn("前中後都接近", text)

        miss = measure_manual_alignment(
            ffmpeg=self.ffmpeg,
            movie=movie_path,
            movie_audio_index=0,
            external=ext_path,
            external_audio_index=0,
            track_id=0,
            offset=true_offset + 0.080,
            ratio=1.0,
            movie_duration=seconds,
            external_duration=ext_duration,
            base=good,
        )
        self.assertAlmostEqual(miss.offset, true_offset + 0.080, places=3)
        self.assertAlmostEqual(miss.ratio, 1.0, places=6)
        self.assertTrue(miss.checked_manual)
        self.assertFalse(miss.ratio_locked)
        self.assertGreaterEqual(len(miss.checkpoints), 1)
        for cp in miss.checkpoints:
            self.assertLess(abs(cp.residual_ms - (-80.0)), 40.0, msg=repr(cp))

        track = AudioTrack(0, 0, "PCM", "und", "", 2, float(SAMPLE_RATE), True)
        locked = align_files_fixed_ratio(
            movie_path,
            track,
            ext_path,
            track,
            ffmpeg=self.ffmpeg,
            ratio=1.0,
            movie_duration=seconds,
            external_duration=ext_duration,
            windows=[40.0],
        )
        self.assertTrue(locked.accepted, msg=repr(locked))
        self.assertTrue(locked.ratio_locked)
        self.assertAlmostEqual(locked.ratio, 1.0, places=6)
        self.assertEqual((locked.ratio_num, locked.ratio_den), (1, 1))
        self.assertLess(abs(locked.offset - true_offset), 0.05, msg=repr(locked))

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

    def test_piecewise_timestamps_change_duration(self) -> None:
        src = self.root / "tone.wav"
        _run(
            [
                self.ffmpeg, "-y",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=4:sample_rate=48000",
                "-c:a", "pcm_s16le",
                str(src),
            ]
        )
        segments = [
            AlignSegment(0.0, 2.0, 0.0, 1.0, 1, 1),
            AlignSegment(2.0, 4.0, 0.5, 25 / 24, 25, 24, cut=True),
        ]
        aligned = render_aligned_external(self.mkvmerge, src, 0, segments, self.root / "work")
        info = identify_media(self.mkvmerge, aligned)
        assert info.duration_s is not None
        self.assertGreater(info.duration_s, 4.45)
        self.assertLess(info.duration_s, 4.95)

    def test_piecewise_negative_offset_renders_without_order_error(self) -> None:
        src = self.root / "neg.ac3"
        _run(
            [
                self.ffmpeg, "-y",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=4:sample_rate=48000",
                "-c:a", "ac3",
                str(src),
            ]
        )
        segments = [
            AlignSegment(0.0, 2.0, -0.694, 1.0, 1, 1),
            AlignSegment(2.0, 4.0, -0.295, 1.001, 1001, 1000, cut=True),
        ]
        aligned = render_aligned_external(self.mkvmerge, src, 0, segments, self.root / "work_neg")
        info = identify_media(self.mkvmerge, aligned)
        assert info.duration_s is not None
        self.assertGreater(info.duration_s, 3.0)
        self.assertLess(info.duration_s, 4.0)

    def test_delayed_audio_pts_mkv_aligns_checkpoints_accurately(self) -> None:
        # 真實 BD MKV 常見情境：影片從 0:00 開始，但音軌有 +500ms 容器 PTS 延遲
        eng = np.vstack([
            synth_program(60, dialogue_shift=0.0, dialogue_seed=1, noise_seed=51),
            synth_program(60, dialogue_shift=0.0, dialogue_seed=2, noise_seed=52),
            synth_program(60, dialogue_shift=0.0, dialogue_seed=3, noise_seed=53),
        ])
        chi = np.vstack([
            synth_program(60, dialogue_shift=0.35, dialogue_seed=11, noise_seed=51),
            synth_program(60, dialogue_shift=0.35, dialogue_seed=12, noise_seed=52),
            synth_program(60, dialogue_shift=0.35, dialogue_seed=13, noise_seed=53),
        ])
        w_eng, w_chi = self.root / "eng.wav", self.root / "chi.wav"
        write_wav(w_eng, eng)
        write_wav(w_chi, chi)
        vid = self.root / "vid.mkv"
        movie = self.root / "delayed_movie.mkv"
        _run([
            self.ffmpeg, "-y",
            "-f", "lavfi", "-i", "testsrc=duration=180:size=160x120:rate=24",
            "-c:v", "libx264", "-preset", "ultrafast", str(vid),
        ])
        _run([self.mkvmerge, "-o", str(movie), str(vid), "--sync", "0:500", str(w_eng)])
        im = identify_media(self.mkvmerge, movie)
        ie = identify_media(self.mkvmerge, w_chi)
        result = align_files(
            movie, im.tracks[0], w_chi, ie.tracks[0],
            ffmpeg=self.ffmpeg, movie_duration=im.duration_s, external_duration=ie.duration_s,
        )
        self.assertTrue(result.accepted, msg=repr(result))
        self.assertFalse(result.piecewise)
        self.assertGreaterEqual(len(result.checkpoints), 3)
        self.assertLess(abs(result.offset - 0.500), 0.030, msg=repr(result))
        self.assertLess(abs(result.ratio - 1.0), 0.0005, msg=repr(result))
        for cp in result.checkpoints:
            self.assertLess(abs(cp.residual_ms), 25.0, msg=repr(cp))

    def test_export_aligned_audio_is_lossless(self) -> None:
        # AC3 沒有時間戳，正延遲和速度比改存成 .mka，原始 AC-3 封包不變。
        dub = self.root / "dub.ac3"
        _run([
            self.ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=2:sample_rate=48000",
            "-c:a", "ac3", "-b:a", "192k", str(dub),
        ])
        before = dub.read_bytes()
        info = identify_media(self.mkvmerge, dub)
        stretched = _accepted(1200, 25 / 24)
        planned, note = plan_aligned_audio(
            dub, info.tracks[0], stretched, "_aligned", self.mkvmerge, self.ffmpeg
        )
        self.assertEqual(planned.suffix.lower(), ".mka")
        self.assertIn(".mka", note)
        output = export_aligned_audio(
            dub, info.tracks[0], stretched, "_aligned",
            mkvmerge=self.mkvmerge, ffmpeg=self.ffmpeg,
        )
        self.assertEqual(output, planned)
        self.assertEqual(dub.read_bytes(), before)
        self.assertIn("AC-3", identify_media(self.mkvmerge, output).tracks[0].codec.upper())
        self.assertGreater(_ffprobe_format(output, "start_time"), 1.05)
        self.assertLess(_ffprobe_format(output, "start_time"), 1.35)
        extracted = output.parent / "out.ac3"
        _run([find_mkvextract(self.mkvmerge), output.name, "tracks", "0:out.ac3"], cwd=output.parent)
        self.assertEqual(extracted.read_bytes(), before)

        trimmed = export_aligned_audio(
            dub, info.tracks[0], _accepted(-800, 1.0), "_trimmed",
            mkvmerge=self.mkvmerge, ffmpeg=self.ffmpeg,
        )
        self.assertEqual(trimmed.suffix.lower(), ".mka")
        self.assertEqual(dub.read_bytes(), before)
        duration = _ffprobe_format(trimmed, "duration")
        self.assertGreater(duration, 1.0)
        self.assertLess(duration, 1.4)

        # M4A 往後移要補靜音封包，原 AAC 仍是輸出的後段，解碼後的波形要真的延遲。
        m4a = self.root / "chirp.m4a"
        _run([
            self.ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "aevalsrc=sin(2*PI*(80+t*280)*t):s=48000:d=2",
            "-c:a", "aac", "-b:a", "128k", "-ac", "2", str(m4a),
        ])
        m4a_before = _sha(m4a)
        source_adts = self.root / "source.aac"
        _run([
            self.ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(m4a), "-map", "0:a:0", "-c", "copy", "-f", "adts", str(source_adts),
        ])
        m4a_info = identify_media(self.mkvmerge, m4a)
        delayed = export_aligned_audio(
            m4a, m4a_info.tracks[0], _accepted(500, 1.0), "_aligned",
            mkvmerge=self.mkvmerge, ffmpeg=self.ffmpeg,
        )
        self.assertEqual(_sha(m4a), m4a_before)
        self.assertEqual(delayed.suffix.lower(), ".m4a")
        delayed_adts = self.root / "delayed.aac"
        _run([
            self.ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(delayed), "-map", "0:a:0", "-c", "copy", "-f", "adts", str(delayed_adts),
        ])
        original_packets = source_adts.read_bytes()
        self.assertTrue(delayed_adts.read_bytes().endswith(original_packets))
        self.assertGreater(delayed_adts.stat().st_size, source_adts.stat().st_size)
        source_pcm = _align_pcm(self.ffmpeg, m4a, 1.3)
        shifted_pcm = _align_pcm(self.ffmpeg, delayed, 1.9)
        self.assertLess(abs(_lag_ms(source_pcm, shifted_pcm) - 500), 12)

        # 多區段不能寫回 WAV 的單一取樣率，改封進 .mka，PCM 檔本身不變。
        wav = self.root / "ramp.wav"
        payload = b"".join(struct.pack("<h", (index * 17) % 2000 - 1000) for index in range(48000))
        with wave.open(str(wav), "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(48000)
            handle.writeframes(payload)
        wav_before = wav.read_bytes()
        wav_info = identify_media(self.mkvmerge, wav)
        segments = [
            AlignSegment(0.0, 1.0, 0.2, 1.0, 1, 1),
            AlignSegment(1.0, 2.0, 0.5, 1.0, 1, 1),
        ]
        piece = _accepted(200, 1.0, piecewise=True, segments=segments)
        piece_out = export_aligned_audio(
            wav, wav_info.tracks[0], piece, "_aligned",
            mkvmerge=self.mkvmerge, ffmpeg=self.ffmpeg,
        )
        self.assertEqual(piece_out.suffix.lower(), ".mka")
        self.assertEqual(wav.read_bytes(), wav_before)

        # 含影像的檔案只取出對齊的那一條音軌，不把整部影片再存一次。
        movie = self.root / "clip.mkv"
        _run([
            self.ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "testsrc=duration=1:size=32x24:rate=10",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1:sample_rate=48000",
            "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "ac3", "-b:a", "192k",
            str(movie),
        ])
        movie_before = _sha(movie)
        movie_info = identify_media(self.mkvmerge, movie)
        isolated = export_aligned_audio(
            movie, movie_info.tracks[0], _accepted(300, 1.0), "_aligned",
            mkvmerge=self.mkvmerge, ffmpeg=self.ffmpeg,
        )
        self.assertEqual(isolated.suffix.lower(), ".mka")
        self.assertEqual(_sha(movie), movie_before)
        isolated_info = identify_media(self.mkvmerge, isolated)
        self.assertEqual(len(isolated_info.tracks), 1)
        self.assertTrue(all(item.type == "audio" for item in isolated_info.all_tracks))
        self.assertGreater(_ffprobe_format(isolated, "start_time"), 0.2)
        self.assertLess(_ffprobe_format(isolated, "start_time"), 0.4)

    def test_mux_multiple_externals_same_mkv_realign_and_synced_subtitles(self) -> None:
        movie_path = self.root / "target.mkv"
        other_mkv = self.root / "other.mkv"
        movie_srt = self.root / "movie_sub.srt"
        ext_srt = self.root / "ext_sub.srt"
        movie_srt.write_text("1\n00:00:10,000 --> 00:00:12,000\n原字幕\n", encoding="utf-8")
        ext_srt.write_text("1\n00:00:10,000 --> 00:00:12,000\n外部字幕\n", encoding="utf-8")
        _run([
            self.ffmpeg, "-y",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=20:sample_rate=48000",
            "-f", "lavfi", "-i", "sine=frequency=550:duration=20:sample_rate=48000",
            "-i", str(movie_srt),
            "-map", "0:a", "-map", "1:a", "-map", "2:s",
            "-c:a", "pcm_s16le", "-c:s", "srt",
            "-metadata:s:a:0", "language=jpn",
            "-metadata:s:a:1", "language=chi",
            "-metadata:s:s:0", "language=chi",
            str(movie_path),
        ])
        _run([
            self.ffmpeg, "-y",
            "-f", "lavfi", "-i", "sine=frequency=660:duration=20:sample_rate=48000",
            "-c:a", "pcm_s16le",
            "-metadata:s:a:0", "language=yue",
            str(other_mkv),
        ])
        movie_info = identify_media(self.mkvmerge, movie_path)
        other_info = identify_media(self.mkvmerge, other_mkv)
        sub_info = identify_media(self.mkvmerge, ext_srt)

        # 取消原 MKV 第 2 條音軌（#1），改用「同 MKV 重對齊」方式拉回並套用 -0.5s，同時再合併 other.mkv 音軌 (+1.5s, 25/24)
        # 並將外部 ext_sub.srt 套用 +1.5s, 25/24 一起合併，原 MKV 字幕也套用 -0.5s
        old_chi_tid = movie_info.tracks[1].track_id
        for t in movie_info.all_tracks:
            if t.id == old_chi_tid:
                t.keep = False
        orig_sub_tid = movie_info.subtitles[0].track_id
        out = build_output_path(movie_path, "_multi")
        cmd = build_mux_command(
            self.mkvmerge,
            movie_path,
            output=out,
            movie_track_names={movie_info.tracks[0].track_id: "日語原音", orig_sub_tid: "原字幕微調"},
            movie_tracks=movie_info.all_tracks,
            extra_externals=[
                align_logic.MuxExternalInput(
                    path=other_mkv,
                    track_id=other_info.tracks[0].track_id,
                    offset=1.5,
                    ratio=25 / 24,
                    track_name="粵語配音",
                    language="yue",
                ),
                align_logic.MuxExternalInput(
                    path=movie_path,
                    track_id=old_chi_tid,
                    offset=-0.5,
                    ratio=1.0,
                    track_name="國語重對齊",
                    language="zh-Hant",
                ),
            ],
            extra_subtitles=[
                align_logic.MuxSubtitleInput(
                    path=ext_srt,
                    track_id=sub_info.subtitles[0].track_id,
                    offset=1.5,
                    ratio=25 / 24,
                    track_name="繁體中文對齊",
                    language="zh-Hant",
                ),
            ],
            movie_track_syncs={orig_sub_tid: (-0.5, 1.0)},
        )
        align_logic.run_mkvmerge(cmd)
        merged = identify_media(self.mkvmerge, out)
        self.assertEqual([t.name for t in merged.tracks], ["日語原音", "粵語配音", "國語重對齊"])
        self.assertEqual([s.name for s in merged.subtitles], ["原字幕微調", "繁體中文對齊"])
        self.assertEqual([t.type for t in merged.all_tracks], ["audio", "audio", "audio", "subtitles", "subtitles"])

        # 用 mkvextract 抽出兩條字幕，驗證時間戳真的依照 offset & ratio 改變
        extract = align_logic.find_mkvextract(self.mkvmerge)
        ex_orig = self.root / "ex_orig.srt"
        ex_ext = self.root / "ex_ext.srt"
        _run([
            extract, str(out), "tracks",
            f"{merged.subtitles[0].track_id}:{ex_orig}",
            f"{merged.subtitles[1].track_id}:{ex_ext}",
        ])
        # 原字幕 10.000s - 0.500s = 9.500s（允許 1ms 量化）
        orig_txt = ex_orig.read_text(encoding="utf-8")
        self.assertTrue("00:00:09,499" in orig_txt or "00:00:09,500" in orig_txt, msg=orig_txt)
        # 外部字幕 10.000s * (25/24) + 1.500s = 11.916667s -> 00:00:11,917 (或 916)
        ext_txt = ex_ext.read_text(encoding="utf-8")
        self.assertTrue("00:00:11,916" in ext_txt or "00:00:11,917" in ext_txt, msg=ext_txt)


class FitCheckpointTests(unittest.TestCase):
    def test_cut_prefers_standard_ratio_over_cut_induced_stretch(self) -> None:
        """片中有剪輯時，頭+尾也能連成一條斜線；應優先採用速度比 1.0 的中+尾，而不是 1.035 的離譜速度比。"""
        head = align_logic.CheckpointResult("頭段", 32.0, 32.0 - 1.7, 0.96)
        mid = align_logic.CheckpointResult("中段", 120.0, 120.0 + 4.3, 0.96)
        tail = align_logic.CheckpointResult("尾段", 202.0, 202.0 + 4.3, 0.97)
        fitted = align_logic._fit_checkpoints([head, mid, tail])
        assert fitted is not None
        offset, ratio, _mask, _drift, cut = fitted
        self.assertAlmostEqual(ratio, 1.0, places=6)
        self.assertAlmostEqual(offset, 4.3, places=3)
        self.assertTrue(cut)
        self.assertFalse(head.inlier)
        self.assertTrue(mid.inlier and tail.inlier)

    def test_real_speed_change_still_fits_all_points(self) -> None:
        ratio = 25 / 24
        pts = [
            align_logic.CheckpointResult(label, t, -1.706 + ratio * t, 0.9)
            for label, t in (("頭段", 31.0), ("中段", 116.0), ("尾段", 196.0))
        ]
        fitted = align_logic._fit_checkpoints(pts)
        assert fitted is not None
        self.assertAlmostEqual(fitted[1], ratio, places=6)
        self.assertTrue(all(p.inlier for p in pts))


class ConditionTests(unittest.TestCase):
    def _accepted(self) -> AlignResult:
        return AlignResult(
            offset=1.25,
            ratio=25 / 24,
            score=0.66,
            prominence=0.2,
            window_seconds=300,
            accepted=True,
            overlap_seconds=280,
            band_scores={"low": 0.7},
            speech_score=0.05,
            delay_ms=1250,
            ratio_num=25,
            ratio_den=24,
            sync="0:1250,25/24",
            notes=[],
        )

    def test_linear_condition_roundtrip(self) -> None:
        payload = condition_payload(self._accepted())
        self.assertEqual(payload["kind"], "mkv-audio-align-condition")
        self.assertEqual(payload["version"], 1)
        self.assertFalse(payload["piecewise"])
        self.assertEqual(payload["segments"], [])
        self.assertEqual(payload["delay_ms"], 1250)
        self.assertEqual((payload["ratio_num"], payload["ratio_den"]), (25, 24))
        self.assertIn("25/24", payload["summary"])
        folder = tempfile.TemporaryDirectory()
        try:
            dest = Path(folder.name) / "dub.align.json"
            write_condition_file(dest, self._accepted())
            loaded = json.loads(dest.read_text(encoding="utf-8"))
        finally:
            folder.cleanup()
        self.assertEqual(loaded["sync"], "0:1250,25/24")

    def test_piecewise_condition_keeps_segments_until_manual(self) -> None:
        result = self._accepted()
        result.piecewise = True
        result.segments = [
            AlignSegment(0.0, 100.0, 1.25, 1.0, 1, 1, lock_times=(10.0, 40.0, 70.0)),
            AlignSegment(100.0, 200.0, 2.5, 25 / 24, 25, 24, cut=True, restart_ms=80.0),
        ]
        payload = condition_payload(result)
        self.assertTrue(payload["piecewise"])
        self.assertEqual(len(payload["segments"]), 2)
        self.assertEqual(payload["segments"][0]["lock_times"], [10.0, 40.0, 70.0])
        self.assertEqual(payload["segments"][1]["restart_ms"], 80.0)
        self.assertIn("多區段", payload["summary"])
        tuned = align_logic.apply_manual_tuning(result, 0.05, 1001 / 1000, 0, is_manual=True)
        manual = condition_payload(tuned)
        self.assertFalse(manual["piecewise"])
        self.assertEqual(manual["segments"], [])
        self.assertEqual(manual["delay_ms"], 50)
        self.assertEqual((manual["ratio_num"], manual["ratio_den"]), (1001, 1000))

    def test_rejected_result_is_not_exported(self) -> None:
        result = self._accepted()
        result.accepted = False
        with self.assertRaises(AlignError):
            condition_payload(result)


class TrackLabelTests(unittest.TestCase):
    def test_label_uses_chinese_language(self) -> None:
        track = AudioTrack(1, 0, "AC-3", "jpn", "Commentary", 6, 48000, True)
        self.assertIn("日語", track.label())
        self.assertIn("預設", track.label())
        self.assertIn("6ch", track.label())


if __name__ == "__main__":
    unittest.main()
