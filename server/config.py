"""Configuration loader for the drive-thru intercom system."""

import logging
import os
import re
from pathlib import Path
from typing import Any, Optional

import yaml

logger = logging.getLogger(__name__)

# Never used as a real value - if reload() ever sees this in security.pin
# it means config.yaml still has the unedited template value in it, which
# is worth a loud warning (silently running with a PIN of "CHANGE_ME"
# defeats the whole point of it).
_TEMPLATE_PIN_PLACEHOLDER = "CHANGE_ME"


class ConfigMissingError(RuntimeError):
    """Raised when config.yaml doesn't exist - config.yaml is gitignored
    on purpose (see .gitignore and README's Security section: it holds
    the dashboard PIN and this site's real device MACs, which must never
    end up in a commit), so a fresh checkout never has one and needs an
    explicit nudge rather than silently running on empty defaults - the
    empty-defaults path used to fall back to a PIN value ("2620") that
    shipped in this repo's git history for months, which is exactly the
    kind of silent-insecure-default this now refuses to do."""


class Config:
    """Configuration container loaded from YAML."""

    def __init__(self, config_path: str | Path | None = None):
        if config_path is None:
            # Look for config.yaml in project root
            config_path = Path(__file__).parent.parent / "config.yaml"

        self._config_path = Path(config_path)
        self._data: dict[str, Any] = {}
        self.reload()

    def reload(self) -> None:
        """Reload configuration from disk."""
        if not self._config_path.exists():
            example = self._config_path.with_name(self._config_path.name + ".example")
            raise ConfigMissingError(
                f"{self._config_path} not found. Copy {example.name} to "
                f"{self._config_path.name} and edit it for this machine's "
                f"hardware/PIN before starting the server: "
                f"cp {example} {self._config_path}"
            )
        with open(self._config_path, "r") as f:
            self._data = yaml.safe_load(f) or {}

        pin = self._data.get("security", {}).get("pin")
        if pin == _TEMPLATE_PIN_PLACEHOLDER:
            logger.warning(
                f"security.pin in {self._config_path} is still the template "
                f"placeholder ({_TEMPLATE_PIN_PLACEHOLDER!r}) - set a real PIN."
            )

    # Serial settings
    @property
    def serial_port(self) -> str:
        return self._data.get("serial", {}).get("port", "/dev/ttyUSB0")

    @property
    def serial_baudrate(self) -> int:
        return self._data.get("serial", {}).get("baudrate", 115200)

    @property
    def heartbeat_timeout_sec(self) -> float:
        return self._data.get("serial", {}).get("heartbeat_timeout_sec", 15.0)

    # Sensor settings
    @property
    def detect_min_cm(self) -> int:
        return self._data.get("sensor", {}).get("detect_min_cm", 50)

    @property
    def detect_max_cm(self) -> int:
        return self._data.get("sensor", {}).get("detect_max_cm", 100)

    @property
    def arrival_hold_sec(self) -> float:
        return self._data.get("sensor", {}).get("arrival_hold_sec", 2.0)

    @property
    def departure_hold_sec(self) -> float:
        return self._data.get("sensor", {}).get("departure_hold_sec", 3.0)

    @property
    def steady_sec(self) -> float:
        return self._data.get("sensor", {}).get("steady_sec", 1.0)

    def set_sensor_settings(
        self,
        detect_min_cm: int,
        detect_max_cm: int,
        arrival_hold_sec: float,
        departure_hold_sec: float,
        steady_sec: float,
    ) -> None:
        """Persist the car-detection band/hysteresis tuning to
        config.yaml, editing the lines in place so comments/formatting are
        preserved."""
        text = self._config_path.read_text()

        def _replace(field: str, value: float, text: str) -> str:
            pattern = re.compile(rf'^(\s*{field}:\s*).*$', re.MULTILINE)
            replacement = rf'\g<1>{value}'
            return pattern.sub(replacement, text, count=1) if pattern.search(text) else text

        text = _replace("detect_min_cm", detect_min_cm, text)
        text = _replace("detect_max_cm", detect_max_cm, text)
        text = _replace("arrival_hold_sec", arrival_hold_sec, text)
        text = _replace("departure_hold_sec", departure_hold_sec, text)
        text = _replace("steady_sec", steady_sec, text)
        self._config_path.write_text(text)
        self.reload()

    # Audio settings
    @property
    def outdoor_mic_node(self) -> str:
        return self._data.get("audio", {}).get("outdoor_mic", "dt_aec_source")

    @property
    def outdoor_speaker_node(self) -> str:
        return self._data.get("audio", {}).get("outdoor_speaker", "dt_aec_sink")

    @property
    def headset_sink_node(self) -> str:
        """The PRIMARY staff headset's output (ears) - whichever device
        actually carries live call audio. Can be any PipeWire sink; a
        plain USB device needs nothing else configured, a Bluetooth one
        also needs bluetooth_adapter set."""
        return self._data.get("audio", {}).get("headset_sink", "")

    @property
    def headset_source_node(self) -> str:
        """The PRIMARY staff headset's input (mic). See headset_sink_node."""
        return self._data.get("audio", {}).get("headset_source", "")

    @property
    def backup_headset_sink_node(self) -> str:
        """The BACKUP staff headset's output (ears) - runs live in
        parallel with the primary at all times (see
        pipewire/99-drivethru-aec.conf's Loopback 3), so staff can switch
        to it if the primary ever has a problem. Empty ("") if there's no
        backup headset configured - its loopbacks are simply skipped."""
        return self._data.get("audio", {}).get("backup_headset_sink", "")

    @property
    def backup_headset_source_node(self) -> str:
        """The BACKUP staff headset's input (mic) - muted by default at
        startup (see main.py) so an idle backup doesn't add room noise to
        what the customer hears. See backup_headset_sink_node."""
        return self._data.get("audio", {}).get("backup_headset_source", "")

    @property
    def bluetooth_adapter(self) -> str:
        """MAC of the Bluetooth controller to pin every bluetoothctl call
        to (see bluetooth_control.set_adapter) - empty/unset trusts BlueZ's
        own default controller, which only works with exactly one adapter
        in the system. Find yours with `bluetoothctl list`."""
        return self._data.get("audio", {}).get("bluetooth_adapter", "")

    @property
    def raw_outdoor_mic_node(self) -> str:
        """Pre-AEC/pre-filter outdoor mic hardware input - used only by the
        tuning recorder (recordings/raw/), not part of the live call path."""
        return self._data.get("audio", {}).get("raw_outdoor_mic", "")

    @property
    def indoor_speaker_node(self) -> str:
        """The indoor notification speaker's PipeWire sink - separate
        hardware from the Bluetooth headset (a small USB audio dongle
        feeding a standalone speaker), used only for the car-arrival
        notification so it reaches staff even without the headset on."""
        return self._data.get("audio", {}).get("indoor_speaker", "")

    @property
    def default_volumes(self) -> dict[str, float]:
        defaults = {
            "outdoor_mic": 1.0,
            "outdoor_speaker": 0.8,
            "headset": 1.0,
            "indoor_mic": 1.0,
            "indoor_speaker": 1.0,
            "backup_headset": 1.0,
            "backup_indoor_mic": 1.0,
        }
        # Merge rather than replace, so a config.yaml written before any
        # of these existed still gets a sane default for them instead of
        # a missing key.
        defaults.update(self._data.get("audio", {}).get("default_volumes", {}))
        return defaults

    @property
    def notification_repeat_interval_sec(self) -> float:
        """How often the indoor notification speaker repeats the
        car-arrival chime while a car remains present - see
        main.py's on_car_arrived/on_car_left."""
        return self._data.get("notification", {}).get("repeat_interval_sec", 6.0)

    def set_default_volume(self, device: str, value: float) -> None:
        """
        Persist a live volume change (from /api/volume) into
        audio.default_volumes, so it's what gets re-applied on the next
        service restart or reboot instead of resetting to whatever
        config.yaml last had - editing the value in place so comments and
        the other volumes are left untouched. If the key doesn't exist yet
        (a config.yaml from before this device existed), it's appended
        under the default_volumes: block instead.
        """
        if device not in (
            "outdoor_mic", "outdoor_speaker", "headset", "indoor_mic",
            "indoor_speaker", "backup_headset", "backup_indoor_mic",
        ):
            return
        text = self._config_path.read_text()
        pattern = re.compile(rf'^(\s*{re.escape(device)}:\s*)[0-9.]+(.*)$', re.MULTILINE)
        if pattern.search(text):
            text = pattern.sub(lambda m: f"{m.group(1)}{value}{m.group(2)}", text, count=1)
        else:
            text = re.sub(
                r'^(\s*default_volumes:\s*\n(?:[ \t]+.*\n)*)',
                rf'\g<1>    {device}: {value}\n',
                text, count=1, flags=re.MULTILINE,
            )
        self._config_path.write_text(text)
        self.reload()

    @property
    def default_audio_mode(self) -> str:
        return self._data.get("audio", {}).get("default_mode", "full_duplex")

    @property
    def chime_path(self) -> Path:
        path = self._data.get("audio", {}).get("chime_path", "server/assets/chime.wav")
        # Make relative to project root
        if not os.path.isabs(path):
            path = Path(__file__).parent.parent / path
        return Path(path)

    def set_chime_path(self, relative_path: str) -> None:
        """Persist which chime sound plays on car arrival (a preset or the
        uploaded custom.wav) to config.yaml, editing the line in place."""
        text = self._config_path.read_text()
        pattern = re.compile(r'^(\s*chime_path:\s*).*$', re.MULTILINE)
        replacement = rf'\g<1>"{relative_path}"'
        if pattern.search(text):
            text = pattern.sub(replacement, text, count=1)
        else:
            text += f'\naudio:\n  chime_path: "{relative_path}"\n'
        self._config_path.write_text(text)
        self.reload()

    # Denoise (DeepFilterNet) settings
    @property
    def denoise_attenuation_limit_db(self) -> float:
        return self._data.get("denoise", {}).get("attenuation_limit_db", 40.0)

    def set_denoise_attenuation_limit_db(self, value: float) -> None:
        """Persist the DeepFilterNet attenuation-limit tuning to config.yaml,
        editing the line in place so comments/formatting are preserved."""
        text = self._config_path.read_text()
        pattern = re.compile(r'^(\s*attenuation_limit_db:\s*).*$', re.MULTILINE)
        replacement = rf'\g<1>{value}'
        if pattern.search(text):
            text = pattern.sub(replacement, text, count=1)
        self._config_path.write_text(text)
        self.reload()

    @property
    def denoise_post_filter_beta(self) -> float:
        return self._data.get("denoise", {}).get("post_filter_beta", 0.0)

    def set_denoise_post_filter_beta(self, value: float) -> None:
        """Persist the DeepFilterNet post-filter-beta tuning to config.yaml,
        editing the line in place if present, else appending it under the
        existing denoise: section (added after post_filter_beta shipped, so
        an older config.yaml won't have the line yet)."""
        text = self._config_path.read_text()
        pattern = re.compile(r'^(\s*post_filter_beta:\s*).*$', re.MULTILINE)
        if pattern.search(text):
            text = pattern.sub(rf'\g<1>{value}', text, count=1)
        else:
            text = re.sub(
                r'^(denoise:\s*\n(?:[ \t]+.*\n)*)',
                rf'\g<1>  post_filter_beta: {value}\n',
                text, count=1, flags=re.MULTILINE,
            )
        self._config_path.write_text(text)
        self.reload()

    # Server settings
    @property
    def server_host(self) -> str:
        return self._data.get("server", {}).get("host", "0.0.0.0")

    @property
    def server_port(self) -> int:
        return self._data.get("server", {}).get("port", 8080)

    def set_headset_nodes(self, sink: str, source: str) -> None:
        """
        Persist the headset sink/source node names to config.yaml, editing
        the two lines in place so comments and formatting are preserved,
        then reload the in-memory config.
        """
        text = self._config_path.read_text()

        def _replace(field: str, value: str, text: str) -> str:
            pattern = re.compile(rf'^(\s*{field}:\s*).*$', re.MULTILINE)
            replacement = rf'\g<1>"{value}"'
            if pattern.search(text):
                return pattern.sub(replacement, text, count=1)
            # Field missing entirely - append under the audio section
            return text

        text = _replace("headset_sink", sink, text)
        text = _replace("headset_source", source, text)
        self._config_path.write_text(text)
        self.reload()

    def set_backup_headset_nodes(self, sink: str, source: str) -> None:
        """Same as set_headset_nodes, for the BACKUP headset - used by
        /api/bluetooth/connect, since the dashboard's Bluetooth pairing UI
        manages the backup (Bluetooth) headset now that the primary is a
        plain USB device with nothing to pair."""
        text = self._config_path.read_text()

        def _replace(field: str, value: str, text: str) -> str:
            pattern = re.compile(rf'^(\s*{field}:\s*).*$', re.MULTILINE)
            replacement = rf'\g<1>"{value}"'
            if pattern.search(text):
                return pattern.sub(replacement, text, count=1)
            return text

        text = _replace("backup_headset_sink", sink, text)
        text = _replace("backup_headset_source", source, text)
        self._config_path.write_text(text)
        self.reload()

    # Security
    @property
    def dashboard_pin(self) -> str:
        # No fallback to a hardcoded value on purpose - this repo shipped
        # "2620" as that fallback for months, in a public GitHub repo, so
        # treat it as burned rather than reuse it as a "safe" default.
        # reload() already guarantees config.yaml exists and warns if this
        # key is still the template placeholder; an actually-missing key
        # here means a hand-edited config.yaml dropped it entirely.
        return str(self._data.get("security", {}).get("pin", _TEMPLATE_PIN_PLACEHOLDER))

    # Tuning recorder
    @property
    def recording_duration_hours(self) -> Optional[float]:
        """None (the default) means no fixed duration - start/stop the
        tuning recorder on demand from the dashboard instead of committing
        to a number of hours/days up front. Set a number here only if you
        want it to auto-stop itself after a fixed window again."""
        return self._data.get("recording", {}).get("duration_hours")

    # Database settings
    @property
    def database_path(self) -> Path:
        path = self._data.get("database", {}).get("path", "drivethru.db")
        if not os.path.isabs(path):
            path = Path(__file__).parent.parent / path
        return Path(path)


# Global config instance
_config: Config | None = None


def get_config() -> Config:
    """Get the global config instance."""
    global _config
    if _config is None:
        _config = Config()
    return _config


def init_config(config_path: str | Path | None = None) -> Config:
    """Initialize the global config instance."""
    global _config
    _config = Config(config_path)
    return _config
