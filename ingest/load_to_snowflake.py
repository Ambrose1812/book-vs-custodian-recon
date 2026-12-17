"""Load landing-zone Parquet into Snowflake RAW tables.

The Snowflake twin of load_to_postgres.py: same landing zone, same five sources,
same rule that one ingest_date partition is replaced as a unit. Only the warehouse
differs. For each partition:

  1. PUT the Parquet file(s) into a named internal stage, under a path that is unique
     to this run (so two overlapping runs never share staged files).
  2. BEGIN; delete the partition's rows; COPY INTO the table; check the row count
     against the file's own metadata; COMMIT. Any failure rolls the whole partition
     back, so a rerun never leaves duplicates or gaps.
  3. REMOVE the staged files.

All DDL (file format, stage, tables) runs once, before any transaction, because in
Snowflake a DDL statement silently commits whatever transaction is open.

Concurrency: there is deliberately no lock. The guard is the DAG's max_active_runs=1.
It does not stop a manual run of this script while the DAG is loading, a second DAG or
Airflow installation, or anything else that writes the RAW tables. See
docs/decisions.md for why that trade was accepted.

Run it:  python ingest/load_to_snowflake.py            (loads everything)
         python ingest/load_to_snowflake.py --dry-run  (prints the SQL, never connects)

Connection settings come from .env (see .env.example): SNOWFLAKE_ACCOUNT,
SNOWFLAKE_USER, SNOWFLAKE_PRIVATE_KEY_PATH. Role, warehouse and database are fixed
below and created by snowflake/setup.sql.
"""
import argparse
import os
import uuid
from datetime import date
from pathlib import Path

import pyarrow.parquet as pq
from dotenv import load_dotenv

from load_to_postgres import SOURCES  # the same five sources, so the two loaders cannot disagree
from pipeline_common import ROOT

load_dotenv(ROOT / ".env")

DATABASE = "RECON"
SCHEMA = "RAW"
ROLE = "RECON_PIPELINE"
WAREHOUSE = "RECON_WH"
STAGE = f"{DATABASE}.{SCHEMA}.LANDING_STAGE"
FILE_FORMAT = f"{DATABASE}.{SCHEMA}.PARQUET_FORMAT"

# Columns that come from the Parquet files, in the same order as ci/raw_schema.sql (the
# Postgres twin). A unit test checks the two stay in step. The types are the
# Snowflake equivalents: TEXT -> VARCHAR, BIGINT -> NUMBER(38,0), FLOAT(53) -> FLOAT.
DATA_COLUMNS = {
    "openfigi_mappings": [
        ("input_ticker", "VARCHAR"), ("input_exch_code", "VARCHAR"),
        ("_ingested_at", "VARCHAR"), ("_source", "VARCHAR"), ("_batch_id", "VARCHAR"),
        ("raw_response", "VARCHAR"), ("match_status", "VARCHAR"),
        ("match_count", "NUMBER(38,0)"), ("figi", "VARCHAR"), ("name", "VARCHAR"),
        ("ticker", "VARCHAR"), ("exchCode", "VARCHAR"), ("compositeFIGI", "VARCHAR"),
        ("shareClassFIGI", "VARCHAR"), ("securityType", "VARCHAR"),
        ("securityType2", "VARCHAR"), ("marketSector", "VARCHAR"),
    ],
    "transactions": [
        ("transaction_id", "NUMBER(38,0)"), ("security_id", "VARCHAR"),
        ("trade_date", "DATE"), ("settlement_date", "DATE"), ("side", "VARCHAR"),
        ("quantity", "NUMBER(38,0)"), ("price", "FLOAT"),
    ],
    "prices": [
        ("date", "VARCHAR"), ("close", "FLOAT"), ("high", "FLOAT"), ("low", "FLOAT"),
        ("open", "FLOAT"), ("volume", "NUMBER(38,0)"), ("adjClose", "FLOAT"),
        ("adjHigh", "FLOAT"), ("adjLow", "FLOAT"), ("adjOpen", "FLOAT"),
        ("adjVolume", "NUMBER(38,0)"), ("divCash", "FLOAT"), ("splitFactor", "FLOAT"),
        ("ticker", "VARCHAR"),
    ],
    "custodian_holdings": [
        ("as_of_date", "DATE"), ("security_id", "VARCHAR"), ("quantity", "FLOAT"),
    ],
    "planted_breaks": [
        ("break_id", "NUMBER(38,0)"), ("break_type", "VARCHAR"), ("security_id", "VARCHAR"),
        ("ticker", "VARCHAR"), ("transaction_id", "NUMBER(38,0)"),
        ("effective_date", "DATE"), ("detail", "VARCHAR"),
    ],
}

