"""Record and play audio through ffmpeg and ALSA.

ffmpeg is told ``-nostdin`` so it cannot steal the keyboard from dev mode.
Recording is stopped with SIGINT, which makes ffmpeg finish the OGG page
instead of leaving a truncated file. ``-t`` is a backstop at the max length.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import signal
from pathlib import Path

from messagebox.alsa import (
    AlsaDevice,
    card_from_alsa_device,
    choose_device,
    parse_alsa_list,
)
from messagebox.config import AudioConfig

log = logging.getLogger("messagebox.audio")


# A trim must leave at least this much audio when the take is that long.
# A shorter take is kept whole, so the cut cannot make an empty file.
MIN_KEEP_MS = 100


def record_command(
    *,
    source_args: list[str],
    output: Path,
    bitrate: str,
    max_seconds: float | None,
) -> list[str]:
    command = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-y",
        *source_args,
    ]
    if max_seconds is not None:
        command.extend(["-t", f"{max_seconds:.3f}"])
    command.extend(
        [
            "-c:a",
            "libopus",
            "-b:a",
            bitrate,
            "-vbr",
            "on",
            "-application",
            "voip",
            "-f",
            "ogg",
            str(output),
        ]
    )
    return command


def capture_wav_command(
    *,
    source_args: list[str],
    output: Path,
    max_seconds: float,
) -> list[str]:
    """WAV, not raw PCM. The header is the rate, channel count, and sample width.

    A headerless file has to be described again at encode time. Guessing
    those numbers from the config stretches the note when the microphone
    delivered something else.
    """
    return [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-y",
        *source_args,
        "-t",
        f"{max_seconds:.3f}",
        "-f",
        "wav",
        str(output),
    ]


def trim_sample_span(
    total_frames: int,
    sample_rate: int,
    trim_start_ms: int,
    trim_end_ms: int,
) -> tuple[int, int]:
    """Frame range ``[start, end)`` to keep.

    Cuts are clamped so a take that is at least ``MIN_KEEP_MS`` long still
    has that much left. A shorter take is not cut at all. The result is
    never empty when ``total_frames`` is positive, and never negative.
    """
    if total_frames <= 0 or sample_rate <= 0:
        return 0, max(0, total_frames)
    start_cut = max(0, int(round(sample_rate * max(0, trim_start_ms) / 1000)))
    end_cut = max(0, int(round(sample_rate * max(0, trim_end_ms) / 1000)))
    floor = min(total_frames, max(1, int(round(sample_rate * MIN_KEEP_MS / 1000))))
    if total_frames <= floor:
        return 0, total_frames
    max_cut = total_frames - floor
    start_cut = min(start_cut, max_cut)
    end_cut = min(end_cut, max_cut - start_cut)
    return start_cut, total_frames - end_cut


def trim_pcm(
    data: bytes,
    *,
    sample_rate: int,
    channels: int,
    trim_start_ms: int,
    trim_end_ms: int,
    sample_width: int = 2,
) -> bytes:
    """Drop leading and trailing frames from interleaved PCM.

    ``sample_width`` is bytes per sample (2 for s16, 4 for s32). A frame is
    ``sample_width * channels`` bytes. Assuming 16-bit mono here is what
    stretched notes from a stereo or 32-bit microphone.
    """
    if channels < 1 or sample_width < 1:
        return b""
    width = sample_width * channels
    usable = len(data) - (len(data) % width)
    frames = usable // width
    start, end = trim_sample_span(frames, sample_rate, trim_start_ms, trim_end_ms)
    if end < start:
        return b""
    return data[start * width : end * width]


def trim_wav(source: Path, dest: Path, trim_start_ms: int, trim_end_ms: int) -> float | None:
    """Copy ``source`` to ``dest`` with the click removed.

    Rate, channels, and sample width come from the WAV header, not from the
    config. None means the file is not a PCM WAV we can edit.
    """
    import wave

    try:
        with wave.open(str(source), "rb") as handle:
            channels = handle.getnchannels()
            rate = handle.getframerate()
            width = handle.getsampwidth()
            frames = handle.getnframes()
            if channels < 1 or rate <= 0 or width < 1 or frames < 0:
                return None
            start, end = trim_sample_span(frames, rate, trim_start_ms, trim_end_ms)
            if end < start:
                return None
            handle.setpos(start)
            payload = handle.readframes(end - start)
    except (wave.Error, EOFError, OSError):
        return None
    dest.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(dest), "wb") as handle:
        handle.setnchannels(channels)
        handle.setsampwidth(width)
        handle.setframerate(rate)
        handle.writeframes(payload)
    return (end - start) / rate


def alsa_record_source(device: str, *, rate: int, channels: int) -> list[str]:
    """Open the mic with the ALSA device's own options.

    ``-ac`` and ``-ar`` are generic ffmpeg options. This demuxer does not
    use them. Its defaults are 48000 Hz and 2 channels, so a USB microphone
    is recorded as stereo unless ``-channels`` and ``-sample_rate`` are set.
    """
    return [
        "-f",
        "alsa",
        "-channels",
        str(channels),
        "-sample_rate",
        str(rate),
        "-i",
        device,
    ]


def lead_in_amplitude(level_db: float) -> float:
    """Linear amplitude for a dBFS level. -60 dB is 0.001 of full scale."""
    return 10 ** (float(level_db) / 20.0)


def rewind_offset(
    *,
    origin: float,
    elapsed: float,
    lead_in: float,
    rewind_seconds: float,
    jumps: int = 1,
) -> float:
    """Where to resume after jumping back, never before the start of the file.

    ``elapsed`` is wall time since this playback process started. The lead-in
    only wakes the speaker, so it does not count as time into the note.
    """
    played = max(0.0, float(elapsed) - max(0.0, float(lead_in)))
    position = max(0.0, float(origin)) + played
    back = max(0.0, float(rewind_seconds)) * max(1, int(jumps))
    return max(0.0, position - back)


def playback_command(
    path: Path,
    device: str,
    *,
    lead_in_ms: int = 300,
    lead_in_mode: str = "noise",
    lead_in_level_db: float = -60.0,
    start_seconds: float = 0.0,
    destination: Path | None = None,
) -> list[str]:
    """Play ``path`` in one ffmpeg process.

    The lead-in and the clip are one filter graph and one output. Digital
    silence does not wake a speaker that sleeps until it sees a signal, so
    the default lead-in is quiet noise. ``destination`` writes a wav instead
    of opening ALSA, for the diagnostic command.
    """
    command = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-y",
    ]
    if lead_in_ms > 0:
        seconds = f"{int(lead_in_ms) / 1000:.3f}"
        if lead_in_mode == "silence":
            source = "anullsrc=r=48000:cl=mono"
        else:
            amplitude = lead_in_amplitude(lead_in_level_db)
            source = (
                "anoisesrc=color=white:"
                f"amplitude={amplitude:.8f}:sample_rate=48000"
            )
        command.extend(["-f", "lavfi", "-t", seconds, "-i", source])
        # Seek the note only. The lead-in stays input 0 so the speaker still
        # wakes, and -ss is not applied to that noise.
        if start_seconds > 0:
            command.extend(["-ss", f"{float(start_seconds):.3f}"])
        command.extend(["-i", str(path)])
        # The clip is resampled without dropping its first samples. The
        # lead-in is input 0, so those samples reach the speaker first.
        command.extend(
            [
                "-filter_complex",
                "[0:a]aformat=sample_fmts=s16:channel_layouts=stereo:sample_rates=48000[lead];"
                "[1:a]aresample=async=0:first_pts=0,"
                "aformat=sample_fmts=s16:channel_layouts=stereo:sample_rates=48000[clip];"
                "[lead][clip]concat=n=2:v=0:a=1[out]",
                "-map",
                "[out]",
            ]
        )
    else:
        if start_seconds > 0:
            command.extend(["-ss", f"{float(start_seconds):.3f}"])
        command.extend(["-i", str(path), "-ac", "2", "-ar", "48000"])
    if destination is None:
        command.extend(["-f", "alsa", device])
    else:
        command.append(str(destination))
    return command


def ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None


class AudioEngine:
    """Resolve ALSA devices and start ffmpeg processes."""

    def __init__(
        self,
        config: AudioConfig,
        *,
        capture_lister=None,
        playback_lister=None,
    ) -> None:
        self.config = config
        self._capture_lister = capture_lister or _arecord_list
        self._playback_lister = playback_lister or _aplay_list
        # Seconds of audio kept after the click trim. None until a take is encoded.
        self.captured_seconds: float | None = None

    def resolve_mic(self) -> str:
        if self.config.mic_device and self.config.mic_device != "auto":
            log.info("mic device override: %s", self.config.mic_device)
            return self.config.mic_device
        chosen = choose_device(
            parse_alsa_list(self._capture_lister()),
            self.config.mic_name_hints,
        )
        if chosen is None:
            log.warning("no USB microphone found; using ALSA default")
            return "default"
        log.info("microphone: %s (%s)", chosen.plughw, chosen.name)
        return chosen.plughw

    def resolve_speaker(self, *, mic_device: str | None = None) -> str:
        if self.config.speaker_device and self.config.speaker_device != "auto":
            log.info("speaker device override: %s", self.config.speaker_device)
            return self.config.speaker_device
        if mic_device is None:
            mic_device = (
                self.resolve_mic() if self.config.mic_device == "auto" else self.config.mic_device
            )
        exclude: set[int] = set()
        mic_card = card_from_alsa_device(mic_device)
        if mic_card is not None:
            exclude.add(mic_card)
        chosen = choose_device(
            parse_alsa_list(self._playback_lister()),
            self.config.speaker_name_hints,
            exclude_cards=exclude,
        )
        if chosen is None:
            log.warning("no USB speaker found; using ALSA default")
            return "default"
        log.info("speaker: %s (%s)", chosen.plughw, chosen.name)
        return chosen.plughw

    def fallback_notes(self) -> list[str]:
        """Warnings when auto-detect did not find a USB mic or speaker.

        An explicit ``mic_device`` or ``speaker_device`` is never reported
        here. Playback through ALSA's ``default`` device can exit 0 and
        still be silent, so the check command has to say so itself.
        """
        mic = self.resolve_mic()
        speaker = self.resolve_speaker(mic_device=mic)
        notes: list[str] = []
        if self.config.mic_device in ("", "auto") and mic == "default":
            notes.append(
                "no USB microphone detected, recording used ALSA default and may fail or be silent"
            )
        if self.config.speaker_device in ("", "auto") and speaker == "default":
            notes.append(
                "no USB speaker detected, playback went to ALSA default and may be silent"
            )
        return notes

    def describe(self) -> str:
        mic_devices = parse_alsa_list(self._capture_lister())
        speaker_devices = parse_alsa_list(self._playback_lister())
        lines = ["Capture devices:"]
        lines.extend(_format_devices(mic_devices) or ["  (none)"])
        lines.append("Playback devices:")
        lines.extend(_format_devices(speaker_devices) or ["  (none)"])
        mic = self.resolve_mic()
        lines.append(f"Using microphone: {mic}")
        lines.append(f"Using speaker: {self.resolve_speaker(mic_device=mic)}")
        return "\n".join(lines)

    def record_cmd(self, output: Path, *, max_seconds: float) -> list[str]:
        return capture_wav_command(
            source_args=alsa_record_source(
                self.resolve_mic(),
                rate=self.config.sample_rate,
                channels=self.config.channels,
            ),
            output=output,
            max_seconds=max_seconds,
        )

    def encode_cmd(self, wav: Path, ogg: Path) -> list[str]:
        # No -ar, -ac, or raw sample format. ffmpeg reads those from the WAV.
        return record_command(
            source_args=["-i", str(wav)],
            output=ogg,
            bitrate=self.config.opus_bitrate,
            max_seconds=None,
        )

    def play_cmd(self, path: Path, *, start_seconds: float = 0.0) -> list[str]:
        return playback_command(
            path,
            self.resolve_speaker(),
            lead_in_ms=self.config.lead_in_ms,
            lead_in_mode=self.config.lead_in_mode,
            lead_in_level_db=self.config.lead_in_level_db,
            start_seconds=start_seconds,
        )

    async def start_recording(self, output: Path, *, max_seconds: float) -> asyncio.subprocess.Process:
        output.parent.mkdir(parents=True, exist_ok=True)
        command = self.record_cmd(output, max_seconds=max_seconds)
        log.info("recording to %s", output.name)
        # stderr is discarded on purpose. A full pipe would stall ffmpeg,
        # and -loglevel error is enough: the caller checks the file size.
        return await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )

    async def stop_recording(
        self,
        proc: asyncio.subprocess.Process,
        output: Path,
        *,
        trim_start_ms: int = 0,
        trim_end_ms: int = 0,
        encode: bool = True,
    ) -> bool:
        """Stop ffmpeg, drop the click, and encode Opus when ``encode`` is set.

        ``output`` is the WAV capture. The note is written beside it as
        ``.ogg``. A discard stops the microphone and does not encode.
        """
        self.captured_seconds = None
        if proc.returncode is None:
            proc.send_signal(signal.SIGINT)
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except TimeoutError:
                proc.kill()
                await proc.wait()
        # SIGINT exits 255, or a negative signal number. A finished -t limit exits 0.
        if proc.returncode not in (0, 255) and not (proc.returncode is not None and proc.returncode < 0):
            log.error("ffmpeg exited %s", proc.returncode)
            return False
        if not encode:
            return True
        if not output.is_file() or output.stat().st_size < 44:
            log.error("recording produced no audio (ffmpeg %s)", proc.returncode)
            return False
        trimmed = output.with_name(output.stem + ".trimmed.wav")
        kept = trim_wav(output, trimmed, trim_start_ms, trim_end_ms)
        if kept is None or kept <= 0 or not trimmed.is_file():
            log.error("could not read the captured wav")
            trimmed.unlink(missing_ok=True)
            return False
        self.captured_seconds = kept
        ogg = output.with_suffix(".ogg")
        try:
            command = self.encode_cmd(trimmed, ogg)
            encoder = await asyncio.create_subprocess_exec(
                *command,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            code = await encoder.wait()
        finally:
            trimmed.unlink(missing_ok=True)
        if code != 0 or not ogg.is_file() or ogg.stat().st_size < 500:
            log.error("could not encode the recording (ffmpeg %s)", code)
            ogg.unlink(missing_ok=True)
            self.captured_seconds = None
            return False
        return True

    async def play(self, path: Path, *, start_seconds: float = 0.0) -> asyncio.subprocess.Process:
        command = self.play_cmd(path, start_seconds=start_seconds)
        return await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )

    async def play_and_wait(self, path: Path) -> bool:
        if not path.is_file():
            log.error("missing sound file %s", path)
            return False
        proc = await self.play(path)
        code = await proc.wait()
        if code != 0:
            log.error("playback failed (ffmpeg %s) for %s", code, path.name)
            return False
        return True


def _format_devices(devices: list[AlsaDevice]) -> list[str]:
    return [f"  card {device.card}: {device.card_id} [{device.name}] -> {device.plughw}" for device in devices]


def _arecord_list() -> str:
    return _run_list("arecord")


def _aplay_list() -> str:
    return _run_list("aplay")


def _run_list(tool: str) -> str:
    import subprocess

    if shutil.which(tool) is None:
        log.error("%s is not installed (apt install alsa-utils)", tool)
        return ""
    try:
        completed = subprocess.run(
            [tool, "-l"],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.error("%s -l failed: %s", tool, exc)
        return ""
    return completed.stdout + completed.stderr
