"""Load config.toml and the bot token.

The token is never stored in the config file. systemd injects it from
``/etc/message-box/env`` (root, mode 600) before the service drops
privileges. Dev mode can use a local ``.env`` instead.
"""

from __future__ import annotations

import os
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from messagebox.announce import MAX_ANNOUNCE_CHARS, clean_announce_text, speakable_title
from messagebox.recipients import normalize_uid


DEFAULT_DATA_DIR = Path("/var/lib/message-box")
DEFAULT_PIPER_VOICE = Path("/opt/message-box/voices/en_US-lessac-medium.onnx")
DEFAULT_ENV_FILE = Path("/etc/message-box/env")
SYSTEM_CONFIG_PATH = Path("/etc/message-box/config.toml")


@dataclass(frozen=True)
class ButtonConfig:
    pin: int = 17
    pull_up: bool = True
    bounce_seconds: float = 0.05
    hold_seconds: float = 0.6
    min_record_seconds: float = 1.0
    max_record_seconds: float = 180.0
    debounce_seconds: float = 0.03


@dataclass(frozen=True)
class LampConfig:
    enabled: bool = True
    pin: int = 26
    active_high: bool = True
    # Short flash every 3 seconds: the focused chat has unheard notes.
    unheard_on_seconds: float = 0.5
    unheard_off_seconds: float = 2.5
    # Even blink, 1 second on and 1 second off: only some other chat has unheard notes.
    elsewhere_on_seconds: float = 1.0
    elsewhere_off_seconds: float = 1.0


@dataclass(frozen=True)
class AudioConfig:
    mic_device: str = "auto"
    speaker_device: str = "auto"
    mic_name_hints: tuple[str, ...] = ("TONOR", "G11", "USB")
    speaker_name_hints: tuple[str, ...] = ("LIELONGREN", "USB Audio", "USB")
    sample_rate: int = 48000
    channels: int = 1
    opus_bitrate: str = "32k"
    play_empty_tone: bool = False
    # How long the speaker is nudged before the real sound. Milliseconds.
    lead_in_ms: int = 300
    # "noise" is a very quiet signal. "silence" is digital zero, which does
    # not wake a speaker that sleeps until it hears something.
    lead_in_mode: str = "noise"
    # Loudness of the noise lead-in. -60 dB is 0.001 of full scale.
    lead_in_level_db: float = -60.0


# Bot API downloads are limited to 20 MiB. The default is lower so one
# approved note cannot fill the card.
DEFAULT_MAX_INCOMING_BYTES = 8 * 1024 * 1024
BOT_API_MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024


@dataclass(frozen=True)
class TelegramConfig:
    allowed_chat_ids: tuple[int, ...] = ()
    family_chat_id: int | None = None
    # Positive Telegram user ids. Empty rejects every sender unless
    # allow_any_sender is set. Listing a user does not allow a new chat.
    allowed_sender_ids: tuple[int, ...] = ()
    allow_any_sender: bool = False
    max_incoming_bytes: int = DEFAULT_MAX_INCOMING_BYTES
    max_incoming_seconds: int = 600


@dataclass(frozen=True)
class PathsConfig:
    data_dir: Path = DEFAULT_DATA_DIR
    env_file: Path = DEFAULT_ENV_FILE


@dataclass(frozen=True)
class RecipientConfig:
    # Older configs set this. The service does not revert to the default chat.
    idle_timeout_seconds: float = 120.0


@dataclass(frozen=True)
class NfcConfig:
    enabled: bool = True
    i2c_bus: int = 1
    # 36 is 0x24, the PN532's I2C address. TOML has no hex literals.
    i2c_address: int = 36


@dataclass(frozen=True)
class CardConfig:
    uid: str
    chat_id: int
    announce: str = ""
    announce_file: Path | None = None


