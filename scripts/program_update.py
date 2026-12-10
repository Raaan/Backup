#!/usr/bin/python3
"""Compare and deploy LA Portal program files from GitHub main."""

import argparse
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile

if __package__:
    from .core_update import atomic, locks, save_journal, sha
    from .program_files import program_files, safe_target, userm_path
else:
    from core_update import atomic, locks, save_journal, sha
    from program_files import program_files, safe_target, userm_path

STATE = Path('/var/lib/la-portal')
PROFILE = Path('/root/private/la-portal.json')
INSTALL_LOCK = Path('/var/lock/la-portal-install.lock')
ORIGINS = {
    'public': 'https://github.com/Raaan/Backup.git',
    'private': 'git@github.com:Raaan/LA_Portal.git',
}


def git(*args):
    env = dict(os.environ, GIT_TERMINAL_PROMPT='0',
               GIT_SSH_COMMAND='ssh -o BatchMode=yes -o StrictHostKeyChecking=yes')
    return subprocess.check_output(['git', *args], env=env, text=True, timeout=90).strip()


def source_for(checkout):
    url = git('-C', str(checkout), 'config', '--get', 'remote.origin.url').removesuffix('.git')
    repo = url.rsplit('/', 1)[-1].lower()
    if re.fullmatch(r'(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)Raaan/(?:Backup|LA_Portal)', url, re.I):
        return 'public' if repo == 'backup' else 'private'
    raise ValueError('请指定 --source public 或 --source private')


def read_target(path):
    if path.is_symlink():
        return ('link', os.readlink(path), 0)
    if not path.exists():
        return None
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
        raise ValueError('目标文件类型或属主异常：'+str(path))
    return ('file', path.read_bytes(), stat.S_IMODE(info.st_mode))


def plan(root, server_id, previous_files):
    changes = {}
    mail = Path('/etc/systemd/system/la-weekly.service').is_file()
    renew = Path('/etc/systemd/system/la-renew.service').is_file()
    payload = list(program_files(root, server_id, mail=mail, renew=renew))
    files = {path: sha(data) for path, data, _ in payload}
    if len(files) != len(payload):
        raise ValueError('程序清单包含重复目标文件')
    targets = [(path, ('file', data, mode)) for path, data, mode in payload]
    targets += [('/usr/local/sbin/userm', ('link', userm_path(root), 0)),
                ('/usr/local/sbin/xrayupdate', ('link', '/opt/la-portal/scripts/xrayupdate', 0))]
    for name, desired in targets:
        path = Path(name)
        if path.parent.resolve() != path.parent:
            raise ValueError('目标目录通过符号链接重定向：'+name)
        current = read_target(path)
        if current and desired[0] != current[0]:
            raise ValueError('目标类型与安装清单不一致：'+name)
        if current and current[0] == 'link' and current != desired:
            if path.name != 'userm' or not re.fullmatch(r'/opt/vps-modules/userm/\d+\.\d+\.\d+/userm\.py', current[1]):
                raise ValueError('命令链接目标异常：'+name)
        if current != desired:
            if name == '/opt/la-portal/schema.sql' and current and current[1] != desired[1]:
                raise ValueError('流量数据库架构发生变化，需要该版本提供数据库迁移')
            if desired[0] == 'file' and (path.suffix == '.py' or path.name == 'xrayupdate'):
                compile(desired[1], name, 'exec')
            changes[path] = (current, desired)
    for name in sorted(previous_files.keys() - files.keys()):
        path = Path(name)
        if not safe_target(name) or path.parent.resolve() != path.parent:
            raise ValueError('无法安全移除旧程序文件：'+name)
        current = read_target(path)
        if current:
            if current[0] != 'file' or sha(current[1]) != previous_files[name]:
                raise ValueError('旧程序文件已被修改，请检查：'+name)
            changes[path] = (current, None)
    return changes, files


def write_target(path, value):
    if value is None:
        path.unlink()
        return
    kind, data, mode = value
    if kind == 'file':
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        atomic(path, data, mode)
    else:
        with tempfile.TemporaryDirectory(dir=path.parent) as temporary:
            link = Path(temporary)/'link'
            link.symlink_to(data)
            os.replace(link, path)


