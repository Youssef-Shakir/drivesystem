"""Configuration loader for the drive-thru intercom system."""

import os
from pathlib import Path
from typing import Any

import yaml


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
        if self._config_path.exists():
            with open(self._config_path, "r") as f:
                self._data = yaml.safe_load(f) or {}
        else:
            self._data = {}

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
    def detect_threshold_cm(self) -> int:
        return self._data.get("sensor", {}).get("detect_threshold_cm", 150)

    @property
    def arrival_hold_sec(self) -> float:
        return self._data.get("sensor", {}).get("arrival_hold_sec", 2.0)

    @property
    def departure_hold_sec(self) -> float:
        return self._data.get("sensor", {}).get("departure_hold_sec", 3.0)

    # Audio settings
    @property
    def outdoor_mic_node(self) -> str:
        return self._data.get("audio", {}).get("outdoor_mic", "dt_aec_source")

    @property
    def outdoor_speaker_node(self) -> str:
        return self._data.get("audio", {}).get("outdoor_speaker", "dt_aec_sink")

    @property
    def headset_sink_node(self) -> str:
        return self._data.get("audio", {}).get("headset_sink", "")

    @property
    def headset_source_node(self) -> str:
        return self._data.get("audio", {}).get("headset_source", "")

    @property
    def default_volumes(self) -> dict[str, float]:
        return self._data.get("audio", {}).get("default_volumes", {
            "outdoor_mic": 1.0,
            "outdoor_speaker": 0.8,
            "headset": 1.0,
        })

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

    # Server settings
    @property
    def server_host(self) -> str:
        return self._data.get("server", {}).get("host", "0.0.0.0")

    @property
    def server_port(self) -> int:
        return self._data.get("server", {}).get("port", 8080)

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