@dataclass(frozen=True)
class AnnounceConfig:
    """How a tapped card says its name. Missing keys mean Piper."""

    engine: str = "piper"
    piper_voice: Path = DEFAULT_PIPER_VOICE
    piper_length_scale: float = 1.0
    # Say "Message from <name>" before a received voice note.
    announce_sender: bool = True
    # Say sent_text after Telegram accepts an outgoing note.
    confirm_sent: bool = True
    sent_text: str = "Sent"
    # Empty means stay quiet when a send fails. The note is still retried.
    not_sent_text: str = "Not sent"


@dataclass(frozen=True)
class RecordingConfig:
    """How much of a take to drop before it is encoded.

    The microphone is still open when the button comes up, so the release
    click is the last part of the file. The press is before the microphone
    opens, so the start is usually left alone.
    """

    trim_end_ms: int = 300
    trim_start_ms: int = 0


@dataclass(frozen=True)
class PlaybackConfig:
    """Double-tap rewind while a note is playing. Missing keys use these defaults."""

    rewind_enabled: bool = True
    rewind_seconds: float = 10.0
    # Time from the end of one tap to the end of the next, while a note is playing.
    double_tap_window_ms: int = 375


@dataclass(frozen=True)
class DevConfig:
    repeat_window_seconds: float = 0.7
    repeat_gap_seconds: float = 0.22


@dataclass(frozen=True)
class AppConfig:
    button: ButtonConfig = field(default_factory=ButtonConfig)
    lamp: LampConfig = field(default_factory=LampConfig)
    audio: AudioConfig = field(default_factory=AudioConfig)
    telegram: TelegramConfig = field(default_factory=TelegramConfig)
    paths: PathsConfig = field(default_factory=PathsConfig)
    recipient: RecipientConfig = field(default_factory=RecipientConfig)
    nfc: NfcConfig = field(default_factory=NfcConfig)
    announce: AnnounceConfig = field(default_factory=AnnounceConfig)
    playback: PlaybackConfig = field(default_factory=PlaybackConfig)
    recording: RecordingConfig = field(default_factory=RecordingConfig)
    senders: dict[int, str] = field(default_factory=dict)
    cards: tuple[CardConfig, ...] = ()
    dev_keys: DevConfig = field(default_factory=DevConfig)
    log_level: str = "INFO"
    dev_mode: bool = False


def parse_env_text(text: str) -> dict[str, str]:
    """Parse a systemd EnvironmentFile / .env body. No shell expansion."""
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def normalize_token(token: str) -> str:
    """Strip quotes and an optional ``bot`` prefix copied from a URL."""
    token = token.strip().strip('"').strip("'").strip()
    if token.lower().startswith("bot") and ":" in token[3:]:
        rest = token[3:]
        head, _, _tail = rest.partition(":")
        if head.isdigit():
            return rest
    return token


def load_token(*candidates: Path) -> str:
    """Return the bot token from the environment, then from the first readable file.

    Existing environment variables win, which is how systemd passes the
    root-only env file into the unprivileged service.
    """
    existing = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if existing:
        return normalize_token(existing)
    for path in candidates:
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        found = parse_env_text(text).get("TELEGRAM_BOT_TOKEN", "").strip()
        if found:
            return normalize_token(found)
    return ""


def resolve_config_path(explicit: Path | None, *, dev: bool) -> Path | None:
    """Pick a config file. None means "built-in defaults".

    A ``config.toml`` in the current directory is used only when this process
    can open it. An unreadable file (common when the service user is started
    from someone else's home directory) is skipped so the system file can be
    used instead. Commands therefore work from any directory.
    """
    if explicit is not None:
        return explicit
    env = os.environ.get("MESSAGEBOX_CONFIG", "").strip()
    if env:
        return Path(env)
    local = Path("config.toml")
    if _openable_file(local):
        return local
    system = SYSTEM_CONFIG_PATH
    # A config.toml in the current directory is often another user's file
    # (running the command from a home directory). Skip it quietly when the
    # system file, or the example in dev mode, can be read. Say something
    # only when that skip leaves no config at all.
    if _present_but_unreadable(local):
        example = Path("config.example.toml")
        fallback = _openable_file(system) or (dev and _openable_file(example))
        if not fallback:
            print(
                "Ignoring config.toml in the current directory because it is not readable.",
                file=sys.stderr,
            )
    if dev:
        example = Path("config.example.toml")
        if _openable_file(example) and not _openable_file(system):
            return example
        if _openable_file(system):
            return system
        if _openable_file(example):
            return example
        return None
    if _openable_file(system):
        return system
    example = Path("config.example.toml")
    if _openable_file(example):
        return example
    return None


