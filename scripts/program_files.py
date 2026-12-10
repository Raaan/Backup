"""Files deployed from the repository by both installation and upgrades."""

import json
from pathlib import PurePosixPath

ROOT_TOOLS = {'/root/xray-usage-collect.py', '/root/xray_common.py',
              '/root/xray-v1-monthly-v2.py', '/usr/local/sbin/weekly-now'}


def userm_path(root):
    manifest = json.loads((root/'scripts/program-files.json').read_text(encoding='utf-8'))
    destinations = [target for source, target, _ in manifest['base'] if source == 'modules/userm/userm.py']
    if len(destinations) != 1 or not safe_target(destinations[0]) or not destinations[0].startswith('/opt/vps-modules/userm/'):
        raise ValueError('Invalid userm deployment target')
    return destinations[0]


def safe_target(target):
    path = PurePosixPath(target)
    return (path.as_posix() == target and '..' not in path.parts and
            (target in ROOT_TOOLS or
             (target.startswith(('/opt/la-portal/', '/opt/vps-modules/userm/')) and
              (path.suffix in ('.py', '.sql') or target == '/opt/la-portal/scripts/xrayupdate'))))


def program_files(root, server_id, *, mail=False, renew=False):
    manifest = json.loads((root/'scripts/program-files.json').read_text(encoding='utf-8'))
    entries = list(manifest['base'])
    for path in sorted((root/'modules/usage/v1_core').glob('*.py')):
        entries.append((path.relative_to(root).as_posix(), '/opt/la-portal/v1_core/'+path.name, '600'))
    for source, target, mode in entries + (manifest['mail'] if mail else []) + (manifest['renew'] if renew else []):
        relative = PurePosixPath(source)
        path = root/source
        if (relative.is_absolute() or '..' in relative.parts or
                not path.resolve().is_relative_to(root.resolve()) or not safe_target(target) or
                mode not in ('600', '700', '755')):
            raise ValueError('Invalid program deployment entry: '+target)
        data = path.read_bytes()
        if path.suffix == '.py' and [source,target,mode] not in manifest['mail']:
            data = data.replace(b'fair-light-1', server_id.encode('ascii'))
        yield target, data, int(mode, 8)
