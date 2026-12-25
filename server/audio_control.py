"""
Audio control via PipeWire (wpctl/pw-dump).

Handles volume control, muting, and PTT (push-to-talk) mode.
"""

import json
import logging
import subprocess
from pathlib import Path
from typing import Optional

from .models import AudioMode

logger = logging.getLogger(__name__)


class AudioController:
    """Controls audio routing and volume via PipeWire."""

    def __init__(
        self,
        outdoor_mic_node: str,
        outdoor_speaker_node: str,
        headset_sink_node: str,
        headset_source_node: str,
        default_volumes: Optional[dict[str, float]] = None,
    ):
        self.outdoor_mic_node = outdoor_mic_node
        self.outdoor_speaker_node = outdoor_speaker_node
        self.headset_sink_node = headset_sink_node
        self.headset_source_node = headset_source_node

        # Current state
        self.volumes: dict[str, float] = default_volumes or {
            "outdoor_mic": 1.0,
            "outdoor_speaker": 0.8,
            "headset": 1.0,
        }
        self.muted: dict[str, bool] = {
            "outdoor_mic": False,
            "outdoor_speaker": False,
            "headset": False,
        }
        self.mode: AudioMode = AudioMode.FULL_DUPLEX
        self.ptt_active: bool = False

        # Node ID cache (node name -> ID)
        self._node_ids: dict[str, Optional[int]] = {}

    def _run_command(self, cmd: list[str], check: bool = True) -> subprocess.CompletedProcess:
        """Run a command and handle errors gracefully."""
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=5,
                check=check,
            )
            return result
        except subprocess.TimeoutExpired:
            logger.warning(f"Command timed out: {' '.join(cmd)}")
            raise
        except subprocess.CalledProcessError as e:
            logger.warning(f"Command failed: {' '.join(cmd)}: {e.stderr}")
            raise
        except FileNotFoundError:
            logger.error(f"Command not found: {cmd[0]}")
            raise

    def _get_node_id(self, node_name: str) -> Optional[int]:
        """Get PipeWire node ID by name using pw-dump."""
        if node_name in self._node_ids:
            return self._node_ids[node_name]

        try:
            result = self._run_command(["pw-dump"], check=True)
            nodes = json.loads(result.stdout)

            for node in nodes:
                if node.get("type") == "PipeWire:Interface:Node":
                    props = node.get("info", {}).get("props", {})
                    name = props.get("node.name", "")
                    if name == node_name:
                        node_id = node.get("id")
                        self._node_ids[node_name] = node_id
                        return node_id

            logger.warning(f"Node not found: {node_name}")
            self._node_ids[node_name] = None
            return None

        except Exception as e:
            logger.error(f"Failed to get node ID for {node_name}: {e}")
            return None

    def refresh_node_ids(self) -> None:
        """Clear node ID cache and refresh."""
        self._node_ids.clear()

    def _set_volume(self, node_name: str, volume: float) -> bool:
        """Set volume for a node (0.0 - 1.5)."""
        node_id = self._get_node_id(node_name)
        if node_id is None:
            return False

        try:
            # wpctl uses percentage, so 1.0 = 100%
            self._run_command(
                ["wpctl", "set-volume", str(node_id), f"{volume:.2f}"],
                check=True
            )
            return True
        except Exception as e:
            logger.error(f"Failed to set volume for {node_name}: {e}")
            return False

    def _set_mute(self, node_name: str, muted: bool) -> bool:
        """Set mute state for a node."""
        node_id = self._get_node_id(node_name)
        if node_id is None:
            return False

        try:
            state = "1" if muted else "0"
            self._run_command(
                ["wpctl", "set-mute", str(node_id), state],
                check=True
            )
            return True
        except Exception as e:
            logger.error(f"Failed to set mute for {node_name}: {e}")
            return False

    def set_outdoor_mic_volume(self, volume: float) -> bool:
        """Set outdoor microphone volume."""
        if self._set_volume(self.outdoor_mic_node, volume):
            self.volumes["outdoor_mic"] = volume
            return True
        return False

    def set_outdoor_speaker_volume(self, volume: float) -> bool:
        """Set outdoor speaker volume."""
        if self._set_volume(self.outdoor_speaker_node, volume):
            self.volumes["outdoor_speaker"] = volume
            return True
        return False

    def set_headset_volume(self, volume: float) -> bool:
        """Set headset volume (affects both sink and source)."""
        success = True
        if self.headset_sink_node:
            success = self._set_volume(self.headset_sink_node, volume) and success
        if self.headset_source_node:
            success = self._set_volume(self.headset_source_node, volume) and success
        if success:
            self.volumes["headset"] = volume
        return success

    def set_volume(self, device: str, volume: float) -> bool:
        """Set volume for a named device."""
        volume = max(0.0, min(1.5, volume))  # Clamp to valid range

        if device == "outdoor_mic":
            return self.set_outdoor_mic_volume(volume)
        elif device == "outdoor_speaker":
            return self.set_outdoor_speaker_volume(volume)
        elif device == "headset":
            return self.set_headset_volume(volume)
        else:
            logger.warning(f"Unknown device: {device}")
            return False

    def set_mute(self, device: str, muted: bool) -> bool:
        """Set mute state for a named device."""
        if device == "outdoor_mic":
            success = self._set_mute(self.outdoor_mic_node, muted)
        elif device == "outdoor_speaker":
            success = self._set_mute(self.outdoor_speaker_node, muted)
        elif device == "headset":
            success = True
            if self.headset_sink_node:
                success = self._set_mute(self.headset_sink_node, muted) and success
            if self.headset_source_node:
                success = self._set_mute(self.headset_source_node, muted) and success
        else:
            logger.warning(f"Unknown device: {device}")
            return False

        if success:
            self.muted[device] = muted
        return success

    def set_mode(self, mode: AudioMode) -> bool:
        """Set audio mode (full_duplex or ptt)."""
        self.mode = mode

        if mode == AudioMode.FULL_DUPLEX:
            # Unmute everything
            self._set_mute(self.outdoor_mic_node, False)
            self._set_mute(self.outdoor_speaker_node, False)
            self.ptt_active = False
        else:
            # PTT mode: mute outdoor mic by default (staff not talking)
            self._set_mute(self.outdoor_mic_node, True)
            self._set_mute(self.outdoor_speaker_node, False)
            self.ptt_active = False

        return True

    def set_ptt(self, active: bool) -> bool:
        """
        Set push-to-talk state (only relevant in PTT mode).

        When PTT is active:
          - Outdoor speaker is unmuted (staff voice goes out)
          - Outdoor mic is muted (prevent echo/feedback)

        When PTT is inactive:
          - Outdoor speaker is muted (staff not talking)
          - Outdoor mic is unmuted (hear customer)
        """
        if self.mode != AudioMode.PTT:
            return False

        self.ptt_active = active

        if active:
            # Talking: mute customer mic, unmute speaker
            self._set_mute(self.outdoor_mic_node, True)
            self._set_mute(self.outdoor_speaker_node, False)
        else:
            # Listening: unmute customer mic, mute speaker
            self._set_mute(self.outdoor_mic_node, False)
            self._set_mute(self.outdoor_speaker_node, True)

        return True

    def play_chime(self, chime_path: Path, headset_sink: Optional[str] = None) -> bool:
        """Play a chime sound to the headset."""
        if not chime_path.exists():
            logger.warning(f"Chime file not found: {chime_path}")
            return False

        sink = headset_sink or self.headset_sink_node
        if not sink:
            logger.warning("No headset sink configured for chime")
            return False

        try:
            # Use pw-play to play to specific sink
            subprocess.Popen(
                ["pw-play", "--target", sink, str(chime_path)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
        except Exception as e:
            logger.error(f"Failed to play chime: {e}")
            return False

    def apply_initial_settings(self) -> None:
        """Apply initial volume and mode settings."""
        for device, volume in self.volumes.items():
            self.set_volume(device, volume)
        self.set_mode(self.mode)


# Global audio controller instance
_audio: Optional[AudioController] = None


def get_audio_controller() -> AudioController:
    """Get the global audio controller instance."""
    global _audio
    if _audio is None:
        from .config import get_config
        config = get_config()
        _audio = AudioController(
            outdoor_mic_node=config.outdoor_mic_node,
            outdoor_speaker_node=config.outdoor_speaker_node,
            headset_sink_node=config.headset_sink_node,
            headset_source_node=config.headset_source_node,
            default_volumes=config.default_volumes,
        )
    return _audio


def init_audio_controller(
    outdoor_mic_node: str,
    outdoor_speaker_node: str,
    headset_sink_node: str,
    headset_source_node: str,
    default_volumes: Optional[dict[str, float]] = None,
) -> AudioController:
    """Initialize the global audio controller instance."""
    global _audio
    _audio = AudioController(
        outdoor_mic_node=outdoor_mic_node,
        outdoor_speaker_node=outdoor_speaker_node,
        headset_sink_node=headset_sink_node,
        headset_source_node=headset_source_node,
        default_volumes=default_volumes,
    )
    return _audio
