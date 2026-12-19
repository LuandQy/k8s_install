#!/usr/bin/env python3
"""Zero-dependency SSH password feeder using SSH_ASKPASS without PTY stdin/stdout distortion."""
import os
import subprocess
import sys


def main(argv=None):
    args = sys.argv[1:] if argv is None else list(argv)
    if os.environ.get('RISE_SSH_ASKPASS_HELPER') == '1':
        sys.stdout.write(os.environ.get('SSHPASS', '') + '\n')
        sys.stdout.flush()
        return 0

    if not args:
        sys.stderr.write('Usage: ssh-pass.py <ssh-command> [args...]\n')
        return 2
    if 'SSHPASS' not in os.environ:
        sys.stderr.write('ssh-pass.py: SSHPASS environment variable is not set\n')
        return 2

    env = os.environ.copy()
    env['RISE_SSH_ASKPASS_HELPER'] = '1'
    env['SSH_ASKPASS'] = os.path.abspath(__file__)
    env['SSH_ASKPASS_REQUIRE'] = 'force'
    env.setdefault('DISPLAY', 'rise:0')
    env.pop('SSH_AUTH_SOCK', None)

    proc = subprocess.run(
        args,
        env=env,
        stdin=sys.stdin,
        stdout=sys.stdout,
        stderr=sys.stderr,
        start_new_session=True,
        check=False,
    )
    return proc.returncode


if __name__ == '__main__':
    raise SystemExit(main())