def apply(changes, source, revision, files):
    import fcntl

    state = STATE/'program-upgrades'
    state.mkdir(mode=0o700, exist_ok=True)
    with INSTALL_LOCK.open('a') as lock, locks():
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for journal in state.glob('*/journal.json'):
            if json.loads(journal.read_text())['status'] in ('applying', 'rollback-needs-review'):
                raise ValueError('存在未完成的程序更新，请先检查 '+str(journal))
        for path, (before, _) in changes.items():
            if read_target(path) != before:
                raise ValueError('文件在比较后发生变化：'+str(path))
        backup = Path(tempfile.mkdtemp(prefix=revision[:10]+'-', dir=state))
        marker = STATE/'program-version.json'
        previous_marker = read_target(marker)
        record = {'status': 'applying', 'source': source, 'revision': revision, 'files': {}}
        for index, (path, (before, _)) in enumerate(changes.items()):
            saved = None
            if before:
                kind, data, mode = before
                if kind == 'file':
                    name = f'before-{index}'
                    atomic(backup/name, data, 0o600)
                    data = name
                saved = {'kind': kind, 'data': data, 'mode': mode}
            record['files'][str(path)] = saved
        save_journal(backup, record)
        attempted = []
        try:
            for path, (_, desired) in changes.items():
                attempted.append(path)
                write_target(path, desired)
            marker_value = ('file', json.dumps({'source': source, 'revision': revision, 'files': files}).encode(), 0o600)
            write_target(marker, marker_value)
            record['status'] = 'committed'
            save_journal(backup, record)
        except BaseException:
            record['status'] = 'rolled-back'
            try:
                if read_target(marker) != previous_marker:
                    write_target(marker, previous_marker)
            except (OSError, ValueError):
                record['status'] = 'rollback-needs-review'
            for path in reversed(attempted):
                before, desired = changes[path]
                try:
                    actual = read_target(path)
                    if actual == before:
                        continue
                    if actual != desired:
                        raise ValueError('Concurrent change')
                    write_target(path, before)
                except (OSError, ValueError):
                    record['status'] = 'rollback-needs-review'
            save_journal(backup, record)
            raise RuntimeError('程序更新中断，状态：'+record['status']+'，备份：'+str(backup)) from None
    print('程序更新完成，备份：'+str(backup))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', choices=ORIGINS)
    parser.add_argument('--config', type=Path)
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    if sys.platform != 'linux' or os.geteuid() != 0:
        parser.error('请在 LA Portal 服务器用 root 执行')
    try:
        installed = json.loads((STATE/'install.json').read_text())
        if installed['status'] not in ('installed-awaiting-acceptance', 'accepted'):
            raise ValueError('仅支持已完成安装的 LA Portal 实例')
        marker = STATE/'program-version.json'
        previous = json.loads(marker.read_text()) if marker.exists() else {}
        source = args.source or previous.get('source') or installed.get('program_source')
        source = source or source_for(Path(__file__).resolve().parents[1])
        profile = args.config or Path(installed.get('profile', PROFILE))
        server_id = installed.get('server_id') or json.loads(profile.read_text(encoding='utf-8-sig'))['server_id']
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}', server_id):
            raise ValueError('服务器 ID 无效')
        with tempfile.TemporaryDirectory(prefix='la-portal-release-') as temporary:
            root = Path(temporary)/'release'
            git('clone', '--quiet', '--depth=1', '--branch', 'main', '--', ORIGINS[source], str(root))
            revision = git('-C', str(root), 'rev-parse', 'HEAD')
            changes, files = plan(root, server_id, previous.get('files', installed.get('programs', {})))
            print('当前程序提交：'+previous.get('revision', installed.get('program_revision', '旧版未记录')))
            print('GitHub '+source+' main：'+revision)
            for path, (before, desired) in changes.items():
                action = '移除' if desired is None else '更新' if before else '新增'
                print(f'{action} {path}')
            if not changes:
                print('已部署的程序文件与仓库一致。')
            elif not args.check:
                if input('输入 APPLY 确认更新，其他输入取消：').strip() == 'APPLY':
                    apply(changes, source, revision, files)
                else:
                    print('已取消更新。')
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
        parser.exit(1, f'程序更新停止：{error}\n')
    except EOFError:
        print('已取消更新。')


if __name__ == '__main__':
    main()
