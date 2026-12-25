"""
Drive-Thru Intercom Server

FastAPI application providing REST API and dashboard for the intercom system.
"""

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import AsyncGenerator

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles

from .audio_control import AudioController, get_audio_controller, init_audio_controller
from .config import Config, get_config, init_config
from .database import Database, get_database, init_database
from .models import (
    AudioMode,
    LaneStatus,
    ModeUpdate,
    MuteUpdate,
    PTTUpdate,
    SensorStatus,
    Stats,
    SystemState,
    VolumeUpdate,
)
from .presence_filter import PresenceFilter
from .serial_listener import SerialListener, init_serial_listener

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

# Global state
presence_filter: PresenceFilter | None = None
serial_listener: SerialListener | None = None


def on_car_arrived() -> None:
    """Handle car arrival event."""
    logger.info("Car arrived at drive-thru")
    db = get_database()
    db.log_arrival()

    # Play chime to headset
    config = get_config()
    audio = get_audio_controller()
    audio.play_chime(config.chime_path)


def on_car_left(service_duration_sec: float) -> None:
    """Handle car departure event."""
    logger.info(f"Car left drive-thru after {service_duration_sec:.1f}s")
    db = get_database()
    db.log_departure(service_duration_sec)


def on_serial_event(event: str) -> None:
    """Handle serial events from ESP32."""
    global presence_filter
    if presence_filter:
        presence_filter.process_event(event)


def on_connection_change(connected: bool) -> None:
    """Handle serial connection state changes."""
    if connected:
        logger.info("Sensor connected")
    else:
        logger.warning("Sensor disconnected")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Application lifespan handler."""
    global presence_filter, serial_listener

    logger.info("Starting drive-thru intercom server...")

    # Initialize config
    config = init_config()

    # Initialize database
    init_database(config.database_path)
    logger.info(f"Database initialized at {config.database_path}")

    # Initialize audio controller
    audio = init_audio_controller(
        outdoor_mic_node=config.outdoor_mic_node,
        outdoor_speaker_node=config.outdoor_speaker_node,
        headset_sink_node=config.headset_sink_node,
        headset_source_node=config.headset_source_node,
        default_volumes=config.default_volumes,
    )
    if config.default_audio_mode == "ptt":
        audio.mode = AudioMode.PTT
    audio.apply_initial_settings()
    logger.info("Audio controller initialized")

    # Initialize presence filter
    presence_filter = PresenceFilter(
        threshold_cm=config.detect_threshold_cm,
        on_car_arrived=on_car_arrived,
        on_car_left=on_car_left,
    )

    # Initialize and start serial listener
    serial_listener = init_serial_listener(
        port=config.serial_port,
        baudrate=config.serial_baudrate,
        heartbeat_timeout_sec=config.heartbeat_timeout_sec,
        on_event=on_serial_event,
        on_connection_change=on_connection_change,
    )
    serial_listener.start()
    logger.info(f"Serial listener started on {config.serial_port}")

    logger.info(f"Server ready at http://{config.server_host}:{config.server_port}")

    yield

    # Shutdown
    logger.info("Shutting down...")
    if serial_listener:
        serial_listener.stop()


app = FastAPI(
    title="Drive-Thru Intercom",
    description="Control and monitoring for drive-thru intercom system",
    version="1.0.0",
    lifespan=lifespan,
)


# Serve static files (order matters - more specific paths first)
static_dir = Path(__file__).parent / "static"
assets_dir = Path(__file__).parent / "assets"
if assets_dir.exists():
    app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")
if static_dir.exists():
    app.mount("/static", StaticFiles(directory=static_dir), name="static")


@app.get("/", response_class=HTMLResponse)
async def get_dashboard():
    """Serve the dashboard HTML."""
    index_path = static_dir / "index.html"
    if index_path.exists():
        return FileResponse(index_path)
    return HTMLResponse("<h1>Dashboard not found</h1>", status_code=404)


@app.get("/api/state", response_model=SystemState)
async def get_state():
    """Get current system state."""
    global presence_filter, serial_listener

    audio = get_audio_controller()

    # Determine sensor status
    sensor_status = SensorStatus.UNKNOWN
    last_heartbeat = None
    last_distance = 0

    if serial_listener:
        if serial_listener.is_sensor_online:
            sensor_status = SensorStatus.ONLINE
        elif serial_listener.connected:
            sensor_status = SensorStatus.OFFLINE
        last_heartbeat = serial_listener.last_heartbeat
        last_distance = serial_listener.last_distance

    # Determine lane status
    lane_status = LaneStatus.EMPTY
    car_arrived_at = None

    if presence_filter:
        if presence_filter.is_car_present:
            lane_status = LaneStatus.CAR_PRESENT
            car_arrived_at = presence_filter.car_arrived_at
        last_distance = presence_filter.last_distance_cm or last_distance

    return SystemState(
        lane_status=lane_status,
        car_arrived_at=car_arrived_at,
        sensor_status=sensor_status,
        last_distance_cm=last_distance,
        last_heartbeat=last_heartbeat,
        audio_mode=audio.mode,
        ptt_active=audio.ptt_active,
        volumes=audio.volumes.copy(),
        muted=audio.muted.copy(),
    )


@app.get("/api/stats", response_model=Stats)
async def get_stats():
    """Get today's statistics."""
    db = get_database()
    return db.get_stats()


