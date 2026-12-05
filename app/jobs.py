"""Background analysis (v1.5+).

Two pools, both created on first use:
- job threads (ANALYSIS_WORKERS): take a queued upload, or an advanced-
  analysis backfill for an older one, and run it with an app context, off
  the request thread -- the upload page returns at once.
- engine processes (ENGINE_PROCESSES): run the analysis engines for one log
  side by side (engines.run). They're pure-Python CPU work, which threads
  can't run in parallel.

A job claims its upload with an atomic UPDATE ... WHERE status='queued', so
several server processes (gunicorn --workers 2) never analyse the same
upload twice. ANALYSIS_PARALLEL=0 runs the engines one after another
in-process instead, exactly as the earlier synchronous pipeline did.
"""
import multiprocessing
import os
import threading
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from datetime import datetime, timedelta, timezone

from flask import current_app

import engines

# An upload still "processing" after this long was interrupted (a restart
# mid-analysis); a younger one may be running in another server process.
STALE_PROCESSING = timedelta(minutes=30)

_lock = threading.Lock()
_threads = None
_procs = None
_pending = set()
_app = None


def init_app(app):
    global _app
    _app = app
    if multiprocessing.parent_process() is not None:
        # An engine worker process re-importing the app's entry script
        # (spawn start method): it only runs engines, never jobs.
        return
    with app.app_context():
        _recover()


def submit(kind, upload_id):
    """Queue a job ("analysis" or "advanced") unless this process already has it queued."""
    key = (kind, upload_id)
    with _lock:
        if key in _pending:
            return False
        _pending.add(key)
    _thread_pool().submit(_run, _app, kind, upload_id)
    return True


def is_pending(kind, upload_id):
    with _lock:
        return (kind, upload_id) in _pending


def pending_count(kind):
    with _lock:
        return sum(1 for k, _ in _pending if k == kind)


def run_engines(calls):
    """calls: {name: (engine, path, drone_model)} -> {name: result, or the exception it raised}."""
    if not current_app.config["ANALYSIS_PARALLEL"]:
        return {name: _call(*args) for name, args in calls.items()}
    try:
        pool = _process_pool(current_app.config["ENGINE_PROCESSES"])
        futures = {name: pool.submit(engines.run, *args) for name, args in calls.items()}
    except (BrokenProcessPool, RuntimeError, OSError):
        current_app.logger.warning("Engine processes unavailable; running engines in-process", exc_info=True)
        _reset_process_pool()
        return {name: _call(*args) for name, args in calls.items()}
    out = {}
    for name, fut in futures.items():
        try:
            out[name] = fut.result()
        except BrokenProcessPool:
            # A worker died (out of memory, killed): retry this one in-process.
            current_app.logger.warning("Engine process for %s died; retrying in-process", name)
            _reset_process_pool()
            out[name] = _call(*calls[name])
        except Exception as exc:
            out[name] = exc
    return out


def _call(engine, path, drone_model):
    try:
        return engines.run(engine, path, drone_model)
    except Exception as exc:
        return exc


def _thread_pool():
    global _threads
    with _lock:
        if _threads is None:
            _threads = ThreadPoolExecutor(
                max_workers=max(1, _app.config["ANALYSIS_WORKERS"]), thread_name_prefix="analysis",
            )
        return _threads


def _process_pool(workers):
    global _procs
    with _lock:
        if _procs is None:
            # spawn on every platform: a forked copy of a multi-threaded web
            # server is unsafe. Workers are recycled now and then to cap
            # memory growth from large logs.
            _procs = ProcessPoolExecutor(
                max_workers=max(1, workers), mp_context=multiprocessing.get_context("spawn"),
                max_tasks_per_child=25,
            )
        return _procs


def _reset_process_pool():
    global _procs
    with _lock:
        pool, _procs = _procs, None
    if pool is not None:
        pool.shutdown(wait=False, cancel_futures=True)


def _run(app, kind, upload_id):
    from app import db

    try:
        with app.app_context():
            try:
                if kind == "analysis":
                    from app.routes_dept import run_queued_upload
                    run_queued_upload(upload_id)
                elif kind == "advanced":
                    from app.routes_dept import run_advanced_for
                    run_advanced_for(upload_id)
            except Exception:
                app.logger.exception("Background %s job failed for upload %s", kind, upload_id)
            finally:
                db.session.remove()
    finally:
        with _lock:
            _pending.discard((kind, upload_id))


def _recover():
    """Picks background uploads interrupted by a restart back up. Only rows
    the background path created (pending_path set) are touched -- anything
    else is left exactly as it is."""
    from app import db
    from app.models import Upload

    now = datetime.now(timezone.utc).replace(tzinfo=None)  # SQLite hands datetimes back naive
    requeue = []
    for u in Upload.query.filter(Upload.status.in_(("queued", "processing")), Upload.pending_path.isnot(None)).all():
        if u.status == "processing" and u.uploaded_at and u.uploaded_at > now - STALE_PROCESSING:
            continue
        if os.path.exists(u.pending_path):
            u.status = "queued"
            requeue.append(u.id)
        else:
            u.status = "failed"
            u.error_message = "Interrupted by a server restart before the analysis finished -- please upload the log again."
            u.pending_path = None
    db.session.commit()
    for upload_id in requeue:
        submit("analysis", upload_id)
    if requeue:
        current_app.logger.warning("Re-queued %d interrupted upload(s): %s", len(requeue), requeue)
