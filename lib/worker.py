"""Independent worker process with SQLITE_BUSY-resilient heartbeat, checkpoint resume, and batched collection."""
import logging
import sqlite3
import threading
import time

from lib import db, jobs
from lib.prices import collect_assets_for_run, download
from lib.settings import stamp


def execute(job, provider=download):
    # Keep one idle connection for the run: closing the last SQLite connection
    # forces a WAL checkpoint. This connection holds no transaction or lock.
    keepalive = db.get_connection()
    stop = threading.Event()
    errors = []

    def pulse():
        while not stop.wait(15):
            try:
                jobs.heartbeat(job)
            except jobs.LostLease as exc:
                errors.append(exc)
                return
            except sqlite3.OperationalError as exc:
                # Retry transient SQLite write contention during large publication transactions.
                if getattr(exc, 'sqlite_errorcode', None) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    continue
                errors.append(exc)
                return
            except Exception as exc:
                errors.append(exc)
                return

    thread = threading.Thread(target=pulse, daemon=True)
    thread.start()
    try:
        from lib.universe import prepare_run
        prepare_run(job)
        with db.get_db() as conn:
            # Priority ordering: benchmarks first, then breadth ETFs, then personal stocks.
            assets = [
                dict(r)
                for r in conn.execute(
                    """SELECT * FROM run_assets WHERE run_id=?
                       ORDER BY CASE role WHEN 'benchmark' THEN 0 WHEN 'breadth_etf' THEN 1 ELSE 2 END, symbol""",
                    (job['run_id'],),
                )
            ]

        def _check_errors():
            if errors:
                raise errors[0]

        collect_assets_for_run(
            job,
            assets,
            provider=provider,
            on_progress=lambda n: jobs.progress(job, 'collect', n),
            check_errors=_check_errors,
        )
        _check_errors()
        jobs.progress(job, 'calculate')
        from lib.publication import publish
        from lib.strategy_service import calculate_run
        calculate_run(job)
        publish(job)
    except jobs.LostLease:
        raise
    except Exception as exc:
        with db.get_db() as conn:
            conn.execute('BEGIN IMMEDIATE')
            jobs.fence(conn, job)
            conn.execute(
                "UPDATE update_runs SET status='failed',error=?,finished_at=? WHERE run_id=?",
                (type(exc).__name__, stamp(), job['run_id']),
            )
        raise
    finally:
        stop.set()
        thread.join(timeout=2)
        keepalive.close()


def run_once(provider=download):
    job = jobs.claim()
    if job:
        execute(job, provider)
        return job['run_id']
    return None


def run_forever():
    while True:
        try:
            run_once()
        except Exception:
            logging.exception('Update worker failed; task retained for inspection')
        time.sleep(2)
