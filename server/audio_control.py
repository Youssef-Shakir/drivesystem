"""
Audio control via PipeWire (wpctl/pw-dump).

Handles volume control, muting, and PTT (push-to-talk) mode.
"""

import json
import logging
import subprocess
import threading
import time
from pathlib import Path
from typing import Optional

from .models import AudioMode

logger = logging.getLogger(__name__)

# The loopback stream module-loopback creates for outdoor-mic -> headset
# audio (see pipewire/99-drivethru-aec.conf). Gating this specific node lets
# voice detection duck wind/engine noise to the headset independently of the
# user's manual outdoor-mic mute button.
MIC_TO_HEADSET_NODE = "dt_loopback_mic_playback"

# The DeepFilterNet filter-chain's capture-side node (see
# pipewire/97-drivethru-deepfilter.conf) - this is the one that carries the
# LADSPA control ports as live-settable Props, not the "dt_denoised_source"
# output side. Its LADSPA node was named "deepfilter" in that config, which
# is why PipeWire prefixes every control port name with "deepfilter:".
DENOISE_NODE_NAME = "dt_deepfilter_capture"
DENOISE_ATTEN_PORT = "deepfilter:Attenuation Limit (dB)"
DENOISE_BETA_PORT = "deepfilter:Post Filter Beta"


