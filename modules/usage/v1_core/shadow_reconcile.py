import sqlite3
from contextlib import closing
from pathlib import Path

from xray_common import normalize_user
SOURCE_TYPES = (
    ('xray-main', 'main', 'last_counters'),
    ('xhttp443', 'xhttp443', 'xhttp443_last_counters'),
    ('hy2-udp443', 'hy2', 'hy2_last_counters'),
)
INSTALLED_CORE = Path('/opt/la-portal/v1_core')
DATABASE = Path('/var/lib/xray-usage-v1/usage.db')


def installed_server_id(database):
    """Read the identity already registered in the local ledger."""
    uri = database.resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as db:
        rows = db.execute('SELECT source_id FROM sources WHERE enabled=1').fetchall()
    expected = {suffix for suffix, _, _ in SOURCE_TYPES}
    names = {}
    for (source,) in rows:
        prefix, separator, suffix = source.partition('/')
        if separator and prefix and suffix in expected:
            names.setdefault(prefix, set()).add(suffix)
    if len(names) != 1 or next(iter(names.values())) != expected:
        raise ValueError('Local traffic ledger must contain one complete enabled source set')
    return next(iter(names))


# Repository fixtures use the rendered template. Installed collectors use the
# ledger, so replacing this file alone cannot switch an existing server ID.
SERVER_ID = (installed_server_id(DATABASE)
             if Path(__file__).resolve().parent == INSTALLED_CORE else 'fair-light-1')
SOURCES = tuple((f'{SERVER_ID}/{suffix}', key, registry, ['*'])
                for suffix, key, registry in SOURCE_TYPES)

def canonical(raw):
    return normalize_user(raw)

def source_counters(state, registry):
    result = []
    for key, value in state.get(registry, {}).items():
        parts = key.split('>>>')
        if (len(parts) != 4 or parts[0] != 'user' or parts[2] != 'traffic'
                or parts[3] not in ('uplink', 'downlink')
                or type(value) is not int or value < 0):
            raise ValueError('Invalid source counter')
        result.append((parts[1], parts[3], value))
    return result