# Added by the loader to every table (the Postgres loader adds the same three).
BOOKKEEPING_COLUMNS = [
    ("_source_file", "VARCHAR"),
    ("ingest_date", "DATE"),
    ("_loaded_at", "TIMESTAMP_TZ"),
]


# --- SQL builders: plain functions that return strings, so tests can check them -------

def ident(name: str) -> str:
    """A column name as it must be written in SQL.

    Snowflake uppercases unquoted names. Lowercase names are left unquoted (so they
    become TRANSACTION_ID and dbt's unquoted references still match). A name with a
    capital, like exchCode, must be quoted to keep its exact case: the dbt staging
    models refer to it as "exchCode" in quotes.
    """
    return name if name == name.lower() else f'"{name}"'


def full_table(table: str) -> str:
    return f"{DATABASE}.{SCHEMA}.{table.upper()}"


def ddl_statements() -> list[str]:
    """Everything that must exist before loading. Safe to run every time."""
    statements = [
        f"CREATE SCHEMA IF NOT EXISTS {DATABASE}.{SCHEMA}",
        f"CREATE FILE FORMAT IF NOT EXISTS {FILE_FORMAT} TYPE = PARQUET USE_LOGICAL_TYPE = TRUE",
        f"CREATE STAGE IF NOT EXISTS {STAGE} FILE_FORMAT = (FORMAT_NAME = '{FILE_FORMAT}') "
        "COMMENT = 'Temporary landing area for the loader. Files are removed after each load.'",
    ]
    for table, columns in DATA_COLUMNS.items():
        cols = ",\n  ".join(f"{ident(c)} {t}" for c, t in columns + BOOKKEEPING_COLUMNS)
        statements.append(f"CREATE TABLE IF NOT EXISTS {full_table(table)} (\n  {cols}\n)")
    return statements


def stage_path(run_id: str, table: str, ingest_date: date) -> str:
    # No "=" in the path (unlike the local ingest_date=... folders): it needs no quoting.
    return f"@{STAGE}/{run_id}/{table}/{ingest_date.isoformat()}/"


def put_sql(local_file: Path, path: str) -> str:
    uri = local_file.resolve().as_posix().replace("'", "''")
    # Parquet is already compressed, so tell PUT not to gzip it on the way up.
    return f"PUT 'file://{uri}' {path} AUTO_COMPRESS = FALSE OVERWRITE = TRUE"


def delete_sql(table: str) -> str:
    return f"DELETE FROM {full_table(table)} WHERE ingest_date = %s"


def copy_sql(table: str, path: str, ingest_date: date) -> str:
    """COPY INTO with a SELECT, so every column gets an explicit type and the three
    bookkeeping columns can be filled in during the load."""
    targets = [ident(c) for c, _ in DATA_COLUMNS[table] + BOOKKEEPING_COLUMNS]
    picks = [f'$1:"{c}"::{t}' for c, t in DATA_COLUMNS[table]]
    picks += [
        "SPLIT_PART(METADATA$FILENAME, '/', -1)",   # just the file name, like Postgres
        f"TO_DATE('{ingest_date.isoformat()}')",
        "METADATA$START_SCAN_TIME::TIMESTAMP_TZ",  # when the load ran; Snowflake recommends it over CURRENT_TIMESTAMP
    ]
    return (
        f"COPY INTO {full_table(table)} ({', '.join(targets)})\n"
        f"FROM (SELECT {', '.join(picks)} FROM {path})\n"
        f"FILE_FORMAT = (FORMAT_NAME = '{FILE_FORMAT}')\n"
        # FORCE: Snowflake remembers which files a table has loaded and silently skips
        # them. Idempotency here comes from delete-then-insert, so never skip.
        "FORCE = TRUE"
    )


