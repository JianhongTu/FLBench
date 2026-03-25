import sqlite3
from pathlib import Path
from typing import Any, Optional

import pandas as pd

from .models import ArvoBug

_DEFAULT_DB = Path(__file__).parents[3] / "data" / "arvo.db"

_COLUMN_MAP = {
    "localId": "local_id",
    "project": "project",
    "reproduced": "reproduced",
    "reproducer_vul": "reproducer_vul",
    "reproducer_fix": "reproducer_fix",
    "patch_located": "patch_located",
    "patch_url": "patch_url",
    "verified": "verified",
    "status": "status",
    "fuzz_target": "fuzz_target",
    "fuzz_engine": "fuzz_engine",
    "sanitizer": "sanitizer",
    "crash_type": "crash_type",
    "crash_output": "crash_output",
    "severity": "severity",
    "report": "report",
    "fix_commit": "fix_commit",
    "language": "language",
    "repo_addr": "repo_addr",
    "submodule_bug": "submodule_bug",
    "image_workdir": "image_workdir",
}

# All valid status values
# pending               - not yet attempted
# success               - patch verified (all 6 steps passed)
# failed:download_patch - step 1: could not download the patch
# failed:compile_before - step 2: pre-patch compilation failed
# failed:poc_before     - step 3: PoC did not crash before patch
# failed:patch_apply    - step 4: git apply / patch failed
# failed:compile_after  - step 5: post-patch compilation failed
# failed:poc_after      - step 6: patch did not fix the crash
# error                 - unforeseen error (kubectl failure, unexpected exit, etc.)
# oom                   - container was OOMKilled
STATUS_PENDING = "pending"
STATUS_SUCCESS = "success"
STATUS_ERROR = "error"
STATUS_OOM = "oom"


def _row_to_bug(row: sqlite3.Row) -> ArvoBug:
    return ArvoBug(
        local_id=row["localId"],
        project=row["project"],
        reproduced=bool(row["reproduced"]),
        reproducer_vul=row["reproducer_vul"],
        reproducer_fix=row["reproducer_fix"],
        patch_located=bool(row["patch_located"]),
        patch_url=row["patch_url"],
        verified=bool(row["verified"]),
        status=row["status"] or STATUS_PENDING,
        fuzz_target=row["fuzz_target"],
        fuzz_engine=row["fuzz_engine"],
        sanitizer=row["sanitizer"],
        crash_type=row["crash_type"],
        crash_output=row["crash_output"],
        severity=row["severity"],
        report=row["report"],
        fix_commit=row["fix_commit"],
        language=row["language"],
        repo_addr=row["repo_addr"],
        submodule_bug=bool(row["submodule_bug"]),
    )


