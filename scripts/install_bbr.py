"""Optional host TCP default for fresh installs. Never change a device qdisc."""
import pathlib
import re
import subprocess

CURRENT = pathlib.Path('/proc/sys/net/ipv4/tcp_congestion_control')
AVAILABLE = CURRENT.with_name('tcp_available_congestion_control')
SYSCTL = pathlib.Path('/etc/sysctl.d/99-zz-la-portal-bbr.conf')
MODULE = pathlib.Path('/etc/modules-load.d/la-portal-bbr.conf')


def settings(previous):
    return {SYSCTL: f'# LA Portal, previous TCP default {previous}\nnet.ipv4.tcp_congestion_control = bbr\n',
            MODULE: 'tcp_bbr\n'}


def restore(state):
    if not state or not state.get('managed'):
        return
    previous = state['previous']
    files = settings(previous)
    try:
        for path in files:
            if path.is_symlink() or (path.exists() and path.read_bytes() != files[path].encode()):
                print('BBR warning: changed configuration retained', path)
                return
        if CURRENT.read_text().strip() == 'bbr':
            CURRENT.write_text(previous + '\n')
        for path in files:
            path.unlink(missing_ok=True)
        state['managed'] = False
    except OSError as exc:
        print('BBR warning: manual recovery required', exc)


def configure():
    state = {'managed': False}
    created = []
    try:
        previous = CURRENT.read_text().strip()
        state['previous'] = previous
        if previous == 'bbr':
            print('BBR already active, existing configuration retained')
            return state
        if not re.fullmatch(r'[a-zA-Z0-9_-]+', previous):
            raise OSError('unknown TCP default')
        if 'bbr' not in AVAILABLE.read_text().split():
            subprocess.run(['modprobe', 'tcp_bbr'], check=True, capture_output=True, timeout=10)
            if 'bbr' not in AVAILABLE.read_text().split():
                raise OSError('kernel does not offer bbr')
        for path, content in settings(previous).items():
            with path.open('xb') as stream:
                created.append(path)
                stream.write(content.encode())
        state['managed'] = True
        CURRENT.write_text('bbr\n')
        if CURRENT.read_text().strip() != 'bbr':
            raise OSError('TCP default did not change')
        print('BBR enabled for new TCP sockets and configured for boot')
    except (OSError, subprocess.SubprocessError) as exc:
        if state['managed']:
            restore(state)
        else:
            for path in created:
                try:
                    path.unlink(missing_ok=True)
                except OSError as error:
                    print('BBR warning: check partial file', error)
        print('BBR warning: setup incomplete, continuing installation', exc)
    return state


def verify():
    """Report the TCP algorithm inherited from each Xray listener."""
    results = {}
    for port in (443, 8443):
        algorithm = 'unknown'
        try:
            output = subprocess.check_output(
                ['ss', '-Hltnip', 'sport = :' + str(port)], text=True, timeout=5)
            match = re.search(r'(?m)^LISTEN\s+.*?"xray",pid=\d+.*\n\s*([\w-]+)\s', output)
            if match:
                algorithm = match[1]
        except (OSError, subprocess.SubprocessError) as exc:
            print('BBR warning: listener check unavailable', exc)
        results[str(port)] = algorithm
        print('BBR PASS' if algorithm == 'bbr' else 'BBR warning', 'Xray TCP', port, algorithm)
    return results