class AudioController:
    """Controls audio routing and volume via PipeWire."""

    def __init__(
        self,
        outdoor_mic_node: str,
        outdoor_speaker_node: str,
        headset_sink_node: str,
        headset_source_node: str,
        indoor_speaker_node: str = "",
        backup_headset_sink_node: str = "",
        backup_headset_source_node: str = "",
        default_volumes: Optional[dict[str, float]] = None,
    ):
        self.outdoor_mic_node = outdoor_mic_node
        self.outdoor_speaker_node = outdoor_speaker_node
        self.headset_sink_node = headset_sink_node
        self.headset_source_node = headset_source_node
        # The indoor notification speaker (a small USB audio dongle feeding
        # a standalone speaker) - separate from the staff headset, so a
        # car-arrival notification reaches staff even without the headset
        # on, and isn't competing with the customer-call audio the headset
        # carries. See main.py's on_car_arrived/on_car_left.
        self.indoor_speaker_node = indoor_speaker_node
        # The BACKUP staff headset (Bluetooth M890BT) - runs in parallel
        # with the primary headset_sink/source_node above; see
        # pipewire/99-drivethru-aec.conf's Loopback 3/4 and main.py.
        self.backup_headset_sink_node = backup_headset_sink_node
        self.backup_headset_source_node = backup_headset_source_node

        # Current state
        self.volumes: dict[str, float] = default_volumes or {
            "outdoor_mic": 1.0,
            "outdoor_speaker": 0.8,
            "headset": 1.0,
            "indoor_mic": 1.0,
            "indoor_speaker": 1.0,
            "backup_headset": 1.0,
            "backup_indoor_mic": 1.0,
        }
        self.volumes.setdefault("indoor_mic", 1.0)
        self.volumes.setdefault("indoor_speaker", 1.0)
        self.volumes.setdefault("backup_headset", 1.0)
        self.volumes.setdefault("backup_indoor_mic", 1.0)
        self.muted: dict[str, bool] = {
            "outdoor_mic": False,
            "outdoor_speaker": False,
            "headset": False,
            "indoor_mic": False,
            "indoor_speaker": False,
            "backup_headset": False,
            "backup_indoor_mic": False,
        }
        self.mode: AudioMode = AudioMode.FULL_DUPLEX
        self.ptt_active: bool = False

        # Voice-gated mic->headset: when enabled, mute the mic->headset
        # loopback unless voice_detector says someone is actually talking.
        self.voice_gate_enabled: bool = False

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

    def _cached_id_still_valid(self, node_name: str, node_id: int) -> bool:
        """
        Confirm a cached node ID still actually refers to node_name.

        PipeWire reassigns IDs from scratch on every PipeWire/WirePlumber
        restart, so a cached ID from before a restart can silently end up
        pointing at a completely different live node afterwards (e.g. the
        outdoor speaker instead of the outdoor mic) - and a volume/mute call
        would then silently hit the wrong device with no error at all. This
        is a cheap single-object check (not a full pw-dump) done before
        trusting a cached ID.
        """
        try:
            result = self._run_command(["pw-cli", "info", str(node_id)], check=True)
            return f'node.name = "{node_name}"' in result.stdout
        except Exception:
            return False

    def _get_node_id(self, node_name: str, retries: int = 3) -> Optional[int]:
        """Get PipeWire node ID by name using pw-dump."""
        if node_name in self._node_ids:
            cached_id = self._node_ids[node_name]
            if cached_id is None or self._cached_id_still_valid(node_name, cached_id):
                return cached_id
            logger.warning(
                f"Cached node ID {cached_id} for {node_name} no longer matches "
                f"(PipeWire/WirePlumber likely restarted) - re-resolving by name"
            )
            del self._node_ids[node_name]

        for attempt in range(retries):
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

            except json.JSONDecodeError as e:
                # pw-dump can return a truncated snapshot if the graph is
                # still settling right after PipeWire/WirePlumber start -
                # retry briefly rather than failing the whole lookup.
                if attempt + 1 < retries:
                    logger.warning(f"pw-dump returned malformed JSON (attempt {attempt + 1}/{retries}): {e}")
                    time.sleep(0.5)
                    continue
                logger.error(f"Failed to get node ID for {node_name}: {e}")
                return None
            except Exception as e:
                logger.error(f"Failed to get node ID for {node_name}: {e}")
                return None

        return None

    def node_exists(self, node_name: str, retries: int = 3) -> bool:
        """
        Whether a PipeWire node with this exact name currently exists - a
        fresh pw-dump check every call, deliberately bypassing
        _get_node_id's cache: that cache stores a "not found" result as a
        permanent None and never re-checks it (it's keyed on a *found*
        id's own staleness, not on absence), which is correct for the
        volume/mute use case but wrong here - this is used to poll
        whether a hot-pluggable device (the primary USB headset) has
        reappeared, which needs an always-fresh answer.

        Retries on a JSON parse failure rather than reporting "not found"
        on the first bad read - pw-dump can return a truncated/doubled
        snapshot under load (confirmed live: this exact method reported
        the primary headset missing - and monitor_primary_headset muted
        the outdoor speaker on the strength of that - during a real car
        arrival, purely because of one bad pw-dump read, while the node
        was actually present the whole time). _get_node_id already
        retries for the same reason; this didn't, and that gap is
        exactly what let a transient parse hiccup turn into muting live
        customer-facing audio.
        """
        if not node_name:
            return False
        for attempt in range(retries):
            try:
                result = self._run_command(["pw-dump"], check=True)
                nodes = json.loads(result.stdout)
                return any(
                    n.get("type") == "PipeWire:Interface:Node"
                    and n.get("info", {}).get("props", {}).get("node.name") == node_name
                    for n in nodes
                )
            except json.JSONDecodeError as e:
                if attempt + 1 < retries:
                    logger.warning(f"pw-dump returned malformed JSON checking {node_name} (attempt {attempt + 1}/{retries}): {e}")
                    time.sleep(0.5)
                    continue
                logger.error(f"Failed to check if node {node_name} exists: {e}")
                return False
            except Exception as e:
                logger.warning(f"Failed to check if node {node_name} exists: {e}")
                return False
        return False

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
        """
        Set headset volume - the staff's EARS only (headset_sink_node, i.e.
        what plays into the headset). This is deliberately independent of
        the staff's mic (see set_indoor_mic_volume) - they used to be
        bundled together under one "headset" control, which meant turning
        down how loud the customer sounded in the headset also silently
        turned down how loud the staff's own voice went out to the
        customer. Split so each control only touches the one device it's
        labeled for.
        """
        if self._set_volume(self.headset_sink_node, volume):
            self.volumes["headset"] = volume
            return True
        return False

    def set_indoor_mic_volume(self, volume: float) -> bool:
        """Set indoor mic volume - the staff headset's MIC only (headset_source_node)."""
        if self._set_volume(self.headset_source_node, volume):
            self.volumes["indoor_mic"] = volume
            return True
        return False

    def set_indoor_speaker_volume(self, volume: float) -> bool:
        """Set the indoor notification speaker's volume (separate hardware
        from the headset - see indoor_speaker_node)."""
        if self._set_volume(self.indoor_speaker_node, volume):
            self.volumes["indoor_speaker"] = volume
            return True
        return False

    def set_backup_headset_volume(self, volume: float) -> bool:
        """Set the BACKUP headset's ears volume - independent of the
        primary headset's own volume."""
        if self._set_volume(self.backup_headset_sink_node, volume):
            self.volumes["backup_headset"] = volume
            return True
        return False

    def set_backup_indoor_mic_volume(self, volume: float) -> bool:
        """Set the BACKUP headset's mic volume."""
        if self._set_volume(self.backup_headset_source_node, volume):
            self.volumes["backup_indoor_mic"] = volume
            return True
        return False

    def set_volume(self, device: str, volume: float) -> bool:
        """Set volume for a named device."""
        volume = max(0.0, min(1.5, volume))  # Clamp to valid range

        if device == "outdoor_mic":
            return self.set_outdoor_mic_volume(volume)
        elif device == "outdoor_speaker":
            return self.set_outdoor_speaker_volume(volume)
        elif device == "headset":
            return self.set_headset_volume(volume)
        elif device == "indoor_mic":
            return self.set_indoor_mic_volume(volume)
        elif device == "indoor_speaker":
            return self.set_indoor_speaker_volume(volume)
        elif device == "backup_headset":
            return self.set_backup_headset_volume(volume)
        elif device == "backup_indoor_mic":
            return self.set_backup_indoor_mic_volume(volume)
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
            # Sink only (staff's ears) - see set_headset_volume's docstring
            # for why this no longer also touches the mic side.
            success = self._set_mute(self.headset_sink_node, muted)
        elif device == "indoor_mic":
            success = self._set_mute(self.headset_source_node, muted)
        elif device == "indoor_speaker":
            success = self._set_mute(self.indoor_speaker_node, muted)
        elif device == "backup_headset":
            success = self._set_mute(self.backup_headset_sink_node, muted)
        elif device == "backup_indoor_mic":
            success = self._set_mute(self.backup_headset_source_node, muted)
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

    def _play_sound_fire_and_forget(self, sink: str, sound_path: Path, timeout: float = 10.0) -> bool:
        """
        Play a sound file to a sink without blocking the caller. Unlike a
        bare Popen() (which leaks a zombie process once pw-play exits, and
        can leave a permanently stuck process if pw-play ever hangs - e.g.
        PipeWire restarting mid-playback), this reaps the child in a
        background thread and kills it if it runs past `timeout`.
        """
        try:
            proc = subprocess.Popen(
                ["pw-play", "--target", sink, str(sound_path)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception as e:
            logger.error(f"Failed to start pw-play for {sink}: {e}")
            return False

        def _reap():
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                logger.warning(f"pw-play to {sink} exceeded {timeout}s, killing it")
                proc.kill()
                proc.wait()

        threading.Thread(target=_reap, daemon=True).start()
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

        return self._play_sound_fire_and_forget(sink, chime_path)

    def play_notification(self, sound_path: Path) -> bool:
        """
        Play a car-arrival notification on the indoor notification speaker
        (separate hardware from the headset - see indoor_speaker_node).
        Called repeatedly while a car is present; see main.py's
        on_car_arrived/on_car_left.
        """
        if not sound_path.exists():
            logger.warning(f"Notification sound not found: {sound_path}")
            return False

        if not self.indoor_speaker_node:
            logger.warning("No indoor_speaker configured for arrival notification")
            return False

        return self._play_sound_fire_and_forget(self.indoor_speaker_node, sound_path)

    def play_test_sound(self, device: str, sound_path: Path) -> bool:
        """Play a test sound to a specific output device."""
        if not sound_path.exists():
            logger.warning(f"Test sound file not found: {sound_path}")
            return False

        if device == "outdoor_speaker":
            sink = self.outdoor_speaker_node
        elif device == "headset":
            sink = self.headset_sink_node
        elif device == "indoor_speaker":
            sink = self.indoor_speaker_node
        elif device == "backup_headset":
            sink = self.backup_headset_sink_node
        else:
            logger.warning(f"Unknown output device: {device}")
            return False

        if not sink:
            logger.warning(f"No sink configured for {device}")
            return False

        return self._play_sound_fire_and_forget(sink, sound_path)

    def _set_denoise_prop(self, prop_name: str, value: float) -> bool:
        """
        Live-tune one DeepFilterNet LADSPA control port without a PipeWire
        restart (every port the filter-chain exposes shows up as a Props
        param on DENOISE_NODE_NAME the same way DENOISE_ATTEN_PORT does).
        No-op (returns False) if the filter isn't loaded, e.g. running
        against an older PipeWire config that predates 97-drivethru-deepfilter.conf.
        """
        node_id = self._get_node_id(DENOISE_NODE_NAME)
        if node_id is None:
            logger.warning(f"Denoise node {DENOISE_NODE_NAME} not found - is 97-drivethru-deepfilter.conf loaded?")
            return False

        try:
            self._run_command(
                ["pw-cli", "set-param", str(node_id), "Props",
                 f'{{ params = [ "{prop_name}" {value:.4f} ] }}'],
                check=True,
            )
            return True
        except Exception as e:
            logger.error(f"Failed to set {prop_name}: {e}")
            return False

    def _get_denoise_prop(self, prop_name: str) -> Optional[float]:
        """Read one DeepFilterNet LADSPA control port's current live value, if loaded."""
        node_id = self._get_node_id(DENOISE_NODE_NAME)
        if node_id is None:
            return None
        try:
            result = self._run_command(["pw-cli", "enum-params", str(node_id), "Props"], check=True)
            # Output has two "Props" objects; the second carries the LADSPA
            # controls as alternating String/Float lines in a "params" Struct.
            lines = result.stdout.splitlines()
            for i, line in enumerate(lines):
                if prop_name in line:
                    value_line = lines[i + 1].strip()
                    if value_line.startswith("Float"):
                        return float(value_line.split()[1])
        except Exception as e:
            logger.warning(f"Failed to read {prop_name}: {e}")
        return None

    def set_denoise_attenuation(self, atten_db: float) -> bool:
        """
        0 = fully bypassed (no suppression), 100 = full/unlimited
        suppression (this cut speech mid-word in testing - avoid).
        """
        return self._set_denoise_prop(DENOISE_ATTEN_PORT, max(0.0, min(100.0, atten_db)))

    def get_denoise_attenuation(self) -> Optional[float]:
        """Read the DeepFilterNet node's current live Attenuation Limit (dB), if loaded."""
        return self._get_denoise_prop(DENOISE_ATTEN_PORT)

    def set_denoise_post_filter_beta(self, beta: float) -> bool:
        """
        0 = post-filter disabled (the shipped default - see
        97-drivethru-deepfilter.conf for why), up to 0.05 = plugin's max.
        This was the other contributor to voice-clipping in earlier
        testing alongside a too-high attenuation limit - raise cautiously.
        """
        return self._set_denoise_prop(DENOISE_BETA_PORT, max(0.0, min(0.05, beta)))

    def get_denoise_post_filter_beta(self) -> Optional[float]:
        """Read the DeepFilterNet node's current live Post Filter Beta, if loaded."""
        return self._get_denoise_prop(DENOISE_BETA_PORT)

    def set_voice_gate_enabled(self, enabled: bool) -> None:
        """Enable/disable voice-gating. Disabling always leaves the mic->headset path open."""
        self.voice_gate_enabled = enabled
        if not enabled:
            self._set_mute(MIC_TO_HEADSET_NODE, False)

    def apply_voice_gate(self, voice_detected: bool) -> bool:
        """Mute/unmute the mic->headset loopback based on voice detection (no-op if disabled)."""
        if not self.voice_gate_enabled:
            return True
        return self._set_mute(MIC_TO_HEADSET_NODE, not voice_detected)

    def apply_initial_settings(self) -> None:
        """Apply initial volume and mode settings."""
        for device, volume in self.volumes.items():
            self.set_volume(device, volume)
        self.set_mode(self.mode)
        self.fix_h510_pro_mixer_controls()

    def fix_h510_pro_mixer_controls(self) -> None:
        """
        The H510-PRO USB wireless headset dongle (primary headset) exposes
        FOUR separate ALSA mixer controls instead of one each for
        playback/capture - 'PCM',0 and 'PCM',1 for output, 'Mic',0 and
        'Mic',1 for input. PipeWire's own volume control (what
        set_headset_volume/the dashboard slider actually touch) only
        reaches ONE of each pair; the other sits at whatever the
        hardware's own power-on default is - 0% on this unit - and
        nothing in the normal PipeWire volume path ever touches it. The
        result: pw-play reports success, the dashboard shows full
        volume, and literally no audio reaches the earpiece (or no audio
        is captured from the mic) because the SECOND control is silently
        gating it shut. Confirmed live by working through `amixer -c
        <card>` directly - found 'PCM',1 and 'Mic',0 sitting at 0% while
        everything PipeWire-visible reported 100%.

        This is pure ALSA hardware state, not something `wpctl`/PipeWire
        volume ever restores - it resets to the device's own power-on
        default on every reboot and likely every USB replug, so it has
        to be re-applied every time this service starts, not just fixed
        once by hand. Addressed by stable ALSA card *name* ("headset",
        from this device's own USB product string), not a numeric index
        - indices are assigned by enumeration order and aren't guaranteed
        stable across reboots when multiple USB audio devices are
        present (and this box has several).

        Best-effort and silent if the card isn't present (e.g. this
        headset unplugged, or a different one in use) - never raises,
        since a missing secondary mixer control on a different headset
        model is not an error.
        """
        for control in ("PCM,1", "Mic,0"):
            try:
                subprocess.run(
                    ["amixer", "-D", "hw:CARD=headset", "sset", control, "100%"],
                    capture_output=True, text=True, timeout=5,
                )
            except Exception as e:
                logger.debug(f"H510-PRO mixer fixup for {control} skipped: {e}")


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
            indoor_speaker_node=config.indoor_speaker_node,
            backup_headset_sink_node=config.backup_headset_sink_node,
            backup_headset_source_node=config.backup_headset_source_node,
            default_volumes=config.default_volumes,
        )
    return _audio


def init_audio_controller(
    outdoor_mic_node: str,
    outdoor_speaker_node: str,
    headset_sink_node: str,
    headset_source_node: str,
    indoor_speaker_node: str = "",
    backup_headset_sink_node: str = "",
    backup_headset_source_node: str = "",
    default_volumes: Optional[dict[str, float]] = None,
) -> AudioController:
    """Initialize the global audio controller instance."""
    global _audio
    _audio = AudioController(
        outdoor_mic_node=outdoor_mic_node,
        outdoor_speaker_node=outdoor_speaker_node,
        headset_sink_node=headset_sink_node,
        headset_source_node=headset_source_node,
        indoor_speaker_node=indoor_speaker_node,
        backup_headset_sink_node=backup_headset_sink_node,
        backup_headset_source_node=backup_headset_source_node,
        default_volumes=default_volumes,
    )
    return _audio
