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
}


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
        # Map snake_case kwargs back to DB column names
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

    def update_verified(self, results: list[dict]) -> tuple[int, int]:
        """Update the verified flag from a list of result dicts.

        Each dict must have ``local_id`` (int) and ``verified`` (bool).
        Returns (verified_count, failed_count).
        """
        verified_count = failed_count = 0
        for r in results:
            flag = 1 if r.get("verified") else 0
            self._conn.execute(
                "UPDATE arvo SET verified = ? WHERE localId = ?",
                (flag, int(r["local_id"])),
            )
            if flag:
                verified_count += 1
            else:
                failed_count += 1
        self._conn.commit()
        return verified_count, failed_count
