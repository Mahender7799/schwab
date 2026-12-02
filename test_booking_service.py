"""Focused automated tests for AppointmentBookingService.

Covers:
1. Successful booking (ISO-8601 strings and UTC datetime objects)
2. Same-provider overlap rejection (partial, exact, enclosing, enclosed)
3. Different-provider non-conflict
4. Adjacent interval allowance (end == next start)
5. Cancellation freeing slots, missing IDs, and already-cancelled IDs
6. Invalid input rejection without mutating stored state
7. Concurrent booking and cancel/rebook thread-safety tests
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import threading
import unittest

from booking_service import (
    AppointmentBookingService,
    AppointmentStatus,
    CancelStatus,
    ConflictError,
    ValidationError,
)


def utc(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=timezone.utc)


class TestAppointmentBookingService(unittest.TestCase):
    def setUp(self) -> None:
        self.service = AppointmentBookingService()

    # --- 1. Successful booking ---

    def test_book_valid_appointment_with_iso_strings(self) -> None:
        appt = self.service.book(
            provider_id="prov-1",
            start_time="2026-12-03T09:00:00Z",
            end_time="2026-12-03T10:00:00Z",
        )
        self.assertEqual(appt.provider_id, "prov-1")
        self.assertEqual(appt.start_time, utc(2026, 12, 3, 9, 0))
        self.assertEqual(appt.end_time, utc(2026, 12, 3, 10, 0))
        self.assertEqual(appt.duration, timedelta(hours=1))
        self.assertEqual(appt.status, AppointmentStatus.ACTIVE)
        self.assertIsNone(appt.cancelled_at)
        self.assertEqual(self.service.get_appointment(appt.appointment_id), appt)

    def test_book_valid_appointment_with_datetime_and_explicit_id(self) -> None:
        appt = self.service.book(
            provider_id="prov-1",
            start_time=utc(2026, 12, 3, 14, 0),
            end_time=utc(2026, 12, 3, 14, 30),
            appointment_id="custom-id-1",
        )
        self.assertEqual(appt.appointment_id, "custom-id-1")
        self.assertEqual(len(self.service.list_appointments("prov-1")), 1)

    # --- 2. Same-provider overlap rejection ---

    def test_same_provider_overlap_variants_are_rejected(self) -> None:
        base = self.service.book(
            "prov-1", "2026-12-03T10:00:00Z", "2026-12-03T11:00:00Z", "base-appt"
        )
        overlapping_cases = [
            ("exact match", "2026-12-03T10:00:00Z", "2026-12-03T11:00:00Z"),
            ("partial overlap at start", "2026-12-03T09:30:00Z", "2026-12-03T10:30:00Z"),
            ("partial overlap at end", "2026-12-03T10:30:00Z", "2026-12-03T11:30:00Z"),
            ("strictly inside", "2026-12-03T10:15:00Z", "2026-12-03T10:45:00Z"),
            ("strictly enclosing", "2026-12-03T09:00:00Z", "2026-12-03T12:00:00Z"),
        ]
        for label, start, end in overlapping_cases:
            with self.subTest(case=label):
                with self.assertRaises(ConflictError) as ctx:
                    self.service.book("prov-1", start, end)
                self.assertEqual(ctx.exception.conflicting_appointment_id, base.appointment_id)

        # Stored bookings must remain unchanged
        self.assertEqual(self.service.list_appointments("prov-1"), [base])

    # --- 3. Different providers do not conflict ---

    def test_different_providers_can_book_same_interval(self) -> None:
        a1 = self.service.book("prov-1", "2026-12-03T10:00:00Z", "2026-12-03T11:00:00Z")
        a2 = self.service.book("prov-2", "2026-12-03T10:00:00Z", "2026-12-03T11:00:00Z")
        self.assertEqual(self.service.list_appointments("prov-1"), [a1])
        self.assertEqual(self.service.list_appointments("prov-2"), [a2])

    # --- 4. Adjacent appointments are allowed ---

    def test_adjacent_appointments_before_and_after_are_allowed(self) -> None:
        middle = self.service.book("prov-1", "2026-12-03T10:00:00Z", "2026-12-03T11:00:00Z")
        after = self.service.book("prov-1", "2026-12-03T11:00:00Z", "2026-12-03T12:00:00Z")
        before = self.service.book("prov-1", "2026-12-03T09:00:00Z", "2026-12-03T10:00:00Z")

        self.assertEqual(
            self.service.list_appointments("prov-1"),
            [before, middle, after],
        )

    # --- 5. Cancellation behavior ---

    def test_cancel_frees_time_slot_for_rebooking(self) -> None:
        original = self.service.book(
            "prov-1", "2026-12-03T10:00:00Z", "2026-12-03T11:00:00Z", "appt-orig"
        )
        result = self.service.cancel(original.appointment_id)
        self.assertEqual(result.status, CancelStatus.CANCELLED)
        self.assertIsNotNone(result.appointment)
        self.assertEqual(result.appointment.status, AppointmentStatus.CANCELLED)
        self.assertIsNotNone(result.appointment.cancelled_at)

        # Active list is now empty; full list retains cancelled record
        self.assertEqual(self.service.list_appointments("prov-1"), [])
        self.assertEqual(len(self.service.list_appointments("prov-1", include_cancelled=True)), 1)

        # Rebooking the exact same slot now succeeds
        rebooked = self.service.book(
            "prov-1", "2026-12-03T10:00:00Z", "2026-12-03T11:00:00Z", "appt-new"
        )
        self.assertEqual(self.service.list_appointments("prov-1"), [rebooked])

    def test_cancel_missing_appointment_returns_not_found(self) -> None:
        result = self.service.cancel("does-not-exist")
        self.assertEqual(result.status, CancelStatus.NOT_FOUND)
        self.assertIsNone(result.appointment)
        self.assertIn("not found", result.message.lower())

    def test_cancel_already_cancelled_appointment_returns_already_cancelled(self) -> None:
        appt = self.service.book("prov-1", "2026-12-03T10:00:00Z", "2026-12-03T11:00:00Z")
        first = self.service.cancel(appt.appointment_id)
        second = self.service.cancel(appt.appointment_id)

        self.assertEqual(first.status, CancelStatus.CANCELLED)
        self.assertEqual(second.status, CancelStatus.ALREADY_CANCELLED)
        self.assertEqual(second.appointment, first.appointment)

    # --- 6. Invalid inputs rejected without mutating stored bookings ---

    def test_invalid_inputs_rejected_without_state_change(self) -> None:
        existing = self.service.book(
            "prov-1", "2026-12-03T10:00:00Z", "2026-12-03T11:00:00Z", "existing-1"
        )

        invalid_book_calls = [
            ("empty provider_id", "", "2026-12-03T12:00:00Z", "2026-12-03T13:00:00Z", None),
            ("whitespace provider_id", "   ", "2026-12-03T12:00:00Z", "2026-12-03T13:00:00Z", None),
            ("none provider_id", None, "2026-12-03T12:00:00Z", "2026-12-03T13:00:00Z", None),
            ("empty appointment_id", "prov-1", "2026-12-03T12:00:00Z", "2026-12-03T13:00:00Z", "  "),
            ("duplicate appointment_id", "prov-1", "2026-12-03T12:00:00Z", "2026-12-03T13:00:00Z", "existing-1"),
            ("zero duration", "prov-1", "2026-12-03T12:00:00Z", "2026-12-03T12:00:00Z", None),
            ("negative duration", "prov-1", "2026-12-03T13:00:00Z", "2026-12-03T12:00:00Z", None),
            ("malformed start", "prov-1", "not-a-timestamp", "2026-12-03T13:00:00Z", None),
            ("malformed end", "prov-1", "2026-12-03T12:00:00Z", "2026-13-45T99:00:00Z", None),
            ("naive start string", "prov-1", "2026-12-03T12:00:00", "2026-12-03T13:00:00Z", None),
            ("naive datetime", "prov-1", datetime(2026, 12, 3, 12, 0), utc(2026, 12, 3, 13, 0), None),
            ("non-UTC offset string", "prov-1", "2026-12-03T12:00:00+05:30", "2026-12-03T13:00:00+05:30", None),
            (
                "non-UTC offset datetime",
                "prov-1",
                datetime(2026, 12, 3, 12, 0, tzinfo=timezone(timedelta(hours=2))),
                utc(2026, 12, 3, 13, 0),
                None,
            ),
        ]

        for label, pid, start, end, aid in invalid_book_calls:
            with self.subTest(case=label):
                with self.assertRaises(ValidationError):
                    self.service.book(pid, start, end, appointment_id=aid)  # type: ignore[arg-type]

        with self.assertRaises(ValidationError):
            self.service.cancel("")

        with self.assertRaises(ValidationError):
            self.service.cancel("   ")

        # Verify stored state is completely untouched
        self.assertEqual(
            self.service.list_appointments("prov-1", include_cancelled=True),
            [existing],
        )

    # --- 7. Focused concurrency tests ---

    def test_concurrent_same_provider_overlapping_bookings_allow_only_one(self) -> None:
        workers = 20
        barrier = threading.Barrier(workers)
        successes = []
        conflicts = []
        unexpected_errors = []
        lock = threading.Lock()

        def attempt_book(idx: int) -> None:
            barrier.wait()
            try:
                appt = self.service.book(
                    "prov-race",
                    "2026-12-03T10:00:00Z",
                    "2026-12-03T11:00:00Z",
                    appointment_id=f"race-{idx}",
                )
                with lock:
                    successes.append(appt)
            except ConflictError as exc:
                with lock:
                    conflicts.append(exc)
            except Exception as exc:  # pragma: no cover - should never happen
                with lock:
                    unexpected_errors.append(exc)

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(attempt_book, i) for i in range(workers)]
            for fut in futures:
                fut.result()

        self.assertEqual(unexpected_errors, [])
        self.assertEqual(len(successes), 1)
        self.assertEqual(len(conflicts), workers - 1)
        self.assertEqual(self.service.list_appointments("prov-race"), successes)

    def test_concurrent_different_providers_all_succeed(self) -> None:
        workers = 12
        barrier = threading.Barrier(workers)

        def book_for_provider(idx: int) -> str:
            barrier.wait()
            appt = self.service.book(
                f"prov-{idx}",
                "2026-12-03T10:00:00Z",
                "2026-12-03T11:00:00Z",
            )
            return appt.provider_id

        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(book_for_provider, range(workers)))

        self.assertEqual(len(results), workers)
        for idx in range(workers):
            self.assertEqual(len(self.service.list_appointments(f"prov-{idx}")), 1)

    def test_concurrent_cancel_and_rebook_preserves_single_active_invariant(self) -> None:
        initial = self.service.book(
            "prov-cancel-race",
            "2026-12-03T10:00:00Z",
            "2026-12-03T11:00:00Z",
            appointment_id="initial-1",
        )
        workers = 10
        barrier = threading.Barrier(workers + 1)

        def do_cancel() -> CancelStatus:
            barrier.wait()
            return self.service.cancel(initial.appointment_id).status

        def do_rebook(idx: int) -> bool:
            barrier.wait()
            try:
                self.service.book(
                    "prov-cancel-race",
                    "2026-12-03T10:00:00Z",
                    "2026-12-03T11:00:00Z",
                    appointment_id=f"rebook-{idx}",
                )
                return True
            except ConflictError:
                return False

        with ThreadPoolExecutor(max_workers=workers + 1) as pool:
            cancel_fut = pool.submit(do_cancel)
            rebook_futs = [pool.submit(do_rebook, i) for i in range(workers)]
            cancel_status = cancel_fut.result()
            rebook_successes = sum(1 for f in rebook_futs if f.result())

        self.assertEqual(cancel_status, CancelStatus.CANCELLED)
        # Either 0 (all rebooks raced before cancel) or 1 (one rebook won after cancel)
        self.assertIn(rebook_successes, (0, 1))
        active = self.service.list_appointments("prov-cancel-race")
        self.assertEqual(len(active), rebook_successes)


if __name__ == "__main__":
    unittest.main()