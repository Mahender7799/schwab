Design Specification: Conflict-Safe Appointment Booking Slice

1. Service Boundary & Scope

Because no starter project was supplied, this implementation provides a self-contained Python service (booking_service.py) and minimal CLI prototype (cli.py) backed by a thread-safe in-memory store.

In scope:

Booking an active appointment for a provider_id over a positive-duration UTC interval [start_time, end_time).

Rejecting overlapping active appointments for the same provider while permitting adjacent intervals and concurrent slots across different providers.

Cancelling an appointment by ID so it no longer blocks its time interval, with explicit outcomes for active, already-cancelled, and missing IDs.

Rejecting invalid identifiers, malformed or non-UTC timestamps, and non-positive durations without mutating stored state.

Out of scope:

Frontend UI, HTTP server, authentication/authorization, notifications, recurring availability, external calendar sync, and persistent database infrastructure.

2. Data Model & API Design

Domain Types

Appointment (frozen dataclass):

appointment_id: str — unique identifier (caller-supplied or generated UUID4).

provider_id: str — non-empty provider identifier.

start_time: datetime — timezone-aware UTC start timestamp.

end_time: datetime — timezone-aware UTC end timestamp (end_time > start_time).

status: AppointmentStatus — ACTIVE or CANCELLED.

created_at: datetime — UTC creation timestamp.

cancelled_at: Optional[datetime] — UTC cancellation timestamp (None while active).

CancelResult (frozen dataclass):

appointment_id: str

status: CancelStatus — CANCELLED, ALREADY_CANCELLED, or NOT_FOUND.

appointment: Optional[Appointment]

message: str

Service Operations (AppointmentBookingService)

Method

Inputs

Success Output

Failure Behavior

book(...)

provider_id, start_time, end_time, optional appointment_id

Frozen Appointment (ACTIVE)

Raises ValidationError (invalid inputs or duplicate ID) or ConflictError (overlap)

cancel(...)

appointment_id

CancelResult (CANCELLED, ALREADY_CANCELLED, or NOT_FOUND)

Raises ValidationError if appointment_id is empty/invalid

get_appointment(...)

appointment_id

Optional[Appointment]

Raises ValidationError if appointment_id is empty/invalid

list_appointments(...)

provider_id, include_cancelled=False

Sorted List[Appointment]

Raises ValidationError if provider_id is empty/invalid

3. Booking Invariant

Appointments are modeled as half-open UTC intervals [start_time, end_time) where start_time < end_time.

Core invariant: For any provider $p$, no two appointments $A, B$ with status == ACTIVE may satisfy:

A.start_time < B.end_time  AND  B.start_time < A.end_time


Adjacency: When A.end_time == B.start_time, B.start_time < A.end_time evaluates to False, so back-to-back appointments are permitted.

Cancellation: Cancelled appointments remain inspectable (include_cancelled=True or get_appointment) for auditability, but are excluded from overlap checks.

Immutability: Appointment instances are frozen dataclasses; cancellation replaces the stored entry with a new CANCELLED copy, preventing accidental caller mutation.

4. Concurrency & Persistence Approach

Persistence: In-memory dictionaries (_appointments_by_provider and _appointment_to_provider).

Per-provider locking: Each provider_id gets its own threading.Lock, allowing concurrent bookings for different providers to proceed without contention while serializing overlap checks and mutations for the same provider.

Deadlock freedom: A lightweight _registry_lock guards lock creation and the appointment_id -> provider_id index. _registry_lock is never held while acquiring a provider lock, enforcing a strict lock hierarchy (provider_lock -> _registry_lock during book, and independent short _registry_lock lookup before provider_lock during cancel).

Production migration path: In a multi-process service backed by PostgreSQL, this same invariant maps directly to a GiST exclusion constraint on tstzrange(start_time, end_time, '[)') scoped by provider_id with WHERE (status = 'ACTIVE'), removing reliance on in-process locks.

5. Key Assumptions & Tradeoffs

Strict UTC-only contract: Naive timestamps and non-UTC offsets (e.g., +05:30) are rejected with ValidationError rather than silently converted. Tradeoff: slightly stricter caller contract in exchange for eliminating ambiguous timezone bugs.

Soft cancellation over hard delete: Cancelled appointments are retained in memory with status=CANCELLED so repeated cancellations return ALREADY_CANCELLED rather than NOT_FOUND. Tradeoff: memory grows linearly with historical cancellations unless pruned.

Linear overlap scan per provider (O(N)): Acceptable for a bounded in-memory prototype; for providers with thousands of active bookings, an interval tree or sorted bisect structure would reduce checks to O(log N).

No past-time restriction: Booking intervals in the past is allowed unless a clock policy is added, keeping tests deterministic without mocking system time.

6. Limitations & Follow-Up Risks

Single-process durability: In-memory state is lost on process exit and cannot enforce uniqueness across multiple worker processes.

Unbounded memory growth: Retaining cancelled and historical appointments indefinitely will eventually require archival or TTL pruning.

Duplicate ID retry semantics: Supplying the same appointment_id twice raises ValidationError rather than acting as an idempotency key; a production API would likely add a dedicated idempotency-key layer.

No provider existence validation: Any non-empty string is accepted as provider_id; integrating with a provider directory would require an existence check.