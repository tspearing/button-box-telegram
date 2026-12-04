"""The button click is cut from the samples before Opus encoding."""

import asyncio
import shutil
import struct
import subprocess
import time
import wave
from pathlib import Path

import pytest

from messagebox.audio import (
    MIN_KEEP_MS,
    AudioEngine,
    alsa_record_source,
    record_command,
    release_end_trim_ms,
    trim_pcm,
    trim_sample_span,
    trim_wav,
)
from messagebox.config import AudioConfig
from messagebox.button_machine import ButtonMachine
from messagebox.cards import build_directory
from messagebox.config import AppConfig, PathsConfig, RecordingConfig
from messagebox.coordinator import Coordinator
from messagebox.queue_store import DiskQueue, Inbox
from messagebox.runtime import Runtime
from messagebox.sounds import SoundBank

RATE = 48000
CHAT = -1000000000001


def _pcm(frames: int, value: int) -> bytes:
    return struct.pack("<" + "h" * frames, *([value] * frames))


def test_end_trim_drops_the_tail_and_keeps_the_start():
    frames = RATE  # one second
    tail = int(RATE * 0.3)
    data = _pcm(frames - tail, 100) + _pcm(tail, 1000)
    kept = trim_pcm(data, sample_rate=RATE, channels=1, trim_start_ms=0, trim_end_ms=300)
    samples = struct.unpack("<" + "h" * (len(kept) // 2), kept)
    assert samples[0] == 100
    assert 1000 not in samples
    assert len(samples) == frames - tail


def test_start_trim_drops_the_head():
    frames = RATE
    head = int(RATE * 0.2)
    data = _pcm(head, 1000) + _pcm(frames - head, 100)
    kept = trim_pcm(data, sample_rate=RATE, channels=1, trim_start_ms=200, trim_end_ms=0)
    samples = struct.unpack("<" + "h" * (len(kept) // 2), kept)
    assert 1000 not in samples
    assert samples[0] == 100
    assert len(samples) == frames - head


def test_a_cut_that_would_empty_the_take_is_clamped():
    short = int(RATE * 0.2)  # 200 ms, less than a 300 ms cut
    data = _pcm(short, 50)
    kept = trim_pcm(data, sample_rate=RATE, channels=1, trim_start_ms=0, trim_end_ms=300)
    assert len(kept) == int(RATE * MIN_KEEP_MS / 1000) * 2
    tiny = _pcm(int(RATE * 0.05), 7)  # shorter than the floor
    assert trim_pcm(tiny, sample_rate=RATE, channels=1, trim_start_ms=100, trim_end_ms=300) == tiny
    assert trim_pcm(b"", sample_rate=RATE, channels=1, trim_start_ms=0, trim_end_ms=300) == b""
    start, end = trim_sample_span(0, RATE, 0, 300)
    assert (start, end) == (0, 0)
    start, end = trim_sample_span(RATE, RATE, 0, 300)
    assert end > start
    assert end - start == RATE - int(RATE * 0.3)


def test_a_release_trims_the_end_and_the_cap_does_not(tmp_path):
    seen: list[dict] = []

    class _Audio:
        captured_seconds = 1.7

        async def stop_recording(self, proc, output, **kwargs) -> bool:
            seen.append(kwargs)
            ogg = Path(output).with_suffix(".ogg")
            ogg.write_bytes(b"OggS" + b"x" * 600)
            return True

    runtime = Runtime(
        AppConfig(
            paths=PathsConfig(data_dir=tmp_path),
            recording=RecordingConfig(trim_end_ms=300, trim_start_ms=40),
        )
    )
    runtime.audio = _Audio()
    runtime._sounds = SoundBank(tmp_path / "sounds")
    runtime._sounds.ensure()
    runtime._outbox = DiskQueue(tmp_path / "outbox")
    runtime._directory = build_directory(CHAT, (), 120)
    runtime._coord = Coordinator(
        ButtonMachine(),
        Inbox(tmp_path / "inbox"),
        focused_chat=lambda: CHAT,
    )

    def arm(name: str) -> None:
        runtime._capturing = True
        runtime._capture_proc = object()
        runtime._capture_path = tmp_path / name
        runtime._capture_path.write_bytes(b"pcm")

    arm("release.pcm")
    asyncio.run(runtime.finish_capture(True, 2.0, False))
    arm("capped.pcm")
    asyncio.run(runtime.finish_capture(True, 180.0, True))

    assert seen[0]["encode"] is True
    assert seen[0]["trim_start_ms"] == 40
    assert seen[0]["trim_end_ms"] == 300
    assert seen[1]["trim_end_ms"] == 0
    assert seen[1]["trim_start_ms"] == 40
    assert len(runtime._outbox) == 2


def _write_wav(path: Path, rate: int, channels: int, width: int, seconds: float) -> None:
    frames = int(rate * seconds)
    if width == 2:
        sample = struct.pack("<h", 1000)
    elif width == 4:
        sample = struct.pack("<i", 1000)
    else:
        raise AssertionError(width)
    frame = sample * channels
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(channels)
        handle.setsampwidth(width)
        handle.setframerate(rate)
        handle.writeframes(frame * frames)


def test_trim_uses_the_wav_header_not_a_mono_16bit_guess(tmp_path):
    source = tmp_path / "stereo.wav"
    _write_wav(source, 48000, 2, 2, 1.0)
    dest = tmp_path / "trimmed.wav"
    kept = trim_wav(source, dest, 0, 300)
    assert kept == pytest.approx(0.7, abs=0.001)
    with wave.open(str(dest), "rb") as handle:
        assert handle.getnchannels() == 2
        assert handle.getsampwidth() == 2
        assert handle.getframerate() == 48000
        # Stereo s16 is 4 bytes per frame. A mono guess would cut twice as much.
        assert handle.getnframes() == 48000 - int(round(48000 * 0.3))
    wide = tmp_path / "wide.wav"
    _write_wav(wide, 48000, 2, 4, 1.0)
    wide_out = tmp_path / "wide-trimmed.wav"
    assert trim_wav(wide, wide_out, 0, 0) == pytest.approx(1.0, abs=0.001)
    with wave.open(str(wide_out), "rb") as handle:
        assert handle.getsampwidth() == 4
        assert handle.getnchannels() == 2
        assert handle.getnframes() == 48000


def test_stop_tail_is_added_to_the_click_trim():
    # One second of audio after the stop, plus the 300 ms click.
    assert release_end_trim_ms(wav_seconds=2.0, wall_seconds=1.0, trim_end_ms=300) == 1300
    # The file is shorter than the wall clock: do not trim a negative amount.
    assert release_end_trim_ms(wav_seconds=1.0, wall_seconds=1.4, trim_end_ms=300) == 300
    # A ridiculous header cannot demand more than the cap.
    assert release_end_trim_ms(wav_seconds=180.0, wall_seconds=1.0, trim_end_ms=300) == 300 + 8000


def test_a_long_wav_header_does_not_hide_the_real_ending(tmp_path):
    path = tmp_path / "padded.wav"
    _write_wav(path, 48000, 1, 2, 1.0)
    data = bytearray(path.read_bytes())
    # Canonical PCM header: the data-chunk size is a little-endian u32 at byte 40.
    data[40:44] = (10**9).to_bytes(4, "little")
    path.write_bytes(data)
    dest = tmp_path / "trimmed.wav"
    kept = trim_wav(path, dest, 0, 300)
    assert kept == pytest.approx(0.7, abs=0.01)
    with wave.open(str(dest), "rb") as handle:
        assert handle.getnframes() / handle.getframerate() == pytest.approx(0.7, abs=0.01)


def test_alsa_capture_sets_device_channels_and_writes_wav():
    command = alsa_record_source("plughw:1,0", rate=48000, channels=1)
    assert command[command.index("-channels") + 1] == "1"
    assert command[command.index("-sample_rate") + 1] == "48000"
    assert "-ac" not in command
    assert "-ar" not in command
    encoded = record_command(
        source_args=["-i", "take.wav"],
        output=Path("note.ogg"),
        bitrate="32k",
        max_seconds=None,
    )
    assert "s16le" not in encoded
    assert "-ac" not in encoded
    assert "-ar" not in encoded


def _ogg_seconds(path: Path) -> float:
    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=nw=1:nk=1",
            str(path),
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert probe.returncode == 0, probe.stderr
    return float(probe.stdout.strip())


@pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="ffmpeg is not installed")
def test_encoded_duration_matches_the_captured_wav(tmp_path):
    # Formats a USB microphone actually opens. Reading any of these as
    # 48 kHz 16-bit mono makes the note much longer and lower.
    formats = (
        (48000, 2, 2),
        (44100, 1, 2),
        (16000, 1, 2),
        (48000, 2, 4),
    )
    for rate, channels, width in formats:
        wav = tmp_path / f"{rate}-{channels}-{width}.wav"
        _write_wav(wav, rate, channels, width, 1.0)
        trimmed = tmp_path / f"{rate}-{channels}-{width}-kept.wav"
        kept = trim_wav(wav, trimmed, 0, 300)
        assert kept == pytest.approx(0.7, abs=0.002)
        ogg = trimmed.with_suffix(".ogg")
        command = record_command(
            source_args=["-i", str(trimmed)],
            output=ogg,
            bitrate="32k",
            max_seconds=None,
        )
        completed = subprocess.run(command, check=False, capture_output=True, timeout=20)
        assert completed.returncode == 0, completed.stderr
        assert _ogg_seconds(ogg) == pytest.approx(0.7, abs=0.08)


class _Finished:
    returncode = 0

    def send_signal(self, _sig) -> None:
        raise AssertionError("the capture had already ended")


@pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="ffmpeg is not installed")
def test_stop_removes_the_buffer_tail_and_the_click_from_wav_and_opus(tmp_path):
    """A 2s file whose stop was requested at 1s loses that extra second and 300ms."""
    source = tmp_path / "live.wav"
    _write_wav(source, 48000, 2, 2, 2.0)
    cut = release_end_trim_ms(wav_seconds=2.0, wall_seconds=1.0, trim_end_ms=300)
    trimmed = tmp_path / "trimmed.wav"
    kept = trim_wav(source, trimmed, 0, cut)
    assert kept == pytest.approx(0.7, abs=0.01)
    with wave.open(str(trimmed), "rb") as handle:
        wav_seconds = handle.getnframes() / handle.getframerate()
    assert wav_seconds == pytest.approx(0.7, abs=0.01)

    engine = AudioEngine(
        AudioConfig(mic_device="plughw:1,0", speaker_device="plughw:2,0", sample_rate=48000, channels=1)
    )
    engine.capture_started = time.monotonic() - 1.0
    ok = asyncio.run(
        engine.stop_recording(
            _Finished(),
            source,
            trim_start_ms=0,
            trim_end_ms=300,
            drop_stop_tail=True,
        )
    )
    assert ok
    assert engine.captured_seconds == pytest.approx(wav_seconds, abs=0.01)
    ogg = source.with_suffix(".ogg")
    assert _ogg_seconds(ogg) == pytest.approx(wav_seconds, abs=0.08)
    # Shorter than the captured file by the click plus the buffer tail.
    assert 2.0 - _ogg_seconds(ogg) == pytest.approx(cut / 1000, abs=0.08)
