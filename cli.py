"""Minimal CLI prototype for the in-memory AppointmentBookingService.

Usage:
    python3 cli.py --demo      # Run a scripted walkthrough of core behaviors
    python3 cli.py             # Launch an interactive session
"""

from __future__ import annotations

import argparse
import shlex
import sys
from typing import List

from booking_service import (
    Appointment,
    AppointmentBookingService,
    BookingError,
    ConflictError,
    ValidationError,
)


def _format_appointment(appt: Appointment) -> str:
    return (
        f"[{appt.status.value}] id={appt.appointment_id} "
        f"provider={appt.provider_id} "
        f"start={appt.start_time.isoformat()} "
        f"end={appt.end_time.isoformat()}"
    )


def run_demo() -> int:
    """Run a deterministic end-to-end walkthrough of booking, conflicts, adjacency, and cancellation."""
    service = AppointmentBookingService()
    print("=== Appointment Booking Service Demo (UTC) ===")

    a1 = service.book("dr-patel", "2026-12-03T09:00:00Z", "2026-12-03T10:00:00Z", "appt-1")
    print("Booked:", _format_appointment(a1))

    # Adjacent appointment (allowed)
    a2 = service.book("dr-patel", "2026-12-03T10:00:00Z", "2026-12-03T10:30:00Z", "appt-2")
    print("Booked adjacent:", _format_appointment(a2))

    # Different provider overlapping time (allowed)
    a3 = service.book("dr-chen", "2026-12-03T09:30:00Z", "2026-12-03T10:30:00Z", "appt-3")
    print("Booked different provider:", _format_appointment(a3))

    # Overlapping appointment for same provider (rejected)
    try:
        service.book("dr-patel", "2026-12-03T09:30:00Z", "2026-12-03T10:00:00Z")
    except ConflictError as exc:
        print("Conflict rejected:", exc)

    # Cancel appt-1 and rebook its slot
    cancel_res = service.cancel("appt-1")
    print(f"Cancel result ({cancel_res.status.value}): {cancel_res.message}")

    repeat_res = service.cancel("appt-1")
    print(f"Repeat cancel ({repeat_res.status.value}): {repeat_res.message}")

    a4 = service.book("dr-patel", "2026-12-03T09:00:00Z", "2026-12-03T10:00:00Z", "appt-4")
    print("Rebooked freed slot:", _format_appointment(a4))

    print("\nActive appointments for dr-patel:")
    for appt in service.list_appointments("dr-patel"):
        print(" ", _format_appointment(appt))

    return 0


def run_repl() -> int:
    """Run an interactive CLI session backed by a single in-memory service instance."""
    service = AppointmentBookingService()
    print("Appointment Booking CLI (in-memory, UTC timestamps). Type 'help' or 'quit'.")

    while True:
        try:
            raw = input("booking> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0

        if not raw:
            continue

        try:
            parts: List[str] = shlex.split(raw)
        except ValueError as exc:
            print(f"Parse error: {exc}")
            continue

        cmd = parts[0].lower()
        args = parts[1:]

        if cmd in ("quit", "exit"):
            return 0
        if cmd == "help":
            print(
                "Commands:\n"
                "  book <provider_id> <start_utc> <end_utc> [appointment_id]\n"
                "  cancel <appointment_id>\n"
                "  list <provider_id> [--all]\n"
                "  quit"
            )
            continue

        try:
            if cmd == "book":
                if len(args) not in (3, 4):
                    print("Usage: book <provider_id> <start_utc> <end_utc> [appointment_id]")
                    continue
                appt_id = args[3] if len(args) == 4 else None
                appt = service.book(args[0], args[1], args[2], appointment_id=appt_id)
                print("Booked:", _format_appointment(appt))
            elif cmd == "cancel":
                if len(args) != 1:
                    print("Usage: cancel <appointment_id>")
                    continue
                res = service.cancel(args[0])
                print(f"[{res.status.value}] {res.message}")
            elif cmd == "list":
                if len(args) not in (1, 2):
                    print("Usage: list <provider_id> [--all]")
                    continue
                include_cancelled = len(args) == 2 and args[1] == "--all"
                appts = service.list_appointments(
                    args[0], include_cancelled=include_cancelled
                )
                if not appts:
                    print("(no appointments)")
                for appt in appts:
                    print(" ", _format_appointment(appt))
            else:
                print(f"Unknown command: {cmd!r}. Type 'help' for commands.")
        except (ValidationError, ConflictError, BookingError) as exc:
            print(f"Error ({type(exc).__name__}): {exc}")


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Minimal CLI prototype for conflict-safe UTC appointment booking."
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Run a scripted demonstration instead of the interactive prompt.",
    )
    parsed = parser.parse_args(argv)
    return run_demo() if parsed.demo else run_repl()


if __name__ == "__main__":
    sys.exit(main())