"""Process-owned background work and outcome receipts for MCP analysis calls."""

from contextlib import ExitStack
from dataclasses import dataclass, field
import json
import logging
from queue import Queue
import re
from threading import Event, Lock, Thread
from time import monotonic, sleep, time
from uuid import uuid4

from .cache import operation_lock
from .gemini_profiles import atomic_json
from .tool_diagnostics import OperationInProgress, RefreshIntentConflict, observe_stages, tool_error, traced

_log = logging.getLogger(__name__)
_WORKERS = 2
_DAY = 86400
_RECEIPT_RETENTION = 7 * _DAY
_RESULT_FIELDS = (
    "analysis_key", "segment_index", "cache_key", "cache_hit", "effective_analysis",
    "api_requests", "api_token_usage", "estimated_cost_usd", "result_status", "audio_analysis", "error", "window_status",
)


def _write_status(path, payload):
    # A Windows reader can briefly prevent replacing an existing receipt.
    # The caller owns its lease. Retry only the receipt, never the analysis.
    for delay in (0.01, 0.02, 0.04):
        try:
            return atomic_json(path, payload)
        except PermissionError as exc:
            if getattr(exc, "winerror", None) not in (5, 32, 33) or exc.filename2 != str(path):
                raise
            sleep(delay)
    atomic_json(path, payload)


def completed(result):
    if result.get("status") != "failed":
        if "segment_index" in result:
            result["window_status"] = result["status"]
        result["status"] = "completed"
    return result


@dataclass
class ActiveAnalysis:
    task_id: str
    force_refresh: bool
    submitted: float = field(default_factory=monotonic)
    started: float | None = None
    stage: tuple[str, float] | None = None
    done: Event = field(default_factory=Event)
    lease: ExitStack | None = None
    outcome: dict | None = None

    def set_stage(self, current):
        previous, self.stage = self.stage, current
        return previous

    def progress(self):
        started, phase = self.started, self.stage
        now = monotonic()
        result = {"task_id": self.task_id, "elapsed_sec": round(now - self.submitted, 3)}
        if started is None:
            return {**result, "status": "queued"}
        if phase is None:
            return {**result, "status": "running", "stage": "tool_execution"}
        name, began = phase
        return {**result, "status": "running", "stage": name, "stage_elapsed_sec": round(now - began, 3)}


