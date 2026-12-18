"""Audit small verified counter-rollover gaps without assigning them to an hour."""
import re

from counter_engine import utc

MAX_ROLLOVER_BYTES = 10 * 1024 * 1024
RELATIVE_ROLLOVER_DENOMINATOR = 1000  # 0.1% = 1/1000
MAX_SAMPLE_INTERVAL_SECONDS = 180


def table_exists(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                      "AND name='v1_recovery_unallocated'").fetchone() is not None


def ensure_schema(db):
    """Migrate the caller's staged copy, retaining the original measured view."""
    if table_exists(db):
        # Accept ledgers that already have the deployed gap format. Do not
        # silently invent a measured view if a partial migration is detected.
        view = db.execute("SELECT sql FROM sqlite_master WHERE type='view' "
                          "AND name='v1_account_period'").fetchone()
        if not view or 'v1_recovery_unallocated' not in view[0].lower():
            raise RuntimeError("Incomplete V1 recovery migration")
        return
    view = db.execute("SELECT sql FROM sqlite_master WHERE type='view' "
                      "AND name='v1_account_period'").fetchone()
    original = re.subn(r"\ACREATE\s+VIEW\s+v1_account_period\s+AS\s+",
                       "CREATE VIEW v1_account_period_measured AS ",
                       view[0] if view else '', count=1, flags=re.I)
    if original[1] != 1:
        raise RuntimeError("Unrecognized V1 account period view")
    db.execute("""CREATE TABLE v1_recovery_unallocated(
         period_id TEXT NOT NULL REFERENCES billing_periods(period_id),
         account_id TEXT NOT NULL REFERENCES accounts(account_id),
         start_exclusive_utc TEXT NOT NULL, end_inclusive_utc TEXT NOT NULL,
         upload_bytes INTEGER NOT NULL CHECK(upload_bytes>=0),
         download_bytes INTEGER NOT NULL CHECK(download_bytes>=0),
         PRIMARY KEY(period_id,account_id,start_exclusive_utc,end_inclusive_utc))""")
    db.execute(original[0])
    db.execute("DROP VIEW v1_account_period")
    db.execute("""CREATE VIEW v1_account_period AS
      SELECT m.period_id,m.account_id,m.canonical_name,
      m.upload_bytes+COALESCE(g.u,0) AS upload_bytes,
      m.download_bytes+COALESCE(g.d,0) AS download_bytes,
      m.total_bytes+COALESCE(g.u+g.d,0) AS total_bytes
      FROM v1_account_period_measured m LEFT JOIN
       (SELECT period_id,account_id,SUM(upload_bytes) AS u,SUM(download_bytes) AS d
        FROM v1_recovery_unallocated GROUP BY period_id,account_id) g
      USING(period_id,account_id)""")


def accept_small_rollover(db, expected, period, last, stamp, changed, unsafe):
    """Record only a bounded shortfall from one existing XHTTP counter generation."""
    seconds = (utc(stamp)-utc(last)).total_seconds()
    if unsafe or len(changed) != 1 or not 0 < seconds <= MAX_SAMPLE_INTERVAL_SECONDS:
        return None
    (source, account), = changed
    if source.rsplit('/', 1)[-1] != 'xhttp443':
        return None
    rows = {}
    for aid, name, up, down in db.execute(
        "SELECT account_id,canonical_name,upload_bytes,download_bytes "
        "FROM v1_account_period WHERE period_id=?", (period,)
    ):
        if up or down:
            key = name.casefold()
            if key in rows:
                return None
            rows[key] = up, down, aid
    diffs = {}
    for name in expected.keys() | rows.keys():
        up, down = expected.get(name, (0, 0))
        old_up, old_down, _ = rows.get(name, (0, 0, None))
        if (up, down) != (old_up, old_down):
            diffs[name] = up-old_up, down-old_down
    if set(diffs) != {account} or account not in rows or account not in expected:
        return None
    up, down = diffs[account]
    error = up+down
    if (min(up, down) < 0 or error <= 0
            or (error > MAX_ROLLOVER_BYTES
                and error*RELATIVE_ROLLOVER_DENOMINATOR > sum(expected[account]))):
        return None
    ensure_schema(db)
    db.execute("""INSERT INTO v1_recovery_unallocated
        (period_id,account_id,start_exclusive_utc,end_inclusive_utc,upload_bytes,download_bytes)
        VALUES (?,?,?,?,?,?)""", (period, rows[account][2], last, stamp, up, down))
    return up, down


def coverage_gaps(db, period=None):
    if not table_exists(db):
        return []
    params = (period,) if period is not None else ()
    where = " WHERE period_id=?" if params else ""
    return db.execute("SELECT start_exclusive_utc,end_inclusive_utc,"
                      "SUM(upload_bytes+download_bytes) FROM v1_recovery_unallocated"
                      + where + " GROUP BY start_exclusive_utc,end_inclusive_utc"
                      " ORDER BY start_exclusive_utc", params).fetchall()
