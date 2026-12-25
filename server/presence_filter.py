"""
Presence filter state machine for car detection.

Processes raw sensor events from the ESP32 and provides filtered
car arrival/departure events with hysteresis.
"""

from datetime import datetime
from enum import Enum
from typing import Callable, Optional


class PresenceState(Enum):
    """State machine states."""
    IDLE = "idle"               # No car, waiting for detection
    DETECTING = "detecting"     # Object detected, waiting for confirmation
    CAR_PRESENT = "car_present" # Car confirmed present
    DEPARTING = "departing"     # Object gone, waiting for departure confirmation


class PresenceFilter:
    """
    State machine that filters raw distance readings to detect car presence.

    The ESP32 already does most of the filtering and sends CAR_ARRIVED/CAR_LEFT
    events. This class tracks the state and provides callbacks for state changes.

    It also handles the case where we only receive heartbeat messages and need
    to maintain state based on distance readings.
    """

    def __init__(
        self,
        threshold_cm: int = 150,
        on_car_arrived: Optional[Callable[[], None]] = None,
        on_car_left: Optional[Callable[[float], None]] = None,
    ):
        """
        Initialize the presence filter.

        Args:
            threshold_cm: Distance threshold for car detection
            on_car_arrived: Callback when a car arrives
            on_car_left: Callback when a car leaves, receives service duration in seconds
        """
        self.threshold_cm = threshold_cm
        self.on_car_arrived = on_car_arrived
        self.on_car_left = on_car_left

        self._state = PresenceState.IDLE
        self._car_arrived_at: Optional[datetime] = None
        self._last_distance_cm: int = 0

    @property
    def state(self) -> PresenceState:
        """Current state."""
        return self._state

    @property
    def car_arrived_at(self) -> Optional[datetime]:
        """Timestamp when current car arrived."""
        return self._car_arrived_at

    @property
    def last_distance_cm(self) -> int:
        """Last known distance reading."""
        return self._last_distance_cm

    @property
    def is_car_present(self) -> bool:
        """Whether a car is currently present."""
        return self._state == PresenceState.CAR_PRESENT

    def process_event(self, event: str) -> None:
        """
        Process a serial event from the ESP32.

        Args:
            event: Raw event string (CAR_ARRIVED, CAR_LEFT, or HB <distance>)
        """
        event = event.strip()

        if event == "CAR_ARRIVED":
            self._handle_car_arrived()
        elif event == "CAR_LEFT":
            self._handle_car_left()
        elif event.startswith("HB "):
            try:
                distance = int(event[3:])
                self._last_distance_cm = distance
            except ValueError:
                pass  # Ignore malformed heartbeat
        elif event == "SENSOR_READY":
            # Sensor just started, reset state
            self._state = PresenceState.IDLE
            self._car_arrived_at = None

    def _handle_car_arrived(self) -> None:
        """Handle CAR_ARRIVED event."""
        if self._state != PresenceState.CAR_PRESENT:
            self._state = PresenceState.CAR_PRESENT
            self._car_arrived_at = datetime.now()
            if self.on_car_arrived:
                try:
                    self.on_car_arrived()
                except Exception:
                    pass  # Don't let callback errors affect state machine

    def _handle_car_left(self) -> None:
        """Handle CAR_LEFT event."""
        if self._state == PresenceState.CAR_PRESENT:
            service_duration = 0.0
            if self._car_arrived_at:
                service_duration = (datetime.now() - self._car_arrived_at).total_seconds()

            self._state = PresenceState.IDLE
            self._car_arrived_at = None

            if self.on_car_left:
                try:
                    self.on_car_left(service_duration)
                except Exception:
                    pass  # Don't let callback errors affect state machine

    def reset(self) -> None:
        """Reset state machine to initial state."""
        self._state = PresenceState.IDLE
        self._car_arrived_at = None
        self._last_distance_cm = 0

    def get_waiting_time_sec(self) -> float:
        """Get how long the current car has been waiting."""
        if self._car_arrived_at and self._state == PresenceState.CAR_PRESENT:
            return (datetime.now() - self._car_arrived_at).total_seconds()
        return 0.0
