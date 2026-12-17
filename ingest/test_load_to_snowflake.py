"""Checks for the Snowflake loader that need no Snowflake account.

Run from the repo root:  python -m unittest discover -s ingest -p "test_*.py" -v

Two kinds of check:
  * the SQL it would send is built correctly (column names, quoting, bookkeeping)
  * the order of statements and the rollback behaviour, using a fake cursor that
    records what it was told to run instead of talking to Snowflake
What these cannot prove is that Snowflake accepts the SQL; only a real run does that.
"""
import re
import tempfile
import unittest
from datetime import date
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

import load_to_snowflake as sf

REPO = Path(__file__).resolve().parent.parent


class FakeCursor:
    """Records every statement. Can be told to fail on one, or to report a row count."""

    def __init__(self, fail_on=None, rows_loaded=None, put_status="UPLOADED"):
        self.log = []
        self.fail_on = fail_on
        self.rows_loaded = rows_loaded
        self.put_status = put_status
        self._result = []

    def execute(self, sql, params=None):
        self.log.append(sql.split("\n")[0])
        self._result = []
        if self.fail_on and sql.startswith(self.fail_on):
            raise RuntimeError(f"simulated failure on {self.fail_on}")
        if sql.startswith("PUT"):
            self._result = [{"STATUS": self.put_status}]
        elif sql.startswith("COPY"):
            self._result = [{"ROWS_LOADED": self.rows_loaded}]

    def fetchall(self):
        return self._result

    def kinds(self):
        return [s.split()[0] if not s.startswith("BEGIN") else "BEGIN" for s in self.log]


def make_partition(root: Path, rows: int) -> Path:
    part = root / "ingest_date=2026-11-05"
    part.mkdir(parents=True)
    pq.write_table(pa.table({"transaction_id": list(range(rows))}), part / "part-0001.parquet")
    return part


class SqlBuilderTests(unittest.TestCase):
    def test_columns_match_the_postgres_schema(self):
        """The Snowflake tables must have the same columns, in the same order, as the
        Postgres ones, otherwise the same dbt models cannot run on both."""
        ddl = (REPO / "ci" / "raw_schema.sql").read_text()
        for table, columns in sf.DATA_COLUMNS.items():
            body = re.search(rf"raw\.{table} \((.*?)\n\);", ddl, re.S).group(1)
            pg_names = [m.group(1).strip('"') for m in re.finditer(r'^\s*("?\w+"?) ', body, re.M)]
            sf_names = [c for c, _ in columns + sf.BOOKKEEPING_COLUMNS]
            self.assertEqual(pg_names, sf_names, table)

    def test_every_source_has_a_table_definition(self):
        for _, _, table in sf.SOURCES:
            self.assertIn(table, sf.DATA_COLUMNS)

    def test_mixed_case_columns_are_quoted_and_lowercase_ones_are_not(self):
        self.assertEqual(sf.ident("exchCode"), '"exchCode"')
        self.assertEqual(sf.ident("compositeFIGI"), '"compositeFIGI"')
        self.assertEqual(sf.ident("transaction_id"), "transaction_id")
        self.assertEqual(sf.ident("_source_file"), "_source_file")

    def test_ddl_runs_before_tables_and_is_rerunnable(self):
        statements = sf.ddl_statements()
        self.assertTrue(all("IF NOT EXISTS" in s for s in statements))
        self.assertEqual(len(statements), 3 + len(sf.DATA_COLUMNS))
        prices = next(s for s in statements if "RAW.PRICES" in s)
        self.assertIn('"adjClose" FLOAT', prices)
        self.assertIn("date VARCHAR", prices)  # prices.date stays text, as in Postgres

    def test_copy_reads_by_name_and_fills_the_bookkeeping_columns(self):
        sql = sf.copy_sql("prices", "@S/run/prices/2026-11-05/", date(2026, 11, 5))
        self.assertIn('$1:"adjClose"::FLOAT', sql)
        self.assertIn("METADATA$FILENAME", sql)
        self.assertIn("TO_DATE('2026-11-05')", sql)
        self.assertIn("FORCE = TRUE", sql)
        # every target column gets exactly one value: the file's columns, then the three extras
        targets = sql.split("(", 1)[1].split(")\nFROM")[0].split(", ")
        self.assertEqual(len(targets), len(sf.DATA_COLUMNS["prices"]) + 3)
        self.assertEqual(sql.count("$1:"), len(sf.DATA_COLUMNS["prices"]))
        self.assertEqual(targets[-3:], ["_source_file", "ingest_date", "_loaded_at"])

    def test_stage_path_is_unique_per_run_and_table(self):
        a = sf.stage_path("run1", "prices", date(2026, 1, 1))
        b = sf.stage_path("run2", "prices", date(2026, 1, 1))
        c = sf.stage_path("run1", "transactions", date(2026, 1, 1))
        self.assertEqual(len({a, b, c}), 3)
        self.assertNotIn("=", a)

    def test_put_does_not_recompress_parquet(self):
        sql = sf.put_sql(Path("/tmp/x.parquet"), "@S/p/")
        self.assertIn("AUTO_COMPRESS = FALSE", sql)

    def test_delete_is_scoped_to_one_partition(self):
        self.assertIn("WHERE ingest_date = %s", sf.delete_sql("prices"))


class LoadPartitionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.part = make_partition(Path(self.tmp.name), rows=350)

    def tearDown(self):
        self.tmp.cleanup()

    def test_happy_path_statement_order(self):
        cur = FakeCursor(rows_loaded=350)
        n = sf.load_partition(cur, "transactions", self.part, "run1")
        self.assertEqual(n, 350)
        self.assertEqual(cur.kinds(), ["PUT", "BEGIN", "DELETE", "COPY", "COMMIT", "REMOVE"])

    def test_copy_failure_rolls_back_and_still_cleans_the_stage(self):
        cur = FakeCursor(fail_on="COPY", rows_loaded=350)
        with self.assertRaises(RuntimeError):
            sf.load_partition(cur, "transactions", self.part, "run1")
        self.assertEqual(cur.kinds(), ["PUT", "BEGIN", "DELETE", "COPY", "ROLLBACK", "REMOVE"])
        self.assertNotIn("COMMIT", cur.kinds())

    def test_row_count_mismatch_rolls_back(self):
        """If Snowflake loads a different number of rows than the file holds, the
        delete must be undone rather than committed."""
        cur = FakeCursor(rows_loaded=349)
        with self.assertRaisesRegex(RuntimeError, "loaded 349 rows but the files hold 350"):
            sf.load_partition(cur, "transactions", self.part, "run1")
        self.assertIn("ROLLBACK", cur.kinds())
        self.assertNotIn("COMMIT", cur.kinds())

    def test_failed_upload_never_touches_the_table(self):
        cur = FakeCursor(put_status="SKIPPED")
        with self.assertRaisesRegex(RuntimeError, "did not upload"):
            sf.load_partition(cur, "transactions", self.part, "run1")
        self.assertNotIn("DELETE", cur.kinds())
        self.assertNotIn("BEGIN", cur.kinds())
        self.assertEqual(cur.kinds()[-1], "REMOVE")

    def test_empty_partition_is_an_error_not_a_silent_delete(self):
        empty = Path(self.tmp.name) / "ingest_date=2026-11-06"
        empty.mkdir()
        cur = FakeCursor()
        with self.assertRaises(FileNotFoundError):
            sf.load_partition(cur, "transactions", empty, "run1")
        self.assertEqual(cur.log, [])


if __name__ == "__main__":
    unittest.main()
