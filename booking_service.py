"""Conflict-safe appointment booking and cancellation service (in-memory, UTC).

This module implements the core scheduling slice:
- Thread-safe booking with half-open [start_time, end_time) overlap prevention
- Idempotent-style cancellation with explicit status reporting
- Strict UTC timestamp and identifier validation without state mutation on failure
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from enum import Enum
import threading
import uuid
from typing import Dict, List, Optional, Union

TimestampInput = Union[datetime, str]


class BookingError(Exception):
    """Base exception for appointment booking service errors."""


class ValidationError(BookingError):
    """Raised when input identifiers, timestamps, or durations are invalid."""


class ConflictError(BookingError):
    """Raised when a requested interval overlaps an active appointment for the same provider."""

    def __init__(self, message: str, conflicting_appointment_id: str) -> None:
        super().__init__(message)
        self.conflicting_appointment_id = conflicting_appointment_id


class AppointmentStatus(str, Enum):
    """Lifecycle status of an appointment."""

    ACTIVE = "ACTIVE"
    CANCELLED = "CANCELLED"


class CancelStatus(str, Enum):
    """Outcome of a cancellation attempt."""

    CANCELLED = "CANCELLED"
    ALREADY_CANCELLED = "ALREADY_CANCELLED"
    NOT_FOUND = "NOT_FOUND"


@dataclass(frozen=True)
class Appointment:
    """Immutable appointment record stored in UTC."""

    appointment_id: str
    provider_id: str
    start_time: datetime
    end_time: datetime
    status: AppointmentStatus = AppointmentStatus.ACTIVE
    created_at: datetime = datetime.fromtimestamp(0, tz=timezone.utc)
    cancelled_at: Optional[datetime] = None

    @property
    def duration(self) -> timedelta:
        return self.end_time - self.start_time


@dataclass(frozen=True)
class CancelResult:
    """Explicit result returned by AppointmentBookingService.cancel."""

    appointment_id: str
    status: CancelStatus
    appointment: Optional[Appointment] = None
    message: str = ""


def _validate_identifier(value: object, field_name: str) -> str:
    """Validate that an identifier is a non-empty, non-whitespace string."""
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{field_name} must be a non-empty string.")
    return value.strip()


def parse_utc_timestamp(value: TimestampInput, field_name: str) -> datetime:
    """Parse and validate a strict UTC timestamp.

    Accepts:
    - A timezone-aware `datetime` whose UTC offset is 0 (e.g., `timezone.utc`).
    - An ISO-8601 string with explicit UTC designator (`Z` or `+00:00` / `-00:00`).

    Rejects:
    - Naive datetimes or timestamps without timezone offsets.
    - Non-UTC timezone offsets (to enforce the UTC-only contract explicitly).
    - Malformed strings or unsupported types.
    """
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise ValidationError(f"{field_name} must be a valid UTC ISO-8601 timestamp.")
        # Support trailing 'Z' across Python 3.9+ (Python 3.11+ supports it natively)
        normalized = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
        try:
            dt = datetime.fromisoformat(normalized)
        except ValueError as exc:
            raise ValidationError(
                f"{field_name} is not a valid ISO-8601 timestamp: {value!r}"
            ) from exc
    else:
        raise ValidationError(
            f"{field_name} must be a datetime or ISO-8601 string, got {type(value).__name__}."
        )

    offset = dt.utcoffset()
    if dt.tzinfo is None or offset is None:
        raise ValidationError(
            f"{field_name} must be timezone-aware and in UTC (naive timestamps are rejected)."
        )
    if offset != timedelta(0):
        raise ValidationError(
            f"{field_name} must be in UTC (offset +00:00 or Z), got offset {offset}."
        )

    return dt.astimezone(timezone.utc)


def intervals_overlap(
    start_a: datetime,
    end_a: datetime,
    start_b: datetime,
    end_b: datetime,
) -> bool:
    """Return True iff half-open intervals [start_a, end_a) and [start_b, end_b) overlap.

    Adjacent intervals (end_a == start_b or end_b == start_a) return False.
    """
    return start_a < end_b and start_b < end_a


class AppointmentBookingService:
    """Thread-safe, in-memory appointment booking and cancellation service.

    Concurrency model:
    - `_registry_lock` protects lookup/creation of per-provider locks and the
      `appointment_id -> provider_id` index.
    - Each provider has its own `threading.Lock` serializing overlap checks,
      bookings, and cancellations for that provider without blocking other providers.
    - Lock discipline: `_registry_lock` is never held while acquiring a provider lock,
      eliminating lock-order deadlocks.
    """

    def __init__(self) -> None:
        self._registry_lock = threading.Lock()
        self._provider_locks: Dict[str, threading.Lock] = {}
        self._appointments_by_provider: Dict[str, Dict[str, Appointment]] = {}
        self._appointment_to_provider: Dict[str, str] = {}

    def _get_provider_lock(self, provider_id: str) -> threading.Lock:
        with self._registry_lock:
            lock = self._provider_locks.get(provider_id)
            if lock is None:
                lock = threading.Lock()
                self._provider_locks[provider_id] = lock
                self._appointments_by_provider.setdefault(provider_id, {})
            return lock

    def book(
        self,
        provider_id: str,
        start_time: TimestampInput,
        end_time: TimestampInput,
        appointment_id: Optional[str] = None,
    ) -> Appointment:
        """Book a new active appointment for `provider_id` over [start_time, end_time).

        Raises:
            ValidationError: If identifiers, timestamps, or duration are invalid,
                or if an explicit `appointment_id` already exists.
            ConflictError: If the interval overlaps an active appointment for the same provider.
        """
        clean_provider_id = _validate_identifier(provider_id, "provider_id")
        parsed_start = parse_utc_timestamp(start_time, "start_time")
        parsed_end = parse_utc_timestamp(end_time, "end_time")

        if parsed_end <= parsed_start:
            raise ValidationError(
                "Appointment duration must be strictly positive (end_time must be after start_time)."
            )

        if appointment_id is not None:
            clean_appointment_id = _validate_identifier(appointment_id, "appointment_id")
        else:
            clean_appointment_id = str(uuid.uuid4())

        provider_lock = self._get_provider_lock(clean_provider_id)
        with provider_lock:
            provider_bookings = self._appointments_by_provider[clean_provider_id]

            for existing in provider_bookings.values():
                if existing.status != AppointmentStatus.ACTIVE:
                    continue
                if intervals_overlap(
                    parsed_start, parsed_end, existing.start_time, existing.end_time
                ):
                    raise ConflictError(
                        (
                            f"Provider '{clean_provider_id}' already has an active appointment "
                            f"'{existing.appointment_id}' from {existing.start_time.isoformat()} "
                            f"to {existing.end_time.isoformat()}."
                        ),
                        conflicting_appointment_id=existing.appointment_id,
                    )

            now_utc = datetime.now(timezone.utc)
            appointment = Appointment(
                appointment_id=clean_appointment_id,
                provider_id=clean_provider_id,
                start_time=parsed_start,
                end_time=parsed_end,
                status=AppointmentStatus.ACTIVE,
                created_at=now_utc,
                cancelled_at=None,
            )

            with self._registry_lock:
                if clean_appointment_id in self._appointment_to_provider:
                    raise ValidationError(
                        f"appointment_id '{clean_appointment_id}' already exists."
                    )
                self._appointment_to_provider[clean_appointment_id] = clean_provider_id

            provider_bookings[clean_appointment_id] = appointment
            return appointment

    def cancel(self, appointment_id: str) -> CancelResult:
        """Cancel an appointment by ID so it no longer blocks its time interval.

        Returns:
            CancelResult with status:
            - CANCELLED: active appointment was cancelled.
            - ALREADY_CANCELLED: appointment exists but was already cancelled.
            - NOT_FOUND: no appointment exists with the given ID.

        Raises:
            ValidationError: If `appointment_id` is missing or empty.
        """
        clean_id = _validate_identifier(appointment_id, "appointment_id")

        with self._registry_lock:
            provider_id = self._appointment_to_provider.get(clean_id)

        if provider_id is None:
            return CancelResult(
                appointment_id=clean_id,
                status=CancelStatus.NOT_FOUND,
                appointment=None,
                message=f"Appointment '{clean_id}' was not found.",
            )

        provider_lock = self._get_provider_lock(provider_id)
        with provider_lock:
            existing = self._appointments_by_provider[provider_id].get(clean_id)
            if existing is None:
                return CancelResult(
                    appointment_id=clean_id,
                    status=CancelStatus.NOT_FOUND,
                    appointment=None,
                    message=f"Appointment '{clean_id}' was not found.",
                )

            if existing.status == AppointmentStatus.CANCELLED:
                return CancelResult(
                    appointment_id=clean_id,
                    status=CancelStatus.ALREADY_CANCELLED,
                    appointment=existing,
                    message=f"Appointment '{clean_id}' is already cancelled.",
                )

            cancelled = replace(
                existing,
                status=AppointmentStatus.CANCELLED,
                cancelled_at=datetime.now(timezone.utc),
            )
            self._appointments_by_provider[provider_id][clean_id] = cancelled
            return CancelResult(
                appointment_id=clean_id,
                status=CancelStatus.CANCELLED,
                appointment=cancelled,
                message=f"Appointment '{clean_id}' cancelled successfully.",
            )

    def get_appointment(self, appointment_id: str) -> Optional[Appointment]:
        """Retrieve a single appointment by ID, or None if not found."""
        clean_id = _validate_identifier(appointment_id, "appointment_id")
        with self._registry_lock:
            provider_id = self._appointment_to_provider.get(clean_id)
        if provider_id is None:
            return None
        provider_lock = self._get_provider_lock(provider_id)
        with provider_lock:
            return self._appointments_by_provider[provider_id].get(clean_id)

    def list_appointments(
        self,
        provider_id: str,
        *,
        include_cancelled: bool = False,
    ) -> List[Appointment]:
        """List appointments for a provider sorted by (start_time, end_time, appointment_id)."""
        clean_provider_id = _validate_identifier(provider_id, "provider_id")
        provider_lock = self._get_provider_lock(clean_provider_id)
        with provider_lock:
            records = list(self._appointments_by_provider[clean_provider_id].values())

        if not include_cancelled:
            records = [r for r in records if r.status == AppointmentStatus.ACTIVE]

        records.sort(key=lambda r: (r.start_time, r.end_time, r.appointment_id))
        return records