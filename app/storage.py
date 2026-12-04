import os
import shutil
import time

from flask import current_app


def allowed_log_file(filename):
    return (
        "." in filename
        and filename.rsplit(".", 1)[1].lower() in current_app.config["ALLOWED_LOG_EXTENSIONS"]
    )


def department_archive_dir(department_slug, msn):
    safe_msn = msn or "unassigned"
    path = os.path.join(current_app.config["ARCHIVE_ROOT"], department_slug, safe_msn)
    os.makedirs(path, exist_ok=True)
    return path


def _retry_on_windows_file_lock(func, *args):
    """On Windows, a file just closed by pymavlink/antivirus/the search
    indexer can stay briefly locked ("being used by another process") even
    though nothing in this app still holds it open -- retry past that
    transient window rather than failing the whole upload over it. No-op
    retry cost on platforms where this never happens (succeeds first try)."""
    last_error = None
    for attempt in range(5):
        try:
            return func(*args)
        except OSError as exc:
            last_error = exc
            time.sleep(0.3 * (attempt + 1))
    raise last_error


def archive_path_for(filename, department_slug, msn, upload_id):
    """Where copy_to_archive() will put this log -- known before it's
    copied, so engines that read the archived copy can start before the
    raw tmp upload is cleaned up."""
    return os.path.join(department_archive_dir(department_slug, msn), f"{upload_id}_{filename}")


def copy_to_archive(tmp_path, dest_path):
    """Copies (rather than moves) an upload to its archive path, keeping the
    file's modified time exactly as a move would -- multilog_analyzer.py
    falls back to it for a log's date. Used when the engines run side by
    side (app/jobs.py): analyzer.py/investigator.py read tmp_path while
    multilog_analyzer.py reads the archived copy at the same time, so both
    have to exist together rather than tmp_path being moved away first.
    The caller removes tmp_path once every engine that reads it has
    finished."""
    _retry_on_windows_file_lock(shutil.copy2, tmp_path, dest_path)
    return dest_path


def remove_with_retry(path):
    if os.path.exists(path):
        _retry_on_windows_file_lock(os.remove, path)