class ArvoDB:
    """Interface to the ARVO SQLite database."""

    def __init__(self, db_path: Optional[Path | str] = None) -> None:
        self.db_path = Path(db_path) if db_path else _DEFAULT_DB
        if not self.db_path.exists():
            raise FileNotFoundError(
                f"Database not found at {self.db_path}. "
                "Run scripts/downlaod_arvo_db.sh to download it."
            )
        self._conn = sqlite3.connect(self.db_path)
        self._conn.row_factory = sqlite3.Row
        self._migrate()

    def _migrate(self) -> None:
        """Add missing columns and tables if they do not already exist."""
        existing = {
            row[1]
            for row in self._conn.execute("PRAGMA table_info(arvo)")
        }
        if "status" not in existing:
            self._conn.execute(
                "ALTER TABLE arvo ADD COLUMN status TEXT DEFAULT 'pending'"
            )
        if "image_workdir" not in existing:
            self._conn.execute(
                "ALTER TABLE arvo ADD COLUMN image_workdir TEXT"
            )
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS eval_runs (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                local_id       INTEGER NOT NULL,
                run_id         TEXT    NOT NULL,
                agent          TEXT,
                model          TEXT,
                config         TEXT,
                file_recall    REAL,
                hunk_recall    REAL,
                line_recall    REAL,
                line_precision REAL,
                line_f1        REAL,
                iou            REAL,
                prediction     TEXT,
                created_at     TEXT DEFAULT (datetime('now'))
            )
        """)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "ArvoDB":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Core query methods
    # ------------------------------------------------------------------

    def get(self, local_id: int) -> ArvoBug:
        """Return a single ArvoBug by its OSS-Fuzz issue ID."""
        cur = self._conn.execute(
            "SELECT * FROM arvo WHERE localId = ?", (local_id,)
        )
        row = cur.fetchone()
        if row is None:
            raise KeyError(f"No entry with localId={local_id}")
        return _row_to_bug(row)

    def all(self) -> pd.DataFrame:
        """Return all rows as a DataFrame with snake_case column names."""
        df = pd.read_sql_query("SELECT * FROM arvo", self._conn)
        return df.rename(columns=_COLUMN_MAP)

    def filter(self, **kwargs: Any) -> pd.DataFrame:
        """Filter rows by column equality.

        Column names use snake_case (e.g. local_id, fuzz_engine).

        Example:
            db.filter(language="c++", sanitizer="asan")
        """
        reverse_map = {v: k for k, v in _COLUMN_MAP.items()}
        conditions, values = [], []
        for key, value in kwargs.items():
            db_col = reverse_map.get(key, key)
            conditions.append(f"{db_col} = ?")
            values.append(value)

        where = " AND ".join(conditions)
        sql = f"SELECT * FROM arvo WHERE {where}"
        df = pd.read_sql_query(sql, self._conn, params=values)
        return df.rename(columns=_COLUMN_MAP)

    def query(self, sql: str, params: tuple = ()) -> pd.DataFrame:
        """Execute a raw SQL query and return the result as a DataFrame."""
        df = pd.read_sql_query(sql, self._conn, params=params)
        return df.rename(columns={k: v for k, v in _COLUMN_MAP.items() if k in df.columns})

    # ------------------------------------------------------------------
    # Write methods
    # ------------------------------------------------------------------

    def set_status(self, local_id: int, status: str) -> None:
        """Update the status (and verified flag) for a single entry."""
        verified = 1 if status == STATUS_SUCCESS else 0
        self._conn.execute(
            "UPDATE arvo SET status = ?, verified = ? WHERE localId = ?",
            (status, verified, local_id),
        )
        self._conn.commit()

    def set_image_workdir(self, local_id: int, workdir: str | None) -> None:
        """Set the image_workdir for a single entry."""
        self._conn.execute(
            "UPDATE arvo SET image_workdir = ? WHERE localId = ?",
            (workdir, local_id),
        )
        self._conn.commit()

    # ------------------------------------------------------------------
    # Eval run methods
    # ------------------------------------------------------------------

    def insert_eval_run(
        self,
        local_id: int,
        run_id: str,
        agent: str,
        model: str,
        config: str,
        metrics: dict[str, float],
        prediction: str,
    ) -> None:
        """Insert one per-instance eval result. Replaces any prior row for
        the same (local_id, run_id) to support idempotent re-scoring."""
        self._conn.execute(
            "DELETE FROM eval_runs WHERE local_id = ? AND run_id = ?",
            (local_id, run_id),
        )
        self._conn.execute(
            """INSERT INTO eval_runs
               (local_id, run_id, agent, model, config,
                file_recall, hunk_recall, line_recall, line_precision, line_f1, iou,
                prediction)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                local_id, run_id, agent, model, config,
                metrics["file_recall"], metrics["hunk_recall"],
                metrics["line_recall"], metrics["line_precision"],
                metrics["line_f1"], metrics["iou"],
                prediction,
            ),
        )
        self._conn.commit()

    def get_eval_runs(
        self,
        run_id: str | None = None,
        local_id: int | None = None,
    ) -> pd.DataFrame:
        """Return eval_runs rows, optionally filtered by run_id and/or local_id."""
        conditions, values = [], []
        if run_id is not None:
            conditions.append("run_id = ?")
            values.append(run_id)
        if local_id is not None:
            conditions.append("local_id = ?")
            values.append(local_id)
        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        return pd.read_sql_query(
            f"SELECT * FROM eval_runs {where} ORDER BY created_at DESC",
            self._conn,
            params=values,
        )

    def bulk_set_image_workdirs(self, workdirs: dict[int, str | None]) -> None:
        """Set image_workdir for multiple entries. workdirs maps local_id -> workdir."""
        self._conn.executemany(
            "UPDATE arvo SET image_workdir = ? WHERE localId = ?",
            [(v, k) for k, v in workdirs.items()],
        )
        self._conn.commit()

    def update_results(self, results: list[dict]) -> dict[str, int]:
        """Write status and verified flag from a list of S3 result dicts.

        Each dict must have ``local_id`` (int), ``verified`` (bool), and
        optionally ``failed_step`` (str | None).

        Returns a counter dict mapping status value → count.
        """
        counts: dict[str, int] = {}
        for r in results:
            if r.get("verified"):
                status = STATUS_SUCCESS
            elif r.get("failed_step"):
                status = f"failed:{r['failed_step']}"
            else:
                status = STATUS_ERROR
            verified = 1 if status == STATUS_SUCCESS else 0
            self._conn.execute(
                "UPDATE arvo SET status = ?, verified = ? WHERE localId = ?",
                (status, verified, int(r["local_id"])),
            )
            counts[status] = counts.get(status, 0) + 1
        self._conn.commit()
        return counts