def _openable_file(path: Path) -> bool:
    """True when ``path`` is a regular file this process can open."""
    try:
        if not path.is_file():
            return False
        with path.open("rb"):
            return True
    except OSError:
        return False


def _present_but_unreadable(path: Path) -> bool:
    """True when ``path`` exists as a file but opening it fails."""
    try:
        if not path.is_file():
            return False
    except OSError:
        return True
    return not _openable_file(path)


def load_config(path: Path | None, *, dev: bool = False) -> AppConfig:
    data: dict = {}
    if path is not None:
        if not path.is_file():
            raise FileNotFoundError(path)
        with path.open("rb") as handle:
            loaded = tomllib.load(handle)
        if not isinstance(loaded, dict):
            raise ValueError(f"{path} must be a TOML table")
        data = loaded
    config = _from_tables(data, dev_mode=dev)
    _validate(config)
    return _apply_runtime_overrides(config, dev=dev)


def resolved_family_chat_id(config: AppConfig) -> int | None:
    """The chat outgoing notes are sent to.

    When the allowlist has exactly one chat and ``family_chat_id`` is omitted,
    that chat is the family. A family id outside a non-empty allowlist is an
    error: the box must not send somewhere it would refuse to hear.
    """
    allowed = config.telegram.allowed_chat_ids
    family = config.telegram.family_chat_id
    if family is None and len(allowed) == 1:
        family = allowed[0]
    if family is not None and allowed and family not in allowed:
        raise ValueError("family_chat_id must be one of allowed_chat_ids")
    if family == 0:
        return None
    return family


def _apply_runtime_overrides(config: AppConfig, *, dev: bool) -> AppConfig:
    mic = os.environ.get("MESSAGEBOX_MIC", "").strip()
    speaker = os.environ.get("MESSAGEBOX_SPEAKER", "").strip()
    data = os.environ.get("MESSAGEBOX_DATA_DIR", "").strip()
    audio = config.audio
    paths = config.paths
    if mic:
        audio = _replace(audio, mic_device=mic)
    if speaker:
        audio = _replace(audio, speaker_device=speaker)
    if data:
        paths = _replace(paths, data_dir=Path(data))
    elif dev and paths.data_dir == DEFAULT_DATA_DIR and not _writable_dir(paths.data_dir):
        paths = _replace(paths, data_dir=Path("data"))
    if audio is config.audio and paths is config.paths:
        return config
    return _replace(config, audio=audio, paths=paths)


def _writable_dir(path: Path) -> bool:
    """True when a dev-mode process could store notes in ``path``.

    This must not create the directory. Checking the parent is enough to
    decide whether to fall back to ``./data`` on a laptop.
    """
    if path.exists():
        return os.access(path, os.W_OK)
    parent = path.parent if path.parent != path else path
    return parent.exists() and os.access(parent, os.W_OK)