class AnalysisTasks:
    """Run submitted work outside the MCP request and SDK worker pool."""

    def __init__(self, cache_dir):
        self.root = cache_dir / "analysis-tasks"
        self._lock = Lock()
        self._active = {}
        self._by_id = {}
        self._queue = Queue()
        self._workers_started = False
        self._next_cleanup = 0

    def try_cache_first(self, identity, *, planned):
        with self._lock:
            return identity not in self._active and (planned or len(self._active) >= _WORKERS)

    def _publish(self, task):
        # Called under _lock. An ID cannot escape before another process can query it.
        progress = task.progress()
        if task.lease is None:
            directory = self.root / task.task_id
            with ExitStack() as lease:
                lease.enter_context(operation_lock(directory))
                _write_status(directory / "status.json", progress)
                task.lease = lease.pop_all()
        return progress

    def submit(self, identity, execute, *, force_refresh, source=None, wait_seconds=0):
        with self._lock:
            task = self._active.get(identity)
            if task is None:
                if not self._workers_started:
                    for _ in range(_WORKERS):
                        Thread(target=self._work, name="video-analysis", daemon=True).start()
                    self._workers_started = True

                task = ActiveAnalysis(uuid4().hex, force_refresh)
                if not wait_seconds:
                    progress = self._publish(task)
                self._active[identity] = self._by_id[task.task_id] = task
                self._queue.put((identity, task, execute, source))
                if not wait_seconds:
                    return progress
            elif task.force_refresh != force_refresh:
                self._publish(task)
                raise RefreshIntentConflict(task.task_id, task.force_refresh)
            elif not wait_seconds:
                return self._publish(task)

        task.done.wait(wait_seconds)
        with self._lock:
            return task.outcome if task.outcome is not None else self._publish(task)

    def wait_progress(self, task_id, timeout):
        """Wait outside the registry lock, then read the usual compact receipt."""
        deadline = monotonic() + timeout
        with self._lock:
            task = self._by_id.get(task_id)
        if task is not None:
            task.done.wait(max(0, deadline - monotonic()))
            return self.progress(task_id)

        # A different server process may own the job. Only its receipt is shared.
        while True:
            result = self.progress(task_id)
            remaining = deadline - monotonic()
            if result["status"] not in ("queued", "running") or remaining <= 0:
                return result
            sleep(min(0.25, remaining))

    def progress(self, task_id):
        if not re.fullmatch(r"[a-f0-9]{32}", task_id):
            raise ValueError("Invalid analysis task_id.")
        with self._lock:
            if (task := self._by_id.get(task_id)) is not None:
                return task.progress()
        directory = self.root / task_id

        def load():
            try:
                return json.loads((directory / "status.json").read_bytes())
            except FileNotFoundError:
                raise ValueError("No analysis task exists for this task_id.") from None

        saved = load()
        if saved["status"] not in {"queued", "running"}:
            return saved
        try:
            with operation_lock(directory):
                saved = load()  # The worker may have recorded its result before releasing the lease.
                if saved["status"] in {"queued", "running"}:
                    return {"task_id": task_id, "status": "interrupted",
                            "message": "The worker exited without recording an outcome. Check reports and usage before resubmitting."}
                return saved
        except OperationInProgress:
            return saved

    def _cleanup(self):
        """Only expire terminal task receipts. Reports and media have separate lifetimes."""
        cutoff = time() - _RECEIPT_RETENTION
        root = self.root.resolve()
        for directory in root.glob("*"):
            try:
                if not re.fullmatch(r"[a-f0-9]{32}", directory.name) or directory.resolve() != directory:
                    continue
                path = directory / "status.json"
                if path.stat().st_mtime >= cutoff:
                    continue
                with operation_lock(directory):
                    saved = json.loads(path.read_bytes())
                    if not isinstance(saved, dict) or saved.get("status") not in ("completed", "failed"):
                        continue
                    if path.stat().st_mtime >= cutoff:
                        continue
                    path.unlink()
                (directory / ".operation.lock").unlink(missing_ok=True)
                directory.rmdir()  # Never recursively remove unexpected files.
            except (OSError, ValueError, OperationInProgress):
                continue

    def _work(self):
        while True:
            item = self._queue.get()
            try:
                self._run(*item)
                with self._lock:
                    cleanup = monotonic() >= self._next_cleanup
                    if cleanup:
                        self._next_cleanup = monotonic() + _DAY
                if cleanup:
                    self._cleanup()
            except Exception:
                _log.exception("Could not record analysis task state for %s", item[1].task_id)
            finally:
                self._queue.task_done()
                del item

    def _run(self, identity, task, execute, source):
        @traced
        def inspect_video():
            result = execute()
            if result.get("status") == "failed" and not result.get("error"):
                result["error"] = json.loads(tool_error(RuntimeError("Analysis failed without a reported reason.")))
            return result

        path = self.root / task.task_id / "status.json"
        try:
            with self._lock:
                task.started = monotonic()
                if task.lease:
                    _write_status(path, task.progress())
            with observe_stages(task.task_id, task.set_stage):
                result = inspect_video()
            result = completed(result)
        except Exception as exc:
            result = {"status": "failed", "error": json.loads(tool_error(exc, source))}

        with self._lock:
            del self._by_id[task.task_id], self._active[identity]
            result["elapsed_sec"] = round(monotonic() - task.submitted, 3)
            if task.lease is not None:
                result["task_id"] = task.task_id
            task.outcome = result
            task.done.set()  # Waiters reacquire _lock after publication.
            if task.lease is not None:
                with task.lease:
                    outcome = {key: result[key] for key in _RESULT_FIELDS if key in result}
                    if result.get("result_status") == "partial":
                        outcome.update({key: result[key] for key in ("engine_used", "markdown", "warnings")})
                    outcome.update(task_id=task.task_id, status=result["status"], elapsed_sec=result["elapsed_sec"])
                    try:
                        _write_status(path, outcome)
                    except Exception as exc:
                        outcome = {"task_id": task.task_id, "status": "failed", "error": json.loads(tool_error(exc, source))}
                        _write_status(path, outcome)