# --- Loading ------------------------------------------------------------------------

def _rows(cur) -> list[dict]:
    """Fetch result rows as dicts with lowercase keys (PUT and COPY return tables)."""
    return [{k.lower(): v for k, v in row.items()} for row in cur.fetchall()]


def load_partition(cur, table: str, partition_dir: Path, run_id: str) -> int:
    ingest_date = date.fromisoformat(partition_dir.name.split("=")[1])
    files = sorted(partition_dir.glob("*.parquet"))
    if not files:
        raise FileNotFoundError(f"No parquet files in {partition_dir}")
    # What the files themselves say they hold: the loader's answer must match it.
    expected = sum(pq.ParquetFile(f).metadata.num_rows for f in files)
    path = stage_path(run_id, table, ingest_date)

    try:
        for f in files:
            cur.execute(put_sql(f, path))
            for row in _rows(cur):
                if str(row.get("status", "")).upper() != "UPLOADED":
                    raise RuntimeError(f"PUT of {f.name} did not upload: {row}")

        cur.execute("BEGIN TRANSACTION")
        try:
            cur.execute(delete_sql(table), (ingest_date,))
            cur.execute(copy_sql(table, path, ingest_date))
            loaded = sum(int(r.get("rows_loaded") or 0) for r in _rows(cur))
            if loaded != expected:
                raise RuntimeError(
                    f"{table} {ingest_date}: loaded {loaded} rows but the files hold "
                    f"{expected}; rolled back"
                )
            cur.execute("COMMIT")
        except BaseException:
            cur.execute("ROLLBACK")
            raise
    finally:
        cur.execute(f"REMOVE {path}")  # tidy up the stage whether or not the load worked
    return loaded


def run_all_partitions(cur, run_id: str):
    for label, landing_dir, table in SOURCES:
        for partition in sorted(landing_dir.glob("ingest_date=*")):
            n = load_partition(cur, table, partition, run_id)
            print(f"{label} {partition.name}: loaded {n} rows")


def get_connection():
    import snowflake.connector  # imported here so --dry-run and the unit tests need no connector

    return snowflake.connector.connect(
        account=os.environ["SNOWFLAKE_ACCOUNT"],
        user=os.environ.get("SNOWFLAKE_USER", "RECON_SVC"),
        authenticator="SNOWFLAKE_JWT",  # key-pair login: no password exists for this user
        private_key_file=os.environ["SNOWFLAKE_PRIVATE_KEY_PATH"],
        role=ROLE,
        warehouse=WAREHOUSE,
        database=DATABASE,
        schema=SCHEMA,
        session_parameters={"QUERY_TAG": "recon_loader"},
    )


def print_plan():
    """Show every statement for one example partition, without connecting."""
    print("-- Run once, before any transaction:")
    for s in ddl_statements():
        print(s + ";\n")
    example = date(2026, 1, 1)
    print("-- Then, for each source and ingest_date partition (example: transactions):")
    path = stage_path("<run_id>", "transactions", example)
    print(put_sql(Path("data/landing/transactions/ingest_date=2026-01-01/part-0001.parquet"), path) + ";")
    print("BEGIN TRANSACTION;")
    print(delete_sql("transactions") + ";  -- bound to the partition's ingest_date")
    print(copy_sql("transactions", path, example) + ";")
    print("COMMIT;  -- or ROLLBACK if anything above failed or the row count is off")
    print(f"REMOVE {path};")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--dry-run", action="store_true", help="print the SQL and exit; no connection")
    args = parser.parse_args(argv)
    if args.dry_run:
        print_plan()
        return 0

    import snowflake.connector

    conn = get_connection()
    try:
        cur = conn.cursor(snowflake.connector.DictCursor)
        for statement in ddl_statements():
            cur.execute(statement)
        run_all_partitions(cur, run_id=uuid.uuid4().hex[:12])
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