def _from_tables(data: dict, *, dev_mode: bool) -> AppConfig:
    button = data.get("button") or {}
    lamp = data.get("lamp") or {}
    audio = data.get("audio") or {}
    telegram = data.get("telegram") or {}
    paths = data.get("paths") or {}
    recipient = data.get("recipient") or {}
    nfc = data.get("nfc") or {}
    dev_keys = data.get("dev") or {}
    announce = data.get("announce") or {}
    playback = data.get("playback") or {}
    recording = data.get("recording") or {}
    logging_table = data.get("logging") or {}
    raw_cards = data.get("cards") or []
    raw_senders = data.get("senders") or {}
    family = telegram.get("family_chat_id", None)
    if family is not None:
        family = int(family)
        if family == 0:
            family = None
    allowed = _id_list(telegram.get("allowed_chat_ids", []), "allowed_chat_ids")
    sender_ids = _id_list(telegram.get("allowed_sender_ids", []), "allowed_sender_ids")
    return AppConfig(
        button=ButtonConfig(
            pin=int(button.get("pin", 17)),
            pull_up=bool(button.get("pull_up", True)),
            bounce_seconds=float(button.get("bounce_seconds", 0.05)),
            hold_seconds=float(button.get("hold_seconds", 0.6)),
            min_record_seconds=float(button.get("min_record_seconds", 1.0)),
            max_record_seconds=float(button.get("max_record_seconds", 180)),
            debounce_seconds=float(button.get("debounce_seconds", 0.03)),
        ),
        lamp=LampConfig(
            enabled=bool(lamp.get("enabled", True)),
            pin=int(lamp.get("pin", 26)),
            active_high=bool(lamp.get("active_high", True)),
            unheard_on_seconds=float(lamp.get("unheard_on_seconds", 0.5)),
            unheard_off_seconds=float(lamp.get("unheard_off_seconds", 2.5)),
            elsewhere_on_seconds=float(lamp.get("elsewhere_on_seconds", 1.0)),
            elsewhere_off_seconds=float(lamp.get("elsewhere_off_seconds", 1.0)),
        ),
        audio=AudioConfig(
            mic_device=str(audio.get("mic_device", "auto")),
            speaker_device=str(audio.get("speaker_device", "auto")),
            mic_name_hints=tuple(audio.get("mic_name_hints", ["TONOR", "G11", "USB"])),
            speaker_name_hints=tuple(
                audio.get("speaker_name_hints", ["LIELONGREN", "USB Audio", "USB"])
            ),
            sample_rate=int(audio.get("sample_rate", 48000)),
            channels=int(audio.get("channels", 1)),
            opus_bitrate=str(audio.get("opus_bitrate", "32k")),
            play_empty_tone=bool(audio.get("play_empty_tone", False)),
            lead_in_ms=int(audio.get("lead_in_ms", 300)),
            lead_in_mode=str(audio.get("lead_in_mode", "noise")).strip().lower(),
            lead_in_level_db=float(audio.get("lead_in_level_db", -60.0)),
        ),
        telegram=TelegramConfig(
            allowed_chat_ids=allowed,
            family_chat_id=family,
            allowed_sender_ids=sender_ids,
            allow_any_sender=_strict_bool(telegram.get("allow_any_sender"), False),
            max_incoming_bytes=int(telegram.get("max_incoming_bytes", DEFAULT_MAX_INCOMING_BYTES)),
            max_incoming_seconds=int(telegram.get("max_incoming_seconds", 600)),
        ),
        paths=PathsConfig(
            data_dir=Path(paths.get("data_dir", str(DEFAULT_DATA_DIR))),
            env_file=Path(paths.get("env_file", str(DEFAULT_ENV_FILE))),
        ),
        recipient=RecipientConfig(
            idle_timeout_seconds=float(recipient.get("idle_timeout_seconds", 120))
        ),
        nfc=NfcConfig(
            enabled=bool(nfc.get("enabled", True)),
            i2c_bus=int(nfc.get("i2c_bus", 1)),
            i2c_address=int(nfc.get("i2c_address", 36)),
        ),
        announce=AnnounceConfig(
            engine=str(announce.get("engine", "piper")).strip().lower(),
            piper_voice=Path(str(announce.get("piper_voice", str(DEFAULT_PIPER_VOICE)))),
            piper_length_scale=float(announce.get("piper_length_scale", 1.0)),
            announce_sender=bool(announce.get("announce_sender", True)),
            confirm_sent=bool(announce.get("confirm_sent", True)),
            sent_text=_spoken_setting(announce.get("sent_text", "Sent"), "Sent"),
            not_sent_text=_spoken_setting(announce.get("not_sent_text", "Not sent"), "Not sent"),
        ),
        playback=PlaybackConfig(
            rewind_enabled=bool(playback.get("rewind_enabled", True)),
            rewind_seconds=float(playback.get("rewind_seconds", 10)),
            double_tap_window_ms=int(playback.get("double_tap_window_ms", 375)),
        ),
        recording=RecordingConfig(
            trim_end_ms=int(recording.get("trim_end_ms", 300)),
            trim_start_ms=int(recording.get("trim_start_ms", 0)),
        ),
        senders=_senders(raw_senders),
        cards=_cards(raw_cards, allowed),
        dev_keys=DevConfig(
            repeat_window_seconds=float(dev_keys.get("repeat_window_seconds", 0.7)),
            repeat_gap_seconds=float(dev_keys.get("repeat_gap_seconds", 0.22)),
        ),
        log_level=str(logging_table.get("level", "INFO")).upper(),
        dev_mode=dev_mode,
    )


