"""比對外部音軌和 MKV 內音軌的時間差與速度比。

模型是：

    MKV 時間 = offset + ratio × 外部時間

offset 單位是秒。正值表示外部音軌的開頭落在 MKV 較後面，加入檔案時要延遲。
ratio > 1 表示外部音軌偏快，mkvmerge 會把時間軸乘上這個比。

不同語言的口白波形不會一樣，所以對齊不用口白頻段。
用的是低頻（音樂低音、爆炸）、高頻音效、瞬態，以及立體聲側邊
（中間人聲會被減掉）。口白帶只算出來當參考，不參與對齊。
對上之後，念白會落在同一個畫面時間。

未指定區間時，搜尋先看前 1 分鐘。沒有穩定重合就改前 5 分鐘，再加大到 15、30、60 分鐘。
若指定取樣起點和比對長度，就只比對那一段（片頭廣告可跳過），不再自動加長。
初步對上之後，從取樣起點往後找共同音效：先鎖定三個音效點，算出這一段的
偏移和速度比，再沿這條線往後比。下一個音效點偏差超過 40ms，就從那裡重找
三個音效點並重算，一直到音軌結尾。整段都在 40ms 以內就用一組 --sync；
分成兩段以上時，另存改寫各段時間戳。
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from shutil import which

import numpy as np
from numpy.lib.stride_tricks import as_strided
from scipy.signal import butter, sosfiltfilt

MKVMERGE_DEFAULT = Path(r"C:\Program Files\MKVToolNix\mkvmerge.exe")
SAMPLE_RATE = 16000
HOP = 160
ENV_HZ = SAMPLE_RATE / HOP
WINDOW_STEPS = (60.0, 300.0, 900.0, 1800.0, 3600.0)
MIN_RATIO = 0.95
MAX_RATIO = 1.05
MIN_SCORE = 0.30
MIN_PROMINENCE = 0.045
MIN_ANCHOR_SCORE = 0.22
MIN_OVERLAP_S = 8.0
MIN_SUPPORT_SCORE = 0.18
# 鎖定三個音效點後往後走。下一個點偏離這條線超過 40ms，就重鎖三點。
DRIFT_BREAK_S = 0.040
EFFECT_BUCKET_S = 45.0
EFFECT_PROBE_S = 16.0
LOCK_SPAN_S = 30.0
LOCK_GAP_S = 8.0
LOCK_SCORE = 0.35

MOVIE_EXT = {".mkv", ".mk3d", ".mks", ".mp4", ".m4v", ".mov", ".ts", ".m2ts"}
AUDIO_EXT = {
    ".mka", ".wav", ".flac", ".mp3", ".aac", ".m4a", ".ac3", ".eac3", ".ec3",
    ".dts", ".ogg", ".opus", ".wma", ".aiff", ".aif", ".mp2", ".thd", ".truehd", ".m4b",
}
SUBTITLE_EXT = {".srt", ".ass", ".ssa", ".sup", ".sub", ".idx", ".vtt", ".mks"}

# 口白帶權重是 0：只報告，不拿來決定 offset。
BASE_WEIGHTS = {
    "low": 0.30,
    "high": 0.20,
    "flux": 0.22,
    "hits": 0.20,
    "side": 0.08,
}
BAND_LABELS = {
    "low": "低頻",
    "high": "高頻音效",
    "flux": "瞬態",
    "hits": "關鍵聲響",
    "side": "立體聲側邊",
    "speech": "口白帶",
}
_LANG = {
    "jpn": "日語", "ja": "日語",
    "eng": "英語", "en": "英語",
    "chi": "中文", "zh": "中文", "zho": "中文",
    "cmn": "國語", "yue": "粵語", "nan": "閩南語",
    "kor": "韓語", "ko": "韓語",
    "fre": "法語", "fra": "法語", "fr": "法語",
    "ger": "德語", "deu": "德語", "de": "德語",
    "spa": "西班牙語", "es": "西班牙語",
    "ita": "義大利語", "it": "義大利語",
    "und": "未標記",
}
_SOS: dict[tuple[float, float, float], np.ndarray] = {}
_PROGRESS = re.compile(r"(?:Progress|進度)\s*[:：]\s*(\d{1,3})\s*%", re.IGNORECASE)
_FILM_RATIOS = (
    1.0,
    1000 / 1001,
    1001 / 1000,
    24 / 25,
    25 / 24,
    960 / 1001,
    25025 / 24000,
)

# --- MKVTrackPicker 語系與軌道挑選常數 ---
_ISO_TO_KEY = {
    "jp": "ja", "jpn": "ja", "ja": "ja",
    "en": "en", "eng": "en",
    "es": "es", "spa": "es",
    "fr": "fr", "fre": "fr", "fra": "fr",
    "de": "de", "ger": "de", "deu": "de",
    "zh": "zh", "chi": "zh", "zho": "zh", "cmn": "zh",
    "ko": "ko", "kor": "ko",
    "pt": "pt", "por": "pt",
    "it": "it", "ita": "it",
    "ru": "ru", "rus": "ru",
    "nl": "nl", "dut": "nl", "nld": "nl",
    "cs": "cs", "cze": "cs", "ces": "cs",
    "ro": "ro", "rum": "ro", "ron": "ro",
    "el": "el", "gre": "el", "ell": "el",
    "is": "is", "ice": "is", "isl": "is",
    "mk": "mk", "mac": "mk", "mkd": "mk",
    "ms": "ms", "may": "ms", "msa": "ms",
    "my": "my", "bur": "my", "mya": "my",
    "fa": "fa", "per": "fa", "fas": "fa",
    "sq": "sq", "alb": "sq", "sqi": "sq",
    "hy": "hy", "arm": "hy", "hye": "hy",
    "eu": "eu", "baq": "eu", "eus": "eu",
    "ka": "ka", "geo": "ka", "kat": "ka",
    "bo": "bo", "tib": "bo", "bod": "bo",
    "cy": "cy", "wel": "cy", "cym": "cy",
    "mi": "mi", "mao": "mi", "mri": "mi",
    "sk": "sk", "slo": "sk", "slk": "sk",
    "sl": "sl", "slv": "sl",
    "hr": "hr", "hrv": "hr", "scr": "hr",
    "sr": "sr", "srp": "sr", "scc": "sr",
    "uk": "uk", "ukr": "uk",
    "pl": "pl", "pol": "pl",
    "sv": "sv", "swe": "sv",
    "no": "no", "nor": "no",
    "nb": "nb", "nob": "nb",
    "nn": "nn", "nno": "nn",
    "da": "da", "dan": "da",
    "fi": "fi", "fin": "fi",
    "hu": "hu", "hun": "hu",
    "tr": "tr", "tur": "tr",
    "he": "he", "heb": "he",
    "ar": "ar", "ara": "ar",
    "hi": "hi", "hin": "hi",
    "th": "th", "tha": "th",
    "vi": "vi", "vie": "vi",
    "id": "id", "ind": "id",
    "fil": "fil", "tl": "tl", "tgl": "tl",
    "yue": "yue", "nan": "nan", "hak": "hak", "wuu": "wuu",
    "gan": "gan", "hsn": "hsn", "cdo": "cdo", "cjy": "cjy",
    "und": "und",
}
_KEY_ALIAS = {
    "ja": "jpn", "en": "eng", "es": "spa", "fr": "fre", "de": "ger",
    "zh": "chi", "ko": "kor", "pt": "por", "it": "ita", "ru": "rus",
    "nl": "dut", "cs": "cze", "ro": "rum", "el": "gre", "pl": "pol",
    "sv": "swe", "hu": "hun", "tr": "tur", "he": "heb", "ar": "ara",
    "hi": "hin", "th": "tha", "vi": "vie", "id": "ind", "da": "dan",
    "fi": "fin", "no": "nor", "uk": "ukr",
}
_NAMES = {
    "ja": "日語", "en": "英語", "zh": "中文", "zh-Hant": "繁體中文", "zh-Hans": "簡體中文",
    "fr": "法語", "es": "西班牙語", "de": "德語", "ko": "韓語",
    "pt": "葡萄牙語", "pt-BR": "巴西葡萄牙語", "pt-PT": "葡萄牙語（葡萄牙）",
    "it": "義大利語", "ru": "俄語", "und": "未標語系",
    "yue": "粵語", "nan": "閩南語", "hak": "客家話", "wuu": "吳語",
    "th": "泰語", "vi": "越南語", "id": "印尼語", "ms": "馬來語",
    "hi": "印地語", "ar": "阿拉伯語", "he": "希伯來語", "tr": "土耳其語",
    "pl": "波蘭語", "nl": "荷蘭語", "sv": "瑞典語", "no": "挪威語",
    "nb": "書面挪威語", "nn": "新挪威語", "da": "丹麥語", "fi": "芬蘭語",
    "cs": "捷克語", "hu": "匈牙利語", "ro": "羅馬尼亞語", "uk": "烏克蘭語",
    "el": "希臘語", "bg": "保加利亞語", "hr": "克羅埃西亞語", "sr": "塞爾維亞語",
    "sk": "斯洛伐克語", "sl": "斯洛維尼亞語", "ca": "加泰隆尼亞語", "eu": "巴斯克語",
    "gl": "加利西亞語", "is": "冰島語", "lv": "拉脫維亞語", "lt": "立陶宛語",
    "et": "愛沙尼亞語", "fa": "波斯語", "tl": "他加祿語", "fil": "菲律賓語",
    "ta": "坦米爾語", "bn": "孟加拉語", "ur": "烏爾都語", "my": "緬甸語",
    "km": "高棉語", "lo": "寮語", "ka": "喬治亞語", "hy": "亞美尼亞語",
    "mk": "馬其頓語", "sq": "阿爾巴尼亞語", "be": "白俄羅斯語", "bs": "波士尼亞語",
    "af": "南非語", "sw": "斯瓦希里語", "la": "拉丁語", "eo": "世界語",
    "cy": "威爾斯語", "ga": "愛爾蘭語", "mul": "多語",
}
_CHINESE_PRIMARY = {"zh", "chi", "zho", "cmn"}
_CHINESE_EXTRA = {"yue", "nan", "hak", "wuu", "gan", "hsn", "cdo", "cjy"}
_HANT_REGIONS = {"TW", "HK", "MO"}
_HANS_REGIONS = {"CN", "SG"}
_SKIP_LANG = {"", "und", "undetermined", "mis", "mul", "zxx"}
_SUFFIX_BAD = set('\\/:*?"<>|')
_COMMENTARY = re.compile(
    r"commentary|commentaries|\bcomments?\b|評論|解說|解说|コメンタリー|コメンタリ",
    re.IGNORECASE,
)
_TYPE_LABEL = {
    "video": "影片",
    "audio": "音軌",
    "subtitles": "字幕",
    "buttons": "按鈕",
}
_KNOWN_TYPES = {"video", "audio", "subtitles", "buttons"}
_TRACK_FLAGS = (
    ("video", "-d", "-D"),
    ("audio", "-a", "-A"),
    ("subtitles", "-s", "-S"),
    ("buttons", "-b", "-B"),
)


class AlignError(Exception):
    pass


class Cancelled(Exception):
    pass


@dataclass
class AudioTrack:
    track_id: int
    ffmpeg_index: int
    codec: str
    language: str
    name: str
    channels: int
    sample_rate: float
    default: bool

    def label(self) -> str:
        lang = _LANG.get(self.language.lower(), self.language or "未標記")
        parts = [f"#{self.track_id}", lang]
        if self.codec:
            parts.append(self.codec)
        if self.channels:
            parts.append(f"{self.channels}ch")
        if self.name:
            parts.append(self.name)
        if self.default:
            parts.append("預設")
        return " · ".join(parts)


@dataclass
class SubtitleTrack:
    track_id: int
    codec: str
    language: str
    name: str
    default: bool
    forced: bool = False

    def label(self) -> str:
        lang = _LANG.get(self.language.lower(), self.language or "未標記")
        parts = [f"#{self.track_id}", lang]
        if self.codec:
            parts.append(self.codec)
        if self.name:
            parts.append(self.name)
        if self.default:
            parts.append("預設")
        if self.forced:
            parts.append("強制")
        return " · ".join(parts)


@dataclass
class TrackInfo:
    id: int
    type: str
    codec: str = ""
    codec_id: str = ""
    language: str = ""
    language_ietf: str = ""
    name: str = ""
    default: bool = False
    forced: bool = False
    enabled: bool = True
    commentary: bool = False
    hearing: bool = False
    visual: bool = False
    channels: int | None = None
    sample_rate: float | None = None
    dimensions: str = ""
    keep: bool = True
    key: str = ""

    def __post_init__(self) -> None:
        if not self.key:
            self.key = language_key(self.language, self.language_ietf)


@dataclass
class MediaInfo:
    path: Path
    tracks: list[AudioTrack]
    duration_s: float | None
    title: str = ""
    warnings: str = ""
    subtitles: list[SubtitleTrack] = field(default_factory=list)
    all_tracks: list[TrackInfo] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.all_tracks and (self.tracks or self.subtitles):
            synthesized: list[TrackInfo] = []
            for at in self.tracks:
                synthesized.append(
                    TrackInfo(
                        id=at.track_id,
                        type="audio",
                        codec=at.codec,
                        language=at.language,
                        name=at.name,
                        default=at.default,
                        channels=at.channels or None,
                        sample_rate=at.sample_rate or None,
                    )
                )
            for st in self.subtitles:
                synthesized.append(
                    TrackInfo(
                        id=st.track_id,
                        type="subtitles",
                        codec=st.codec,
                        language=st.language,
                        name=st.name,
                        default=st.default,
                        forced=st.forced,
                    )
                )
            synthesized.sort(key=lambda item: item.id)
            self.all_tracks = synthesized


@dataclass
class DropAssignment:
    movie: Path | None = None
    external: Path | None = None
    ignored: list[Path] = field(default_factory=list)


@dataclass
class MuxExternalInput:
    path: Path
    track_id: int
    offset: float = 0.0
    ratio: float = 1.0
    track_name: str | None = None
    language: str | None = None


@dataclass
class MuxSubtitleInput:
    """額外合併進目標 MKV 的字幕軌（可來自其他 MKV 或獨立字幕檔），支援套用對齊偏移與速度比。"""

    path: Path
    track_id: int
    offset: float = 0.0
    ratio: float = 1.0
    track_name: str | None = None
    language: str | None = None


@dataclass
class CheckpointResult:
    label: str
    ext_time: float
    mkv_time: float
    score: float
    residual_ms: float = 0.0
    inlier: bool = True


@dataclass
class AlignSegment:
    """外部時間落在 [ext_start, ext_end) 時，MKV 時間 = offset + ratio × 外部時間。"""

    ext_start: float
    ext_end: float
    offset: float
    ratio: float
    ratio_num: int = 1
    ratio_den: int = 1
    cut: bool = False
    lock_times: tuple[float, ...] = ()
    restart_ms: float = 0.0


@dataclass
class AlignResult:
    offset: float
    ratio: float
    score: float
    prominence: float
    window_seconds: float
    accepted: bool
    overlap_seconds: float
    band_scores: dict[str, float]
    speech_score: float | None
    delay_ms: int
    ratio_num: int
    ratio_den: int
    sync: str
    notes: list[str]
    anchor_scores: tuple[float, float] | None = None
    reason: str = ""
    checkpoints: list[CheckpointResult] = field(default_factory=list)
    max_drift_ms: float | None = None
    cut_mismatch: bool = False
    manual_adjusted: bool = False
    sample_start_mkv: float = 0.0
    sample_start_ext: float = 0.0
    segments: list[AlignSegment] = field(default_factory=list)
    piecewise: bool = False
    full_span: bool = False
    checked_manual: bool = False
    ratio_locked: bool = False


def no_window_flags() -> int:
    if sys.platform == "win32":
        return subprocess.CREATE_NO_WINDOW
    return 0


def find_tool(preferred: str, default: Path | None, name: str) -> str:
    candidates = [preferred]
    if default is not None:
        candidates.append(str(default))
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return str(Path(candidate))
    found = which(name)
    if found:
        return found
    return str(default) if default is not None else name


def find_mkvmerge(preferred: str = "") -> str:
    if preferred and Path(preferred).is_file():
        return str(Path(preferred))
    for candidate in (
        MKVMERGE_DEFAULT,
        Path(r"C:\Program Files (x86)\MKVToolNix\mkvmerge.exe"),
    ):
        if candidate.is_file():
            return str(candidate)
    found = which("mkvmerge")
    if found:
        return found
    return preferred or str(MKVMERGE_DEFAULT)


def find_mkvextract(mkvmerge: str) -> str:
    sibling = Path(mkvmerge).with_name("mkvextract.exe")
    if sibling.is_file():
        return str(sibling)
    found = which("mkvextract")
    if found:
        return found
    return str(sibling)


def find_ffmpeg(preferred: str = "") -> str:
    if preferred and Path(preferred).is_file():
        return str(Path(preferred))
    found = which("ffmpeg")
    if found:
        return found
    local_app = os.environ.get("LOCALAPPDATA", "")
    extra = [
        Path(r"C:\ffmpeg\bin\ffmpeg.exe"),
        Path(r"C:\Program Files\ffmpeg\bin\ffmpeg.exe"),
    ]
    if local_app:
        extra.append(Path(local_app) / r"Microsoft\WinGet\Links\ffmpeg.exe")
    for candidate in extra:
        if candidate.is_file():
            return str(candidate)
    return preferred or "ffmpeg"


def probe_tool(path: str) -> str:
    if not path:
        return ""
    resolved = str(Path(path)) if Path(path).is_file() else (which(path) or "")
    if not resolved:
        return ""
    stem = Path(resolved).stem.lower()
    flags = ("-version", "--version") if "ffmpeg" in stem else ("--version", "-version")
    for flag in flags:
        try:
            proc = subprocess.run(
                [resolved, flag],
                capture_output=True,
                timeout=20,
                creationflags=no_window_flags(),
            )
        except (OSError, subprocess.TimeoutExpired):
            return ""
        text = proc.stdout.decode("utf-8", "replace").strip()
        if not text:
            text = proc.stderr.decode("utf-8", "replace").strip()
        if proc.returncode == 0 and text:
            return text.splitlines()[0]
    return ""


def language_key(language: str, language_ietf: str = "") -> str:
    ietf = (language_ietf or "").strip().replace("_", "-")
    legacy = (language or "").strip().lower()
    if ietf and ietf.lower() not in _SKIP_LANG:
        return _normalize_ietf(ietf)
    if legacy and legacy not in _SKIP_LANG:
        return _ISO_TO_KEY.get(legacy, legacy)
    return "und"


def _normalize_ietf(tag: str) -> str:
    parts = [part for part in tag.split("-") if part]
    if not parts:
        return "und"
    primary = _ISO_TO_KEY.get(parts[0].lower(), parts[0].lower())
    script = ""
    region = ""
    for part in parts[1:]:
        if len(part) == 4 and part.isalpha() and not script:
            script = part[:1].upper() + part[1:].lower()
            continue
        if len(part) in {2, 3} and part.isalnum() and not region:
            region = part.upper()
    if primary in _CHINESE_PRIMARY or primary == "zh":
        if script in {"Hant", "Hans"}:
            return f"zh-{script}"
        if region in _HANT_REGIONS:
            return "zh-Hant"
        if region in _HANS_REGIONS:
            return "zh-Hans"
        return "zh"
    if primary == "pt" and region in {"BR", "PT"}:
        return f"pt-{region}"
    return primary


def is_chinese_key(key: str) -> bool:
    folded = key.lower()
    return folded == "zh" or folded.startswith("zh-") or folded in _CHINESE_EXTRA


def language_display(key: str) -> str:
    alias = _KEY_ALIAS.get(key, "")
    name = _NAMES.get(key, "")
    bits: list[str] = []
    if alias and alias != key:
        bits.append(alias)
    bits.append(key)
    if name:
        bits.append(name)
    return " · ".join(bits)


def track_name_key(name: str) -> str:
    return (name or "").strip().casefold()


def is_commentary(track: TrackInfo) -> bool:
    if track.commentary:
        return True
    return bool(_COMMENTARY.search(track.name or ""))


def type_label(track_type: str) -> str:
    return _TYPE_LABEL.get(track_type, track_type or "其他")


def channel_label(channels: int) -> str:
    return {1: "1ch", 2: "2ch", 6: "5.1", 8: "7.1"}.get(channels, f"{channels}ch")


def track_detail(track: TrackInfo) -> str:
    parts: list[str] = []
    if track.codec or track.codec_id:
        parts.append(track.codec or track.codec_id)
    if track.dimensions:
        parts.append(track.dimensions)
    if track.channels:
        parts.append(channel_label(int(track.channels)))
    if track.sample_rate:
        hz = float(track.sample_rate)
        parts.append(f"{hz / 1000:g} kHz" if hz >= 1000 else f"{hz:g} Hz")
    return " · ".join(parts)


def track_marks(track: TrackInfo) -> str:
    marks: list[str] = []
    if track.default:
        marks.append("預設")
    if track.forced:
        marks.append("強制")
    if is_commentary(track):
        marks.append("評論")
    if track.hearing:
        marks.append("聽障")
    if track.visual:
        marks.append("視障")
    if not track.enabled:
        marks.append("停用")
    return " · ".join(marks)


def rule_selects(track: TrackInfo, *, keys: set[str], names: set[str]) -> bool:
    lang_hit = track.key in keys
    name_hit = track_name_key(track.name) in names
    if keys and names:
        return lang_hit or name_hit
    if keys:
        return lang_hit
    if names:
        return name_hit
    return False


def apply_language_rule(
    tracks: list[TrackInfo],
    *,
    audio_keys: set[str],
    subtitle_keys: set[str],
    mode: str,
    drop_commentary: bool = False,
    keep_forced_subs: bool = True,
    audio_names: set[str] | None = None,
    subtitle_names: set[str] | None = None,
) -> None:
    if mode not in {"keep", "remove"}:
        raise AlignError(f"未知的篩選模式：{mode}")
    a_keys = set(audio_keys)
    s_keys = set(subtitle_keys)
    a_names = set(audio_names or ())
    s_names = set(subtitle_names or ())
    for track in tracks:
        if track.type == "audio":
            selected = rule_selects(track, keys=a_keys, names=a_names)
        elif track.type == "subtitles":
            selected = rule_selects(track, keys=s_keys, names=s_names)
        else:
            continue
        track.keep = selected if mode == "keep" else not selected
        if track.type == "subtitles" and keep_forced_subs and track.forced:
            track.keep = True
        if track.type == "audio" and drop_commentary and is_commentary(track):
            track.keep = False


def apply_preset_rule(
    tracks: list[TrackInfo],
    preset: str,
    *,
    keep_forced_subs: bool = True,
    drop_commentary: bool = False,
) -> None:
    if preset == "ja-zh":
        zh_keys = {t.key for t in tracks if t.type == "subtitles" and is_chinese_key(t.key)}
        apply_language_rule(
            tracks,
            audio_keys={"ja"},
            subtitle_keys=zh_keys or {"zh", "zh-Hant", "zh-Hans"},
            mode="keep",
            drop_commentary=drop_commentary,
            keep_forced_subs=keep_forced_subs,
        )
    elif preset == "drop-western":
        apply_language_rule(
            tracks,
            audio_keys={"en", "es", "fr"},
            subtitle_keys={"en", "es", "fr"},
            mode="remove",
            drop_commentary=drop_commentary,
            keep_forced_subs=keep_forced_subs,
        )
    else:
        raise AlignError(f"未知的預設規則：{preset}")


def validate_suffix(suffix: str) -> str:
    text = suffix.strip()
    if text.lower().endswith(".mkv"):
        text = text[:-4].strip()
    if not text:
        raise AlignError("後綴不可空白，否則會覆蓋原檔名")
    if any(ch in text for ch in _SUFFIX_BAD):
        raise AlignError('後綴不能包含 \\ / : * ? " < > |')
    if text.endswith(".") or text.endswith(" "):
        raise AlignError("後綴不能以空白或句點結尾")
    if text in {".", ".."}:
        raise AlignError("後綴無效")
    return text


def context_menu_command(pythonw: Path, script: Path) -> str:
    return f'"{pythonw}" "{script}" "%1"'


def _kind(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in MOVIE_EXT:
        return "movie"
    if ext in AUDIO_EXT:
        return "audio"
    return "other"


def assign_dropped_files(paths, target: str = "auto") -> DropAssignment:
    """把拖進來的檔案分成 MKV 參考檔和外部音軌。不存在的路徑放進 ignored。"""
    files: list[Path] = []
    ignored: list[Path] = []
    for raw in paths:
        path = Path(raw)
        if path.is_file():
            files.append(path)
        else:
            ignored.append(path)
    movie: Path | None = None
    external: Path | None = None
    pool = list(files)
    if target == "movie" and pool:
        movie = pool.pop(0)
    elif target == "external" and pool:
        external = pool.pop(0)
    for path in pool:
        kind = _kind(path)
        if kind == "movie" and movie is None:
            movie = path
        elif kind == "audio" and external is None:
            external = path
        elif kind == "movie" and external is None:
            external = path
        elif kind == "other" and movie is None:
            movie = path
        elif kind == "other" and external is None:
            external = path
        else:
            ignored.append(path)
    return DropAssignment(movie, external, ignored)


def collect_external_paths(paths) -> tuple[list[Path], list[Path]]:
    """收集拖進右側音軌來源區的多個檔案（支援 MKV 與各類音訊）。"""
    valid: list[Path] = []
    ignored: list[Path] = []
    for raw in paths:
        path = Path(raw)
        if path.is_file():
            valid.append(path)
        else:
            ignored.append(path)
    return valid, ignored


def plan_windows(
    duration: float | None,
    steps: list[float] | tuple[float, ...] | None = None,
) -> list[float]:
    """先 1 分鐘、再 5 分鐘，然後 15、30、60 分鐘。檔案較短就停在實際長度。

    steps 有給時改用那一串長度，仍會截到 duration。只給一個長度就只比那一段。
    """
    source = WINDOW_STEPS if steps is None else steps
    chosen_steps = [float(step) for step in source if float(step) > 0]
    if not chosen_steps:
        return []
    if duration is None or duration <= 0:
        return chosen_steps
    if duration < MIN_OVERLAP_S:
        return [float(duration)]
    chosen: list[float] = []
    for step in chosen_steps:
        if duration > step + 0.5:
            chosen.append(step)
        else:
            chosen.append(float(duration))
            break
    return chosen or [float(duration)]


def window_label(seconds: float) -> str:
    if abs(seconds - 60) < 1:
        return "前 1 分鐘"
    if abs(seconds - 300) < 1:
        return "前 5 分鐘"
    return f"前 {window_span_text(seconds)}"


def window_span_text(seconds: float) -> str:
    """比對長度，例如「10 分鐘」或「1 分 30 秒」。"""
    if seconds < 0:
        seconds = 0.0
    minutes = seconds / 60.0
    if minutes >= 1 and abs(minutes - round(minutes)) < 0.05:
        return f"{int(round(minutes))} 分鐘"
    whole = int(seconds)
    mins, secs = divmod(whole, 60)
    if mins and secs:
        return f"{mins} 分 {secs} 秒"
    if mins:
        return f"{mins} 分鐘"
    return f"{whole} 秒"


def sample_clock(seconds: float) -> str:
    """取樣起點，例如 5:00 或 1:05:00。"""
    total = int(round(float(seconds)))
    if total < 0:
        total = 0
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def hard_span_length(remain_mkv: float | None, remain_ext: float | None) -> float:
    """艱困比對用的長度：起點之後較短的那一條。還不知道長度時先解到檔尾。"""
    known = [float(value) for value in (remain_mkv, remain_ext) if value is not None and value > 0]
    if not known:
        return 24.0 * 3600.0
    return float(min(known))


def sample_range_label(
    seconds: float,
    start_mkv: float = 0.0,
    start_ext: float = 0.0,
    full_span: bool = False,
) -> str:
    """從檔頭開始時維持「前 N 分鐘」。有起點時寫出從幾分幾秒之後比對。"""
    if full_span:
        span = window_span_text(seconds)
        if abs(start_mkv) < 0.5 and abs(start_ext) < 0.5:
            return f"艱困比對整段 {span}"
        if abs(start_mkv - start_ext) < 0.5:
            return f"艱困比對 {sample_clock(start_mkv)} 之後的整段 {span}"
        return f"艱困比對，參考 {sample_clock(start_mkv)}、外部 {sample_clock(start_ext)} 之後的整段 {span}"
    if abs(start_mkv) < 0.5 and abs(start_ext) < 0.5:
        return window_label(seconds)
    span = window_span_text(seconds)
    if abs(start_mkv - start_ext) < 0.5:
        return f"{sample_clock(start_mkv)} 之後的 {span}"
    return f"參考 {sample_clock(start_mkv)}、外部 {sample_clock(start_ext)} 之後的 {span}"


def lift_sample_offset(local_offset: float, ratio: float, start_mkv: float, start_ext: float) -> float:
    """切片裡的 offset 換成整條檔案的 offset。

    切片時間：mkv_local = local_offset + ratio × ext_local
    檔案時間：mkv = start_mkv + local_offset + ratio × (ext - start_ext)
    所以 global_offset = start_mkv + local_offset − ratio × start_ext。
    """
    return float(start_mkv) + float(local_offset) - float(ratio) * float(start_ext)


_STANDARD_FILM_FRACTIONS = (
    (1.0, 1, 1),
    (1000 / 1001, 1000, 1001),
    (1001 / 1000, 1001, 1000),
    (24 / 25, 24, 25),
    (25 / 24, 25, 24),
    (960 / 1001, 960, 1001),
    (25025 / 24000, 25025, 24000),
)


def snap_film_ratio(ratio: float, span_seconds: float, tol_seconds: float = 0.030) -> float:
    """若估出的速度比與常見影視幀率比在整個跨度上的累積差距 <= tol_seconds，吸附到精確幀率比。"""
    eff_span = max(float(span_seconds), 20.0)
    best_val = ratio
    best_err = tol_seconds + 1.0
    for value, _num, _den in _STANDARD_FILM_FRACTIONS:
        err = abs(ratio - value) * eff_span
        if err <= tol_seconds and err < best_err:
            best_err = err
            best_val = value
    return best_val


def ratio_fraction(ratio: float) -> tuple[int, int]:
    for value, num, den in _STANDARD_FILM_FRACTIONS:
        if abs(ratio - value) <= 8e-6:
            return num, den
    frac = Fraction(ratio).limit_denominator(1000000)
    return frac.numerator, frac.denominator


def sync_argument(track_id: int, offset: float, ratio: float) -> tuple[int, int, int, str]:
    delay_ms = int(np.round(np.float64(offset) * 1000.0))
    num, den = ratio_fraction(ratio)
    return delay_ms, num, den, f"{track_id}:{delay_ms},{num}/{den}"


def _fill_sync(result: AlignResult, track_id: int) -> AlignResult:
    delay_ms, num, den, sync = sync_argument(track_id, result.offset, result.ratio)
    result.delay_ms = delay_ms
    result.ratio_num = num
    result.ratio_den = den
    result.sync = sync
    return result


def apply_manual_tuning(
    base: AlignResult | None,
    offset: float,
    ratio: float,
    track_id: int = 0,
    *,
    is_manual: bool = True,
) -> AlignResult:
    """根據手動微調的 offset（秒）與 ratio 重新計算 sync 參數與頭中尾各點殘差。"""
    if not np.isfinite(offset) or not np.isfinite(ratio) or not (0.2 <= ratio <= 5.0):
        raise AlignError("速度比或延遲數值超出合理範圍")
    if base is None:
        tuned = AlignResult(
            offset=float(offset),
            ratio=float(ratio),
            score=0.0,
            prominence=0.0,
            window_seconds=0.0,
            accepted=True,
            overlap_seconds=0.0,
            band_scores={},
            speech_score=None,
            delay_ms=0,
            ratio_num=1,
            ratio_den=1,
            sync="",
            notes=["手動設定對齊參數。"],
            manual_adjusted=is_manual,
        )
        return _fill_sync(tuned, track_id)

    new_cps: list[CheckpointResult] = []
    for cp in base.checkpoints:
        res_ms = float((cp.mkv_time - (offset + ratio * cp.ext_time)) * 1000.0)
        new_cps.append(
            CheckpointResult(
                label=cp.label,
                ext_time=cp.ext_time,
                mkv_time=cp.mkv_time,
                score=cp.score,
                residual_ms=res_ms,
                inlier=abs(res_ms) <= 120.0,
            )
        )
    max_drift = max((abs(cp.residual_ms) for cp in new_cps), default=None) if new_cps else None
    tuned = AlignResult(
        offset=float(offset),
        ratio=float(ratio),
        score=base.score,
        prominence=base.prominence,
        window_seconds=base.window_seconds,
        accepted=True if is_manual else base.accepted,
        overlap_seconds=base.overlap_seconds,
        band_scores=dict(base.band_scores),
        speech_score=base.speech_score,
        delay_ms=0,
        ratio_num=1,
        ratio_den=1,
        sync="",
        notes=list(base.notes),
        anchor_scores=base.anchor_scores,
        reason="" if is_manual else base.reason,
        checkpoints=new_cps,
        max_drift_ms=max_drift,
        cut_mismatch=base.cut_mismatch,
        manual_adjusted=is_manual,
        sample_start_mkv=base.sample_start_mkv,
        sample_start_ext=base.sample_start_ext,
        piecewise=False,
        segments=[],
        full_span=base.full_span,
        checked_manual=bool(base.checked_manual),
    )
    if is_manual and base.piecewise:
        tuned.notes.append("手動微調改回整軌同一組偏移和速度比。")
    return _fill_sync(tuned, track_id)


CONDITION_KIND = "mkv-audio-align-condition"
CONDITION_VERSION = 1


def _segment_payload(seg: AlignSegment) -> dict:
    num, den = int(seg.ratio_num), int(seg.ratio_den)
    if num <= 0 or den <= 0:
        num, den = ratio_fraction(seg.ratio)
    return {
        "ext_start": float(seg.ext_start),
        "ext_end": float(seg.ext_end),
        "offset": float(seg.offset),
        "ratio": float(seg.ratio),
        "ratio_num": int(num),
        "ratio_den": int(den),
        "cut": bool(seg.cut),
        "lock_times": [float(item) for item in seg.lock_times],
        "restart_ms": float(seg.restart_ms),
    }


def condition_payload(result: AlignResult) -> dict:
    """把已接受的對齊結果寫成批次工具能讀的條件。手動微調只留整軌一組。"""
    if not result.accepted:
        raise AlignError("還沒有可匯出的對齊結果")
    num, den = int(result.ratio_num), int(result.ratio_den)
    if num <= 0 or den <= 0:
        num, den = ratio_fraction(result.ratio)
    piecewise = bool(result.piecewise and len(result.segments) >= 2 and not result.manual_adjusted)
    segments = [_segment_payload(seg) for seg in result.segments] if piecewise else []
    if piecewise:
        summary = segment_summary_text(result)
    else:
        summary = f"延遲 {int(result.delay_ms):+d} ms，速度比 {num}/{den}"
    return {
        "kind": CONDITION_KIND,
        "version": CONDITION_VERSION,
        "offset": float(result.offset),
        "ratio": float(result.ratio),
        "delay_ms": int(result.delay_ms),
        "ratio_num": int(num),
        "ratio_den": int(den),
        "sync": str(result.sync),
        "piecewise": piecewise,
        "manual": bool(result.manual_adjusted),
        "segments": segments,
        "summary": summary,
    }


def write_condition_file(path: Path, result: AlignResult) -> None:
    dest = Path(path)
    payload = condition_payload(result)
    dest.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def offset_text(offset: float) -> str:
    clock = _clock(abs(offset))
    if offset >= 0.0005:
        return f"+{offset:.3f} 秒（外部音軌延遲 {clock}）"
    if offset <= -0.0005:
        return f"{offset:.3f} 秒（外部音軌提前 {clock}）"
    return "+0.000 秒（兩邊同時開始）"


def ratio_text(ratio: float, num: int, den: int) -> str:
    if num == den:
        return "1.000000（同速）"
    if ratio > 1:
        note = "外部音軌偏快，時間軸要拉長"
    else:
        note = "外部音軌偏慢，時間軸要縮短"
    return f"{ratio:.6f}（{num}/{den}，{note}）"


def formula_text(offset: float, ratio: float) -> str:
    return f"MKV 時間 = {offset:+.3f} + {ratio:.6f} × 外部時間"


def _clock(seconds: float) -> str:
    total_ms = int(np.round(np.float64(seconds) * 1000.0))
    milli = total_ms % 1000
    total_s = total_ms // 1000
    sec = total_s % 60
    minutes = (total_s // 60) % 60
    hours = total_s // 3600
    if hours:
        return f"{hours}:{minutes:02d}:{sec:02d}.{milli:03d}"
    return f"{minutes:02d}:{sec:02d}.{milli:03d}"


def band_score_text(scores: dict[str, float], speech: float | None) -> str:
    parts = []
    for key in ("low", "high", "flux", "hits", "side"):
        if key in scores:
            parts.append(f"{BAND_LABELS[key]} {scores[key]:.2f}")
    text = "、".join(parts) if parts else "沒有可用頻帶"
    if speech is not None:
        text += f"。口白帶參考 {speech:.2f}，這項不參與對齊"
    return text


def _segment_phrase(seg: AlignSegment, index: int) -> str:
    start = sample_clock(seg.ext_start)
    end = sample_clock(seg.ext_end)
    if seg.ratio_num == seg.ratio_den:
        speed = "同速"
    else:
        speed = f"{seg.ratio:.6f}（{seg.ratio_num}/{seg.ratio_den}）"
    locks = ""
    if len(seg.lock_times) >= 3:
        clocks = "、".join(sample_clock(t) for t in seg.lock_times[:3])
        locks = f"，三個音效點 {clocks}"
    if seg.cut:
        reason = "，剪輯斷點"
    elif index > 0 and abs(seg.restart_ms) >= 40.0:
        reason = f"，偏差超過 40ms（{seg.restart_ms:+.0f}ms）後重鎖"
    else:
        reason = ""
    return f"{start}–{end} 偏移 {seg.offset:+.3f} 秒、{speed}{locks}{reason}"


def segment_summary_text(result: AlignResult) -> str:
    if len(result.segments) < 2:
        return ""
    parts = [_segment_phrase(seg, index) for index, seg in enumerate(result.segments)]
    return "多區段：" + "；".join(parts)


def _checkpoint_phrase(cp: CheckpointResult) -> str:
    stamp = _clock(cp.ext_time).split(".")[0]
    picture = _clock(cp.mkv_time).split(".")[0]
    tag = f"{cp.label} 外部 {stamp}→參考 {picture}（{cp.residual_ms:+.0f}ms，分數 {cp.score:.2f}）"
    if not cp.inlier:
        tag += "[偏離]"
    return tag


def _manual_check_text(result: AlignResult) -> str:
    """手動值在前、中、尾和波形實際位置差幾毫秒。正值表示聲音比這組設定晚。"""
    if not result.checkpoints:
        return "手動值波形檢查：前、中、尾都對不上。"
    order = ("頭段", "中段", "尾段")
    by_label = {cp.label: cp for cp in result.checkpoints}
    uses_span = any(cp.label in order for cp in result.checkpoints)
    parts: list[str] = []
    for label in order:
        cp = by_label.get(label)
        if cp is None:
            if uses_span:
                parts.append(f"{label}對不上")
            continue
        mark = "" if cp.inlier else "[偏離]"
        parts.append(f"{label}差 {cp.residual_ms:+.0f}ms（分數 {cp.score:.2f}）{mark}")
    for cp in result.checkpoints:
        if cp.label in order:
            continue
        mark = "" if cp.inlier else "[偏離]"
        parts.append(f"{cp.label}差 {cp.residual_ms:+.0f}ms（分數 {cp.score:.2f}）{mark}")
    worst = max(abs(cp.residual_ms) for cp in result.checkpoints)
    text = "手動值波形檢查：" + " · ".join(parts) + f"。最大 {worst:.0f}ms。"
    missing = uses_span and any(label not in by_label for label in order)
    if missing:
        text += "有區段對不上。"
    elif worst <= 40.0:
        text += "前中後都接近這組設定。"
    else:
        text += "有位置差超過 40ms。"
    return text


def checkpoint_summary_text(result: AlignResult) -> str:
    if result.checked_manual:
        return _manual_check_text(result)
    spans = segment_summary_text(result)
    if not result.checkpoints:
        text = "短音訊（沒有足夠的共同音效錨點）"
        if spans:
            text += "\n" + spans
        return text
    held = [cp for cp in result.checkpoints if cp.label == "沿用"]
    shown = [cp for cp in result.checkpoints if cp.label != "沿用"]
    parts = [_checkpoint_phrase(cp) for cp in shown]
    text = f"共同音效錨點 {len(result.checkpoints)} 個"
    if parts:
        text += "：" + " · ".join(parts)
    if held:
        worst = max(abs(cp.residual_ms) for cp in held)
        text += f" · 沿線再比 {len(held)} 個（最大 {worst:.0f}ms）"
    if spans:
        text += "\n" + spans
    elif any(cp.label.startswith("鎖定") for cp in result.checkpoints):
        text += "\n鎖定三個音效點後往後比對，偏差都在 40ms 以內，整軌用同一組偏移和速度比。"
    elif len(result.checkpoints) >= 2:
        text += "\n各錨點落在同一條線，整軌用同一組偏移和速度比。"
    return text


def extract_json(text: str) -> dict:
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end < start:
        raise AlignError("mkvmerge 沒有回傳 JSON")
    try:
        data = json.loads(text[start : end + 1])
    except json.JSONDecodeError as exc:
        raise AlignError("mkvmerge 的 JSON 無法解析") from exc
    if not isinstance(data, dict):
        raise AlignError("mkvmerge 的 JSON 不是物件")
    return data


def identify_media(mkvmerge: str, path: Path, timeout: float = 180) -> MediaInfo:
    if not Path(mkvmerge).is_file() and which(mkvmerge) is None:
        raise AlignError(f"找不到 mkvmerge：{mkvmerge}")
    proc = subprocess.run(
        [
            mkvmerge,
            "--ui-language", "en",
            "--output-charset", "UTF-8",
            "--identification-format", "json",
            "--identify",
            str(path),
        ],
        capture_output=True,
        timeout=timeout,
        creationflags=no_window_flags(),
    )
    stdout = proc.stdout.decode("utf-8", "replace")
    stderr = proc.stderr.decode("utf-8", "replace").strip()
    if not stdout.strip():
        raise AlignError(stderr or f"mkvmerge 結束碼 {proc.returncode}")
    data = extract_json(stdout)
    if proc.returncode not in {0, 1} and not data.get("tracks"):
        raise AlignError(stderr or f"mkvmerge 結束碼 {proc.returncode}")
    container = data.get("container") or {}
    if container and container.get("recognized") is False:
        raise AlignError("mkvmerge 無法辨識這個檔案")
    if container and container.get("supported") is False:
        raise AlignError("mkvmerge 不支援這個檔案")
    props = container.get("properties") or {}
    duration_s = _duration_seconds(props.get("duration"))
    title = str(props.get("title") or "")
    tracks: list[AudioTrack] = []
    subtitles: list[SubtitleTrack] = []
    all_tracks: list[TrackInfo] = []
    audio_ordinal = 0
    for raw in data.get("tracks") or []:
        if not isinstance(raw, dict) or "id" not in raw:
            continue
        kind = str(raw.get("type") or "").lower()
        track_props = raw.get("properties") or {}
        track_id = int(raw["id"])
        codec = str(raw.get("codec") or track_props.get("codec_id") or "")
        codec_id = str(track_props.get("codec_id") or "")
        language = str(track_props.get("language") or "")
        language_ietf = str(track_props.get("language_ietf") or "")
        name = str(track_props.get("track_name") or "")
        default = _as_bool(track_props.get("default_track"))
        forced = _as_bool(track_props.get("forced_track"))
        enabled = _as_bool(track_props.get("enabled_track", True)) if "enabled_track" in track_props else True
        channels = _as_int(track_props.get("audio_channels"))
        sample_rate = _as_float(track_props.get("audio_sampling_frequency"))
        dim_raw = str(track_props.get("display_dimensions") or track_props.get("pixel_dimensions") or "").strip()
        dimensions = "" if dim_raw in {"", "0x0"} else dim_raw
        all_tracks.append(
            TrackInfo(
                id=track_id,
                type=kind,
                codec=codec,
                codec_id=codec_id,
                language=language,
                language_ietf=language_ietf,
                name=name,
                default=default,
                forced=forced,
                enabled=enabled,
                commentary=_as_bool(track_props.get("flag_commentary")),
                hearing=_as_bool(track_props.get("flag_hearing_impaired")),
                visual=_as_bool(track_props.get("flag_visual_impaired")),
                channels=channels or None,
                sample_rate=sample_rate or None,
                dimensions=dimensions,
                keep=True,
                key=language_key(language, language_ietf),
            )
        )
        if kind == "audio":
            tracks.append(
                AudioTrack(
                    track_id=track_id,
                    ffmpeg_index=audio_ordinal,
                    codec=codec,
                    language=language,
                    name=name,
                    channels=channels,
                    sample_rate=sample_rate,
                    default=default,
                )
            )
            audio_ordinal += 1
        elif kind == "subtitles":
            subtitles.append(
                SubtitleTrack(
                    track_id=track_id,
                    codec=codec,
                    language=language,
                    name=name,
                    default=default,
                    forced=forced,
                )
            )
    if not tracks and not subtitles:
        raise AlignError("檔案裡沒有音軌")
    return MediaInfo(
        path=Path(path),
        tracks=tracks,
        duration_s=duration_s,
        title=title,
        warnings=stderr,
        subtitles=subtitles,
        all_tracks=all_tracks,
    )


def _duration_seconds(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    # mkvmerge 的 container duration 是奈秒。
    return number / 1_000_000_000.0


def _as_int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _as_float(value) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _as_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes"}
    return False


def _band_sos(lo: float, hi: float) -> np.ndarray:
    key = (float(SAMPLE_RATE), lo, hi)
    cached = _SOS.get(key)
    if cached is None:
        cached = butter(4, [lo, hi], btype="bandpass", fs=SAMPLE_RATE, output="sos")
        _SOS[key] = cached
    return cached


def _log_rms(wave: np.ndarray, hop: int = HOP) -> np.ndarray:
    count = len(wave) // hop
    if count <= 0:
        return np.zeros(1, dtype=np.float64)
    frames = np.asarray(wave[: count * hop], dtype=np.float64).reshape(count, hop)
    rms = np.sqrt(np.mean(frames * frames, axis=1) + 1e-12)
    median = float(np.median(rms))
    if median < 1e-8:
        median = 1.0
    return np.log1p(rms / median)


def _highpass_envelope(values: np.ndarray, seconds: float = 1.5) -> np.ndarray:
    win = max(3, int(round(seconds * ENV_HZ)))
    if len(values) <= win:
        return values - np.mean(values)
    kernel = np.ones(win, dtype=np.float64) / win
    slow = np.convolve(values, kernel, mode="same")
    return values - slow


def _filter_band(wave: np.ndarray, lo: float, hi: float) -> np.ndarray:
    if len(wave) < HOP * 4:
        return np.zeros(1, dtype=np.float64)
    try:
        filtered = sosfiltfilt(_band_sos(lo, hi), np.asarray(wave, dtype=np.float64))
    except ValueError:
        return np.zeros(1, dtype=np.float64)
    return _highpass_envelope(_log_rms(filtered))


def _spectral_flux(wave: np.ndarray) -> np.ndarray:
    """語音頻段壓低後的頻譜通量。音效和配樂打擊還在，口白起音貢獻很小。"""
    n_fft = 512
    if len(wave) < n_fft:
        return np.zeros(1, dtype=np.float64)
    samples = np.ascontiguousarray(wave, dtype=np.float64)
    window = np.hanning(n_fft)
    freqs = np.fft.rfftfreq(n_fft, 1.0 / SAMPLE_RATE)
    weight = np.ones(freqs.shape, dtype=np.float64)
    weight[(freqs >= 250.0) & (freqs <= 3200.0)] = 0.12
    total = (len(samples) - n_fft) // HOP + 1
    item = samples.strides[0]
    flux = np.empty(total, dtype=np.float64)
    prev: np.ndarray | None = None
    chunk = 2048
    for start in range(0, total, chunk):
        count = min(chunk, total - start)
        frames = as_strided(
            samples[start * HOP :],
            shape=(count, n_fft),
            strides=(HOP * item, item),
        )
        mag = np.abs(np.fft.rfft(frames * window, axis=1))
        delta = np.empty_like(mag)
        if prev is None:
            delta[0] = 0.0
        else:
            delta[0] = mag[0] - prev
        if count > 1:
            delta[1:] = mag[1:] - mag[:-1]
        np.maximum(delta, 0.0, out=delta)
        flux[start : start + count] = delta @ weight
        prev = mag[-1]
    # 通量幀的中心比 RMS 幀晚約 11ms，拉回同一個時間格。
    rms_len = len(samples) // HOP
    shift = (n_fft / 2 - HOP / 2) / HOP
    grid = np.arange(rms_len, dtype=np.float64) - shift
    aligned = np.interp(grid, np.arange(total, dtype=np.float64), flux, left=0.0, right=0.0)
    median = float(np.median(aligned))
    if median < 1e-8:
        median = 1.0
    return np.log1p(aligned / median)


def _hit_feature(flux: np.ndarray) -> np.ndarray | None:
    if len(flux) < int(3 * ENV_HZ):
        return None
    thresh = float(np.quantile(flux, 0.90))
    hits = np.where(flux >= thresh, flux, 0.0)
    if int(np.count_nonzero(hits)) < 8:
        return None
    kernel = np.array([0.25, 0.6, 1.0, 0.6, 0.25], dtype=np.float64)
    return np.convolve(hits, kernel, mode="same")


def _trim_bands(bands: dict[str, np.ndarray]) -> dict[str, np.ndarray]:
    usable = {key: np.asarray(value, dtype=np.float64) for key, value in bands.items() if len(value) > 0}
    if not usable:
        return {}
    length = min(len(value) for value in usable.values())
    if length <= 1:
        return {}
    return {key: value[:length].copy() for key, value in usable.items()}


def extract_features(pcm: np.ndarray) -> tuple[dict[str, np.ndarray], np.ndarray | None]:
    """pcm 形狀是 (n,) 或 (n, channels)，數值大約在 -1 到 1。"""
    audio = np.asarray(pcm, dtype=np.float32)
    if audio.ndim == 1:
        mid = audio.astype(np.float64, copy=False)
        side = None
    elif audio.ndim == 2 and audio.shape[1] >= 2:
        left = audio[:, 0].astype(np.float64, copy=False)
        right = audio[:, 1].astype(np.float64, copy=False)
        mid = (left + right) * 0.5
        side = (left - right) * 0.5
        side_power = float(np.dot(side, side))
        mid_power = float(np.dot(mid, mid)) + 1e-12
        if side_power / mid_power < 0.01:
            side = None
    elif audio.ndim == 2 and audio.shape[1] == 1:
        mid = audio[:, 0].astype(np.float64, copy=False)
        side = None
    else:
        raise AlignError("音訊形狀無法辨認")
    bands: dict[str, np.ndarray] = {
        "low": _filter_band(mid, 40.0, 140.0),
        "high": _filter_band(mid, 4000.0, 7500.0),
        "flux": _spectral_flux(mid),
    }
    hits = _hit_feature(bands["flux"])
    if hits is not None:
        bands["hits"] = hits
    if side is not None:
        bands["side"] = _highpass_envelope(_log_rms(side))
    speech = _filter_band(mid, 300.0, 3000.0)
    bands = _trim_bands(bands)
    if len(speech) > 1 and bands:
        speech = speech[: min(len(speech), len(next(iter(bands.values()))))]
    elif len(speech) <= 1:
        speech = None
    return bands, speech


def _adapt_weights(mkv: dict[str, np.ndarray], ext: dict[str, np.ndarray]) -> dict[str, float]:
    weights: dict[str, float] = {}
    for key, base in BASE_WEIGHTS.items():
        if key not in mkv or key not in ext:
            continue
        if float(np.std(mkv[key])) < 1e-4 or float(np.std(ext[key])) < 1e-4:
            continue
        weights[key] = base
    total = sum(weights.values())
    if total <= 0:
        return {}
    return {key: value / total for key, value in weights.items()}


def pearson_xcorr(a: np.ndarray, b: np.ndarray, min_overlap: int) -> tuple[np.ndarray, np.ndarray]:
    """每個 lag 的重疊區各自做 Pearson。lag > 0 表示 b[0] 對到 a[lag]。"""
    series_a = np.ascontiguousarray(a, dtype=np.float64)
    series_b = np.ascontiguousarray(b, dtype=np.float64)
    na = int(series_a.size)
    nb = int(series_b.size)
    if na < min_overlap or nb < min_overlap or min_overlap < 8:
        return np.zeros(0, dtype=np.int64), np.zeros(0, dtype=np.float64)
    need = na + nb - 1
    nfft = 1 << (need - 1).bit_length()
    corr = np.fft.irfft(np.fft.rfft(series_a, nfft) * np.conj(np.fft.rfft(series_b, nfft)), nfft)
    ca = np.empty(na + 1, dtype=np.float64)
    ca2 = np.empty(na + 1, dtype=np.float64)
    cb = np.empty(nb + 1, dtype=np.float64)
    cb2 = np.empty(nb + 1, dtype=np.float64)
    ca[0] = ca2[0] = cb[0] = cb2[0] = 0.0
    np.cumsum(series_a, out=ca[1:])
    np.cumsum(series_a * series_a, out=ca2[1:])
    np.cumsum(series_b, out=cb[1:])
    np.cumsum(series_b * series_b, out=cb2[1:])

    pos = np.arange(0, na - min_overlap + 1, dtype=np.int64)
    overlap_pos = np.minimum(nb, na - pos)
    sum_ab_pos = corr[pos]
    sum_a_pos = ca[pos + overlap_pos] - ca[pos]
    sum_a2_pos = ca2[pos + overlap_pos] - ca2[pos]
    sum_b_pos = cb[overlap_pos]
    sum_b2_pos = cb2[overlap_pos]

    neg_k = np.arange(1, nb - min_overlap + 1, dtype=np.int64)

    def finish(dot, sa, sa2, sb, sb2, overlap):
        count = overlap.astype(np.float64)
        centered = dot - sa * sb / count
        var_a = sa2 - (sa * sa) / count
        var_b = sb2 - (sb * sb) / count
        out = np.zeros(dot.shape, dtype=np.float64)
        ok = (var_a > 1e-10) & (var_b > 1e-10)
        out[ok] = centered[ok] / np.sqrt(var_a[ok] * var_b[ok])
        np.clip(out, -1.0, 1.0, out=out)
        return out

    scores_pos = finish(sum_ab_pos, sum_a_pos, sum_a2_pos, sum_b_pos, sum_b2_pos, overlap_pos)
    if neg_k.size:
        overlap_neg = np.minimum(na, nb - neg_k)
        scores_neg = finish(
            corr[nfft - neg_k],
            ca[overlap_neg],
            ca2[overlap_neg],
            cb[neg_k + overlap_neg] - cb[neg_k],
            cb2[neg_k + overlap_neg] - cb2[neg_k],
            overlap_neg,
        )
        lags = np.concatenate((-neg_k[::-1], pos))
        scores = np.concatenate((scores_neg[::-1], scores_pos))
    else:
        lags = pos
        scores = scores_pos
    return lags, scores


def pearson_at(a: np.ndarray, b: np.ndarray, lag: int) -> float:
    if lag >= 0:
        count = min(len(b), len(a) - lag)
        if count < 8:
            return 0.0
        left = a[lag : lag + count]
        right = b[:count]
    else:
        start = -lag
        count = min(len(a), len(b) - start)
        if count < 8:
            return 0.0
        left = a[:count]
        right = b[start : start + count]
    left = left - np.mean(left)
    right = right - np.mean(right)
    denom_a = float(np.dot(left, left))
    denom_b = float(np.dot(right, right))
    if denom_a <= 1e-12 or denom_b <= 1e-12:
        return 0.0
    return float(np.dot(left, right) / np.sqrt(denom_a * denom_b))


def _parabolic(scores: np.ndarray, index: int) -> float:
    if index <= 0 or index >= len(scores) - 1:
        return float(index)
    y0 = float(scores[index - 1])
    y1 = float(scores[index])
    y2 = float(scores[index + 1])
    denom = y0 - 2.0 * y1 + y2
    if denom == 0.0 or not np.isfinite(denom):
        return float(index)
    delta = 0.5 * (y0 - y2) / denom
    if not np.isfinite(delta):
        return float(index)
    return float(index) + float(np.clip(delta, -1.0, 1.0))


def _overlap_seconds(na: int, nb: int, lag: float, env_hz: float) -> float:
    lag_i = int(np.floor(lag))
    if lag_i >= 0:
        count = min(nb, na - lag_i)
    else:
        count = min(na, nb + lag_i)
    return max(0.0, count / env_hz)


def stretch_bands(bands: dict[str, np.ndarray], ratio: float) -> dict[str, np.ndarray]:
    if not bands or abs(ratio - 1.0) < 1e-8:
        return bands
    length = len(next(iter(bands.values())))
    n_out = max(8, int(round(length * ratio)))
    src = np.arange(n_out, dtype=np.float64) / ratio
    last = length - 1
    valid = int(np.searchsorted(src, last, side="right"))
    src = src[: max(valid, 1)]
    grid = np.arange(length, dtype=np.float64)
    return {key: np.interp(src, grid, np.asarray(values, dtype=np.float64)) for key, values in bands.items()}


def _unique_ratios(values) -> list[float]:
    unique: list[float] = []
    seen: set[float] = set()
    for value in values:
        number = float(value)
        if number < MIN_RATIO - 1e-6 or number > MAX_RATIO + 1e-6:
            continue
        key = round(number, 6)
        if key in seen:
            continue
        seen.add(key)
        unique.append(number)
    return unique


def _candidate_ratios() -> list[float]:
    values = list(_FILM_RATIOS)
    values.extend(np.arange(0.96, 1.045 + 1e-9, 0.0025).tolist())
    return _unique_ratios(values)


def _polish_ratios(hint: float) -> list[float]:
    return _unique_ratios(np.arange(hint - 0.003, hint + 0.003 + 1e-9, 0.00025))


def _combined_curve(
    reference: dict[str, np.ndarray],
    query: dict[str, np.ndarray],
    weights: dict[str, float],
    min_overlap: int,
) -> tuple[np.ndarray, np.ndarray]:
    lags: np.ndarray | None = None
    combined: np.ndarray | None = None
    for key, weight in weights.items():
        band_lags, scores = pearson_xcorr(reference[key], query[key], min_overlap)
        if band_lags.size == 0:
            continue
        if lags is None:
            lags = band_lags
            combined = scores * weight
            continue
        if len(band_lags) != len(lags) or int(band_lags[0]) != int(lags[0]):
            raise AlignError("頻帶長度不一致，無法一起比對")
        combined = combined + scores * weight
    if lags is None or combined is None:
        return np.zeros(0, dtype=np.int64), np.zeros(0, dtype=np.float64)
    np.nan_to_num(combined, nan=-1.0, posinf=1.0, neginf=-1.0, copy=False)
    return lags, combined


def _peak(lags: np.ndarray, scores: np.ndarray, env_hz: float) -> tuple[float, float, float, int]:
    index = int(np.argmax(scores))
    refined = _parabolic(scores, index)
    lag = float(np.interp(refined, np.arange(len(lags)), lags.astype(np.float64)))
    best = float(scores[index])
    exclude = max(1, int(round(0.20 * env_hz)))
    masked = scores.copy()
    lo = max(0, index - exclude)
    hi = min(len(masked), index + exclude + 1)
    masked[lo:hi] = -np.inf
    if np.isfinite(masked).any():
        second = float(np.max(masked))
    else:
        second = 0.0
    prominence = best - second
    return lag, best, prominence, index


def _min_overlap(na: int, nb: int, env_hz: float) -> int:
    floor = int(round(MIN_OVERLAP_S * env_hz))
    short = min(na, nb)
    if short < floor:
        return max(int(2 * env_hz), short // 2)
    return floor


@dataclass
class _RawMatch:
    offset: float
    ratio: float
    score: float
    prominence: float
    overlap_seconds: float
    band_scores: dict[str, float]
    speech_score: float | None
    lags: np.ndarray
    scores: np.ndarray
    anchor_scores: tuple[float, float] | None = None


def _match_ratio(
    reference: dict[str, np.ndarray],
    query: dict[str, np.ndarray],
    speech_ref: np.ndarray | None,
    speech_query: np.ndarray | None,
    weights: dict[str, float],
    ratio: float,
    env_hz: float,
) -> _RawMatch | None:
    stretched = stretch_bands(query, ratio)
    speech_stretched = None
    if speech_query is not None:
        speech_stretched = stretch_bands({"speech": speech_query}, ratio)["speech"]
    ref_len = len(next(iter(reference.values())))
    qry_len = len(next(iter(stretched.values())))
    min_overlap = _min_overlap(ref_len, qry_len, env_hz)
    lags, scores = _combined_curve(reference, stretched, weights, min_overlap)
    if lags.size == 0:
        return None
    lag, score, prominence, index = _peak(lags, scores, env_hz)
    lag_i = int(np.round(lag))
    band_scores = {
        key: pearson_at(reference[key], stretched[key], lag_i)
        for key in weights
    }
    speech_score = None
    if speech_ref is not None and speech_stretched is not None:
        speech_score = pearson_at(speech_ref, speech_stretched, lag_i)
    return _RawMatch(
        offset=lag / env_hz,
        ratio=ratio,
        score=score,
        prominence=prominence,
        overlap_seconds=_overlap_seconds(ref_len, qry_len, lag, env_hz),
        band_scores=band_scores,
        speech_score=speech_score,
        lags=lags,
        scores=scores,
    )


def _score_near(match: _RawMatch, offset: float, env_hz: float) -> float:
    if match.lags.size == 0:
        return 0.0
    target = offset * env_hz
    index = int(np.argmin(np.abs(match.lags.astype(np.float64) - target)))
    return float(match.scores[index])


def _locate_slice(
    reference: dict[str, np.ndarray],
    query: dict[str, np.ndarray],
    weights: dict[str, float],
    start: int,
    length: int,
    predicted: float,
    radius: float,
    ratio: float,
    env_hz: float,
) -> tuple[float, float] | None:
    pieces = {}
    for key, weight in weights.items():
        if weight <= 0 or key not in query or key not in reference:
            continue
        piece = query[key][start : start + length]
        if len(piece) < int(2 * env_hz):
            return None
        pieces[key] = piece
    stretched = stretch_bands(pieces, ratio)
    piece_len = len(next(iter(stretched.values())))
    any_ref = next(iter(reference.values()))
    center = int(round(predicted * env_hz))
    rad = int(round(radius * env_hz))
    left = max(0, center - rad)
    right = min(len(any_ref), center + piece_len + rad)
    if right - left < max(8, piece_len // 2):
        return None
    window = {key: values[left:right] for key, values in reference.items() if key in stretched}
    min_overlap = max(8, int(piece_len * 0.6))
    lags, scores = _combined_curve(window, stretched, weights, min_overlap)
    if lags.size == 0:
        return None
    index = int(np.argmax(scores))
    refined = _parabolic(scores, index)
    lag = float(np.interp(refined, np.arange(len(lags)), lags.astype(np.float64)))
    absolute = (left + lag) / env_hz
    return absolute, float(scores[index])


def _refine_anchors(
    reference: dict[str, np.ndarray],
    query: dict[str, np.ndarray],
    weights: dict[str, float],
    offset: float,
    ratio: float,
    env_hz: float,
    *,
    lock_ratio: bool = False,
) -> tuple[float, float, float, float] | None:
    any_query = next(iter(query.values()))
    length = len(any_query)
    seg = int(round(12.0 * env_hz))
    if length < seg * 2 + int(4 * env_hz):
        seg = max(int(4 * env_hz), length // 5)
    if seg < int(3 * env_hz) or length < seg * 2:
        return None
    energy = np.zeros(length, dtype=np.float64)
    for key, weight in weights.items():
        energy += weight * np.abs(query[key])
    cumulative = np.empty(length + 1, dtype=np.float64)
    cumulative[0] = 0.0
    np.cumsum(energy, out=cumulative[1:])

    def best_start(region_lo: int, region_hi: int) -> int | None:
        hi = min(region_hi, length - seg)
        if hi <= region_lo:
            return None
        starts = np.arange(region_lo, hi, dtype=np.int64)
        totals = cumulative[starts + seg] - cumulative[starts]
        return int(starts[int(np.argmax(totals))])

    first = best_start(0, int(length * 0.45))
    second = best_start(int(length * 0.55), length)
    if first is None or second is None or second <= first:
        return None

    def locate(start: int) -> tuple[float, float] | None:
        external_t = start / env_hz
        predicted = offset + ratio * external_t
        drift = abs(ratio - 1.0) * external_t
        radius = max(5.0, drift + 3.0)
        return _locate_slice(
            reference, query, weights, start, seg, predicted, radius, ratio, env_hz
        )

    left = locate(first)
    right = locate(second)
    if left is None or right is None:
        return None
    t1 = first / env_hz
    t2 = second / env_hz
    if lock_ratio:
        new_offset = 0.5 * ((left[0] - ratio * t1) + (right[0] - ratio * t2))
        return new_offset, float(ratio), left[1], right[1]
    new_ratio = (right[0] - left[0]) / (t2 - t1)
    if not (MIN_RATIO - 0.01 <= new_ratio <= MAX_RATIO + 0.01):
        return None
    new_ratio = snap_film_ratio(new_ratio, t2 - t1, tol_seconds=0.030)
    new_offset = 0.5 * ((left[0] - new_ratio * t1) + (right[0] - new_ratio * t2))
    return new_offset, new_ratio, left[1], right[1]


def _support_ok(match: _RawMatch, weights: dict[str, float]) -> bool:
    used = [key for key, weight in weights.items() if weight > 0]
    strong = [key for key in used if match.band_scores.get(key, 0.0) >= MIN_SUPPORT_SCORE]
    if len(used) >= 2:
        return len(strong) >= 2
    return match.score >= 0.55


def _accepted(match: _RawMatch, weights: dict[str, float]) -> tuple[bool, str]:
    if match.overlap_seconds < min(MIN_OVERLAP_S, 2.0):
        return False, "重疊太短"
    if match.score < MIN_SCORE:
        return False, "分數不足"
    if match.prominence < MIN_PROMINENCE:
        return False, "主峰不夠突出"
    if not _support_ok(match, weights):
        return False, "只有單一頻帶重合"
    if match.anchor_scores is None:
        if match.score >= 0.62 and match.prominence >= 0.08:
            return True, ""
        return False, "兩段錨點對不上"
    if min(match.anchor_scores) < MIN_ANCHOR_SCORE:
        return False, "前後段錨點不一致"
    return True, ""


def align_features(
    reference: dict[str, np.ndarray],
    query: dict[str, np.ndarray],
    speech_ref: np.ndarray | None,
    speech_query: np.ndarray | None,
    env_hz: float = ENV_HZ,
    cancel: threading.Event | None = None,
    on_ratio=None,
) -> tuple[_RawMatch | None, dict[str, float]]:
    weights = _adapt_weights(reference, query)
    if not weights:
        return None, {}
    common = [key for key in weights if key in reference and key in query]
    length = min(min(len(reference[key]), len(query[key])) for key in common)
    reference = {key: reference[key][:length] for key in common}
    query = {key: query[key][:length] for key in common}
    if speech_ref is not None:
        speech_ref = speech_ref[:length]
    if speech_query is not None:
        speech_query = speech_query[:length]
    ratios = _candidate_ratios()
    best: _RawMatch | None = None
    for index, ratio in enumerate(ratios):
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        if on_ratio is not None:
            on_ratio(index, len(ratios), ratio)
        match = _match_ratio(reference, query, speech_ref, speech_query, weights, ratio, env_hz)
        if match is not None and (best is None or match.score > best.score):
            best = match
    if best is None:
        return None, weights
    for ratio in _polish_ratios(best.ratio):
        if abs(ratio - best.ratio) < 1e-8:
            continue
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        match = _match_ratio(reference, query, speech_ref, speech_query, weights, ratio, env_hz)
        if match is not None and match.score > best.score:
            best = match
    if best.score < 0.18:
        return best, weights
    refined = _refine_anchors(reference, query, weights, best.offset, best.ratio, env_hz)
    if refined is None:
        return best, weights
    new_offset, new_ratio, anchor_a, anchor_b = refined
    best.anchor_scores = (anchor_a, anchor_b)
    checked = _match_ratio(reference, query, speech_ref, speech_query, weights, new_ratio, env_hz)
    if checked is None:
        return best, weights
    local = _score_near(checked, new_offset, env_hz)
    if local + 0.03 >= checked.score and local + 0.05 >= best.score:
        checked.offset = new_offset
        checked.score = local
        checked.anchor_scores = (anchor_a, anchor_b)
        lag_i = int(np.round(new_offset * env_hz))
        stretched = stretch_bands(query, new_ratio)
        checked.band_scores = {
            key: pearson_at(reference[key], stretched[key], lag_i) for key in weights
        }
        if speech_ref is not None and speech_query is not None:
            speech = stretch_bands({"speech": speech_query}, new_ratio)["speech"]
            checked.speech_score = pearson_at(speech_ref, speech, lag_i)
        checked.overlap_seconds = _overlap_seconds(
            len(next(iter(reference.values()))),
            len(next(iter(stretched.values()))),
            new_offset * env_hz,
            env_hz,
        )
        return checked, weights
    return best, weights


def _result_from_match(
    match: _RawMatch | None,
    weights: dict[str, float],
    window_seconds: float,
    track_id: int,
) -> AlignResult:
    if match is None:
        delay_ms, num, den, sync = sync_argument(track_id, 0.0, 1.0)
        return AlignResult(
            offset=0.0,
            ratio=1.0,
            score=0.0,
            prominence=0.0,
            window_seconds=window_seconds,
            accepted=False,
            overlap_seconds=0.0,
            band_scores={},
            speech_score=None,
            delay_ms=delay_ms,
            ratio_num=num,
            ratio_den=den,
            sync=sync,
            notes=[],
            reason="沒有可用的背景聲",
        )
    ok, reason = _accepted(match, weights)
    result = AlignResult(
        offset=float(match.offset),
        ratio=float(match.ratio),
        score=float(match.score),
        prominence=float(match.prominence),
        window_seconds=window_seconds,
        accepted=ok,
        overlap_seconds=float(match.overlap_seconds),
        band_scores={key: float(value) for key, value in match.band_scores.items()},
        speech_score=None if match.speech_score is None else float(match.speech_score),
        delay_ms=0,
        ratio_num=1,
        ratio_den=1,
        sync="",
        notes=[],
        anchor_scores=match.anchor_scores,
        reason=reason,
    )
    return _fill_sync(result, track_id)


def align_arrays(
    mkv_pcm: np.ndarray,
    ext_pcm: np.ndarray,
    *,
    track_id: int = 0,
    cancel: threading.Event | None = None,
    on_ratio=None,
) -> AlignResult:
    mkv_bands, mkv_speech = extract_features(mkv_pcm)
    ext_bands, ext_speech = extract_features(ext_pcm)
    window = min(len(mkv_pcm), len(ext_pcm)) / SAMPLE_RATE
    match, weights = align_features(
        mkv_bands,
        ext_bands,
        mkv_speech,
        ext_speech,
        ENV_HZ,
        cancel=cancel,
        on_ratio=on_ratio,
    )
    return _result_from_match(match, weights, window, track_id)


def match_fixed_ratio(
    mkv_pcm: np.ndarray,
    ext_pcm: np.ndarray,
    ratio: float = 1.0,
    *,
    track_id: int = 0,
    cancel: threading.Event | None = None,
) -> AlignResult:
    """只在給定的速度比上找最佳偏移。一般對齊仍會搜尋多組速度比。"""
    if cancel is not None and cancel.is_set():
        raise Cancelled()
    if not np.isfinite(ratio) or not (0.5 <= float(ratio) <= 2.0):
        raise AlignError("速度比要介於 0.5 和 2 之間")
    ratio = float(ratio)
    mkv_bands, mkv_speech = extract_features(mkv_pcm)
    ext_bands, ext_speech = extract_features(ext_pcm)
    window = min(len(mkv_pcm), len(ext_pcm)) / SAMPLE_RATE
    weights = _adapt_weights(mkv_bands, ext_bands)
    if not weights:
        result = _result_from_match(None, {}, window, track_id)
        result.ratio_locked = True
        return result
    common = [key for key in weights if key in mkv_bands and key in ext_bands]
    length = min(min(len(mkv_bands[key]), len(ext_bands[key])) for key in common)
    reference = {key: mkv_bands[key][:length] for key in common}
    query = {key: ext_bands[key][:length] for key in common}
    speech_ref = None if mkv_speech is None else mkv_speech[:length]
    speech_query = None if ext_speech is None else ext_speech[:length]
    match = _match_ratio(reference, query, speech_ref, speech_query, weights, ratio, ENV_HZ)
    if match is None:
        result = _result_from_match(None, weights, window, track_id)
        result.ratio_locked = True
        return result
    refined = _refine_anchors(reference, query, weights, match.offset, ratio, ENV_HZ, lock_ratio=True)
    if refined is not None:
        new_offset, new_ratio, anchor_a, anchor_b = refined
        local = _score_near(match, new_offset, ENV_HZ)
        if local + 0.03 >= match.score:
            match.offset = new_offset
            match.ratio = new_ratio
            match.score = local
            match.anchor_scores = (anchor_a, anchor_b)
            lag_i = int(np.round(new_offset * ENV_HZ))
            stretched = stretch_bands(query, new_ratio)
            match.band_scores = {
                key: pearson_at(reference[key], stretched[key], lag_i) for key in weights
            }
            if speech_ref is not None and speech_query is not None:
                speech = stretch_bands({"speech": speech_query}, new_ratio)["speech"]
                match.speech_score = pearson_at(speech_ref, speech, lag_i)
            match.overlap_seconds = _overlap_seconds(
                len(next(iter(reference.values()))),
                len(next(iter(stretched.values()))),
                new_offset * ENV_HZ,
                ENV_HZ,
            )
    ok, reason = _accepted(match, weights)
    result = _result_from_match(match, weights, window, track_id)
    result.accepted = True
    result.manual_adjusted = True
    result.ratio_locked = True
    result.reason = "" if ok else reason
    if not ok:
        result.notes.append(f"同速重算的重合不算穩（{reason}）。")
    result.notes.append("速度比固定後，只重算了延遲。")
    return _fill_sync(result, track_id)


_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", re.IGNORECASE)


def probe_media_duration(ffmpeg: str, path: Path) -> float | None:
    """當 mkvmerge 未提供容器長度（如 .wav/.mp3/.ac3）時，用 ffmpeg 檔頭快速取得秒數。"""
    resolved = str(Path(ffmpeg)) if Path(ffmpeg).is_file() else (which(ffmpeg) or "")
    if not resolved:
        return None
    try:
        proc = subprocess.run(
            [resolved, "-hide_banner", "-i", str(path)],
            capture_output=True,
            timeout=15,
            creationflags=no_window_flags(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    stderr = proc.stderr.decode("utf-8", "replace")
    match = _DURATION_RE.search(stderr)
    if not match:
        return None
    hours, minutes, seconds = int(match.group(1)), int(match.group(2)), float(match.group(3))
    total = hours * 3600.0 + minutes * 60.0 + seconds
    return total if total > 0 else None


def plan_checkpoints(
    ext_duration: float | None,
    movie_duration: float | None,
    offset: float,
    ratio: float,
    start_ext: float = 0.0,
) -> list[tuple[str, float, float]]:
    """規劃頭、中、尾多點取樣位置：(標籤, 外部起始秒, 取樣長度秒)。每點取 45 秒以確保抗口白干擾。"""
    safe_ratio = max(float(ratio), 0.5)
    candidates: list[float] = []
    if ext_duration is not None and ext_duration > 0:
        candidates.append(float(ext_duration))
    if movie_duration is not None and movie_duration > 0:
        est_ext = (float(movie_duration) - float(offset)) / safe_ratio
        if est_ext > 0:
            candidates.append(est_ext)
    if not candidates:
        return []
    usable_end = min(candidates)
    lo_ext = max(float(start_ext), 0.0, -float(offset) / safe_ratio)
    usable_span = usable_end - lo_ext
    if usable_span < 75.0:
        return []
    probe = min(45.0, max(20.0, usable_span * 0.18))
    hi_ext = usable_end - probe
    if hi_ext - lo_ext < 35.0:
        return []
    if usable_span < 360.0:
        specs = (("頭段", 0.05), ("中段", 0.50), ("尾段", 0.92))
    elif usable_span < 1800.0:
        specs = (("頭段", 0.04), ("前中", 0.27), ("中段", 0.50), ("後中", 0.73), ("尾段", 0.92))
    else:
        specs = (
            ("頭段", 0.03),
            ("前段", 0.21),
            ("中前", 0.39),
            ("中後", 0.58),
            ("後段", 0.76),
            ("尾段", 0.92),
        )
    return [(label, lo_ext + frac * (hi_ext - lo_ext), probe) for label, frac in specs]


def _measure_checkpoint_pcm(
    mkv_slice: np.ndarray,
    mkv_start_s: float,
    ext_slice: np.ndarray,
    ext_start_s: float,
    cur_ratio: float,
    label: str,
    *,
    lock_ratio: bool = False,
) -> CheckpointResult | None:
    if len(mkv_slice) < SAMPLE_RATE * 6 or len(ext_slice) < SAMPLE_RATE * 6:
        return None
    mkv_bands, _ = extract_features(mkv_slice)
    ext_bands, _ = extract_features(ext_slice)
    weights = _adapt_weights(mkv_bands, ext_bands)
    if not weights:
        return None
    common = [k for k in weights if k in mkv_bands and k in ext_bands]
    if not common:
        return None
    mkv_bands = {k: mkv_bands[k] for k in common}
    ext_bands = {k: ext_bands[k] for k in common}
    ext_frames = len(next(iter(ext_bands.values())))
    if ext_frames < int(4 * ENV_HZ):
        return None

    def try_ratio(r: float) -> tuple[float, float, float, float] | None:
        stretched = stretch_bands(ext_bands, r)
        qry_len = len(next(iter(stretched.values())))
        ref_len = len(next(iter(mkv_bands.values())))
        min_ov = max(int(4 * ENV_HZ), min(int(qry_len * 0.65), ref_len // 2))
        lags, scores = _combined_curve(mkv_bands, stretched, weights, min_ov)
        if lags.size == 0:
            return None
        lag, sc, prom, _ = _peak(lags, scores, ENV_HZ)
        return lag, sc, prom, r

    best_try = try_ratio(cur_ratio)
    if not lock_ratio and (best_try is None or best_try[1] < 0.32):
        for r_cand in _FILM_RATIOS:
            if abs(r_cand - cur_ratio) < 1e-5:
                continue
            cand = try_ratio(r_cand)
            if cand is not None and (best_try is None or cand[1] > best_try[1]):
                best_try = cand

    if best_try is None:
        return None
    lag, score, prominence, used_ratio = best_try
    if score < 0.25 or prominence < 0.035:
        return None

    ext_len_s = ext_frames / ENV_HZ
    delta_s = lag / ENV_HZ
    ext_mid = ext_start_s + 0.5 * ext_len_s
    mkv_mid = mkv_start_s + delta_s + 0.5 * ext_len_s * used_ratio
    return CheckpointResult(label=label, ext_time=float(ext_mid), mkv_time=float(mkv_mid), score=float(score))


def _near_standard_ratio(ratio: float, tol: float = 0.0006) -> bool:
    return any(abs(float(ratio) - value) <= tol for value, _n, _d in _STANDARD_FILM_FRACTIONS)


def _fit_checkpoints(
    points: list[CheckpointResult],
    inlier_tol_s: float = 0.120,
) -> tuple[float, float, list[bool], float, bool] | None:
    """對多點 (ext_time, mkv_time) 做抗離群值線性擬合與幀率比吸附。"""
    n = len(points)
    if n < 2:
        return None
    xs = np.array([p.ext_time for p in points], dtype=np.float64)
    ys = np.array([p.mkv_time for p in points], dtype=np.float64)
    ws = np.array([max(p.score, 0.1) ** 2 for p in points], dtype=np.float64)
    if float(np.max(xs) - np.min(xs)) < 30.0:
        return None

    best_mask: np.ndarray | None = None
    best_weight_sum = -1.0
    best_err = float("inf")
    for i in range(n):
        for j in range(i + 1, n):
            dx = xs[j] - xs[i]
            if dx < 30.0:
                continue
            slope = (ys[j] - ys[i]) / dx
            if not (MIN_RATIO - 0.01 <= slope <= MAX_RATIO + 0.01):
                continue
            intercept = ys[i] - slope * xs[i]
            res = np.abs(ys - (intercept + slope * xs))
            mask = res <= inlier_tol_s
            if int(np.sum(mask)) < 2:
                continue
            w_sum = float(np.sum(ws[mask]))
            mse = float(np.sum(ws[mask] * (res[mask] ** 2))) / max(w_sum, 1e-9)
            # 兩組點都只有兩個吻合時（例如片中有剪輯：頭+尾連成一條斜線、中+尾連成另一條），
            # 優先選速度比貼近常見影視幀率比（1、25/24、24/25…）的那一組，避免被剪輯點誘導出離譜的速度比。
            w_score = w_sum + (0.5 * float(np.mean(ws)) if _near_standard_ratio(slope) else 0.0)
            if w_score > best_weight_sum + 1e-6 or (abs(w_score - best_weight_sum) <= 1e-6 and mse < best_err):
                best_weight_sum = w_score
                best_err = mse
                best_mask = mask

    cut_mismatch = False
    if best_mask is None:
        # 所有點對都無法落在 120ms 內（例如影片中段有增減剪輯片段），改對全點做加權擬合並標記剪輯差異
        best_mask = np.ones(n, dtype=bool)
        cut_mismatch = True

    in_x = xs[best_mask]
    in_y = ys[best_mask]
    in_w = ws[best_mask]
    in_span = float(np.max(in_x) - np.min(in_x))
    if in_span < 30.0:
        return None

    w_total = float(np.sum(in_w))
    mean_x = float(np.sum(in_w * in_x)) / w_total
    mean_y = float(np.sum(in_w * in_y)) / w_total
    denom = float(np.sum(in_w * ((in_x - mean_x) ** 2)))
    if denom <= 1e-9:
        return None
    raw_ratio = float(np.sum(in_w * (in_x - mean_x) * (in_y - mean_y))) / denom
    if not (MIN_RATIO - 0.01 <= raw_ratio <= MAX_RATIO + 0.01):
        return None

    final_ratio = snap_film_ratio(raw_ratio, in_span, tol_seconds=0.030)
    final_offset = mean_y - final_ratio * mean_x

    all_res_s = ys - (final_offset + final_ratio * xs)
    final_mask = np.abs(all_res_s) <= inlier_tol_s
    if int(np.sum(final_mask)) < 2:
        final_mask = best_mask

    for idx, p in enumerate(points):
        p.residual_ms = float(all_res_s[idx] * 1000.0)
        p.inlier = bool(final_mask[idx])
        if not p.inlier and p.score >= 0.38 and abs(p.residual_ms) > 180.0:
            cut_mismatch = True

    inlier_res_ms = [abs(p.residual_ms) for p in points if p.inlier]
    max_drift_ms = max(inlier_res_ms) if inlier_res_ms else float(np.max(np.abs(all_res_s)) * 1000.0)
    return float(final_offset), float(final_ratio), [bool(v) for v in final_mask], float(max_drift_ms), cut_mismatch


def select_anchor_points(points: list[CheckpointResult]) -> list[CheckpointResult]:
    """留下夠穩、而且時間往前走的共同音效點。太近的點只留分數高的。"""
    ranked = [
        p
        for p in points
        if p.score >= 0.35 and np.isfinite(p.ext_time) and np.isfinite(p.mkv_time)
    ]
    ranked.sort(key=lambda p: (p.ext_time, -p.score))
    kept: list[CheckpointResult] = []
    for point in ranked:
        if kept and point.ext_time - kept[-1].ext_time < 20.0:
            if point.score > kept[-1].score:
                kept[-1] = point
            continue
        if kept and point.mkv_time + 1.0 < kept[-1].mkv_time:
            continue
        kept.append(point)
    return kept


def map_ext_time(segments: list[AlignSegment], ext_time: float) -> float:
    if not segments:
        return float(ext_time)
    chosen = segments[-1]
    for seg in segments:
        if ext_time < seg.ext_end or seg is segments[-1]:
            chosen = seg
            break
    return chosen.offset + chosen.ratio * float(ext_time)


def _fill_segment(seg: AlignSegment) -> AlignSegment:
    seg.ratio_num, seg.ratio_den = ratio_fraction(seg.ratio)
    return seg


def build_anchor_segments(
    points: list[CheckpointResult],
    *,
    offset: float,
    ratio: float,
    ext_duration: float | None = None,
) -> tuple[list[AlignSegment], bool]:
    """相鄰錨點各連一條線。速度比落在可接受範圍就用這段自己的 offset 和 ratio。

    速度比超出約 5% 時不當成變速，當成剪輯斷點：這段維持前一段的速度，
    下一個錨點改用新的偏移。整軌一條線已經能對上時，不啟用分段。
    """
    anchors = select_anchor_points(points)
    end = float(ext_duration) if ext_duration and ext_duration > 0 else 0.0
    if len(anchors) < 2:
        seg = _fill_segment(AlignSegment(0.0, max(end, 0.0), float(offset), float(ratio)))
        return [seg], False

    pieces: list[AlignSegment] = []
    running_ratio = float(ratio)
    pending_cut = False
    last_index = len(anchors) - 2
    for index, (left, right) in enumerate(zip(anchors, anchors[1:])):
        dx = float(right.ext_time - left.ext_time)
        raw = float((right.mkv_time - left.mkv_time) / dx)
        cut = not (MIN_RATIO <= raw <= MAX_RATIO)
        if cut:
            used = running_ratio
            off = float(left.mkv_time - used * left.ext_time)
            pieces.append(
                AlignSegment(float(left.ext_time), float(right.ext_time), off, used, cut=pending_cut)
            )
            pending_cut = True
            if index == last_index:
                restart = float(right.mkv_time - used * right.ext_time)
                pieces.append(
                    AlignSegment(float(right.ext_time), float(right.ext_time), restart, used, cut=True)
                )
            continue
        snapped = snap_film_ratio(raw, dx, tol_seconds=0.030)
        snapped_end = left.mkv_time + snapped * dx
        if abs(snapped_end - right.mkv_time) <= 0.030:
            used = snapped
        else:
            used = raw
        off = float(left.mkv_time - used * left.ext_time)
        pieces.append(
            AlignSegment(float(left.ext_time), float(right.ext_time), off, used, cut=pending_cut)
        )
        pending_cut = False
        running_ratio = used

    if not pieces:
        seg = _fill_segment(AlignSegment(0.0, max(end, 0.0), float(offset), float(ratio)))
        return [seg], False

    pieces[0].ext_start = 0.0
    if end > pieces[-1].ext_end:
        pieces[-1].ext_end = end
    elif pieces[-1].ext_end <= pieces[-1].ext_start:
        pieces[-1].ext_end = max(end, pieces[-1].ext_start + 0.001)

    merged: list[AlignSegment] = []
    for seg in pieces:
        _fill_segment(seg)
        if not merged:
            merged.append(seg)
            continue
        prev = merged[-1]
        boundary = seg.ext_start
        predicted = prev.offset + prev.ratio * boundary
        actual = seg.offset + seg.ratio * boundary
        if (not seg.cut) and abs(prev.ratio - seg.ratio) < 5e-5 and abs(predicted - actual) <= 0.020:
            prev.ext_end = seg.ext_end
            continue
        merged.append(seg)

    return merged, len(merged) >= 2


def map_packet_ms(times_ms: list[float], segments: list[AlignSegment]) -> list[float]:
    """把每個音訊封包的時間戳改到對應分段。結果嚴格遞增，mkvmerge 才收。"""
    mapped: list[float] = []
    previous = -1.0e18
    for raw in times_ms:
        value = map_ext_time(segments, float(raw) / 1000.0) * 1000.0
        if value <= previous:
            value = previous + 0.001
        previous = value
        mapped.append(value)
    return mapped


def _apply_checkpoint_fit(
    result: AlignResult,
    matched: list[CheckpointResult],
    track_id: int,
    ext_duration: float | None = None,
) -> AlignResult:
    result.checkpoints = matched
    fitted = _fit_checkpoints(matched)
    if fitted is None:
        return _fill_sync(result, track_id)
    new_offset, new_ratio, _mask, max_drift_ms, cut_mismatch = fitted
    inliers = [p for p in matched if p.inlier]
    span_min = (max(p.ext_time for p in inliers) - min(p.ext_time for p in inliers)) / 60.0 if len(inliers) >= 2 else 0.0
    result.offset = new_offset
    result.ratio = new_ratio
    result.max_drift_ms = max_drift_ms
    result.cut_mismatch = cut_mismatch
    result.segments = []
    result.piecewise = False
    result.notes.append(
        f"頭中尾多點校正（{len(inliers)}/{len(matched)} 點吻合，跨度 {span_min:.1f} 分鐘，最大殘差 {max_drift_ms:.0f} ms）。"
    )
    if cut_mismatch:
        result.notes.append("注意：部分區間殘差超過 180 ms，兩邊可能有剪輯版本差異（增減片段或過場長短不同）。")
    return _fill_sync(result, track_id)


@dataclass
class WalkFit:
    """三點鎖定往後走的結果。沒鎖成時 offset、ratio 維持呼叫端傳來的初步對齊。"""

    points: list[CheckpointResult] = field(default_factory=list)
    segments: list[AlignSegment] = field(default_factory=list)
    piecewise: bool = False
    offset: float = 0.0
    ratio: float = 1.0
    notes: list[str] = field(default_factory=list)
    locked: bool = False


def _walk_bounds(
    ext_duration: float | None,
    movie_duration: float | None,
    offset: float,
    ratio: float,
    start_ext: float,
) -> tuple[float, float] | None:
    safe = max(float(ratio), 0.5)
    ends: list[float] = []
    if ext_duration is not None and ext_duration > 0:
        ends.append(float(ext_duration))
    if movie_duration is not None and movie_duration > 0:
        est = (float(movie_duration) - float(offset)) / safe
        if est > 0:
            ends.append(est)
    if not ends:
        return None
    hi = min(ends)
    lo = max(float(start_ext), 0.0, -float(offset) / safe)
    if hi - lo < 75.0:
        return None
    return lo, hi


def _effect_buckets(lo: float, hi: float) -> list[float]:
    times: list[float] = []
    cursor = float(lo)
    while cursor + 12.0 <= hi:
        times.append(cursor)
        cursor += EFFECT_BUCKET_S
    return times


def _fit_segment_inliers(
    points: list[CheckpointResult],
    *,
    hint_ratio: float | None = None,
    tol_s: float = DRIFT_BREAK_S,
) -> tuple[float, float] | None:
    """用一組共同音效點做加權線性擬合。跨度短時優先沿用既有穩定速度比，避免 3 點雜訊擬出誇張斜率。"""
    if len(points) < 3:
        return None
    xs = np.array([p.ext_time for p in points], dtype=np.float64)
    ys = np.array([p.mkv_time for p in points], dtype=np.float64)
    span = float(np.max(xs) - np.min(xs))
    if span < LOCK_SPAN_S:
        return None
    weights = np.array([max(p.score, 0.1) ** 2 for p in points], dtype=np.float64)
    weight_sum = float(np.sum(weights))
    mean_x = float(np.sum(weights * xs)) / weight_sum
    mean_y = float(np.sum(weights * ys)) / weight_sum
    variance = float(np.sum(weights * ((xs - mean_x) ** 2)))
    if variance <= 1e-9:
        return None
    raw = float(np.sum(weights * (xs - mean_x) * (ys - mean_y))) / variance
    candidates: list[float] = []
    if hint_ratio is not None and MIN_RATIO <= hint_ratio <= MAX_RATIO and span < 300.0:
        candidates.append(float(hint_ratio))
    if MIN_RATIO <= raw <= MAX_RATIO:
        snapped = snap_film_ratio(raw, span, tol_seconds=0.030)
        candidates.append(float(snapped))
        candidates.append(float(raw))
    elif hint_ratio is not None and MIN_RATIO <= hint_ratio <= MAX_RATIO:
        if float(hint_ratio) not in candidates:
            candidates.append(float(hint_ratio))
    for ratio in candidates:
        fitted_offset = mean_y - ratio * mean_x
        residual = ys - (fitted_offset + ratio * xs)
        if float(np.max(np.abs(residual))) <= tol_s:
            return float(fitted_offset), float(ratio)
    return None


def _fit_three(points: list[CheckpointResult], *, hint_ratio: float | None = None) -> tuple[float, float] | None:
    """三個音效點要跨過 30 秒，而且每一點都落在同一條 40ms 以內的線上。"""
    if len(points) != 3:
        return None
    return _fit_segment_inliers(points, hint_ratio=hint_ratio, tol_s=DRIFT_BREAK_S)


def _strongest_hit_offset(pcm: np.ndarray) -> float:
    """這段音訊裡最強的音效時刻（秒）。沒有明顯敲擊時用中間。"""
    audio = np.asarray(pcm)
    dur = len(audio) / SAMPLE_RATE
    if dur < 1.0:
        return dur * 0.5
    if audio.ndim == 2:
        wave = audio.mean(axis=1)
    else:
        wave = audio
    flux = _spectral_flux(np.asarray(wave, dtype=np.float64))
    hits = _hit_feature(flux)
    series = hits if hits is not None else flux
    if len(series) < 3:
        return dur * 0.5
    margin = int(0.3 * ENV_HZ)
    if len(series) > 2 * margin + 1:
        offset = margin
        view = series[margin:-margin]
    else:
        offset = 0
        view = series
    return float((offset + int(np.argmax(view))) / ENV_HZ)


def _crop_around_hit(pcm: np.ndarray) -> tuple[float, np.ndarray]:
    """回傳（片段起點秒, 以最強音效為中心的約 16 秒）。"""
    dur = len(pcm) / SAMPLE_RATE
    if dur <= EFFECT_PROBE_S + 0.5:
        return 0.0, pcm
    peak = _strongest_hit_offset(pcm)
    local = min(max(0.0, peak - EFFECT_PROBE_S / 2.0), dur - EFFECT_PROBE_S)
    start = int(round(local * SAMPLE_RATE))
    end = int(round((local + EFFECT_PROBE_S) * SAMPLE_RATE))
    return local, pcm[start:end]


def _mark_residual(point: CheckpointResult, offset: float, ratio: float) -> float:
    residual_ms = float((point.mkv_time - (offset + ratio * point.ext_time)) * 1000.0)
    point.residual_ms = residual_ms
    point.inlier = abs(residual_ms) <= DRIFT_BREAK_S * 1000.0
    return residual_ms


def walk_locked_points(
    candidates: list[float],
    measure,
    *,
    offset: float,
    ratio: float,
    ext_duration: float,
    on_status=None,
    cancel: threading.Event | None = None,
) -> WalkFit:
    """先鎖三個吻合的音效點，沿這條線往後。偏差超過 40ms 的點不拿來續用，改從它重鎖三點。

    measure(bucket_start, offset, ratio, label) 回傳共同音效點，或 None。
    回傳的 ext_time 可以落在 bucket 裡面，不必等於 bucket_start。
    """
    fit = WalkFit(offset=float(offset), ratio=float(ratio))
    if len(candidates) < 3:
        return fit

    search_offset = float(offset)
    search_ratio = float(ratio)
    pending: list[CheckpointResult] = []
    seg_inliers: list[CheckpointResult] = []
    drift_buffer: list[CheckpointResult] = []
    segments: list[AlignSegment] = []
    locked = False
    seg_start = 0.0
    last_good = -1.0e9
    open_restart = 0.0
    open_offset = float(offset)
    open_ratio = float(ratio)
    open_locks: tuple[float, ...] = ()
    lock_serial = 0
    total = len(candidates)

    def report(index: int, message: str, log_it: bool) -> None:
        if on_status is None:
            return
        percent = 78 + int((index + 1) / total * 20)
        on_status(min(98, percent), message, log_it)

    def remember(point: CheckpointResult) -> None:
        if all(existing is not point for existing in fit.points):
            fit.points.append(point)

    def adopt(trio: list[CheckpointResult], fitted_offset: float, fitted_ratio: float) -> None:
        nonlocal locked, search_offset, search_ratio, last_good
        nonlocal open_offset, open_ratio, open_locks, lock_serial, pending, seg_inliers, drift_buffer
        for point in trio:
            lock_serial += 1
            point.label = f"鎖定{lock_serial}"
            _mark_residual(point, fitted_offset, fitted_ratio)
            remember(point)
        earlier = [point for point in pending if all(point is not chosen for chosen in trio)]
        for point in earlier:
            point.label = "未採用"
            _mark_residual(point, fitted_offset, fitted_ratio)
            remember(point)
        pending = []
        seg_inliers = list(trio)
        drift_buffer = []
        locked = True
        search_offset = fitted_offset
        search_ratio = fitted_ratio
        open_offset = fitted_offset
        open_ratio = fitted_ratio
        open_locks = tuple(point.ext_time for point in trio)
        last_good = trio[-1].ext_time
        clocks = "、".join(sample_clock(point.ext_time) for point in trio)
        report(min(total - 1, lock_serial), f"已鎖定 3 個音效點（{clocks}），往後比對", True)

    index = 0
    while index < total:
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        bucket = candidates[index]
        if locked and bucket + 8.0 < last_good:
            index += 1
            continue
        if pending and bucket < pending[-1].ext_time + LOCK_GAP_S:
            index += 1
            continue
        report(index, f"正在比對音效點 {sample_clock(bucket)}", False)
        point = measure(bucket, search_offset, search_ratio, "音效")
        index += 1
        if point is None or point.score < LOCK_SCORE or not np.isfinite(point.ext_time):
            continue
        if pending and point.ext_time - pending[-1].ext_time < LOCK_GAP_S:
            if point.score > pending[-1].score:
                old = pending[-1]
                fit.points = [existing for existing in fit.points if existing is not old]
                pending[-1] = point
                remember(point)
            continue
        if locked and point.ext_time < last_good + LOCK_GAP_S:
            continue

        if not locked:
            remember(point)
            pending.append(point)
            hint_r = open_ratio if segments else None
            while len(pending) >= 3:
                trio = pending[-3:]
                fitted = _fit_three(trio, hint_ratio=hint_r)
                if fitted is None:
                    dropped = pending.pop(0)
                    dropped.label = "未採用"
                    remember(dropped)
                    continue
                adopt(trio, fitted[0], fitted[1])
                break
            continue

        residual_ms = _mark_residual(point, open_offset, open_ratio)
        if abs(residual_ms) <= DRIFT_BREAK_S * 1000.0:
            # 若前一點只是單點雜訊，維持原段不切斷
            drift_buffer = []
            point.label = "沿用"
            remember(point)
            last_good = point.ext_time
            seg_inliers.append(point)
            refined = _fit_segment_inliers(seg_inliers, hint_ratio=None, tol_s=DRIFT_BREAK_S)
            if refined is not None:
                open_offset, open_ratio = refined
                search_offset, search_ratio = refined
                _mark_residual(point, open_offset, open_ratio)
            continue

        # 單一音效點偏離可能是配音干擾，需連續 2 點都超過 40ms 才確認切段重鎖
        point.label = "偏差"
        point.inlier = False
        remember(point)
        drift_buffer.append(point)
        if len(drift_buffer) < 2:
            continue

        first_bad = drift_buffer[0]
        if first_bad.ext_time > seg_start + 1.0:
            segments.append(
                AlignSegment(
                    seg_start,
                    float(first_bad.ext_time),
                    open_offset,
                    open_ratio,
                    lock_times=open_locks,
                    restart_ms=open_restart,
                )
            )
            seg_start = float(first_bad.ext_time)
        open_restart = first_bad.residual_ms
        locked = False
        pending = list(drift_buffer)
        drift_buffer = []
        seg_inliers = []
        search_offset = float(point.mkv_time - open_ratio * point.ext_time)
        search_ratio = open_ratio
        report(index - 1, "連續偏差超過 40ms，重新找 3 個音效點", True)

    failed_relock = locked is False and bool(segments)
    if locked:
        end = max(float(ext_duration), last_good)
        if end <= seg_start:
            end = seg_start + 0.001
        segments.append(
            AlignSegment(
                seg_start,
                end,
                open_offset,
                open_ratio,
                lock_times=open_locks,
                restart_ms=open_restart,
            )
        )
    elif failed_relock:
        segments[-1].ext_end = max(float(ext_duration), segments[-1].ext_end, seg_start)
        held_offset = segments[-1].offset
        held_ratio = segments[-1].ratio
        for point in pending:
            residual_ms = _mark_residual(point, held_offset, held_ratio)
            if abs(residual_ms) > DRIFT_BREAK_S * 1000.0:
                point.label = "偏差"
                point.inlier = False
            remember(point)

    if not segments:
        if fit.points:
            fit.notes.append("沒有三個共同音效點能落在同一條 40ms 以內的線上，維持初步對齊。")
        return fit

    segments[0].ext_start = 0.0
    if float(ext_duration) > segments[-1].ext_end:
        segments[-1].ext_end = float(ext_duration)
    merged: list[AlignSegment] = []
    for seg in segments:
        _fill_segment(seg)
        if not merged:
            merged.append(seg)
            continue
        prev = merged[-1]
        boundary = seg.ext_start
        predicted = prev.offset + prev.ratio * boundary
        actual = seg.offset + seg.ratio * boundary
        if (not seg.cut) and abs(prev.ratio - seg.ratio) < 5e-5 and abs(predicted - actual) <= 0.040:
            prev.ext_end = seg.ext_end
            continue
        merged.append(seg)

    # 若全長所有音效點其實可用單一直線解釋（>=80% 點落在 60ms 內且無連續 3 點偏離），優先收斂為單一全域對齊
    if len(merged) >= 2 and len(fit.points) >= 6:
        global_fit = _fit_checkpoints(list(fit.points), inlier_tol_s=0.060)
        if global_fit is not None:
            g_off, g_rat, g_mask, _g_max, _g_cut = global_fit
            inlier_ratio = sum(1 for ok in g_mask if ok) / len(g_mask)
            max_bad_run = 0
            cur_bad_run = 0
            for ok in g_mask:
                if ok:
                    cur_bad_run = 0
                else:
                    cur_bad_run += 1
                    if cur_bad_run > max_bad_run:
                        max_bad_run = cur_bad_run
            if inlier_ratio >= 0.80 and max_bad_run < 3:
                for pt in fit.points:
                    _mark_residual(pt, g_off, g_rat)
                merged = [
                    _fill_segment(
                        AlignSegment(
                            0.0,
                            max(float(ext_duration), merged[-1].ext_end),
                            g_off,
                            g_rat,
                            lock_times=merged[0].lock_times,
                        )
                    )
                ]

    fit.segments = merged
    fit.piecewise = len(merged) >= 2
    fit.locked = True
    fit.offset = merged[0].offset
    fit.ratio = merged[0].ratio
    clocks = "、".join(sample_clock(t) for t in merged[0].lock_times[:3])
    if fit.piecewise:
        fit.notes.append(f"先鎖定 3 個音效點（{clocks}），往後比對，偏差超過 40ms 就重鎖三個音效點。")
        holder = AlignResult(
            offset=fit.offset,
            ratio=fit.ratio,
            score=0.0,
            prominence=0.0,
            window_seconds=0.0,
            accepted=True,
            overlap_seconds=0.0,
            band_scores={},
            speech_score=None,
            delay_ms=0,
            ratio_num=1,
            ratio_den=1,
            sync="",
            notes=[],
            segments=merged,
            piecewise=True,
        )
        fit.notes.append(segment_summary_text(holder) + "。")
        fit.notes.append("另存時每一段用自己的偏移和速度比。")
    elif failed_relock:
        fit.notes.append(f"先鎖定 3 個音效點（{clocks}）。")
    else:
        fit.notes.append(f"先鎖定 3 個音效點（{clocks}），往後比對都在 40ms 以內，整軌用同一組偏移和速度比。")
    if failed_relock:
        fit.notes.append("偏差超過 40ms 之後，沒有再鎖定到三個音效點，上一段維持到結尾。")
    return fit


def _apply_walk_fit(result: AlignResult, fit: WalkFit, track_id: int) -> AlignResult:
    if fit.points:
        result.checkpoints = fit.points
    result.notes.extend(fit.notes)
    if not fit.locked:
        return _fill_sync(result, track_id)
    result.offset = fit.offset
    result.ratio = fit.ratio
    inliers = [point for point in fit.points if point.inlier]
    if inliers:
        result.max_drift_ms = max(abs(point.residual_ms) for point in inliers)
    result.cut_mismatch = any(abs(seg.restart_ms) > 180.0 for seg in fit.segments)
    result.segments = list(fit.segments) if fit.piecewise else []
    result.piecewise = fit.piecewise
    if result.cut_mismatch:
        result.notes.append("注意：有音效點偏差超過 180 ms，兩邊可能有剪輯版本差異。")
    return _fill_sync(result, track_id)


def _measure_effect_pcm(
    mkv_pcm: np.ndarray,
    ext_pcm: np.ndarray,
    bucket_start: float,
    offset: float,
    ratio: float,
    label: str,
) -> CheckpointResult | None:
    ext_dur = len(ext_pcm) / SAMPLE_RATE
    bucket_len = min(EFFECT_BUCKET_S, ext_dur - bucket_start)
    if bucket_len < 8.0:
        return None
    e0 = int(round(bucket_start * SAMPLE_RATE))
    e1 = int(round((bucket_start + bucket_len) * SAMPLE_RATE))
    local, probe = _crop_around_hit(ext_pcm[e0:e1])
    ext_start = bucket_start + local
    probe_len = len(probe) / SAMPLE_RATE
    best: CheckpointResult | None = None
    for margin in (22.0, 60.0):
        mkv_start = max(0.0, offset + ratio * ext_start - margin)
        mkv_len = probe_len * max(ratio, 0.5) + 2.0 * margin
        m0 = int(round(mkv_start * SAMPLE_RATE))
        m1 = min(len(mkv_pcm), int(round((mkv_start + mkv_len) * SAMPLE_RATE)))
        if m1 - m0 < int(SAMPLE_RATE * 6):
            continue
        found = _measure_checkpoint_pcm(mkv_pcm[m0:m1], mkv_start, probe, ext_start, ratio, label)
        if found is None:
            continue
        if best is None or found.score > best.score:
            best = found
        if found.score >= LOCK_SCORE:
            break
    return best


def _walk_pcm_result(
    result: AlignResult,
    mkv_pcm: np.ndarray,
    ext_pcm: np.ndarray,
    track_id: int,
    on_status=None,
    cancel: threading.Event | None = None,
) -> AlignResult:
    ext_dur = len(ext_pcm) / SAMPLE_RATE
    mkv_dur = len(mkv_pcm) / SAMPLE_RATE
    bounds = _walk_bounds(ext_dur, mkv_dur, result.offset, result.ratio, result.sample_start_ext)
    if bounds is None:
        return _fill_sync(result, track_id)
    candidates = _effect_buckets(*bounds)
    if len(candidates) < 3:
        return _fill_sync(result, track_id)
    if on_status is not None:
        on_status(76, f"初步對齊完成，正在鎖定 3 個音效點並往後比對，約 {len(candidates)} 個音效點…", True)

    def measure(bucket: float, offset: float, ratio: float, label: str) -> CheckpointResult | None:
        return _measure_effect_pcm(mkv_pcm, ext_pcm, bucket, offset, ratio, label)

    fit = walk_locked_points(
        candidates,
        measure,
        offset=result.offset,
        ratio=result.ratio,
        ext_duration=ext_dur,
        on_status=on_status,
        cancel=cancel,
    )
    return _apply_walk_fit(result, fit, track_id)


def align_progressive_pcm(
    mkv_pcm: np.ndarray,
    ext_pcm: np.ndarray,
    *,
    windows: list[float] | None = None,
    track_id: int = 0,
    on_status=None,
    cancel: threading.Event | None = None,
) -> AlignResult:
    mkv_dur = len(mkv_pcm) / SAMPLE_RATE
    ext_dur = len(ext_pcm) / SAMPLE_RATE
    duration = min(mkv_dur, ext_dur)
    steps = list(windows) if windows is not None else plan_windows(duration)
    notes: list[str] = []
    best: AlignResult | None = None
    total = max(1, len(steps))
    for index, window in enumerate(steps):
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        label = window_label(window)
        if on_status is not None:
            on_status(int(index / total * 75), f"正在比對{label}", True)

        def on_ratio(ratio_index: int, ratio_count: int, ratio: float, _index=index, _label=label) -> None:
            if on_status is None:
                return
            frac = (_index + (ratio_index + 1) / max(1, ratio_count)) / total
            on_status(int(min(75, frac * 75)), f"正在比對{_label}，速率 {ratio:.4f}", False)

        count = int(round(window * SAMPLE_RATE))
        mkv_part = mkv_pcm[:count]
        ext_part = ext_pcm[:count]
        got = min(len(mkv_part), len(ext_part)) / SAMPLE_RATE
        if got < 2:
            notes.append(f"{label}太短，無法對齊。")
            continue
        result = align_arrays(
            mkv_part,
            ext_part,
            track_id=track_id,
            cancel=cancel,
            on_ratio=on_ratio,
        )
        result.window_seconds = got
        if result.accepted:
            if notes:
                result.notes = notes + [f"{label}對上了。"]
            else:
                result.notes = [f"使用{label}對齊。"]
            checkpoints = plan_checkpoints(ext_dur, mkv_dur, result.offset, result.ratio, result.sample_start_ext)
            if checkpoints:
                cur_offset, cur_ratio = result.offset, result.ratio
                matched: list[CheckpointResult] = []
                margin = 22.0
                for cp_idx, (cp_label, ext_start, probe_len) in enumerate(checkpoints):
                    if cancel is not None and cancel.is_set():
                        raise Cancelled()
                    if on_status is not None:
                        pct = 78 + int((cp_idx + 1) / len(checkpoints) * 20)
                        on_status(pct, f"正在檢查{cp_label}（{_clock(ext_start).split('.')[0]}）", False)
                    pred_mkv = cur_offset + cur_ratio * ext_start
                    mkv_start = max(0.0, pred_mkv - margin)
                    mkv_len = probe_len * cur_ratio + 2.0 * margin
                    e0 = int(round(ext_start * SAMPLE_RATE))
                    e1 = int(round((ext_start + probe_len) * SAMPLE_RATE))
                    m0 = int(round(mkv_start * SAMPLE_RATE))
                    m1 = int(round((mkv_start + mkv_len) * SAMPLE_RATE))
                    cp = _measure_checkpoint_pcm(
                        mkv_pcm[m0:m1], mkv_start, ext_pcm[e0:e1], ext_start, cur_ratio, cp_label
                    )
                    if cp is not None:
                        matched.append(cp)
                        interim = _fit_checkpoints(matched)
                        if interim is not None:
                            cur_offset, cur_ratio = interim[0], interim[1]
                if len(matched) >= 2:
                    result = _apply_checkpoint_fit(result, matched, track_id, ext_duration=ext_dur)
            return _fill_sync(result, track_id)
        if index + 1 < len(steps):
            nxt = window_label(steps[index + 1])
            notes.append(f"{label}沒有穩定重合（分數 {result.score:.2f}），改比對{nxt}。")
        else:
            notes.append(f"{label}沒有穩定重合（分數 {result.score:.2f}）。")
        best = result
        if got + 0.75 < window:
            break
    if best is None:
        raise AlignError("音訊太短，無法對齊")
    best.accepted = False
    best.notes = notes
    return _fill_sync(best, track_id)


def _decode_pcm(
    ffmpeg: str,
    path: Path,
    *,
    duration: float,
    audio_index: int,
    cancel: threading.Event | None,
    start: float = 0.0,
    accurate: bool = False,
) -> np.ndarray:
    if not Path(ffmpeg).is_file() and which(ffmpeg) is None:
        raise AlignError(f"找不到 ffmpeg：{ffmpeg}")
    cmd = [ffmpeg, "-v", "error"]
    # -ss 放在 -i 前面會直接跳到容器時間軸；從 0:00 或 accurate 模式解碼時必須加 aresample=async=1:first_pts=0
    # 以保留 MKV 音軌原本的容器開頭延遲（避免主對齊與頭中尾抽樣差一個音軌 PTS 延遲）。
    if start > 0.0005 and not accurate:
        cmd.extend(["-ss", f"{start:.3f}"])
    cmd.extend(["-i", str(path)])
    if start > 0.0005 and accurate:
        cmd.extend(["-ss", f"{start:.3f}"])
    cmd.extend(["-t", f"{duration:.3f}", "-map", f"0:a:{audio_index}"])
    if start <= 0.0005 or accurate:
        cmd.extend(["-af", "aresample=async=1:first_pts=0"])
    cmd.extend([
        "-ac", "2",
        "-ar", str(SAMPLE_RATE),
        "-f", "f32le",
        "pipe:1",
    ])
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        creationflags=no_window_flags(),
    )
    assert proc.stdout is not None
    assert proc.stderr is not None
    err_box: list[bytes] = []

    def drain() -> None:
        err_box.append(proc.stderr.read())

    drainer = threading.Thread(target=drain, daemon=True)
    drainer.start()
    chunks: list[bytes] = []
    try:
        while True:
            if cancel is not None and cancel.is_set():
                proc.kill()
                raise Cancelled()
            block = proc.stdout.read(1 << 20)
            if not block:
                break
            chunks.append(block)
    finally:
        if proc.poll() is None and cancel is not None and cancel.is_set():
            proc.kill()
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        drainer.join(timeout=5)
        _close_pipes(proc)
    if cancel is not None and cancel.is_set():
        raise Cancelled()
    code = proc.returncode
    raw = b"".join(chunks)
    if code not in {0, None} and len(raw) < SAMPLE_RATE:
        err = b"".join(err_box).decode("utf-8", "replace").strip()
        raise AlignError(err or f"ffmpeg 結束碼 {code}")
    if len(raw) < 8:
        err = b"".join(err_box).decode("utf-8", "replace").strip()
        raise AlignError(err or "ffmpeg 沒有解出音訊")
    samples = np.frombuffer(raw, dtype=np.float32)
    usable = samples.size // 2 * 2
    return np.array(samples[:usable].reshape(-1, 2), dtype=np.float32, copy=True)


def _verify_checkpoints_files(
    result: AlignResult,
    *,
    ffmpeg: str,
    movie: Path,
    movie_audio_index: int,
    external: Path,
    external_audio_index: int,
    external_track_id: int,
    movie_duration: float | None,
    external_duration: float | None,
    on_status=None,
    cancel: threading.Event | None = None,
) -> AlignResult:
    m_dur = movie_duration if (movie_duration and movie_duration > 0) else probe_media_duration(ffmpeg, movie)
    e_dur = external_duration if (external_duration and external_duration > 0) else probe_media_duration(ffmpeg, external)
    checkpoints = plan_checkpoints(e_dur, m_dur, result.offset, result.ratio, result.sample_start_ext)
    if not checkpoints:
        return _fill_sync(result, external_track_id)

    if on_status is not None:
        on_status(76, f"初步對齊完成，正在抽樣頭、中、尾共 {len(checkpoints)} 點做全長校正…", True)

    cur_offset = result.offset
    cur_ratio = result.ratio
    matched: list[CheckpointResult] = []
    margin = 22.0
    for idx, (cp_label, ext_start, probe_len) in enumerate(checkpoints):
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        if on_status is not None:
            pct = 78 + int((idx + 1) / len(checkpoints) * 20)
            on_status(pct, f"正在檢查{cp_label}（{_clock(ext_start).split('.')[0]}）", False)
        pred_mkv = cur_offset + cur_ratio * ext_start
        mkv_start = max(0.0, pred_mkv - margin)
        mkv_len = probe_len * cur_ratio + 2.0 * margin
        try:
            ext_slice = _decode_pcm(
                ffmpeg,
                external,
                start=ext_start,
                duration=probe_len,
                audio_index=external_audio_index,
                cancel=cancel,
            )
            mkv_slice = _decode_pcm(
                ffmpeg,
                movie,
                start=mkv_start,
                duration=mkv_len,
                audio_index=movie_audio_index,
                cancel=cancel,
            )
        except AlignError:
            continue
        cp = _measure_checkpoint_pcm(mkv_slice, mkv_start, ext_slice, ext_start, cur_ratio, cp_label)
        if cp is not None:
            matched.append(cp)
            interim = _fit_checkpoints(matched)
            if interim is not None:
                cur_offset, cur_ratio = interim[0], interim[1]

    if len(matched) >= 2:
        return _apply_checkpoint_fit(result, matched, external_track_id, ext_duration=e_dur)
    result.checkpoints = matched
    return _fill_sync(result, external_track_id)


def plan_manual_checkpoints(
    ext_duration: float | None,
    movie_duration: float | None,
    offset: float,
    ratio: float,
    start_ext: float = 0.0,
    start_mkv: float = 0.0,
) -> list[tuple[str, float, float]]:
    """手動檢查只用前、中、尾三點。回傳 (標籤, 外部起始秒, 取樣長度秒)。"""
    safe_ratio = max(float(ratio), 0.5)
    candidates: list[float] = []
    if ext_duration is not None and ext_duration > 0:
        candidates.append(float(ext_duration))
    if movie_duration is not None and movie_duration > 0:
        est_ext = (float(movie_duration) - float(offset)) / safe_ratio
        if est_ext > 0:
            candidates.append(est_ext)
    if not candidates:
        return []
    usable_end = min(candidates)
    lo_ext = max(float(start_ext), 0.0, (float(start_mkv) - float(offset)) / safe_ratio)
    usable_span = usable_end - lo_ext
    if usable_span < 24.0:
        return []
    probe = min(45.0, max(20.0, usable_span * 0.18))
    hi_ext = usable_end - probe
    if hi_ext - lo_ext < 16.0:
        probe = max(8.0, usable_span / 4.0)
        hi_ext = usable_end - probe
        if hi_ext - lo_ext < 12.0:
            return []
    specs = (("頭段", 0.05), ("中段", 0.50), ("尾段", 0.92))
    return [(label, lo_ext + frac * (hi_ext - lo_ext), probe) for label, frac in specs]


def measure_manual_alignment(
    *,
    ffmpeg: str,
    movie: Path,
    movie_audio_index: int,
    external: Path,
    external_audio_index: int,
    track_id: int,
    offset: float,
    ratio: float,
    movie_duration: float | None = None,
    external_duration: float | None = None,
    start_mkv: float = 0.0,
    start_ext: float = 0.0,
    base: AlignResult | None = None,
    on_status=None,
    cancel: threading.Event | None = None,
) -> AlignResult:
    """用固定的手動偏移和速度比抽前、中、尾。只回報時間差，不改這組數字。"""
    locked = bool(base.ratio_locked) if base is not None else False
    tuned = apply_manual_tuning(base, float(offset), float(ratio), track_id, is_manual=True)
    tuned.sample_start_mkv = float(start_mkv)
    tuned.sample_start_ext = float(start_ext)
    m_dur = movie_duration if (movie_duration and movie_duration > 0) else probe_media_duration(ffmpeg, Path(movie))
    e_dur = (
        external_duration
        if (external_duration and external_duration > 0)
        else probe_media_duration(ffmpeg, Path(external))
    )
    checkpoints = plan_manual_checkpoints(e_dur, m_dur, tuned.offset, tuned.ratio, start_ext, start_mkv)
    if not checkpoints:
        raise AlignError("可用的重疊太短，沒辦法分前、中、尾檢查。")
    if on_status is not None:
        on_status(8, f"正在用手動值檢查前、中、尾，共 {len(checkpoints)} 點", True)
    matched: list[CheckpointResult] = []
    margin = 22.0
    for index, (label, ext_start, probe_len) in enumerate(checkpoints):
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        if on_status is not None:
            pct = 15 + int((index + 1) / len(checkpoints) * 80)
            on_status(pct, f"正在檢查{label}（{_clock(ext_start).split('.')[0]}）", False)
        pred_mkv = tuned.offset + tuned.ratio * ext_start
        mkv_start = max(0.0, pred_mkv - margin)
        mkv_len = probe_len * tuned.ratio + 2.0 * margin
        try:
            ext_slice = _decode_pcm(
                ffmpeg,
                Path(external),
                start=ext_start,
                duration=probe_len,
                audio_index=external_audio_index,
                cancel=cancel,
            )
            mkv_slice = _decode_pcm(
                ffmpeg,
                Path(movie),
                start=mkv_start,
                duration=mkv_len,
                audio_index=movie_audio_index,
                cancel=cancel,
            )
        except AlignError:
            continue
        cp = _measure_checkpoint_pcm(
            mkv_slice, mkv_start, ext_slice, ext_start, tuned.ratio, label, lock_ratio=True
        )
        if cp is None:
            continue
        cp.residual_ms = float((cp.mkv_time - (tuned.offset + tuned.ratio * cp.ext_time)) * 1000.0)
        cp.inlier = abs(cp.residual_ms) <= 40.0
        matched.append(cp)
    tuned.checkpoints = matched
    tuned.checked_manual = True
    tuned.ratio_locked = locked
    tuned.piecewise = False
    tuned.segments = []
    drifts = [abs(cp.residual_ms) for cp in matched]
    tuned.max_drift_ms = max(drifts) if drifts else None
    tuned.notes.append(_manual_check_text(tuned))
    if on_status is not None:
        on_status(100, "手動值檢查完成", True)
    return _fill_sync(tuned, track_id)


def minimize_locked_offset(result: AlignResult, track_id: int | None = None) -> AlignResult:
    """速度比維持鎖定值，把延遲改成讓前、中、尾的最大時間差最小。

    每一點各自對上的延遲是 mkv_time − ratio × ext_time。
    單一延遲取這些值的最小與最大的中點，最大殘差就會最小。
    """
    if not result.checkpoints:
        return result
    ratio = float(result.ratio)
    locals_s = [float(cp.mkv_time) - ratio * float(cp.ext_time) for cp in result.checkpoints]
    new_offset = 0.5 * (min(locals_s) + max(locals_s))
    delay_ms = int(np.round(np.float64(new_offset) * 1000.0))
    result.offset = delay_ms / 1000.0
    for cp in result.checkpoints:
        cp.residual_ms = float((cp.mkv_time - (result.offset + ratio * cp.ext_time)) * 1000.0)
        cp.inlier = abs(cp.residual_ms) <= 40.0
    drifts = [abs(cp.residual_ms) for cp in result.checkpoints]
    result.max_drift_ms = max(drifts) if drifts else None
    result.ratio_locked = True
    result.checked_manual = True
    result.manual_adjusted = True
    result.piecewise = False
    result.segments = []
    result.notes = [note for note in result.notes if not str(note).startswith("手動值波形檢查")]
    result.notes.append(f"已依前、中、尾把延遲收到最大時間差最小（延遲 {delay_ms:+d} ms）。")
    result.notes.append(_manual_check_text(result))
    if track_id is None:
        head = str(result.sync).split(":", 1)[0]
        try:
            track_id = int(head)
        except ValueError:
            track_id = 0
    return _fill_sync(result, track_id)


def align_files_fixed_ratio(
    movie: Path,
    movie_track: AudioTrack,
    external: Path,
    external_track: AudioTrack,
    *,
    ffmpeg: str,
    ratio: float = 1.0,
    movie_duration: float | None = None,
    external_duration: float | None = None,
    on_status=None,
    cancel: threading.Event | None = None,
    start_mkv: float = 0.0,
    start_ext: float = 0.0,
    windows: list[float] | tuple[float, ...] | None = None,
    full_span: bool = False,
) -> AlignResult:
    """把速度比固定住，只在使用者指定的取樣範圍重算偏移。"""
    start_mkv = max(0.0, float(start_mkv))
    start_ext = max(0.0, float(start_ext))
    requested = None if windows is None else [float(step) for step in windows if float(step) > 0]
    if not full_span and windows is not None and (not requested or max(requested) < MIN_OVERLAP_S):
        raise AlignError(f"比對區間至少要 {int(MIN_OVERLAP_S)} 秒。")
    m_dur = movie_duration if (movie_duration and movie_duration > 0) else probe_media_duration(ffmpeg, Path(movie))
    e_dur = (
        external_duration
        if (external_duration and external_duration > 0)
        else probe_media_duration(ffmpeg, Path(external))
    )
    remain_m = None if not (m_dur and m_dur > 0) else m_dur - start_mkv
    remain_e = None if not (e_dur and e_dur > 0) else e_dur - start_ext
    known = [value for value in (remain_m, remain_e) if value is not None]
    if known and min(known) < MIN_OVERLAP_S:
        raise AlignError(f"取樣起點之後剩下的音訊不到 {int(MIN_OVERLAP_S)} 秒，請把起點往前移。")
    if full_span:
        window = hard_span_length(remain_m, remain_e)
    elif requested:
        window = float(requested[-1])
    else:
        window = 300.0
    if known:
        window = min(window, min(known))
    if window < MIN_OVERLAP_S:
        raise AlignError(f"比對區間至少要 {int(MIN_OVERLAP_S)} 秒。")
    if on_status is not None:
        on_status(5, f"速度比固定為 {ratio:.6f}，正在重算延遲", True)
    mkv_pcm = _decode_pcm(
        ffmpeg,
        Path(movie),
        duration=window,
        audio_index=movie_track.ffmpeg_index,
        cancel=cancel,
        start=start_mkv,
        accurate=True,
    )
    ext_pcm = _decode_pcm(
        ffmpeg,
        Path(external),
        duration=window,
        audio_index=external_track.ffmpeg_index,
        cancel=cancel,
        start=start_ext,
        accurate=True,
    )
    got = min(len(mkv_pcm), len(ext_pcm)) / SAMPLE_RATE
    result = match_fixed_ratio(mkv_pcm, ext_pcm, ratio, track_id=external_track.track_id, cancel=cancel)
    del mkv_pcm, ext_pcm
    result.window_seconds = got
    result.full_span = full_span
    result = _place_sample(result, start_mkv, start_ext, external_track.track_id)
    result.ratio_locked = True
    result.manual_adjusted = True
    if result.accepted:
        result.notes.insert(0, f"速度比固定為 {result.ratio_num}/{result.ratio_den}，已依取樣範圍重算延遲。")
    return result


def _place_sample(result: AlignResult, start_mkv: float, start_ext: float, track_id: int) -> AlignResult:
    result.offset = lift_sample_offset(result.offset, result.ratio, start_mkv, start_ext)
    result.sample_start_mkv = float(start_mkv)
    result.sample_start_ext = float(start_ext)
    return _fill_sync(result, track_id)


def align_files(
    movie: Path,
    movie_track: AudioTrack,
    external: Path,
    external_track: AudioTrack,
    *,
    ffmpeg: str,
    movie_duration: float | None = None,
    external_duration: float | None = None,
    on_status=None,
    cancel: threading.Event | None = None,
    start_mkv: float = 0.0,
    start_ext: float = 0.0,
    windows: list[float] | tuple[float, ...] | None = None,
    full_span: bool = False,
) -> AlignResult:
    start_mkv = max(0.0, float(start_mkv))
    start_ext = max(0.0, float(start_ext))
    requested = None if windows is None else [float(step) for step in windows if float(step) > 0]
    if not full_span and windows is not None and (not requested or max(requested) < MIN_OVERLAP_S):
        raise AlignError(f"比對區間至少要 {int(MIN_OVERLAP_S)} 秒。")

    m_dur = movie_duration if (movie_duration and movie_duration > 0) else probe_media_duration(ffmpeg, Path(movie))
    e_dur = (
        external_duration
        if (external_duration and external_duration > 0)
        else probe_media_duration(ffmpeg, Path(external))
    )
    remain_m = None if not (m_dur and m_dur > 0) else m_dur - start_mkv
    remain_e = None if not (e_dur and e_dur > 0) else e_dur - start_ext
    known = [value for value in (remain_m, remain_e) if value is not None]
    if known and min(known) < MIN_OVERLAP_S:
        raise AlignError(f"取樣起點之後剩下的音訊不到 {int(MIN_OVERLAP_S)} 秒，請把起點往前移。")
    if full_span:
        requested = [hard_span_length(remain_m, remain_e)]
    planned = plan_windows(min(known) if known else None, requested)
    if not planned:
        raise AlignError("音訊太短，無法對齊")
    notes: list[str] = []
    if requested is not None and planned[-1] + 0.75 < max(requested):
        notes.append(f"起點之後只剩 {window_span_text(planned[-1])}，比對區間已縮短。")
    best: AlignResult | None = None
    total = len(planned)
    for index, window in enumerate(planned):
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        if full_span and not known and abs(window - 24.0 * 3600.0) < 1.0:
            label = "艱困比對整段音軌"
        else:
            label = sample_range_label(window, start_mkv, start_ext, full_span=full_span)
        if on_status is not None:
            on_status(int(index / max(1, total) * 72), f"解碼並比對{label}", True)

        def on_ratio(ratio_index: int, ratio_count: int, ratio: float, _index=index, _label=label) -> None:
            if on_status is None:
                return
            frac = (_index + (ratio_index + 1) / max(1, ratio_count)) / total
            on_status(int(min(74, frac * 74)), f"正在比對{_label}，速率 {ratio:.4f}", False)

        mkv_pcm = _decode_pcm(
            ffmpeg,
            Path(movie),
            duration=window,
            audio_index=movie_track.ffmpeg_index,
            cancel=cancel,
            start=start_mkv,
            accurate=True,
        )
        ext_pcm = _decode_pcm(
            ffmpeg,
            Path(external),
            duration=window,
            audio_index=external_track.ffmpeg_index,
            cancel=cancel,
            start=start_ext,
            accurate=True,
        )
        got = min(len(mkv_pcm), len(ext_pcm)) / SAMPLE_RATE
        result = align_arrays(
            mkv_pcm,
            ext_pcm,
            track_id=external_track.track_id,
            cancel=cancel,
            on_ratio=on_ratio,
        )
        result.window_seconds = got
        result.full_span = full_span
        del mkv_pcm, ext_pcm
        result = _place_sample(result, start_mkv, start_ext, external_track.track_id)
        if result.accepted:
            done_label = sample_range_label(got, start_mkv, start_ext, full_span=full_span)
            if full_span:
                done = f"使用{done_label}。"
            elif start_mkv > 0.5 or start_ext > 0.5:
                done = f"從參考 {sample_clock(start_mkv)}、外部 {sample_clock(start_ext)} 起，比對 {window_span_text(got)}。"
            elif notes:
                done = f"{done_label}對上了。"
            else:
                done = f"使用{done_label}對齊。"
            result.notes = notes + [done]
            return _verify_checkpoints_files(
                result,
                ffmpeg=ffmpeg,
                movie=Path(movie),
                movie_audio_index=movie_track.ffmpeg_index,
                external=Path(external),
                external_audio_index=external_track.ffmpeg_index,
                external_track_id=external_track.track_id,
                movie_duration=m_dur,
                external_duration=e_dur,
                on_status=on_status,
                cancel=cancel,
            )
        if index + 1 < len(planned) and got + 0.75 >= window:
            nxt = sample_range_label(planned[index + 1], start_mkv, start_ext, full_span=full_span)
            notes.append(f"{label}沒有穩定重合（分數 {result.score:.2f}），改比對{nxt}。")
            best = result
            continue
        fail = f"{label}沒有穩定重合（分數 {result.score:.2f}）。"
        if full_span:
            fail += "可改起點，跳過片頭廣告再試。"
        elif requested is not None:
            fail += "可改起點或加長比對區間再試。"
        notes.append(fail)
        best = result
        best.notes = list(notes)
        best.accepted = False
        return best
    if best is None:
        raise AlignError("音訊太短，無法對齊")
    best.notes = notes
    best.accepted = False
    return _place_sample(best, start_mkv, start_ext, external_track.track_id)


def read_timestamp_v2(path: Path) -> list[float]:
    values: list[float] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        values.append(float(text))
    return values


def write_timestamp_v2(path: Path, times_ms: list[float]) -> None:
    lines = ["# timestamp format v2"]
    previous = -1.0e18
    for value in times_ms:
        if value < 0.0:
            value = 0.0
        if value <= previous:
            value = previous + 0.001
        previous = value
        lines.append(f"{value:.6f}")
    path.write_text("\n".join(lines) + "\n", encoding="ascii")


def render_aligned_external(
    mkvmerge: str,
    external: Path,
    track_id: int,
    segments: list[AlignSegment],
    work_dir: Path,
    cancel: threading.Event | None = None,
) -> Path:
    """把外部音軌複製成一條，再依錨點分段改寫每個封包的時間戳。不重新編碼。"""
    if len(segments) < 2:
        raise AlignError("沒有可分段的錨點")
    extract = find_mkvextract(mkvmerge)
    if not Path(extract).is_file() and which(extract) is None:
        raise AlignError(f"找不到 mkvextract：{extract}")
    work_dir.mkdir(parents=True, exist_ok=True)
    plain = work_dir / "plain.mka"
    stamps = work_dir / "timestamps.txt"
    mapped_path = work_dir / "mapped.txt"
    aligned = work_dir / "aligned.mka"
    if cancel is not None and cancel.is_set():
        raise Cancelled()
    # 時間戳參數是「軌號:檔名」。Windows 路徑裡的磁碟機冒號會被切開，所以檔名用工作目錄裡的相對路徑。
    run_mkvmerge(
        [
            mkvmerge,
            "--ui-language", "en",
            "--output-charset", "UTF-8",
            "-o", "plain.mka",
            "--audio-tracks", str(track_id),
            "--no-video",
            "--no-subtitles",
            "--no-chapters",
            "--no-attachments",
            "--no-buttons",
            "--no-global-tags",
            str(external),
        ],
        cancel=cancel,
        cwd=work_dir,
    )
    if cancel is not None and cancel.is_set():
        raise Cancelled()
    proc = subprocess.run(
        [extract, "plain.mka", "timestamps_v2", "0:timestamps.txt"],
        capture_output=True,
        creationflags=no_window_flags(),
        cwd=str(work_dir),
    )
    if proc.returncode != 0 or not stamps.is_file():
        err = proc.stderr.decode("utf-8", "replace").strip() or proc.stdout.decode("utf-8", "replace").strip()
        raise AlignError(err or "mkvextract 沒有寫出時間戳")
    original = read_timestamp_v2(stamps)
    if len(original) < 2:
        raise AlignError("外部音軌沒有足夠的音訊封包")
    mapped = map_packet_ms(original, segments)
    # mkvmerge timestamp v2 不允許負數時間戳；若開頭為負偏移，先整體平移到 >= 0 再用 --sync 負延遲裁切
    shift_ms = 0.0
    if mapped and mapped[0] < 0.0:
        shift_ms = -mapped[0]
        mapped = [value + shift_ms for value in mapped]
    write_timestamp_v2(mapped_path, mapped)
    if cancel is not None and cancel.is_set():
        raise Cancelled()
    mux_args = [
        mkvmerge,
        "--ui-language", "en",
        "--output-charset", "UTF-8",
        "-o", "aligned.mka",
        "--timestamps", "0:mapped.txt",
    ]
    if shift_ms > 0.0:
        mux_args.extend(["--sync", f"0:{-int(round(shift_ms))}"])
    mux_args.append("plain.mka")
    run_mkvmerge(
        mux_args,
        cancel=cancel,
        cwd=work_dir,
    )
    if not aligned.is_file() or aligned.stat().st_size <= 0:
        raise AlignError("分段時間戳沒有寫出音軌")
    return aligned


def build_output_path(movie: Path, suffix: str = "_aligned") -> Path:
    suffix = validate_suffix(suffix)
    parent = movie.parent
    stem = movie.stem
    candidate = parent / f"{stem}{suffix}.mkv"
    number = 2
    movie_resolved = movie.resolve()
    while candidate.exists() or _same_file(candidate, movie_resolved):
        candidate = parent / f"{stem}{suffix} ({number}).mkv"
        number += 1
        if number > 10000:
            raise AlignError("找不到可用的輸出檔名")
    return candidate


def _same_file(candidate: Path, movie_resolved: Path) -> bool:
    try:
        return os.path.normcase(str(candidate.resolve())) == os.path.normcase(str(movie_resolved))
    except OSError:
        return False


def build_mux_command(
    mkvmerge: str,
    movie: Path,
    external: Path | None = None,
    external_track_id: int | None = None,
    offset: float = 0.0,
    ratio: float = 1.0,
    output: Path | None = None,
    movie_track_names: dict[int, str] | None = None,
    external_track_name: str | None = None,
    movie_tracks: list[TrackInfo] | None = None,
    external_language: str | None = None,
    extra_externals: list[MuxExternalInput] | None = None,
    extra_subtitles: list[MuxSubtitleInput] | None = None,
    movie_track_syncs: dict[int, tuple[float, float]] | None = None,
) -> list[str]:
    if output is None:
        raise AlignError("未指定輸出路徑")
    movie_path = Path(movie)
    output_path = Path(output)
    if _same_file(output_path, movie_path.resolve()):
        raise AlignError("輸出不能覆蓋原始 MKV")

    ext_list: list[MuxExternalInput] = []
    if extra_externals is not None:
        ext_list = list(extra_externals)
    elif external is not None:
        if external_track_id is None:
            raise AlignError("未指定外部音軌 ID")
        ext_list = [
            MuxExternalInput(
                path=Path(external),
                track_id=int(external_track_id),
                offset=float(offset),
                ratio=float(ratio),
                track_name=external_track_name,
                language=external_language,
            )
        ]

    sub_list: list[MuxSubtitleInput] = list(extra_subtitles) if extra_subtitles is not None else []

    for ext in ext_list:
        if _same_file(output_path, Path(ext.path).resolve()):
            raise AlignError("輸出不能覆蓋外部音軌")
    for sub in sub_list:
        if _same_file(output_path, Path(sub.path).resolve()):
            raise AlignError("輸出不能覆蓋外部字幕")

    kept_ids_set: set[int] | None = None
    if movie_tracks is not None:
        kept_movie = [t for t in movie_tracks if t.keep]
        if not kept_movie and not ext_list and not sub_list:
            raise AlignError("沒有要保留的軌道")
        unknown = [t for t in movie_tracks if not t.keep and t.type not in _KNOWN_TYPES]
        if unknown:
            kinds = "、".join(sorted({t.type or "未知" for t in unknown}))
            raise AlignError(f"無法排除這類軌道：{kinds}")
        kept_ids_set = {t.id for t in kept_movie}

    args = [
        mkvmerge,
        "--ui-language", "en",
        "--output-charset", "UTF-8",
        "-o", str(output_path),
    ]

    if movie_tracks is not None:
        order_parts: list[str] = []
        ext_inserted = False
        for t in movie_tracks:
            if not t.keep:
                continue
            if not ext_inserted and ext_list and t.type not in {"video", "audio"}:
                for file_idx, ext in enumerate(ext_list, start=1):
                    order_parts.append(f"{file_idx}:{ext.track_id}")
                ext_inserted = True
            order_parts.append(f"0:{t.id}")
        if not ext_inserted and ext_list:
            for file_idx, ext in enumerate(ext_list, start=1):
                order_parts.append(f"{file_idx}:{ext.track_id}")
        sub_base = 1 + len(ext_list)
        for sub_idx, sub in enumerate(sub_list):
            order_parts.append(f"{sub_base + sub_idx}:{sub.track_id}")
        if order_parts:
            args.extend(["--track-order", ",".join(order_parts)])

        kept_audio = [t for t in movie_tracks if t.type == "audio" and t.keep]
        if kept_audio and not any(t.default for t in kept_audio):
            args.extend(["--default-track-flag", f"{kept_audio[0].id}:yes"])

        for kind, keep_flag, none_flag in _TRACK_FLAGS:
            group = [t for t in movie_tracks if t.type == kind]
            if not group:
                continue
            group_kept = [str(t.id) for t in group if t.keep]
            if len(group_kept) == len(group):
                continue
            if not group_kept:
                args.append(none_flag)
            else:
                args.extend([keep_flag, ",".join(group_kept)])

    if movie_track_names:
        for track_id, name in sorted(movie_track_names.items()):
            if kept_ids_set is not None and track_id not in kept_ids_set:
                continue
            args.extend(["--track-name", f"{track_id}:{name}"])

    if movie_track_syncs:
        for track_id, (m_offset, m_ratio) in sorted(movie_track_syncs.items()):
            if kept_ids_set is not None and track_id not in kept_ids_set:
                continue
            _d, _n, _den, m_sync = sync_argument(track_id, m_offset, m_ratio)
            args.extend(["--sync", m_sync])

    args.append(str(movie_path))

    no_movie_audio = movie_tracks is not None and not any(t.type == "audio" and t.keep for t in movie_tracks)
    for idx, ext in enumerate(ext_list):
        _delay_ms, _num, _den, sync = sync_argument(ext.track_id, ext.offset, ext.ratio)
        if no_movie_audio and idx == 0:
            args.extend(["--default-track-flag", f"{ext.track_id}:yes"])
        if ext.language:
            args.extend(["--language", f"{ext.track_id}:{ext.language}"])
        if ext.track_name is not None:
            args.extend(["--track-name", f"{ext.track_id}:{ext.track_name}"])
        args.extend([
            "--sync", sync,
            "--audio-tracks", str(ext.track_id),
            "--no-video",
            "--no-subtitles",
            "--no-chapters",
            "--no-attachments",
            "--no-buttons",
            "--no-global-tags",
            str(Path(ext.path)),
        ])

    for sub in sub_list:
        _delay_ms, _num, _den, sync = sync_argument(sub.track_id, sub.offset, sub.ratio)
        if sub.language:
            args.extend(["--language", f"{sub.track_id}:{sub.language}"])
        if sub.track_name is not None:
            args.extend(["--track-name", f"{sub.track_id}:{sub.track_name}"])
        args.extend([
            "--sync", sync,
            "--subtitle-tracks", str(sub.track_id),
            "--no-video",
            "--no-audio",
            "--no-chapters",
            "--no-attachments",
            "--no-buttons",
            "--no-global-tags",
            str(Path(sub.path)),
        ])

    return args


def parse_progress(line: str) -> int | None:
    match = _PROGRESS.search(line)
    if not match:
        return None
    value = int(match.group(1))
    if value > 100:
        return None
    return value


def _close_pipes(proc: subprocess.Popen) -> None:
    for pipe in (proc.stdout, proc.stderr):
        if pipe is None:
            continue
        try:
            pipe.close()
        except OSError:
            continue


def run_mkvmerge(
    args: list[str],
    on_line=None,
    cancel: threading.Event | None = None,
    cwd: Path | None = None,
) -> str:
    proc = subprocess.Popen(
        args,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        creationflags=no_window_flags(),
        cwd=None if cwd is None else str(cwd),
    )
    assert proc.stdout is not None
    lines: list[str] = []
    code = 1
    try:
        for raw in proc.stdout:
            if cancel is not None and cancel.is_set():
                proc.kill()
                raise Cancelled()
            line = raw.decode("utf-8", "replace").rstrip()
            lines.append(line)
            if on_line is not None:
                on_line(line)
        code = proc.wait()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
        _close_pipes(proc)
    if code != 0:
        tail = "\n".join(lines[-12:])
        raise AlignError(tail or f"mkvmerge 結束碼 {code}")
    return "\n".join(lines)


def quote_command(args: list[str]) -> str:
    parts = []
    for arg in args:
        text = str(arg)
        if text == "" or any(ch.isspace() for ch in text) or '"' in text:
            parts.append('"' + text.replace('"', '\\"') + '"')
        else:
            parts.append(text)
    return " ".join(parts)


def _batch_script_path() -> Path:
    """原始碼跟同層 AudioAlignBatch 共用；打包後改找內嵌或執行檔旁的檔。"""
    candidates: list[Path] = []
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidates.append(Path(meipass) / "batch_logic.py")
        candidates.append(Path(sys.executable).resolve().parent / "batch_logic.py")
    here = Path(__file__).resolve().parent
    candidates.append(here / "batch_logic.py")
    candidates.append(here.parent / "AudioAlignBatch" / "batch_logic.py")
    for path in candidates:
        if path.is_file():
            return path
    raise AlignError("找不到同層的 AudioAlignBatch，無法無損另存音軌")


def _import_batch():
    """載入同層 AudioAlignBatch 的無損套用。兩邊維持同一套做法。"""
    name = "audio_align_batch_logic"
    cached = sys.modules.get(name)
    if cached is not None:
        return cached
    script = _batch_script_path()
    spec = importlib.util.spec_from_file_location(name, script)
    if spec is None or spec.loader is None:
        raise AlignError("找不到同層的 AudioAlignBatch，無法無損另存音軌")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _batch_condition(batch, result: AlignResult):
    if not result.accepted:
        raise AlignError("還沒有可匯出的對齊結果")
    try:
        return batch.condition_from_payload(condition_payload(result))
    except batch.BatchError as exc:
        raise AlignError(str(exc)) from exc


def _source_layout(batch, mkvmerge: str, source: Path):
    info = batch.identify_media(mkvmerge, source)
    audios = tuple(track for track in info.tracks if track.type == "audio")
    if not audios:
        raise AlignError("檔案裡沒有音軌")
    has_video = any(track.type == "video" for track in info.tracks)
    return len(audios) == 1 and not has_video, info


def _require_selected(info, track: AudioTrack) -> None:
    audios = tuple(item for item in info.tracks if item.type == "audio")
    if any(item.id == track.track_id for item in audios):
        return
    raise AlignError("這條音軌不在檔案裡")


def plan_aligned_audio(
    source: Path,
    track: AudioTrack,
    result: AlignResult,
    suffix: str,
    mkvmerge: str,
    ffmpeg: str,
) -> tuple[Path, str]:
    """決定無損另存的路徑。單一音訊檔沿用批次工具的容器規則。"""
    batch = _import_batch()
    condition = _batch_condition(batch, result)
    src = Path(source)
    try:
        direct, info = _source_layout(batch, mkvmerge, src)
        if not direct:
            _require_selected(info, track)
            output = batch.build_output_path(src, suffix, ".mka")
            return output, "這個檔案含有影像或其他音軌，只取出對齊的那一條，原始編碼封進 .mka。"
        plan = batch.plan_apply(src, condition, suffix, mkvmerge=mkvmerge, ffmpeg=ffmpeg)
        return plan.output, plan.note
    except batch.BatchError as exc:
        raise AlignError(str(exc)) from exc


def export_aligned_audio(
    source: Path,
    track: AudioTrack,
    result: AlignResult,
    suffix: str,
    *,
    mkvmerge: str,
    ffmpeg: str,
    cancel: threading.Event | None = None,
    on_progress=None,
    on_log=None,
) -> Path:
    """用 AudioAlignBatch 的無損方式另存。不修改來源，也不重新編碼有損音訊。"""
    batch = _import_batch()
    condition = _batch_condition(batch, result)
    src = Path(source)
    if on_log is not None:
        on_log(batch.describe(condition))
    try:
        direct, info = _source_layout(batch, mkvmerge, src)
        if direct:
            applied = batch.apply_alignment(
                src,
                condition,
                suffix,
                mkvmerge=mkvmerge,
                ffmpeg=ffmpeg,
                cancel=cancel,
                on_progress=on_progress,
                on_log=on_log,
            )
            return applied.output
        _require_selected(info, track)
        if on_log is not None:
            on_log("這個檔案含有影像或其他音軌，只取出對齊的那一條，原始編碼封進 .mka。")
        return _export_isolated_track(
            batch, src, track, condition, suffix, mkvmerge, ffmpeg, cancel, on_progress, on_log
        )
    except batch.Cancelled:
        raise Cancelled() from None
    except batch.BatchError as exc:
        raise AlignError(str(exc)) from exc


def _export_isolated_track(
    batch,
    source: Path,
    track: AudioTrack,
    condition,
    suffix: str,
    mkvmerge: str,
    ffmpeg: str,
    cancel: threading.Event | None,
    on_progress,
    on_log,
) -> Path:
    with tempfile.TemporaryDirectory(prefix="align-audio-") as raw:
        staged = Path(raw) / "track.mka"
        args = [
            mkvmerge,
            "--ui-language", "en",
            "--output-charset", "UTF-8",
            "-o", str(staged),
            "--audio-tracks", str(track.track_id),
            "--no-video",
            "--no-subtitles",
            "--no-chapters",
            "--no-attachments",
            "--no-buttons",
            "--no-global-tags",
            str(source),
        ]
        if on_log is not None:
            on_log(quote_command(args))
        run_mkvmerge(args, cancel=cancel)
        applied = batch.apply_alignment(
            staged,
            condition,
            suffix,
            mkvmerge=mkvmerge,
            ffmpeg=ffmpeg,
            cancel=cancel,
            on_progress=on_progress,
            on_log=on_log,
        )
        final = batch.build_output_path(source, suffix, applied.output.suffix)
        if _same_file(final, source.resolve()):
            raise AlignError("輸出不能覆蓋原始外部音軌")
        shutil.move(str(applied.output), str(final))
        return final
