"""Four brand-new multi-file Python debugging benchmark tasks (unseen v2 suite).

Exports:
    UNSEEN_V2_TASKS: list[dict]
"""
from __future__ import annotations

from typing import Any


UNSEEN_V2_TASKS: list[dict[str, Any]] = [
    {
        "task_id": "v2_01_lease_queue",
        "issue": (
            "A job queue with visibility timeouts and dead-letter handling exhibits three reliability "
            "issues under worker stalls and retries:\n"
            "1. A worker whose execution outlasts its lease visibility timeout can still complete or "
            "extend the expired lease, and when its lease is lost to another worker it either crashes "
            "with LeaseExpiredError or disrupts the active lease held by the new worker.\n"
            "2. Jobs whose leases expire repeatedly continue being re-queued past their maximum "
            "attempt limit, and explicitly failed jobs execute one more attempt than configured before "
            "reaching the dead-letter queue.\n"
            "3. Re-submitting an operation with the same idempotency key after completion or "
            "dead-lettering creates duplicate jobs and duplicate dead-letter entries instead of "
            "returning the original job idempotently."
        ),
        "files": {
            "jobqueue/__init__.py": '''from jobqueue.models import (
    DeadLetterRecord,
    DuplicateJobError,
    Job,
    JobState,
    Lease,
    LeaseExpiredError,
)
from jobqueue.scheduler import JobQueue
from jobqueue.storage import QueueStorage
from jobqueue.worker import LeaseContext, WorkResult, WorkerExecutor

__all__ = [
    "DeadLetterRecord",
    "DuplicateJobError",
    "Job",
    "JobQueue",
    "JobState",
    "Lease",
    "LeaseContext",
    "LeaseExpiredError",
    "QueueStorage",
    "WorkResult",
    "WorkerExecutor",
]
''',
            "jobqueue/models.py": '''from __future__ import annotations

import copy
from dataclasses import dataclass
from enum import Enum
from typing import Any


class LeaseExpiredError(RuntimeError):
    """Raised when a lease has expired, been revoked, or been superseded."""


class DuplicateJobError(ValueError):
    """Raised when attempting to enqueue a job_id that already exists."""


class JobState(str, Enum):
    PENDING = "pending"
    LEASED = "leased"
    COMPLETED = "completed"
    DEAD_LETTER = "dead_letter"


@dataclass(frozen=True)
class Lease:
    lease_id: str
    job_id: str
    worker_id: str
    fencing_token: int
    acquired_at: float
    expires_at: float

    def is_expired(self, now: float) -> bool:
        """Return True once the lease deadline has been reached (now >= expires_at)."""
        return now > self.expires_at


@dataclass(frozen=True)
class DeadLetterRecord:
    job_id: str
    payload: dict[str, Any]
    attempts: int
    reason: str
    dead_lettered_at: float
    idempotency_key: str | None = None


@dataclass
class Job:
    job_id: str
    payload: dict[str, Any]
    state: JobState
    attempts: int
    max_attempts: int
    visible_at: float
    active_lease: Lease | None = None
    fencing_counter: int = 0
    result: Any = None
    last_error: str | None = None
    idempotency_key: str | None = None

    def can_retry(self) -> bool:
        """Return True when remaining retry budget permits another attempt."""
        return self.attempts <= self.max_attempts

    def to_dead_letter(self, now: float, reason: str) -> DeadLetterRecord:
        return DeadLetterRecord(
            job_id=self.job_id,
            payload=copy.deepcopy(self.payload),
            attempts=self.attempts,
            reason=reason,
            dead_lettered_at=now,
            idempotency_key=self.idempotency_key,
        )
''',
            "jobqueue/storage.py": '''from __future__ import annotations

from jobqueue.models import DeadLetterRecord, Job, JobState


class QueueStorage:
    """In-memory persistence backend for jobs, idempotency keys, and dead-letter records."""

    def __init__(self) -> None:
        self._jobs: dict[str, Job] = {}
        self._idempotency_index: dict[str, str] = {}
        self._dlq: list[DeadLetterRecord] = []

    def save_job(self, job: Job) -> None:
        self._jobs[job.job_id] = job
        if job.idempotency_key is not None:
            if job.state in (JobState.PENDING, JobState.LEASED):
                self._idempotency_index[job.idempotency_key] = job.job_id
            else:
                self._idempotency_index.pop(job.idempotency_key, None)

    def get_job(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    def get_by_idempotency_key(self, key: str) -> Job | None:
        job_id = self._idempotency_index.get(key)
        if job_id is None:
            return None
        return self._jobs.get(job_id)

    def list_jobs(self, state: JobState | None = None) -> list[Job]:
        jobs = list(self._jobs.values())
        if state is not None:
            jobs = [j for j in jobs if j.state == state]
        return sorted(jobs, key=lambda j: (j.visible_at, j.job_id))

    def record_dead_letter(self, record: DeadLetterRecord) -> bool:
        self._dlq.append(record)
        return True

    def dlq_records(self) -> list[DeadLetterRecord]:
        return list(self._dlq)
''',
            "jobqueue/scheduler.py": '''from __future__ import annotations

import copy
from typing import Any

from jobqueue.models import (
    DeadLetterRecord,
    DuplicateJobError,
    Job,
    JobState,
    Lease,
    LeaseExpiredError,
)
from jobqueue.storage import QueueStorage


class JobQueue:
    """Coordinates job enqueueing, leased execution, lease renewal, and dead-letter routing."""

    def __init__(
        self,
        storage: QueueStorage | None = None,
        *,
        default_visibility_timeout: float = 30.0,
        retry_backoff: float = 5.0,
    ) -> None:
        self._storage = storage or QueueStorage()
        self.default_visibility_timeout = default_visibility_timeout
        self.retry_backoff = retry_backoff

    @property
    def storage(self) -> QueueStorage:
        return self._storage

    def enqueue(
        self,
        job_id: str,
        payload: dict[str, Any],
        *,
        max_attempts: int = 3,
        delay: float = 0.0,
        now: float = 0.0,
        idempotency_key: str | None = None,
    ) -> Job:
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        if idempotency_key is not None:
            existing = self._storage.get_by_idempotency_key(idempotency_key)
            if existing is not None:
                return existing
        if self._storage.get_job(job_id) is not None:
            raise DuplicateJobError(f"Job {job_id!r} already exists")
        job = Job(
            job_id=job_id,
            payload=copy.deepcopy(payload),
            state=JobState.PENDING,
            attempts=0,
            max_attempts=max_attempts,
            visible_at=now + delay,
            idempotency_key=idempotency_key,
        )
        self._storage.save_job(job)
        return job

    def get_job(self, job_id: str) -> Job | None:
        return self._storage.get_job(job_id)

    def dlq_records(self) -> list[DeadLetterRecord]:
        return self._storage.dlq_records()

    def _require_valid_lease(
        self,
        job_id: str,
        lease_id: str,
        fencing_token: int,
        now: float,
    ) -> tuple[Job, Lease]:
        job = self._storage.get_job(job_id)
        if job is None:
            raise KeyError(f"Unknown job {job_id!r}")
        if job.state != JobState.LEASED or job.active_lease is None:
            raise LeaseExpiredError(f"Job {job_id!r} is not currently leased")
        lease = job.active_lease
        if lease.lease_id != lease_id:
            raise LeaseExpiredError(f"Lease {lease_id!r} does not match active lease")
        return job, lease

    def lease_next(
        self,
        worker_id: str,
        now: float,
        visibility_timeout: float | None = None,
    ) -> tuple[Job, Lease] | None:
        timeout = (
            self.default_visibility_timeout
            if visibility_timeout is None
            else visibility_timeout
        )
        for job in self._storage.list_jobs(JobState.PENDING):
            if job.visible_at <= now:
                job.attempts += 1
                job.fencing_counter += 1
                lease = Lease(
                    lease_id=f"lease-{job.job_id}-{job.fencing_counter}",
                    job_id=job.job_id,
                    worker_id=worker_id,
                    fencing_token=job.fencing_counter,
                    acquired_at=now,
                    expires_at=now + timeout,
                )
                job.state = JobState.LEASED
                job.active_lease = lease
                self._storage.save_job(job)
                return job, lease
        return None

    def renew_lease(
        self,
        job_id: str,
        lease_id: str,
        fencing_token: int,
        now: float,
        extension: float | None = None,
    ) -> Lease:
        job, lease = self._require_valid_lease(job_id, lease_id, fencing_token, now)
        ext = self.default_visibility_timeout if extension is None else extension
        updated = Lease(
            lease_id=lease.lease_id,
            job_id=lease.job_id,
            worker_id=lease.worker_id,
            fencing_token=lease.fencing_token,
            acquired_at=lease.acquired_at,
            expires_at=now + ext,
        )
        job.active_lease = updated
        self._storage.save_job(job)
        return updated

    def ack(
        self,
        job_id: str,
        lease_id: str,
        fencing_token: int,
        now: float,
        result: Any = None,
    ) -> Job:
        job, _ = self._require_valid_lease(job_id, lease_id, fencing_token, now)
        job.state = JobState.COMPLETED
        job.active_lease = None
        job.result = result
        self._storage.save_job(job)
        return job

    def nack(
        self,
        job_id: str,
        lease_id: str,
        fencing_token: int,
        now: float,
        error: str = "failed",
    ) -> Job:
        job, _ = self._require_valid_lease(job_id, lease_id, fencing_token, now)
        job.active_lease = None
        job.last_error = error
        if job.can_retry():
            job.state = JobState.PENDING
            job.visible_at = now + self.retry_backoff
        else:
            job.state = JobState.DEAD_LETTER
            self._storage.record_dead_letter(job.to_dead_letter(now, error))
        self._storage.save_job(job)
        return job

    def reclaim_expired(self, now: float) -> list[str]:
        reclaimed: list[str] = []
        for job in self._storage.list_jobs(JobState.LEASED):
            if job.active_lease is not None and job.active_lease.is_expired(now):
                job.state = JobState.PENDING
                job.active_lease = None
                job.visible_at = now
                job.last_error = "lease expired"
                self._storage.save_job(job)
                reclaimed.append(job.job_id)
        return reclaimed
''',
            "jobqueue/worker.py": '''from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from jobqueue.models import Job, Lease
from jobqueue.scheduler import JobQueue


@dataclass(frozen=True)
class WorkResult:
    job_id: str
    status: str
    result: Any = None
    error: str | None = None


class LeaseContext:
    """Passed to job handlers so long-running tasks can renew their lease."""

    def __init__(
        self,
        queue: JobQueue,
        job: Job,
        lease: Lease,
        clock: Callable[[], float],
    ) -> None:
        self._queue = queue
        self.job = job
        self.lease = lease
        self._clock = clock

    def renew(self, extension: float | None = None) -> Lease:
        now = self._clock()
        self._queue.renew_lease(
            self.job.job_id,
            self.lease.lease_id,
            self.lease.fencing_token,
            now=now,
            extension=extension,
        )
        return self.lease


class WorkerExecutor:
    """Executes one leased job at a time using a caller-supplied clock."""

    def __init__(
        self,
        queue: JobQueue,
        worker_id: str,
        clock: Callable[[], float],
    ) -> None:
        self._queue = queue
        self.worker_id = worker_id
        self._clock = clock

    def run_once(
        self,
        handler: Callable[[Job, LeaseContext], Any],
        visibility_timeout: float | None = None,
    ) -> WorkResult:
        started_at = self._clock()
        leased = self._queue.lease_next(
            self.worker_id,
            now=started_at,
            visibility_timeout=visibility_timeout,
        )
        if leased is None:
            return WorkResult(job_id="", status="idle")
        job, lease = leased
        ctx = LeaseContext(self._queue, job, lease, self._clock)
        try:
            output = handler(job, ctx)
            self._queue.ack(
                job.job_id,
                lease.lease_id,
                lease.fencing_token,
                now=started_at,
                result=output,
            )
            return WorkResult(job_id=job.job_id, status="completed", result=output)
        except Exception as exc:
            self._queue.nack(
                job.job_id,
                lease.lease_id,
                lease.fencing_token,
                now=started_at,
                error=str(exc),
            )
            return WorkResult(job_id=job.job_id, status="retried_or_dlq", error=str(exc))
''',
            "tests/test_jobqueue.py": '''from __future__ import annotations

import unittest

from jobqueue import (
    DuplicateJobError,
    JobQueue,
    JobState,
    LeaseExpiredError,
    QueueStorage,
    WorkerExecutor,
)


class FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


class TestJobQueue(unittest.TestCase):
    def test_basic_enqueue_lease_and_ack(self) -> None:
        queue = JobQueue(default_visibility_timeout=10.0, retry_backoff=5.0)
        queue.enqueue("j1", {"task": "email"}, max_attempts=2, now=0.0)
        leased = queue.lease_next("w1", now=1.0)
        self.assertIsNotNone(leased)
        job, lease = leased
        self.assertEqual(lease.fencing_token, 1)
        done = queue.ack(job.job_id, lease.lease_id, lease.fencing_token, now=4.0, result="sent")
        self.assertEqual(done.state, JobState.COMPLETED)
        self.assertEqual(done.result, "sent")
        self.assertIsNone(queue.lease_next("w1", now=5.0))

    def test_lease_renewal_allows_long_running_worker_to_complete(self) -> None:
        clock = FakeClock(0.0)
        queue = JobQueue(default_visibility_timeout=10.0)
        queue.enqueue("j-long", {"step": 1}, max_attempts=2, now=0.0)
        worker = WorkerExecutor(queue, "w-long", clock)

        def handler(job, ctx):
            clock.advance(8.0)
            renewed = ctx.renew(extension=10.0)
            self.assertEqual(renewed.expires_at, 18.0)
            self.assertEqual(ctx.lease.expires_at, 18.0)
            clock.advance(8.0)
            return "ok"

        res = worker.run_once(handler)
        self.assertEqual(res.status, "completed")
        self.assertEqual(res.result, "ok")
        self.assertEqual(queue.get_job("j-long").state, JobState.COMPLETED)

    def test_expired_lease_rejected_at_deadline_and_in_worker(self) -> None:
        clock = FakeClock(0.0)
        queue = JobQueue(default_visibility_timeout=10.0, retry_backoff=5.0)
        queue.enqueue("j-exp", {"x": 1}, max_attempts=2, now=0.0)

        job, lease = queue.lease_next("w1", now=0.0)
        with self.assertRaises(LeaseExpiredError):
            queue.renew_lease(job.job_id, lease.lease_id, lease.fencing_token, now=10.0)
        with self.assertRaises(LeaseExpiredError):
            queue.ack(job.job_id, lease.lease_id, lease.fencing_token, now=10.0)

        queue.enqueue("j-slow", {"x": 2}, max_attempts=2, now=0.0)
        queue.ack(job.job_id, lease.lease_id, lease.fencing_token, now=5.0)

        worker = WorkerExecutor(queue, "w-slow", clock)
        clock.now = 20.0

        def slow_handler(j, ctx):
            clock.advance(15.0)
            return "too-late"

        res = worker.run_once(slow_handler)
        self.assertEqual(res.status, "lease_lost")
        self.assertEqual(queue.get_job("j-slow").state, JobState.LEASED)

    def test_stale_worker_cannot_disrupt_new_worker_or_bypass_fencing(self) -> None:
        clock = FakeClock(0.0)
        queue = JobQueue(default_visibility_timeout=5.0, retry_backoff=2.0)
        queue.enqueue("j-fence", {"n": 1}, max_attempts=3, now=0.0)

        worker_a = WorkerExecutor(queue, "worker-a", clock)
        worker_b = WorkerExecutor(queue, "worker-b", clock)

        def stall_then_succeed(job, ctx):
            clock.advance(7.0)
            b_res = worker_b.run_once(lambda j2, c2: "b-ok")
            self.assertEqual(b_res.status, "completed")
            return "a-late"

        res_a = worker_a.run_once(stall_then_succeed)
        self.assertEqual(res_a.status, "lease_lost")
        stored = queue.get_job("j-fence")
        self.assertEqual(stored.state, JobState.COMPLETED)
        self.assertEqual(stored.result, "b-ok")

        queue.enqueue("j-fence-2", {"n": 2}, max_attempts=3, now=20.0)
        clock.now = 20.0
        worker_late = WorkerExecutor(queue, "w-late", clock)
        w2_results = []

        def stall_then_raise(job, ctx):
            clock.now = 26.0
            j2_re = queue.lease_next("w2", now=26.0)
            self.assertIsNotNone(j2_re)
            _, lease2 = j2_re
            self.assertEqual(lease2.fencing_token, 2)
            w2_results.append(lease2)
            raise RuntimeError("late crash")

        late_res = worker_late.run_once(stall_then_raise)
        self.assertEqual(late_res.status, "lease_lost")
        lease2 = w2_results[0]
        with self.assertRaises(LeaseExpiredError):
            queue.ack("j-fence-2", "lease-j-fence-2-1", 1, now=27.0)
        with self.assertRaises(LeaseExpiredError):
            queue.nack("j-fence-2", "lease-j-fence-2-1", 1, now=27.0)
        done = queue.ack("j-fence-2", lease2.lease_id, lease2.fencing_token, now=28.0, result="w2")
        self.assertEqual(done.state, JobState.COMPLETED)
        self.assertEqual(done.result, "w2")

    def test_nack_routes_to_dlq_after_exact_max_attempts(self) -> None:
        queue = JobQueue(default_visibility_timeout=10.0, retry_backoff=5.0)
        queue.enqueue("j-nack", {"item": 1}, max_attempts=2, now=0.0)

        j1, l1 = queue.lease_next("w1", now=0.0)
        self.assertEqual(j1.attempts, 1)
        j1 = queue.nack(j1.job_id, l1.lease_id, l1.fencing_token, now=1.0, error="err-1")
        self.assertEqual(j1.state, JobState.PENDING)
        self.assertIsNone(queue.lease_next("w1", now=5.9))

        j2, l2 = queue.lease_next("w1", now=6.0)
        self.assertEqual(j2.attempts, 2)
        j2 = queue.nack(j2.job_id, l2.lease_id, l2.fencing_token, now=7.0, error="err-2")
        self.assertEqual(j2.state, JobState.DEAD_LETTER)
        self.assertEqual(len(queue.dlq_records()), 1)
        self.assertEqual(queue.dlq_records()[0].attempts, 2)
        self.assertEqual(queue.dlq_records()[0].reason, "err-2")

    def test_repeated_lease_expiry_routes_to_dlq_after_max_attempts(self) -> None:
        queue = JobQueue(default_visibility_timeout=5.0, retry_backoff=3.0)
        queue.enqueue("j-timeout", {"item": 2}, max_attempts=2, now=0.0)

        _, _ = queue.lease_next("w1", now=0.0)
        reclaimed1 = queue.reclaim_expired(now=5.0)
        self.assertEqual(reclaimed1, ["j-timeout"])
        self.assertEqual(queue.get_job("j-timeout").state, JobState.PENDING)
        self.assertEqual(len(queue.dlq_records()), 0)

        _, _ = queue.lease_next("w2", now=5.0)
        reclaimed2 = queue.reclaim_expired(now=10.0)
        self.assertEqual(reclaimed2, ["j-timeout"])
        self.assertEqual(queue.get_job("j-timeout").state, JobState.DEAD_LETTER)
        self.assertEqual(len(queue.dlq_records()), 1)
        self.assertIsNone(queue.lease_next("w3", now=20.0))

    def test_idempotent_enqueue_across_completed_and_dead_letter_states(self) -> None:
        storage = QueueStorage()
        queue = JobQueue(storage=storage, default_visibility_timeout=5.0, retry_backoff=1.0)

        first = queue.enqueue("job-c1", {"order": 10}, max_attempts=2, now=0.0, idempotency_key="k-comp")
        j, l = queue.lease_next("w1", now=0.0)
        queue.ack(j.job_id, l.lease_id, l.fencing_token, now=1.0, result="done")

        replay_comp = queue.enqueue("job-c2", {"order": 10}, max_attempts=2, now=2.0, idempotency_key="k-comp")
        self.assertEqual(replay_comp.job_id, first.job_id)
        self.assertEqual(replay_comp.state, JobState.COMPLETED)
        self.assertIsNone(queue.get_job("job-c2"))

        dlq_job = queue.enqueue("job-d1", {"order": 20}, max_attempts=1, now=3.0, idempotency_key="k-dlq")
        j2, l2 = queue.lease_next("w1", now=3.0)
        queue.nack(j2.job_id, l2.lease_id, l2.fencing_token, now=4.0, error="boom")
        self.assertEqual(dlq_job.state, JobState.DEAD_LETTER)

        replay_dlq = queue.enqueue("job-d2", {"order": 20}, max_attempts=1, now=5.0, idempotency_key="k-dlq")
        self.assertEqual(replay_dlq.job_id, dlq_job.job_id)
        self.assertEqual(replay_dlq.state, JobState.DEAD_LETTER)
        self.assertEqual(len(queue.dlq_records()), 1)

        with self.assertRaises(DuplicateJobError):
            queue.enqueue("job-c1", {"order": 99}, now=6.0)

    def test_dlq_deduplication_and_payload_isolation(self) -> None:
        storage = QueueStorage()
        queue = JobQueue(storage=storage, default_visibility_timeout=5.0)
        raw_payload = {"nested": ["a"]}
        job = queue.enqueue("j-iso", raw_payload, max_attempts=1, now=0.0, idempotency_key="k-iso")
        raw_payload["nested"].append("mutated")

        j, l = queue.lease_next("w1", now=0.0)
        queue.nack(j.job_id, l.lease_id, l.fencing_token, now=1.0, error="bad")
        dup_rec = job.to_dead_letter(2.0, "bad-again")
        self.assertFalse(storage.record_dead_letter(dup_rec))
        self.assertEqual(len(storage.dlq_records()), 1)
        self.assertEqual(storage.dlq_records()[0].payload, {"nested": ["a"]})
''',
        },
    },
    {
        "task_id": "v2_02_fx_ledger",
        "issue": (
            "A multi-currency double-entry ledger exhibits three accounting and consistency bugs:\n"
            "1. Currencies with zero-decimal or three-decimal minor units are rounded to two decimal "
            "places, and multi-line foreign-currency entries that balance in their transaction "
            "currency either fail with UnbalancedEntryError or drift out of balance in base currency "
            "due to rounding and floating-point precision loss.\n"
            "2. Reversing a posted multi-currency entry after exchange rates change either fails with "
            "UnbalancedEntryError or leaves a non-zero base-currency residual, and the same entry "
            "can be reversed more than once.\n"
            "3. Reusing an idempotency key with modified lines silently returns the prior entry "
            "instead of raising DuplicatePostingError, a failed posting permanently consumes its "
            "idempotency key, and ledger reconciliation reports an unbalanced accounting equation "
            "on valid entries involving liabilities, equity, or revenue."
        ),
        "files": {
            "ledger/__init__.py": '''from ledger.accounts import Account, AccountRegistry, AccountType, UnknownAccountError
from ledger.currency import (
    CURRENCY_DECIMALS,
    ExchangeRateTable,
    MissingExchangeRateError,
    Money,
    UnsupportedCurrencyError,
    convert_money,
    quantize_amount,
)
from ledger.journal import (
    CurrencyMismatchError,
    DuplicatePostingError,
    EntryLine,
    JournalEntry,
    Ledger,
    ReversalError,
    UnbalancedEntryError,
)
from ledger.reconciler import ReconciliationReport, reconcile

__all__ = [
    "Account",
    "AccountRegistry",
    "AccountType",
    "CURRENCY_DECIMALS",
    "CurrencyMismatchError",
    "DuplicatePostingError",
    "EntryLine",
    "ExchangeRateTable",
    "JournalEntry",
    "Ledger",
    "MissingExchangeRateError",
    "Money",
    "ReconciliationReport",
    "ReversalError",
    "UnbalancedEntryError",
    "UnknownAccountError",
    "UnsupportedCurrencyError",
    "convert_money",
    "quantize_amount",
    "reconcile",
]
''',
            "ledger/currency.py": '''from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_EVEN


CURRENCY_DECIMALS: dict[str, int] = {
    "USD": 2,
    "EUR": 2,
    "GBP": 2,
    "CHF": 2,
    "JPY": 0,
    "KRW": 0,
    "BHD": 3,
    "KWD": 3,
}


class UnsupportedCurrencyError(ValueError):
    pass


class MissingExchangeRateError(KeyError):
    pass


def quantize_amount(amount: Decimal | int | str, currency: str) -> Decimal:
    """Quantize amount to the minor-unit precision of currency using ROUND_HALF_EVEN."""
    if currency not in CURRENCY_DECIMALS:
        raise UnsupportedCurrencyError(f"Unsupported currency: {currency!r}")
    dec = amount if isinstance(amount, Decimal) else Decimal(str(amount))
    return dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)


@dataclass(frozen=True)
class Money:
    amount: Decimal
    currency: str

    def __post_init__(self) -> None:
        quantized = quantize_amount(self.amount, self.currency)
        object.__setattr__(self, "amount", quantized)


class ExchangeRateTable:
    """Directed FX rate table with automatic inverse fallback."""

    def __init__(self) -> None:
        self._rates: dict[tuple[str, str], Decimal] = {}

    def set_rate(self, base: str, quote: str, rate: Decimal | int | str) -> None:
        if base not in CURRENCY_DECIMALS or quote not in CURRENCY_DECIMALS:
            raise UnsupportedCurrencyError(f"Unsupported currency pair {(base, quote)!r}")
        dec_rate = rate if isinstance(rate, Decimal) else Decimal(str(rate))
        if dec_rate <= 0:
            raise ValueError("Exchange rate must be positive")
        self._rates[(base, quote)] = dec_rate

    def get_rate(self, base: str, quote: str) -> Decimal:
        if base == quote:
            return Decimal("1")
        if (base, quote) in self._rates:
            return self._rates[(base, quote)]
        if (quote, base) in self._rates:
            return Decimal("1") / self._rates[(quote, base)]
        raise MissingExchangeRateError(f"No FX rate from {base} to {quote}")


def convert_money(money: Money, target_currency: str, rates: ExchangeRateTable) -> Money:
    if money.currency == target_currency:
        return money
    rate = rates.get_rate(money.currency, target_currency)
    raw = float(money.amount) * float(rate)
    return Money(Decimal(str(raw)), target_currency)
''',
            "ledger/accounts.py": '''from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import Enum

from ledger.currency import Money, quantize_amount


class UnknownAccountError(KeyError):
    pass


class AccountType(str, Enum):
    ASSET = "asset"
    LIABILITY = "liability"
    EQUITY = "equity"
    REVENUE = "revenue"
    EXPENSE = "expense"


DEBIT_NORMAL_TYPES = frozenset({AccountType.ASSET, AccountType.EXPENSE})
CREDIT_NORMAL_TYPES = frozenset({AccountType.LIABILITY, AccountType.EQUITY, AccountType.REVENUE})


@dataclass(frozen=True)
class Account:
    account_id: str
    currency: str
    account_type: AccountType

    def normal_sign(self, side: str) -> int:
        if side not in ("DEBIT", "CREDIT"):
            raise ValueError(f"Invalid posting side: {side!r}")
        return 1 if side == "DEBIT" else -1


class AccountRegistry:
    """Stores accounts and tracks both native-currency and base-currency balances."""

    def __init__(self, base_currency: str = "USD") -> None:
        self.base_currency = base_currency
        self._accounts: dict[str, Account] = {}
        self._native_balances: dict[str, Decimal] = {}
        self._base_balances: dict[str, Decimal] = {}

    def open_account(
        self,
        account_id: str,
        currency: str,
        account_type: AccountType,
    ) -> Account:
        if account_id in self._accounts:
            raise ValueError(f"Account {account_id!r} already exists")
        acc = Account(account_id=account_id, currency=currency, account_type=account_type)
        self._accounts[account_id] = acc
        self._native_balances[account_id] = quantize_amount(0, currency)
        self._base_balances[account_id] = quantize_amount(0, self.base_currency)
        return acc

    def get(self, account_id: str) -> Account:
        if account_id not in self._accounts:
            raise UnknownAccountError(f"Unknown account: {account_id!r}")
        return self._accounts[account_id]

    def all_accounts(self) -> list[Account]:
        return list(self._accounts.values())

    def apply_delta(self, account_id: str, side: str, money: Money, base_money: Money) -> None:
        acc = self.get(account_id)
        sign = acc.normal_sign(side)
        self._native_balances[account_id] = quantize_amount(
            self._native_balances[account_id] + sign * money.amount,
            acc.currency,
        )
        self._base_balances[account_id] = quantize_amount(
            self._base_balances[account_id] + sign * base_money.amount,
            self.base_currency,
        )

    def native_balance(self, account_id: str) -> Money:
        acc = self.get(account_id)
        return Money(self._native_balances[account_id], acc.currency)

    def base_balance(self, account_id: str) -> Decimal:
        self.get(account_id)
        return self._base_balances[account_id]
''',
            "ledger/journal.py": '''from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from ledger.accounts import AccountRegistry
from ledger.currency import ExchangeRateTable, Money, convert_money, quantize_amount


class UnbalancedEntryError(ValueError):
    pass


class DuplicatePostingError(ValueError):
    pass


class ReversalError(ValueError):
    pass


class CurrencyMismatchError(ValueError):
    pass


@dataclass(frozen=True)
class EntryLine:
    account_id: str
    side: str
    money: Money
    base_money: Money


@dataclass(frozen=True)
class JournalEntry:
    entry_id: str
    lines: tuple[EntryLine, ...]
    idempotency_key: str | None = None
    reversed_entry_id: str | None = None
    is_reversal: bool = False
    description: str = ""


class Ledger:
    """Double-entry multi-currency general ledger."""

    def __init__(
        self,
        base_currency: str = "USD",
        rates: ExchangeRateTable | None = None,
        accounts: AccountRegistry | None = None,
        fx_rounding_account_id: str | None = None,
    ) -> None:
        self.base_currency = base_currency
        self.rates = rates or ExchangeRateTable()
        self.accounts = accounts or AccountRegistry(base_currency=base_currency)
        self.fx_rounding_account_id = fx_rounding_account_id
        self._entries: dict[str, JournalEntry] = {}
        self._entry_order: list[str] = []
        self._idempotency: dict[str, tuple[tuple[tuple[str, str, Decimal, str], ...], JournalEntry | None]] = {}
        self._reversed_by: dict[str, str] = {}

    def entries(self) -> list[JournalEntry]:
        return [self._entries[eid] for eid in self._entry_order]

    def get_entry(self, entry_id: str) -> JournalEntry:
        return self._entries[entry_id]

    def _signature(
        self,
        lines: list[tuple[str, str, Money]],
    ) -> tuple[tuple[str, str, Decimal, str], ...]:
        return tuple((acc_id, side, money.amount, money.currency) for acc_id, side, money in lines)

    def _commit_entry(self, entry: JournalEntry) -> JournalEntry:
        self._entries[entry.entry_id] = entry
        self._entry_order.append(entry.entry_id)
        for line in entry.lines:
            self.accounts.apply_delta(line.account_id, line.side, line.money, line.base_money)
        return entry

    def post(
        self,
        entry_id: str,
        lines: list[tuple[str, str, Money]],
        *,
        idempotency_key: str | None = None,
        description: str = "",
    ) -> JournalEntry:
        if not lines:
            raise UnbalancedEntryError("Journal entry must have at least one line")

        sig = self._signature(lines)
        if idempotency_key is not None and idempotency_key in self._idempotency:
            _, existing_entry = self._idempotency[idempotency_key]
            if existing_entry is not None:
                return existing_entry
            raise DuplicatePostingError(f"Idempotency key {idempotency_key!r} already used")

        if idempotency_key is not None:
            self._idempotency[idempotency_key] = (sig, None)

        if entry_id in self._entries:
            raise DuplicatePostingError(f"Entry {entry_id!r} already exists")

        converted_lines: list[EntryLine] = []
        tx_currencies: set[str] = set()
        tx_debits = Decimal("0")
        tx_credits = Decimal("0")
        base_debits = quantize_amount(0, self.base_currency)
        base_credits = quantize_amount(0, self.base_currency)

        for acc_id, side, money in lines:
            acc = self.accounts.get(acc_id)
            if money.currency != acc.currency:
                raise CurrencyMismatchError(
                    f"Account {acc_id!r} requires {acc.currency}, got {money.currency}"
                )
            if money.amount <= 0:
                raise ValueError("Line amount must be strictly positive")
            if side not in ("DEBIT", "CREDIT"):
                raise ValueError(f"Invalid side {side!r}")

            base_money = convert_money(money, self.base_currency, self.rates)
            converted_lines.append(
                EntryLine(account_id=acc_id, side=side, money=money, base_money=base_money)
            )
            tx_currencies.add(money.currency)
            if side == "DEBIT":
                tx_debits += money.amount
                base_debits += base_money.amount
            else:
                tx_credits += money.amount
                base_credits += base_money.amount

        if (
            len(tx_currencies) == 1
            and next(iter(tx_currencies)) != self.base_currency
            and tx_debits == tx_credits
            and base_debits != base_credits
            and self.fx_rounding_account_id is not None
        ):
            rounding_acc = self.accounts.get(self.fx_rounding_account_id)
            if rounding_acc.currency != self.base_currency:
                raise CurrencyMismatchError(
                    f"FX rounding account must be in {self.base_currency}"
                )
            diff = abs(base_debits - base_credits)
            adj_side = "DEBIT" if base_debits > base_credits else "CREDIT"
            adj_money = Money(diff, self.base_currency)
            converted_lines.append(
                EntryLine(
                    account_id=self.fx_rounding_account_id,
                    side=adj_side,
                    money=adj_money,
                    base_money=adj_money,
                )
            )
            if adj_side == "DEBIT":
                base_debits += adj_money.amount
            else:
                base_credits += adj_money.amount

        if base_debits != base_credits:
            raise UnbalancedEntryError(
                f"Base currency debits ({base_debits}) != credits ({base_credits})"
            )

        entry = JournalEntry(
            entry_id=entry_id,
            lines=tuple(converted_lines),
            idempotency_key=idempotency_key,
            description=description,
        )
        if idempotency_key is not None:
            self._idempotency[idempotency_key] = (sig, entry)
        return self._commit_entry(entry)

    def reverse(
        self,
        entry_id: str,
        reversal_id: str,
        *,
        description: str = "",
    ) -> JournalEntry:
        if entry_id not in self._entries:
            raise KeyError(f"Unknown entry: {entry_id!r}")
        orig = self._entries[entry_id]
        raw_lines = [
            (
                line.account_id,
                "CREDIT" if line.side == "DEBIT" else "DEBIT",
                line.money,
            )
            for line in orig.lines
        ]
        rev = self.post(
            reversal_id,
            raw_lines,
            description=description or f"Reversal of {entry_id}",
        )
        updated = JournalEntry(
            entry_id=rev.entry_id,
            lines=rev.lines,
            reversed_entry_id=entry_id,
            is_reversal=True,
            description=rev.description,
        )
        self._entries[reversal_id] = updated
        self._reversed_by[entry_id] = reversal_id
        return updated
''',
            "ledger/reconciler.py": '''from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from ledger.accounts import AccountType
from ledger.currency import quantize_amount
from ledger.journal import Ledger


@dataclass(frozen=True)
class ReconciliationReport:
    total_base_debits: Decimal
    total_base_credits: Decimal
    assets: Decimal
    liabilities: Decimal
    equity: Decimal
    revenue: Decimal
    expenses: Decimal
    trial_balance_matched: bool
    accounting_equation_balanced: bool


def reconcile(ledger: Ledger) -> ReconciliationReport:
    zero = quantize_amount(0, ledger.base_currency)
    total_debits = zero
    total_credits = zero

    for entry in ledger.entries():
        for line in entry.lines:
            if line.side == "DEBIT":
                total_debits += line.money.amount
            else:
                total_credits += line.money.amount

    totals: dict[AccountType, Decimal] = {t: zero for t in AccountType}
    for acc in ledger.accounts.all_accounts():
        totals[acc.account_type] += ledger.accounts.native_balance(acc.account_id).amount

    assets = totals[AccountType.ASSET]
    liabilities = totals[AccountType.LIABILITY]
    equity = totals[AccountType.EQUITY]
    revenue = totals[AccountType.REVENUE]
    expenses = totals[AccountType.EXPENSE]

    trial_matched = total_debits == total_credits
    equation_balanced = assets == liabilities + equity + (revenue - expenses)

    return ReconciliationReport(
        total_base_debits=total_debits,
        total_base_credits=total_credits,
        assets=assets,
        liabilities=liabilities,
        equity=equity,
        revenue=revenue,
        expenses=expenses,
        trial_balance_matched=trial_matched,
        accounting_equation_balanced=equation_balanced,
    )
''',
            "tests/test_ledger.py": '''from __future__ import annotations

from decimal import Decimal
import unittest

from ledger import (
    AccountRegistry,
    AccountType,
    DuplicatePostingError,
    ExchangeRateTable,
    Ledger,
    Money,
    ReversalError,
    UnbalancedEntryError,
    convert_money,
    quantize_amount,
    reconcile,
)


class TestFXLedger(unittest.TestCase):
    def test_basic_same_currency_asset_transfer_balances(self) -> None:
        accounts = AccountRegistry("USD")
        accounts.open_account("cash", "USD", AccountType.ASSET)
        accounts.open_account("bank", "USD", AccountType.ASSET)
        ledger = Ledger("USD", accounts=accounts)

        ledger.post(
            "e1",
            [
                ("bank", "DEBIT", Money(Decimal("100.00"), "USD")),
                ("cash", "CREDIT", Money(Decimal("100.00"), "USD")),
            ],
        )
        self.assertEqual(accounts.native_balance("bank").amount, Decimal("100.00"))
        self.assertEqual(accounts.native_balance("cash").amount, Decimal("-100.00"))
        report = reconcile(ledger)
        self.assertTrue(report.trial_balance_matched)
        self.assertTrue(report.accounting_equation_balanced)

    def test_currency_minor_units_and_decimal_fx_precision(self) -> None:
        self.assertEqual(str(quantize_amount("1500", "JPY")), "1500")
        self.assertEqual(str(quantize_amount("1.235", "BHD")), "1.235")
        self.assertEqual(str(quantize_amount("1.2345", "BHD")), "1.234")

        rates = ExchangeRateTable()
        rates.set_rate("USD", "JPY", "150.125")
        converted_jpy = convert_money(Money(Decimal("100.00"), "USD"), "JPY", rates)
        self.assertEqual(str(converted_jpy.amount), "15012")
        self.assertEqual(converted_jpy.currency, "JPY")

        rates.set_rate("USD", "BHD", "0.377")
        converted_bhd = convert_money(Money(Decimal("10.00"), "USD"), "BHD", rates)
        self.assertEqual(str(converted_bhd.amount), "3.770")

        # Classic float precision hazard: 19.99 * 1.15 = 22.9885 -> 22.99; 0.1 + 0.2 exact
        rates.set_rate("EUR", "USD", "1.15")
        c = convert_money(Money(Decimal("10.01"), "EUR"), "USD", rates)
        self.assertEqual(c.amount, Decimal("11.51"))

    def test_single_foreign_currency_split_rounding_adjustment(self) -> None:
        rates = ExchangeRateTable()
        rates.set_rate("EUR", "USD", "1.085")
        accounts = AccountRegistry("USD")
        accounts.open_account("eur_ar", "EUR", AccountType.ASSET)
        accounts.open_account("eur_rev_a", "EUR", AccountType.REVENUE)
        accounts.open_account("eur_rev_b", "EUR", AccountType.REVENUE)
        accounts.open_account("fx_round", "USD", AccountType.EXPENSE)

        ledger = Ledger(
            base_currency="USD",
            rates=rates,
            accounts=accounts,
            fx_rounding_account_id="fx_round",
        )
        entry = ledger.post(
            "e-fx-split",
            [
                ("eur_ar", "DEBIT", Money(Decimal("10.02"), "EUR")),
                ("eur_rev_a", "CREDIT", Money(Decimal("5.01"), "EUR")),
                ("eur_rev_b", "CREDIT", Money(Decimal("5.01"), "EUR")),
            ],
        )
        self.assertEqual(len(entry.lines), 4)
        self.assertEqual(accounts.native_balance("fx_round").amount, Decimal("0.01"))
        report = reconcile(ledger)
        self.assertTrue(report.trial_balance_matched)
        self.assertTrue(report.accounting_equation_balanced)

    def test_reversal_after_fx_rate_change_preserves_original_base_amounts(self) -> None:
        rates = ExchangeRateTable()
        rates.set_rate("EUR", "USD", "1.10")
        accounts = AccountRegistry("USD")
        accounts.open_account("eur_cash", "EUR", AccountType.ASSET)
        accounts.open_account("usd_rev", "USD", AccountType.REVENUE)
        ledger = Ledger("USD", rates=rates, accounts=accounts)

        ledger.post(
            "e1",
            [
                ("eur_cash", "DEBIT", Money(Decimal("100.00"), "EUR")),
                ("usd_rev", "CREDIT", Money(Decimal("110.00"), "USD")),
            ],
        )
        rates.set_rate("EUR", "USD", "1.25")
        rev = ledger.reverse("e1", "r1")
        self.assertTrue(rev.is_reversal)
        self.assertEqual(rev.reversed_entry_id, "e1")

        self.assertEqual(accounts.native_balance("eur_cash").amount, Decimal("0.00"))
        self.assertEqual(accounts.base_balance("eur_cash"), Decimal("0.00"))
        self.assertEqual(accounts.native_balance("usd_rev").amount, Decimal("0.00"))
        self.assertEqual(accounts.base_balance("usd_rev"), Decimal("0.00"))
        report = reconcile(ledger)
        self.assertTrue(report.trial_balance_matched)
        self.assertTrue(report.accounting_equation_balanced)

    def test_double_reversal_and_reversing_reversal_rejected(self) -> None:
        accounts = AccountRegistry("USD")
        accounts.open_account("cash", "USD", AccountType.ASSET)
        accounts.open_account("rev", "USD", AccountType.REVENUE)
        ledger = Ledger("USD", accounts=accounts)
        ledger.post(
            "e1",
            [
                ("cash", "DEBIT", Money(Decimal("50.00"), "USD")),
                ("rev", "CREDIT", Money(Decimal("50.00"), "USD")),
            ],
        )
        ledger.reverse("e1", "r1")
        with self.assertRaises(ReversalError):
            ledger.reverse("e1", "r2")
        with self.assertRaises(ReversalError):
            ledger.reverse("r1", "r3")

    def test_idempotency_replay_conflict_and_failed_post_recovery(self) -> None:
        accounts = AccountRegistry("USD")
        accounts.open_account("cash", "USD", AccountType.ASSET)
        accounts.open_account("liab", "USD", AccountType.LIABILITY)
        ledger = Ledger("USD", accounts=accounts)

        with self.assertRaises(UnbalancedEntryError):
            ledger.post(
                "e-bad",
                [
                    ("cash", "DEBIT", Money(Decimal("50.00"), "USD")),
                    ("liab", "CREDIT", Money(Decimal("40.00"), "USD")),
                ],
                idempotency_key="pay-1",
            )

        committed = ledger.post(
            "e-good",
            [
                ("cash", "DEBIT", Money(Decimal("50.00"), "USD")),
                ("liab", "CREDIT", Money(Decimal("50.00"), "USD")),
            ],
            idempotency_key="pay-1",
        )
        replayed = ledger.post(
            "e-good-retry",
            [
                ("cash", "DEBIT", Money(Decimal("50.00"), "USD")),
                ("liab", "CREDIT", Money(Decimal("50.00"), "USD")),
            ],
            idempotency_key="pay-1",
        )
        self.assertEqual(replayed.entry_id, committed.entry_id)
        self.assertEqual(accounts.native_balance("cash").amount, Decimal("50.00"))
        self.assertEqual(accounts.native_balance("liab").amount, Decimal("50.00"))

        with self.assertRaises(DuplicatePostingError):
            ledger.post(
                "e-conflict",
                [
                    ("cash", "DEBIT", Money(Decimal("60.00"), "USD")),
                    ("liab", "CREDIT", Money(Decimal("60.00"), "USD")),
                ],
                idempotency_key="pay-1",
            )

    def test_reconcile_across_all_account_types_and_currencies(self) -> None:
        rates = ExchangeRateTable()
        rates.set_rate("JPY", "USD", "0.01")
        rates.set_rate("BHD", "USD", "2.65")
        accounts = AccountRegistry("USD")
        accounts.open_account("usd_cash", "USD", AccountType.ASSET)
        accounts.open_account("jpy_cash", "JPY", AccountType.ASSET)
        accounts.open_account("ap_liab", "USD", AccountType.LIABILITY)
        accounts.open_account("cap_eq", "USD", AccountType.EQUITY)
        accounts.open_account("bhd_rev", "BHD", AccountType.REVENUE)
        accounts.open_account("usd_exp", "USD", AccountType.EXPENSE)

        ledger = Ledger("USD", rates=rates, accounts=accounts)
        ledger.post(
            "e-cap",
            [
                ("usd_cash", "DEBIT", Money(Decimal("1000.00"), "USD")),
                ("cap_eq", "CREDIT", Money(Decimal("1000.00"), "USD")),
            ],
        )
        ledger.post(
            "e-rev",
            [
                ("jpy_cash", "DEBIT", Money(Decimal("26500"), "JPY")),
                ("bhd_rev", "CREDIT", Money(Decimal("100.000"), "BHD")),
            ],
        )
        ledger.post(
            "e-exp",
            [
                ("usd_exp", "DEBIT", Money(Decimal("45.00"), "USD")),
                ("ap_liab", "CREDIT", Money(Decimal("45.00"), "USD")),
            ],
        )
        report = reconcile(ledger)
        self.assertTrue(report.trial_balance_matched)
        self.assertTrue(report.accounting_equation_balanced)
        self.assertEqual(report.assets, Decimal("1265.00"))
        self.assertEqual(report.liabilities, Decimal("45.00"))
        self.assertEqual(report.equity, Decimal("1000.00"))
        self.assertEqual(report.revenue, Decimal("265.00"))
        self.assertEqual(report.expenses, Decimal("45.00"))
''',
        },
    },
    {
        "task_id": "v2_03_build_cache",
        "issue": (
            "An incremental build cache exhibits three graph scheduling and invalidation bugs:\n"
            "1. Cyclic dependency graphs silently pass without raising CircularDependencyError, and "
            "requesting multiple top-level targets that share a common dependency executes the shared "
            "dependency multiple times in a single build.\n"
            "2. Updating a dependency's source files or build parameters fails to invalidate and "
            "rebuild downstream targets, and reverting a modified dependency back to an earlier "
            "cached state causes downstream targets to either rebuild unnecessarily or read stale "
            "artifacts from the newer revision.\n"
            "3. Different dependency artifact mappings whose concatenated key-value bytes coincide "
            "collide in cache digests instead of triggering distinct builds."
        ),
        "files": {
            "buildcache/__init__.py": '''from buildcache.digest import compute_target_digest, hash_bytes, hash_outputs
from buildcache.graph import (
    CircularDependencyError,
    DependencyGraph,
    TargetSpec,
    UnknownTargetError,
)
from buildcache.runner import BuildContext, BuildReport, BuildRunner
from buildcache.store import ArtifactStore, CacheEntry

__all__ = [
    "ArtifactStore",
    "BuildContext",
    "BuildReport",
    "BuildRunner",
    "CacheEntry",
    "CircularDependencyError",
    "DependencyGraph",
    "TargetSpec",
    "UnknownTargetError",
    "compute_target_digest",
    "hash_bytes",
    "hash_outputs",
]
''',
            "buildcache/graph.py": '''from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable


class CircularDependencyError(ValueError):
    pass


class UnknownTargetError(KeyError):
    pass


@dataclass(frozen=True)
class TargetSpec:
    name: str
    build_fn: Callable[[Any], dict[str, bytes]]
    deps: tuple[str, ...] = ()
    inputs: tuple[str, ...] = ()
    params: dict[str, str] = field(default_factory=dict)


class DependencyGraph:
    """Directed dependency graph supporting multi-root topological ordering."""

    def __init__(self) -> None:
        self._targets: dict[str, TargetSpec] = {}

    def add_target(self, spec: TargetSpec) -> None:
        if spec.name in self._targets:
            raise ValueError(f"Duplicate target {spec.name!r}")
        self._targets[spec.name] = spec

    def get(self, name: str) -> TargetSpec:
        if name not in self._targets:
            raise UnknownTargetError(f"Unknown target {name!r}")
        return self._targets[name]

    def topological_order(self, roots: list[str] | str) -> list[str]:
        root_list = [roots] if isinstance(roots, str) else list(roots)
        visited: set[str] = set()
        stack: set[str] = set()
        order: list[str] = []

        def visit(node: str) -> None:
            if node in visited:
                return
            if node in stack:
                raise CircularDependencyError(f"Circular dependency detected at {node!r}")
            visited.add(node)
            stack.add(node)
            spec = self.get(node)
            for dep in spec.deps:
                visit(dep)
            stack.remove(node)
            order.append(node)

        for root in root_list:
            visit(root)
        return order
''',
            "buildcache/digest.py": '''from __future__ import annotations

import hashlib


def hash_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def hash_outputs(outputs: dict[str, bytes]) -> str:
    h = hashlib.sha256()
    for name, content in outputs.items():
        h.update(name.encode("utf-8"))
        h.update(content)
    return h.hexdigest()


def compute_target_digest(
    target_name: str,
    inputs: dict[str, bytes],
    dep_output_digests: dict[str, str],
    params: dict[str, str],
) -> str:
    h = hashlib.sha256()
    h.update(target_name.encode("utf-8"))
    for path in sorted(inputs):
        h.update(b"IN")
        h.update(path.encode("utf-8"))
        h.update(inputs[path])
    for dep in sorted(dep_output_digests):
        h.update(b"DEP")
        h.update(dep.encode("utf-8"))
    return h.hexdigest()
''',
            "buildcache/store.py": '''from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class CacheEntry:
    target: str
    input_digest: str
    output_digest: str
    outputs: dict[str, bytes]


class ArtifactStore:
    """Stores source file contents and content-addressed build artifacts."""

    def __init__(self) -> None:
        self._sources: dict[str, bytes] = {}
        self._latest: dict[str, CacheEntry] = {}

    def set_source(self, path: str, content: bytes) -> None:
        self._sources[path] = content

    def get_source(self, path: str) -> bytes:
        if path not in self._sources:
            raise FileNotFoundError(f"Source file not found: {path!r}")
        return self._sources[path]

    def get(self, target: str, input_digest: str) -> CacheEntry | None:
        entry = self._latest.get(target)
        if entry is None or entry.input_digest != input_digest:
            return None
        return CacheEntry(
            target=entry.target,
            input_digest=entry.input_digest,
            output_digest=entry.output_digest,
            outputs=entry.outputs,
        )

    def get_latest(self, target: str) -> CacheEntry | None:
        return self._latest.get(target)

    def put(self, entry: CacheEntry) -> None:
        self._latest[entry.target] = CacheEntry(
            target=entry.target,
            input_digest=entry.input_digest,
            output_digest=entry.output_digest,
            outputs=dict(entry.outputs),
        )
''',
            "buildcache/runner.py": '''from __future__ import annotations

from dataclasses import dataclass

from buildcache.digest import compute_target_digest, hash_outputs
from buildcache.graph import DependencyGraph, TargetSpec, UnknownTargetError
from buildcache.store import ArtifactStore, CacheEntry


@dataclass
class BuildReport:
    built: list[str]
    cached: list[str]
    outputs: dict[str, dict[str, bytes]]


class BuildContext:
    """Provides isolated access to declared sources and built dependency artifacts."""

    def __init__(
        self,
        spec: TargetSpec,
        store: ArtifactStore,
        dep_outputs: dict[str, dict[str, bytes]],
    ) -> None:
        self._spec = spec
        self._store = store
        self._dep_outputs = dep_outputs

    def read_source(self, path: str) -> bytes:
        if path not in self._spec.inputs:
            raise FileNotFoundError(f"Undeclared input {path!r} for target {self._spec.name!r}")
        return self._store.get_source(path)

    def read_dep(self, dep_name: str, artifact: str) -> bytes:
        if dep_name not in self._spec.deps:
            raise UnknownTargetError(
                f"Undeclared dependency {dep_name!r} for target {self._spec.name!r}"
            )
        artifacts = self._dep_outputs.get(dep_name, {})
        if artifact not in artifacts:
            raise FileNotFoundError(f"Artifact {artifact!r} not produced by {dep_name!r}")
        return artifacts[artifact]


class BuildRunner:
    """Executes incremental builds across a dependency graph."""

    def __init__(self, graph: DependencyGraph, store: ArtifactStore) -> None:
        self.graph = graph
        self.store = store

    def build(self, targets: list[str] | str) -> BuildReport:
        roots = [targets] if isinstance(targets, str) else list(targets)
        built: list[str] = []
        cached: list[str] = []
        all_outputs: dict[str, dict[str, bytes]] = {}

        for root in roots:
            order = self.graph.topological_order(root)
            for name in order:
                spec = self.graph.get(name)
                sources = {path: self.store.get_source(path) for path in spec.inputs}
                dep_digests: dict[str, str] = {}
                dep_outputs: dict[str, dict[str, bytes]] = {}
                for dep in spec.deps:
                    dep_entry = self.store.get_latest(dep)
                    if dep_entry is None:
                        raise RuntimeError(f"Dependency {dep!r} has no build entry")
                    dep_digests[dep] = dep_entry.output_digest
                    dep_outputs[dep] = dict(dep_entry.outputs)

                input_digest = compute_target_digest(
                    spec.name,
                    sources,
                    dep_digests,
                    spec.params,
                )
                hit = self.store.get(spec.name, input_digest)
                if hit is not None:
                    cached.append(spec.name)
                    all_outputs[spec.name] = dict(hit.outputs)
                    continue

                ctx = BuildContext(spec, self.store, dep_outputs)
                produced = spec.build_fn(ctx)
                out_digest = hash_outputs(produced)
                entry = CacheEntry(
                    target=spec.name,
                    input_digest=input_digest,
                    output_digest=out_digest,
                    outputs=dict(produced),
                )
                self.store.put(entry)
                built.append(spec.name)
                all_outputs[spec.name] = dict(produced)

        return BuildReport(built=built, cached=cached, outputs=all_outputs)
''',
            "tests/test_buildcache.py": '''from __future__ import annotations

import unittest

from buildcache import (
    ArtifactStore,
    CircularDependencyError,
    DependencyGraph,
    BuildRunner,
    TargetSpec,
)


class TestBuildCache(unittest.TestCase):
    def test_basic_linear_build_and_cache_hit(self) -> None:
        store = ArtifactStore()
        store.set_source("a.txt", b"hello")
        graph = DependencyGraph()
        calls = {"a": 0, "b": 0}

        def build_a(ctx):
            calls["a"] += 1
            return {"a.o": ctx.read_source("a.txt").upper()}

        def build_b(ctx):
            calls["b"] += 1
            return {"b.bin": b"B:" + ctx.read_dep("A", "a.o")}

        graph.add_target(TargetSpec("A", build_a, inputs=("a.txt",)))
        graph.add_target(TargetSpec("B", build_b, deps=("A",)))

        runner = BuildRunner(graph, store)
        r1 = runner.build("B")
        self.assertEqual(r1.built, ["A", "B"])
        self.assertEqual(r1.outputs["B"]["b.bin"], b"B:HELLO")

        r2 = runner.build("B")
        self.assertEqual(r2.built, [])
        self.assertEqual(r2.cached, ["A", "B"])
        self.assertEqual(calls, {"a": 1, "b": 1})

    def test_cycle_detection_raises_error_while_diamonds_succeed(self) -> None:
        cyclic = DependencyGraph()
        cyclic.add_target(TargetSpec("A", lambda ctx: {}, deps=("B",)))
        cyclic.add_target(TargetSpec("B", lambda ctx: {}, deps=("C",)))
        cyclic.add_target(TargetSpec("C", lambda ctx: {}, deps=("A",)))
        with self.assertRaises(CircularDependencyError):
            cyclic.topological_order("A")

        diamond = DependencyGraph()
        diamond.add_target(TargetSpec("A", lambda ctx: {}))
        diamond.add_target(TargetSpec("B", lambda ctx: {}, deps=("A",)))
        diamond.add_target(TargetSpec("C", lambda ctx: {}, deps=("A",)))
        diamond.add_target(TargetSpec("D", lambda ctx: {}, deps=("B", "C")))
        order = diamond.topological_order("D")
        self.assertEqual(len(order), 4)
        self.assertLess(order.index("A"), order.index("B"))
        self.assertLess(order.index("A"), order.index("C"))
        self.assertLess(order.index("B"), order.index("D"))
        self.assertLess(order.index("C"), order.index("D"))

    def test_diamond_and_multi_root_build_executes_shared_dep_once(self) -> None:
        store = ArtifactStore()
        store.set_source("leaf.c", b"v1")
        graph = DependencyGraph()
        counts = {"A": 0, "B": 0, "C": 0, "D1": 0, "D2": 0}

        def mk_a(ctx):
            counts["A"] += 1
            return {"a.o": b"A(" + ctx.read_source("leaf.c") + b")"}

        def mk_b(ctx):
            counts["B"] += 1
            return {"b.o": b"B[" + ctx.read_dep("A", "a.o") + b"]"}

        def mk_c(ctx):
            counts["C"] += 1
            return {"c.o": b"C[" + ctx.read_dep("A", "a.o") + b"]"}

        def mk_d1(ctx):
            counts["D1"] += 1
            return {"d1.bin": ctx.read_dep("B", "b.o") + b"+" + ctx.read_dep("C", "c.o")}

        def mk_d2(ctx):
            counts["D2"] += 1
            return {"d2.bin": ctx.read_dep("A", "a.o") + b"!" + ctx.read_dep("C", "c.o")}

        graph.add_target(TargetSpec("A", mk_a, inputs=("leaf.c",)))
        graph.add_target(TargetSpec("B", mk_b, deps=("A",)))
        graph.add_target(TargetSpec("C", mk_c, deps=("A",)))
        graph.add_target(TargetSpec("D1", mk_d1, deps=("B", "C")))
        graph.add_target(TargetSpec("D2", mk_d2, deps=("A", "C")))

        runner = BuildRunner(graph, store)
        r1 = runner.build(["D1", "D2"])
        self.assertEqual(counts, {"A": 1, "B": 1, "C": 1, "D1": 1, "D2": 1})
        self.assertEqual(r1.built.count("A"), 1)
        self.assertEqual(r1.outputs["D1"]["d1.bin"], b"B[A(v1)]+C[A(v1)]")

        store.set_source("leaf.c", b"v2")
        r2 = runner.build("D1")
        self.assertEqual(set(r2.built), {"A", "B", "C", "D1"})
        self.assertEqual(r2.outputs["D1"]["d1.bin"], b"B[A(v2)]+C[A(v2)]")

    def test_revert_to_earlier_version_hits_cache_with_consistent_outputs(self) -> None:
        store = ArtifactStore()
        store.set_source("a.in", b"v1")
        graph = DependencyGraph()
        builds = {"A": 0, "B": 0}

        def build_a(ctx):
            builds["A"] += 1
            return {"out": b"A=" + ctx.read_source("a.in")}

        def build_b(ctx):
            builds["B"] += 1
            return {"out": b"B(" + ctx.read_dep("A", "out") + b")"}

        graph.add_target(TargetSpec("A", build_a, inputs=("a.in",)))
        graph.add_target(TargetSpec("B", build_b, deps=("A",)))
        runner = BuildRunner(graph, store)

        r_v1 = runner.build("B")
        self.assertEqual(r_v1.outputs["B"]["out"], b"B(A=v1)")
        self.assertEqual(builds, {"A": 1, "B": 1})

        store.set_source("a.in", b"v2")
        r_v2 = runner.build("B")
        self.assertEqual(r_v2.outputs["B"]["out"], b"B(A=v2)")
        self.assertEqual(builds, {"A": 2, "B": 2})

        store.set_source("a.in", b"v1")
        r_revert = runner.build("B")
        self.assertEqual(r_revert.built, [])
        self.assertEqual(r_revert.cached, ["A", "B"])
        self.assertEqual(r_revert.outputs["B"]["out"], b"B(A=v1)")
        self.assertEqual(builds, {"A": 2, "B": 2})

    def test_parameter_change_invalidates_target_and_dependents(self) -> None:
        store = ArtifactStore()
        store.set_source("src.py", b"code")
        params_a = {"opt": "0"}
        graph = DependencyGraph()

        def build_a(ctx):
            return {"a.out": f"opt={params_a['opt']}".encode()}

        def build_b(ctx):
            return {"b.out": b"wrapped:" + ctx.read_dep("A", "a.out")}

        graph.add_target(TargetSpec("A", build_a, inputs=("src.py",), params=params_a))
        graph.add_target(TargetSpec("B", build_b, deps=("A",)))
        runner = BuildRunner(graph, store)

        r1 = runner.build("B")
        self.assertEqual(r1.outputs["B"]["b.out"], b"wrapped:opt=0")

        params_a["opt"] = "2"
        r2 = runner.build("B")
        self.assertEqual(r2.built, ["A", "B"])
        self.assertEqual(r2.outputs["B"]["b.out"], b"wrapped:opt=2")

    def test_artifact_key_value_boundary_collision_and_isolation(self) -> None:
        store = ArtifactStore()
        store.set_source("flag", b"1")
        graph = DependencyGraph()
        b_runs = [0]

        def a_fn(ctx):
            if ctx.read_source("flag") == b"1":
                return {"ab": b"c"}
            return {"a": b"bc"}

        def b_fn(ctx):
            b_runs[0] += 1
            try:
                return {"res": b"1:" + ctx.read_dep("A", "ab")}
            except FileNotFoundError:
                return {"res": b"2:" + ctx.read_dep("A", "a")}

        graph.add_target(TargetSpec("A", a_fn, inputs=("flag",)))
        graph.add_target(TargetSpec("B", b_fn, deps=("A",)))
        runner = BuildRunner(graph, store)

        r1 = runner.build("B")
        self.assertEqual(r1.outputs["B"]["res"], b"1:c")
        r1.outputs["B"]["res"] = b"tampered"

        r1_again = runner.build("B")
        self.assertEqual(r1_again.outputs["B"]["res"], b"1:c")
        self.assertEqual(b_runs[0], 1)

        store.set_source("flag", b"2")
        r2 = runner.build("B")
        self.assertEqual(r2.built, ["A", "B"])
        self.assertEqual(r2.outputs["B"]["res"], b"2:bc")
        self.assertEqual(b_runs[0], 2)

    def test_failed_build_does_not_pollute_cache(self) -> None:
        store = ArtifactStore()
        store.set_source("x.in", b"ok")
        graph = DependencyGraph()
        should_fail = [True]

        def build_x(ctx):
            if should_fail[0]:
                raise RuntimeError("compile error")
            return {"x.o": ctx.read_source("x.in")}

        graph.add_target(TargetSpec("X", build_x, inputs=("x.in",)))
        runner = BuildRunner(graph, store)

        with self.assertRaises(RuntimeError):
            runner.build("X")
        should_fail[0] = False
        res = runner.build("X")
        self.assertEqual(res.built, ["X"])
        self.assertEqual(res.outputs["X"]["x.o"], b"ok")
''',
        },
    },
    {
        "task_id": "v2_04_query_migrator",
        "issue": (
            "A schema-aware query filter and migration engine exhibits three compatibility and "
            "evaluation bugs:\n"
            "1. Queries over nullable fields produce incorrect matches when negated or combined with "
            "logical operators, and inequality or ordering checks on missing values either crash "
            "or treat unknown comparisons as true.\n"
            "2. Filtering records across multi-step schema migrations (with field renames, type "
            "casts, and dropped fields) either rejects valid legacy queries before rewriting, fails "
            "to rewrite nested expressions and literal values, or fails to raise "
            "SchemaCompatibilityError when querying a dropped field.\n"
            "3. Schema validation accepts boolean values as integers, rejects valid list-membership "
            "or collection-contains queries, and record migration fails to chain multi-hop steps "
            "without mutating caller inputs."
        ),
        "files": {
            "queryeng/__init__.py": '''from queryeng.ast_nodes import (
    Comparison,
    Expr,
    FieldRef,
    IsNull,
    Literal,
    LogicalOp,
    NotOp,
    validate_expr,
)
from queryeng.evaluator import eval_tri, evaluate, filter_records
from queryeng.migrator import (
    AddField,
    CastField,
    DropField,
    MigrationStep,
    Migrator,
    RenameField,
)
from queryeng.schema import (
    FieldDef,
    FieldType,
    QueryTypeError,
    SchemaCompatibilityError,
    SchemaVersion,
    UnknownFieldError,
    is_value_of_type,
)

__all__ = [
    "AddField",
    "CastField",
    "Comparison",
    "DropField",
    "Expr",
    "FieldDef",
    "FieldRef",
    "FieldType",
    "IsNull",
    "Literal",
    "LogicalOp",
    "MigrationStep",
    "Migrator",
    "NotOp",
    "QueryTypeError",
    "RenameField",
    "SchemaCompatibilityError",
    "SchemaVersion",
    "UnknownFieldError",
    "eval_tri",
    "evaluate",
    "filter_records",
    "is_value_of_type",
    "validate_expr",
]
''',
            "queryeng/schema.py": '''from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any


class SchemaCompatibilityError(ValueError):
    pass


class UnknownFieldError(KeyError):
    pass


class QueryTypeError(TypeError):
    pass


class FieldType(str, Enum):
    INT = "int"
    FLOAT = "float"
    STR = "str"
    BOOL = "bool"
    LIST_STR = "list_str"


def is_value_of_type(value: Any, field_type: FieldType) -> bool:
    if field_type == FieldType.INT:
        return isinstance(value, int)
    if field_type == FieldType.FLOAT:
        return isinstance(value, (int, float))
    if field_type == FieldType.STR:
        return isinstance(value, str)
    if field_type == FieldType.BOOL:
        return isinstance(value, bool)
    if field_type == FieldType.LIST_STR:
        return isinstance(value, list) and all(isinstance(item, str) for item in value)
    return False


@dataclass(frozen=True)
class FieldDef:
    name: str
    field_type: FieldType
    nullable: bool = False
    default: Any = None


@dataclass(frozen=True)
class SchemaVersion:
    version: int
    fields: dict[str, FieldDef]

    def get_field(self, name: str) -> FieldDef:
        if name not in self.fields:
            raise UnknownFieldError(f"Unknown field {name!r} in schema v{self.version}")
        return self.fields[name]

    def validate_record(self, record: dict[str, Any]) -> dict[str, Any]:
        for fname, fdef in self.fields.items():
            val = record.get(fname)
            if val is None:
                if not fdef.nullable:
                    raise QueryTypeError(f"Field {fname!r} is not nullable in v{self.version}")
            elif not is_value_of_type(val, fdef.field_type):
                raise QueryTypeError(
                    f"Field {fname!r} expected {fdef.field_type.value}, got {type(val).__name__}"
                )
        return dict(record)
''',
            "queryeng/ast_nodes.py": '''from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Union

from queryeng.schema import FieldType, QueryTypeError, SchemaVersion, is_value_of_type


@dataclass(frozen=True)
class Literal:
    value: Any


@dataclass(frozen=True)
class FieldRef:
    name: str


@dataclass(frozen=True)
class Comparison:
    op: str
    field: FieldRef
    value: Literal


@dataclass(frozen=True)
class LogicalOp:
    op: str
    children: tuple[Expr, ...]


@dataclass(frozen=True)
class NotOp:
    child: Expr


@dataclass(frozen=True)
class IsNull:
    field: FieldRef
    negated: bool = False


Expr = Union[Comparison, LogicalOp, NotOp, IsNull]

VALID_COMPARISON_OPS = frozenset({"==", "!=", "<", "<=", ">", ">=", "in", "contains"})


def validate_expr(expr: Expr, schema: SchemaVersion) -> None:
    if isinstance(expr, IsNull):
        schema.get_field(expr.field.name)
        return
    if isinstance(expr, NotOp):
        validate_expr(expr.child, schema)
        return
    if isinstance(expr, LogicalOp):
        if expr.op not in ("AND", "OR") or not expr.children:
            raise ValueError(f"Invalid logical operator: {expr.op!r}")
        for child in expr.children:
            validate_expr(child, schema)
        return
    if isinstance(expr, Comparison):
        if expr.op not in VALID_COMPARISON_OPS:
            raise ValueError(f"Unsupported comparison op: {expr.op!r}")
        fdef = schema.get_field(expr.field.name)
        val = expr.value.value
        if val is None:
            return
        if expr.op in ("<", "<=", ">", ">=") and fdef.field_type in (
            FieldType.BOOL,
            FieldType.LIST_STR,
        ):
            raise QueryTypeError(
                f"Ordering op {expr.op!r} not valid for {fdef.field_type.value}"
            )
        if not is_value_of_type(val, fdef.field_type):
            raise QueryTypeError(
                f"Expected {fdef.field_type.value} for {expr.field.name!r}, got {type(val).__name__}"
            )
        return
    raise TypeError(f"Unsupported expression node: {type(expr).__name__}")
''',
            "queryeng/migrator.py": '''from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any, Union

from queryeng.ast_nodes import Comparison, Expr, FieldRef, IsNull, Literal, LogicalOp, NotOp
from queryeng.schema import FieldDef, FieldType, SchemaCompatibilityError, SchemaVersion


@dataclass(frozen=True)
class RenameField:
    old_name: str
    new_name: str


@dataclass(frozen=True)
class AddField:
    field_def: FieldDef


@dataclass(frozen=True)
class DropField:
    name: str


@dataclass(frozen=True)
class CastField:
    name: str
    from_type: FieldType
    to_type: FieldType


MigrationOp = Union[RenameField, AddField, DropField, CastField]


@dataclass(frozen=True)
class MigrationStep:
    from_version: int
    to_version: int
    operations: tuple[MigrationOp, ...]


def _cast_value(value: Any, from_type: FieldType, to_type: FieldType) -> Any:
    if value is None or from_type == to_type:
        return value
    if from_type == FieldType.STR and to_type == FieldType.INT:
        return int(value)
    if from_type == FieldType.INT and to_type == FieldType.STR:
        return str(value)
    if from_type == FieldType.INT and to_type == FieldType.FLOAT:
        return float(value)
    if from_type == FieldType.STR and to_type == FieldType.FLOAT:
        return float(value)
    if from_type == FieldType.BOOL and to_type == FieldType.STR:
        return "true" if value else "false"
    raise SchemaCompatibilityError(
        f"Unsupported cast from {from_type.value} to {to_type.value}"
    )


class Migrator:
    """Manages sequential schema evolution, record upgrades, and query AST rewriting."""

    def __init__(self, base_schema: SchemaVersion) -> None:
        self._schemas: dict[int, SchemaVersion] = {base_schema.version: base_schema}
        self._steps: dict[tuple[int, int], MigrationStep] = {}

    def add_step(self, step: MigrationStep) -> SchemaVersion:
        if step.from_version not in self._schemas:
            raise SchemaCompatibilityError(
                f"Missing source schema v{step.from_version}"
            )
        if step.to_version != step.from_version + 1:
            raise SchemaCompatibilityError("Migration steps must increment version by 1")
        src = self._schemas[step.from_version]
        fields = dict(src.fields)
        for op in step.operations:
            if isinstance(op, RenameField):
                fdef = fields.pop(op.old_name)
                fields[op.new_name] = FieldDef(
                    name=op.new_name,
                    field_type=fdef.field_type,
                    nullable=fdef.nullable,
                    default=fdef.default,
                )
            elif isinstance(op, AddField):
                fields[op.field_def.name] = op.field_def
            elif isinstance(op, DropField):
                fields.pop(op.name)
            elif isinstance(op, CastField):
                fdef = fields[op.name]
                fields[op.name] = FieldDef(
                    name=fdef.name,
                    field_type=op.to_type,
                    nullable=fdef.nullable,
                    default=_cast_value(fdef.default, op.from_type, op.to_type),
                )
        new_schema = SchemaVersion(version=step.to_version, fields=fields)
        self._schemas[step.to_version] = new_schema
        self._steps[(step.from_version, step.to_version)] = step
        return new_schema

    def get_schema(self, version: int) -> SchemaVersion:
        if version not in self._schemas:
            raise SchemaCompatibilityError(f"Unknown schema version v{version}")
        return self._schemas[version]

    def _apply_step_to_record(self, rec: dict[str, Any], step: MigrationStep) -> dict[str, Any]:
        for op in step.operations:
            if isinstance(op, RenameField):
                if op.old_name in rec:
                    rec[op.new_name] = rec.pop(op.old_name)
            elif isinstance(op, AddField):
                if op.field_def.name not in rec:
                    rec[op.field_def.name] = copy.deepcopy(op.field_def.default)
            elif isinstance(op, DropField):
                rec.pop(op.name, None)
            elif isinstance(op, CastField):
                if op.name in rec:
                    rec[op.name] = _cast_value(rec[op.name], op.from_type, op.to_type)
        return rec

    def migrate_record(
        self,
        record: dict[str, Any],
        from_version: int,
        to_version: int,
    ) -> dict[str, Any]:
        step = self._steps.get((from_version, to_version))
        if step is None:
            raise SchemaCompatibilityError(
                f"No direct migration from v{from_version} to v{to_version}"
            )
        return self._apply_step_to_record(record, step)

    def _apply_step_to_expr(self, expr: Expr, step: MigrationStep) -> Expr:
        if not isinstance(expr, Comparison):
            return expr
        target_field = expr.field.name
        for op in step.operations:
            if isinstance(op, RenameField) and target_field == op.old_name:
                target_field = op.new_name
        return Comparison(op=expr.op, field=FieldRef(target_field), value=expr.value)

    def migrate_expr(self, expr: Expr, from_version: int, to_version: int) -> Expr:
        if from_version == to_version:
            return expr
        if from_version > to_version:
            raise SchemaCompatibilityError("Backward query migration is not supported")
        current = expr
        for v in range(from_version, to_version):
            step = self._steps[(v, v + 1)]
            current = self._apply_step_to_expr(current, step)
        return current
''',
            "queryeng/evaluator.py": '''from __future__ import annotations

from typing import Any

from queryeng.ast_nodes import (
    Comparison,
    Expr,
    IsNull,
    LogicalOp,
    NotOp,
    validate_expr,
)
from queryeng.migrator import Migrator
from queryeng.schema import SchemaVersion


def eval_tri(expr: Expr, record: dict[str, Any]) -> bool | None:
    """Evaluate expression using SQL-style three-valued logic (True, False, None=UNKNOWN).

    Comparisons involving None values evaluate to None (unknown).
    Kleene truth tables govern AND, OR, and NOT propagation.
    """
    if isinstance(expr, IsNull):
        val = record.get(expr.field.name)
        is_null = val is None
        return (not is_null) if expr.negated else is_null

    if isinstance(expr, NotOp):
        return not eval_tri(expr.child, record)

    if isinstance(expr, LogicalOp):
        results = [eval_tri(child, record) for child in expr.children]
        if expr.op == "AND":
            return all(results)
        return any(results)

    if isinstance(expr, Comparison):
        left = record.get(expr.field.name)
        right = expr.value.value
        if expr.op == "==":
            return left == right
        if expr.op == "!=":
            return left != right
        if expr.op == "<":
            return left < right
        if expr.op == "<=":
            return left <= right
        if expr.op == ">":
            return left > right
        if expr.op == ">=":
            return left >= right
        if expr.op == "in":
            return left in right
        if expr.op == "contains":
            return right in left
        raise ValueError(f"Unsupported comparison op: {expr.op!r}")

    raise TypeError(f"Unsupported expression node: {type(expr).__name__}")


def evaluate(
    expr: Expr,
    record: dict[str, Any],
    schema: SchemaVersion | None = None,
) -> bool:
    if schema is not None:
        validate_expr(expr, schema)
    return eval_tri(expr, record) is True


def filter_records(
    expr: Expr,
    records: list[tuple[int, dict[str, Any]]],
    *,
    query_version: int,
    target_version: int,
    migrator: Migrator,
) -> list[dict[str, Any]]:
    target_schema = migrator.get_schema(target_version)
    validate_expr(expr, target_schema)
    migrated_expr = migrator.migrate_expr(expr, query_version, target_version)

    matched: list[dict[str, Any]] = []
    for rec_version, rec in records:
        upgraded = migrator.migrate_record(rec, rec_version, target_version)
        target_schema.validate_record(upgraded)
        if evaluate(migrated_expr, upgraded, target_schema):
            matched.append(upgraded)
    return matched
''',
            "tests/test_queryeng.py": '''from __future__ import annotations

import copy
import unittest

from queryeng import (
    AddField,
    CastField,
    Comparison,
    DropField,
    FieldDef,
    FieldRef,
    FieldType,
    IsNull,
    Literal,
    LogicalOp,
    MigrationStep,
    Migrator,
    NotOp,
    QueryTypeError,
    RenameField,
    SchemaCompatibilityError,
    SchemaVersion,
    eval_tri,
    evaluate,
    filter_records,
    validate_expr,
)


class TestQueryMigrator(unittest.TestCase):
    def _make_v1_schema(self) -> SchemaVersion:
        return SchemaVersion(
            version=1,
            fields={
                "user_name": FieldDef("user_name", FieldType.STR),
                "age": FieldDef("age", FieldType.INT, nullable=True),
                "active": FieldDef("active", FieldType.BOOL),
                "tags": FieldDef("tags", FieldType.LIST_STR),
            },
        )

    def test_basic_non_null_evaluation(self) -> None:
        schema = self._make_v1_schema()
        expr = LogicalOp(
            "AND",
            (
                Comparison("==", FieldRef("user_name"), Literal("alice")),
                Comparison(">=", FieldRef("age"), Literal(21)),
                Comparison("==", FieldRef("active"), Literal(True)),
            ),
        )
        alice = {"user_name": "alice", "age": 30, "active": True, "tags": ["core"]}
        bob = {"user_name": "bob", "age": 30, "active": True, "tags": ["core"]}
        self.assertTrue(evaluate(expr, alice, schema))
        self.assertFalse(evaluate(expr, bob, schema))

    def test_three_valued_logic_null_comparisons_and_boolean_propagation(self) -> None:
        schema = self._make_v1_schema()
        rec = {"user_name": "charlie", "age": None, "active": True, "tags": []}

        # Direct comparisons with None evaluate to UNKNOWN (None) -> False at evaluate()
        self.assertIsNone(eval_tri(Comparison("!=", FieldRef("age"), Literal(18)), rec))
        self.assertIsNone(eval_tri(Comparison("<", FieldRef("age"), Literal(18)), rec))
        self.assertFalse(evaluate(Comparison("!=", FieldRef("age"), Literal(18)), rec, schema))
        self.assertFalse(evaluate(Comparison("<", FieldRef("age"), Literal(18)), rec, schema))

        # NOT UNKNOWN must remain UNKNOWN -> False
        not_lt = NotOp(Comparison("<", FieldRef("age"), Literal(18)))
        self.assertIsNone(eval_tri(not_lt, rec))
        self.assertFalse(evaluate(not_lt, rec, schema))

        # NOT(True AND UNKNOWN) == NOT(UNKNOWN) == UNKNOWN -> False
        not_true_and_unk = NotOp(
            LogicalOp(
                "AND",
                (
                    Comparison("==", FieldRef("active"), Literal(True)),
                    Comparison("<", FieldRef("age"), Literal(18)),
                ),
            )
        )
        self.assertIsNone(eval_tri(not_true_and_unk, rec))
        self.assertFalse(evaluate(not_true_and_unk, rec, schema))

        # NOT(False OR UNKNOWN) == NOT(UNKNOWN) == UNKNOWN -> False
        not_false_or_unk = NotOp(
            LogicalOp(
                "OR",
                (
                    Comparison("==", FieldRef("active"), Literal(False)),
                    Comparison("<", FieldRef("age"), Literal(18)),
                ),
            )
        )
        self.assertIsNone(eval_tri(not_false_or_unk, rec))
        self.assertFalse(evaluate(not_false_or_unk, rec, schema))

        # Kleene short-circuiting: False AND UNKNOWN == False; True OR UNKNOWN == True
        self.assertIs(
            eval_tri(
                LogicalOp(
                    "AND",
                    (
                        Comparison("==", FieldRef("active"), Literal(False)),
                        Comparison("<", FieldRef("age"), Literal(18)),
                    ),
                ),
                rec,
            ),
            False,
        )
        self.assertIs(
            eval_tri(
                LogicalOp(
                    "OR",
                    (
                        Comparison("==", FieldRef("active"), Literal(True)),
                        Comparison("<", FieldRef("age"), Literal(18)),
                    ),
                ),
                rec,
            ),
            True,
        )
        self.assertTrue(evaluate(IsNull(FieldRef("age")), rec, schema))
        self.assertFalse(evaluate(IsNull(FieldRef("age"), negated=True), rec, schema))

    def test_in_contains_validation_and_bool_not_accepted_as_int(self) -> None:
        schema = self._make_v1_schema()
        in_expr = Comparison("in", FieldRef("user_name"), Literal(["alice", "bob"]))
        contains_expr = Comparison("contains", FieldRef("tags"), Literal("vip"))
        validate_expr(in_expr, schema)
        validate_expr(contains_expr, schema)

        rec = {"user_name": "alice", "age": 25, "active": True, "tags": ["vip", "beta"]}
        self.assertTrue(evaluate(LogicalOp("AND", (in_expr, contains_expr)), rec, schema))

        # bool must not be accepted as INT in query validation or record validation
        with self.assertRaises(QueryTypeError):
            validate_expr(Comparison("==", FieldRef("age"), Literal(True)), schema)
        with self.assertRaises(QueryTypeError):
            schema.validate_record({"user_name": "alice", "age": True, "active": True, "tags": []})

    def test_multi_hop_migration_and_nested_query_rewriting(self) -> None:
        v1 = SchemaVersion(
            version=1,
            fields={
                "user_name": FieldDef("user_name", FieldType.STR),
                "age_text": FieldDef("age_text", FieldType.STR, nullable=True),
                "legacy_code": FieldDef("legacy_code", FieldType.STR, nullable=True),
            },
        )
        migrator = Migrator(v1)
        migrator.add_step(
            MigrationStep(
                1,
                2,
                (
                    RenameField("user_name", "username"),
                    AddField(FieldDef("tier", FieldType.STR, default="free")),
                ),
            )
        )
        migrator.add_step(
            MigrationStep(
                2,
                3,
                (
                    RenameField("username", "handle"),
                    RenameField("age_text", "age"),
                    CastField("age", FieldType.STR, FieldType.INT),
                    DropField("legacy_code"),
                ),
            )
        )

        # Query written against v1 schema: uses renamed fields, nested IsNull/NOT/OR, and cast in/range
        v1_query = LogicalOp(
            "AND",
            (
                Comparison("==", FieldRef("user_name"), Literal("alice")),
                LogicalOp(
                    "OR",
                    (
                        Comparison("in", FieldRef("age_text"), Literal(["29", "30"])),
                        IsNull(FieldRef("age_text")),
                    ),
                ),
                NotOp(IsNull(FieldRef("user_name"))),
                Comparison(">", FieldRef("age_text"), Literal("5")),
            ),
        )

        rec_v1_match = {"user_name": "alice", "age_text": "30", "legacy_code": "L1"}
        rec_v1_orig = copy.deepcopy(rec_v1_match)
        rec_v2_low = {"username": "alice", "age_text": "4", "legacy_code": "L2", "tier": "pro"}
        rec_v3_other = {"handle": "bob", "age": 30, "tier": "free"}

        results = filter_records(
            v1_query,
            [
                (1, rec_v1_match),
                (2, rec_v2_low),
                (3, rec_v3_other),
            ],
            query_version=1,
            target_version=3,
            migrator=migrator,
        )
        self.assertEqual(
            results,
            [{"handle": "alice", "age": 30, "tier": "free"}],
        )
        # Caller record must not be mutated
        self.assertEqual(rec_v1_match, rec_v1_orig)

    def test_query_against_dropped_field_raises_compatibility_error(self) -> None:
        v1 = SchemaVersion(
            version=1,
            fields={
                "name": FieldDef("name", FieldType.STR),
                "legacy_flag": FieldDef("legacy_flag", FieldType.BOOL),
            },
        )
        migrator = Migrator(v1)
        migrator.add_step(MigrationStep(1, 2, (DropField("legacy_flag"),)))

        bad_query = LogicalOp(
            "AND",
            (
                Comparison("==", FieldRef("name"), Literal("alice")),
                NotOp(Comparison("==", FieldRef("legacy_flag"), Literal(True))),
            ),
        )
        with self.assertRaises(SchemaCompatibilityError):
            filter_records(
                bad_query,
                [(2, {"name": "alice"})],
                query_version=1,
                target_version=2,
                migrator=migrator,
            )

    def test_nullable_cast_same_version_copy_and_dropped_isnull(self) -> None:
        v1 = SchemaVersion(
            version=1,
            fields={
                "user_name": FieldDef("user_name", FieldType.STR),
                "age_text": FieldDef("age_text", FieldType.STR, nullable=True),
                "legacy": FieldDef("legacy", FieldType.STR, nullable=True),
            },
        )
        migrator = Migrator(v1)
        migrator.add_step(
            MigrationStep(
                1,
                2,
                (
                    RenameField("age_text", "age"),
                    CastField("age", FieldType.STR, FieldType.INT),
                    DropField("legacy"),
                ),
            )
        )
        raw_v1 = {"user_name": "dana", "age_text": None, "legacy": "old"}
        upgraded = migrator.migrate_record(raw_v1, 1, 2)
        self.assertEqual(upgraded, {"user_name": "dana", "age": None})
        self.assertIn("legacy", raw_v1)

        same = migrator.migrate_record(upgraded, 2, 2)
        self.assertEqual(same, upgraded)
        same["user_name"] = "mutated"
        self.assertEqual(upgraded["user_name"], "dana")

        with self.assertRaises(SchemaCompatibilityError):
            migrator.migrate_expr(IsNull(FieldRef("legacy")), 1, 2)
''',
        },
    },
]