def _validate(config: AppConfig) -> None:
    if config.button.pin == config.lamp.pin and config.lamp.enabled:
        raise ValueError("button pin and lamp pin must be different")
    for pin, name in ((config.button.pin, "button"), (config.lamp.pin, "lamp")):
        if not 0 <= pin <= 27:
            raise ValueError(f"{name} pin must be a BCM number from 0 to 27")
    for label, seconds in (
        ("unheard_on_seconds", config.lamp.unheard_on_seconds),
        ("unheard_off_seconds", config.lamp.unheard_off_seconds),
        ("elsewhere_on_seconds", config.lamp.elsewhere_on_seconds),
        ("elsewhere_off_seconds", config.lamp.elsewhere_off_seconds),
    ):
        if seconds <= 0:
            raise ValueError(f"lamp.{label} must be positive")
    if config.audio.sample_rate < 8000:
        raise ValueError("sample_rate is too low")
    if not 0 <= config.audio.lead_in_ms <= 2000:
        raise ValueError("audio.lead_in_ms must be from 0 to 2000")
    if config.audio.lead_in_mode not in {"noise", "silence"}:
        raise ValueError("audio.lead_in_mode must be 'noise' or 'silence'")
    if not -90 <= config.audio.lead_in_level_db <= -20:
        raise ValueError("audio.lead_in_level_db must be from -90 to -20")
    if config.audio.channels not in {1, 2}:
        raise ValueError("channels must be 1 or 2")
    if config.button.hold_seconds <= 0 or config.button.min_record_seconds <= 0:
        raise ValueError("button timings must be positive")
    if config.button.max_record_seconds <= config.button.min_record_seconds:
        raise ValueError("max_record_seconds must be longer than min_record_seconds")
    if config.button.debounce_seconds < 0:
        raise ValueError("debounce_seconds cannot be negative")
    if config.button.debounce_seconds >= config.button.hold_seconds:
        raise ValueError("debounce_seconds must be shorter than the hold threshold")
    if not 0 <= config.nfc.i2c_bus <= 9:
        raise ValueError("nfc.i2c_bus must be from 0 to 9")
    if not 0x08 <= config.nfc.i2c_address <= 0x77:
        raise ValueError("nfc.i2c_address must be a 7-bit I2C address (36 is 0x24)")
    if config.announce.engine not in {"piper", "espeak"}:
        raise ValueError("announce.engine must be 'piper' or 'espeak'")
    if not 0 < config.announce.piper_length_scale <= 3:
        raise ValueError("announce.piper_length_scale must be greater than 0 and at most 3")
    for label, ms in (
        ("trim_end_ms", config.recording.trim_end_ms),
        ("trim_start_ms", config.recording.trim_start_ms),
    ):
        if not 0 <= ms <= 2000:
            raise ValueError(f"recording.{label} must be from 0 to 2000")
    if any(chat_id == 0 for chat_id in config.telegram.allowed_chat_ids):
        raise ValueError("allowed_chat_ids cannot contain 0")
    if any(sender_id <= 0 for sender_id in config.telegram.allowed_sender_ids):
        raise ValueError("allowed_sender_ids must be positive user ids")
    if not 1 <= config.telegram.max_incoming_bytes <= BOT_API_MAX_DOWNLOAD_BYTES:
        raise ValueError("telegram.max_incoming_bytes must be from 1 to 20971520")
    if not 1 <= config.telegram.max_incoming_seconds <= 3600:
        raise ValueError("telegram.max_incoming_seconds must be from 1 to 3600")
    if config.playback.rewind_seconds <= 0:
        raise ValueError("playback.rewind_seconds must be positive")
    if not 0 <= config.playback.double_tap_window_ms <= 2000:
        raise ValueError("playback.double_tap_window_ms must be from 0 to 2000")
    seen: set[str] = set()
    for card in config.cards:
        if card.uid in seen:
            raise ValueError(f"card uid {card.uid} is listed more than once")
        seen.add(card.uid)