@app.post("/api/volume")
async def set_volume(update: VolumeUpdate):
    """Set volume for a device."""
    audio = get_audio_controller()
    if update.device not in ("outdoor_mic", "outdoor_speaker", "headset"):
        raise HTTPException(status_code=400, detail=f"Unknown device: {update.device}")

    success = audio.set_volume(update.device, update.volume)
    if not success:
        raise HTTPException(status_code=500, detail="Failed to set volume")

    return {"status": "ok", "device": update.device, "volume": update.volume}


@app.post("/api/mute")
async def set_mute(update: MuteUpdate):
    """Set mute state for a device."""
    audio = get_audio_controller()
    if update.device not in ("outdoor_mic", "outdoor_speaker", "headset"):
        raise HTTPException(status_code=400, detail=f"Unknown device: {update.device}")

    success = audio.set_mute(update.device, update.muted)
    if not success:
        raise HTTPException(status_code=500, detail="Failed to set mute state")

    return {"status": "ok", "device": update.device, "muted": update.muted}


@app.post("/api/mode")
async def set_mode(update: ModeUpdate):
    """Set audio mode (full_duplex or ptt)."""
    audio = get_audio_controller()
    success = audio.set_mode(update.mode)
    if not success:
        raise HTTPException(status_code=500, detail="Failed to set mode")

    return {"status": "ok", "mode": update.mode}


@app.post("/api/ptt")
async def set_ptt(update: PTTUpdate):
    """Set push-to-talk state (only in PTT mode)."""
    audio = get_audio_controller()
    if audio.mode != AudioMode.PTT:
        raise HTTPException(status_code=400, detail="PTT only available in PTT mode")

    success = audio.set_ptt(update.active)
    if not success:
        raise HTTPException(status_code=500, detail="Failed to set PTT state")

    return {"status": "ok", "active": update.active}


@app.post("/api/refresh-audio")
async def refresh_audio():
    """Refresh audio node IDs (call after PipeWire restart)."""
    audio = get_audio_controller()
    audio.refresh_node_ids()
    audio.apply_initial_settings()
    return {"status": "ok"}


@app.get("/api/settings")
async def get_settings():
    """Get current device settings."""
    config = get_config()
    audio = get_audio_controller()
    return {
        "serial_port": config.serial_port,
        "detect_threshold_cm": config.detect_threshold_cm,
        "devices": {
            "outdoor_mic": audio.outdoor_mic_node,
            "outdoor_speaker": audio.outdoor_speaker_node,
            "headset_sink": audio.headset_sink_node,
            "headset_source": audio.headset_source_node,
        }
    }


@app.post("/api/simulate/car-arrived")
async def simulate_car_arrived():
    """Simulate a car arrival (for testing)."""
    global presence_filter
    if presence_filter:
        presence_filter.process_event("CAR_ARRIVED")
    return {"status": "ok", "event": "CAR_ARRIVED"}


@app.post("/api/simulate/car-left")
async def simulate_car_left():
    """Simulate a car departure (for testing)."""
    global presence_filter
    if presence_filter:
        presence_filter.process_event("CAR_LEFT")
    return {"status": "ok", "event": "CAR_LEFT"}


# Audio processing settings (in-memory, adjustable via API)
audio_filter_settings = {
    "high_pass": {"enabled": True, "cutoff": 150},
    "noise_gate": {"enabled": True, "threshold": 0.015, "reduction": 0.2},
    "presence_boost": {"enabled": True, "low_freq": 2000, "high_freq": 4000, "gain": 0.3},
    "compressor": {"enabled": True, "threshold": 0.25, "ratio": 0.4},
    "normalize": {"enabled": True, "target": 0.85},
}


@app.get("/api/filter-settings")
async def get_filter_settings():
    """Get current audio filter settings."""
    return audio_filter_settings


@app.post("/api/filter-settings")
async def update_filter_settings(settings: dict):
    """Update audio filter settings."""
    global audio_filter_settings
    for key, value in settings.items():
        if key in audio_filter_settings:
            audio_filter_settings[key].update(value)
    return {"status": "ok", "settings": audio_filter_settings}


@app.post("/api/process-audio")
async def process_audio_with_settings():
    """Reprocess the recording with current filter settings."""
    import subprocess

    # Run the processing script with current settings
    settings_json = str(audio_filter_settings).replace("'", '"')
    result = subprocess.run(
        ["python3", "scripts/process_recording.py", "--settings", settings_json],
        capture_output=True,
        text=True,
        cwd="/mnt/f/drivesystem"
    )

    if result.returncode == 0:
        return {"status": "ok", "output": result.stdout}
    else:
        return {"status": "error", "error": result.stderr}


@app.get("/api/pipewire-nodes")
async def get_pipewire_nodes():
    """Get available PipeWire nodes."""
    import json
    import subprocess
    try:
        result = subprocess.run(
            ["pw-dump"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        nodes = json.loads(result.stdout)
        audio_nodes = []
        for node in nodes:
            if node.get("type") == "PipeWire:Interface:Node":
                props = node.get("info", {}).get("props", {})
                name = props.get("node.name", "")
                desc = props.get("node.description", "")
                media_class = props.get("media.class", "")
                if name and media_class in ("Audio/Sink", "Audio/Source", "Stream/Output/Audio", "Stream/Input/Audio"):
                    audio_nodes.append({
                        "id": node.get("id"),
                        "name": name,
                        "description": desc,
                        "class": media_class,
                    })
        return {"nodes": audio_nodes}
    except Exception as e:
        return {"nodes": [], "error": str(e)}


def main():
    """Run the server."""
    import uvicorn

    config = get_config()
    uvicorn.run(
        "server.main:app",
        host=config.server_host,
        port=config.server_port,
        reload=False,
    )


if __name__ == "__main__":
    main()
