"""Audio container detection and duration, without external tools.

Voice notes arrive either as raw ADTS AAC (`.aac`) or as an MP4/M4A container
(`.m4a`). mutagen reads ADTS fine but loses the track in some M4A files (a `meta`
box breaks its atom walk), so MP4 duration is read straight from the `mdhd` box
of the `soun` track, reusing the box parser from helpers.chat_video.
"""

import struct
from io import BytesIO

import mutagen
from mutagen.aac import AAC

from helpers.chat_video import _boxes

# ADTS sampling frequencies by sampling_frequency_index.
_ADTS_FREQS = [
    96000,
    88200,
    64000,
    48000,
    44100,
    32000,
    24000,
    22050,
    16000,
    12000,
    11025,
    8000,
    7350,
]


def detect_audio(head: bytes):
    """Return (extension, content_type) from the first bytes, or None."""
    if not isinstance(head, (bytes, bytearray)) or len(head) < 4:
        return None
    # ADTS AAC: syncword 0xFFF with layer bits 00. Must be checked before MP3,
    # because the MP3 test (0xFF 0xEx) also matches ADTS (0xFF 0xF1/0xF9).
    if head[0] == 0xFF and (head[1] & 0xF6) == 0xF0:
        return ".aac", "audio/aac"
    if head[4:8] == b"ftyp":
        return ".m4a", "audio/mp4"
    if head[:3] == b"ID3" or (head[0] == 0xFF and (head[1] & 0xE0) == 0xE0):
        return ".mp3", "audio/mpeg"
    if head[:4] == b"OggS":
        return ".ogg", "audio/ogg"
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return ".wav", "audio/wav"
    return None


def _adts_duration(data: bytes) -> float:
    """Duration from ADTS frame headers (fallback when mutagen fails)."""
    i = 0
    n = len(data)
    total_samples = 0
    freq = 0
    frames = 0
    while i + 7 <= n:
        if data[i] != 0xFF or (data[i + 1] & 0xF6) != 0xF0:
            break
        sr_index = (data[i + 2] >> 2) & 0x0F
        if sr_index >= len(_ADTS_FREQS):
            break
        freq = _ADTS_FREQS[sr_index]
        frame_len = (
            ((data[i + 3] & 0x03) << 11) | (data[i + 4] << 3) | (data[i + 5] >> 5)
        )
        if frame_len < 7:
            break
        raw_blocks = data[i + 6] & 0x03
        total_samples += 1024 * (raw_blocks + 1)
        frames += 1
        i += frame_len
        if frames > 1_000_000:
            break
    if not freq:
        return 0.0
    return round(total_samples / freq, 2)


def _mp4_audio_duration(data: bytes) -> float:
    """Duration from the mdhd box of the first audio (`soun`) track."""
    try:
        top = list(_boxes(data, 0, len(data)))
    except ValueError:
        return 0.0
    moov = next(((a, b) for k, a, b in top if k == b"moov"), None)
    if moov is None:
        return 0.0
    for kind, start, end in _boxes(data, *moov):
        if kind != b"trak":
            continue
        mdia = next(
            ((a, b) for k, a, b in _boxes(data, start, end) if k == b"mdia"), None
        )
        if not mdia:
            continue
        media = list(_boxes(data, *mdia))
        handler = next(((a, b) for k, a, b in media if k == b"hdlr"), None)
        if (
            not handler
            or handler[1] - handler[0] < 12
            or data[handler[0] + 8 : handler[0] + 12] != b"soun"
        ):
            continue
        mdhd = next(((a, b) for k, a, b in media if k == b"mdhd"), None)
        if not mdhd:
            continue
        header, finish = mdhd
        if data[header] == 0 and finish - header >= 20:
            timescale, duration = struct.unpack_from(">II", data, header + 12)
        elif data[header] == 1 and finish - header >= 32:
            timescale = struct.unpack_from(">I", data, header + 20)[0]
            duration = struct.unpack_from(">Q", data, header + 24)[0]
        else:
            return 0.0
        return round(duration / timescale, 2) if timescale else 0.0
    return 0.0


def audio_duration(data: bytes, ext: str) -> float:
    """Duration in seconds for a recognised audio blob (0 if unknown)."""
    try:
        if ext == ".aac":
            try:
                return round(AAC(BytesIO(data)).info.length, 2)
            except Exception:
                return _adts_duration(data)
        if ext == ".m4a":
            value = _mp4_audio_duration(data)
            if value > 0:
                return value
            try:
                parsed = mutagen.File(BytesIO(data))
                return round(parsed.info.length, 2) if parsed else 0.0
            except Exception:
                return 0.0
        parsed = mutagen.File(BytesIO(data))
        if parsed is not None and getattr(parsed.info, "length", None):
            return round(parsed.info.length, 2)
    except Exception:
        pass
    return 0.0