def _strict_bool(value, default: bool) -> bool:
    """Missing means the default. Any other non-boolean is a config error.

    ``bool("false")`` is True, so a quoted word must not turn a security
    switch on.
    """
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    raise ValueError("expected true or false, not a string")


def _id_list(raw, label: str) -> tuple[int, ...]:
    """A TOML array of integers. Anything else refuses to start."""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError(f"{label} must be a list of numbers")
    parsed: list[int] = []
    for item in raw:
        if isinstance(item, bool) or not isinstance(item, int):
            raise ValueError(f"{label} entries must be integers")
        parsed.append(item)
    return tuple(parsed)


def _senders(raw) -> dict[int, str]:
    if not raw:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("senders must be a table of user id = \"spoken name\"")
    parsed: dict[int, str] = {}
    for key, value in raw.items():
        try:
            user_id = int(str(key))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"sender id {key!r} is not a number") from exc
        spoken = speakable_title(str(value or ""))
        if spoken:
            parsed[user_id] = spoken
    return parsed


def _spoken_setting(value, default: str) -> str:
    if value is None:
        return default
    return speakable_title(str(value))


def _cards(raw, allowed: tuple[int, ...]) -> tuple[CardConfig, ...]:
    if not isinstance(raw, list):
        raise ValueError("cards must be a list of [[cards]] tables")
    cards: list[CardConfig] = []
    for entry in raw:
        cards.append(_one_card(entry, allowed))
    return tuple(cards)


def _one_card(entry, allowed: tuple[int, ...]) -> CardConfig:
    if not isinstance(entry, dict):
        raise ValueError("each [[cards]] entry must be a table")
    uid = _card_uid(str(entry.get("uid", "")))
    if "chat_id" not in entry:
        raise ValueError(f"card {uid} needs a chat_id")
    chat_id = int(entry["chat_id"])
    if chat_id not in allowed:
        raise ValueError(f"card {uid} chat_id {chat_id} is not in allowed_chat_ids")
    announce = clean_announce_text(str(entry.get("announce", "") or ""))
    if len(announce) > MAX_ANNOUNCE_CHARS:
        raise ValueError(f"card {uid} announce text is longer than {MAX_ANNOUNCE_CHARS} characters")
    file_raw = entry.get("announce_file")
    announce_file = Path(str(file_raw)) if file_raw else None
    return CardConfig(uid=uid, chat_id=chat_id, announce=announce, announce_file=announce_file)


def _card_uid(uid: str) -> str:
    try:
        cleaned = normalize_uid(uid)
    except ValueError as exc:
        raise ValueError(f"card uid {uid!r} is empty") from exc
    if any(char not in "0123456789ABCDEF" for char in cleaned):
        raise ValueError(f"card uid {uid!r} is not hex")
    if len(cleaned) % 2 or not 8 <= len(cleaned) <= 20:
        raise ValueError(f"card uid {uid!r} must be 4 to 10 bytes of hex")
    return cleaned


def _replace(obj, **changes):
    from dataclasses import replace

    return replace(obj, **changes)
