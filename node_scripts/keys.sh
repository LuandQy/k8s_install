#!/usr/bin/env bash
set -euo pipefail
# --check is read-only and runs on all targets before any public-key write.
# A private key is never copied to nodes. Python/OpenSSH must already be present.
command -v python3 >/dev/null || { printf 'SSH key policy: Python 3 is required before key distribution\n' >&2; exit 1; }
python3 - "$@" <<'PY'
import base64
import errno
import fcntl
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys


class PolicyError(Exception):
    pass


def fail(message):
    raise PolicyError(message)


def blob(value):
    try:
        return base64.b64decode(value + '=' * ((-len(value)) % 4), validate=True)
    except (ValueError, UnicodeError):
        return None


def existing_match(content, key_type, key_blob, encoded):
    found = False
    try:
        text = content.decode('utf-8')
    except UnicodeError:
        fail('authorized_keys is not valid UTF-8; review manually')
    if re.search(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', text):
        fail('authorized_keys contains control characters; review manually')
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        try:
            # Read only the options/key/blob prefix. Comments are free text and
            # may contain unmatched quotes (e.g. Bob's laptop), not shell input.
            lexer = shlex.shlex(line, posix=True)
            lexer.whitespace_split = True
            lexer.commenters = ''
            first, second = lexer.get_token(), lexer.get_token()
            if blob(second or '') == key_blob:
                if first != key_type or not re.match(re.escape(key_type) + r'[ \t]+', line.lstrip()):
                    fail('ambiguous key type in authorized_keys; review manually')
                found = True
                continue
            if first and first.startswith(('ssh-', 'ecdsa-', 'sk-')):
                # A different unrestricted key; its trailing comment is ignored.
                continue
            third = lexer.get_token()
            if blob(third or '') == key_blob:
                if second != key_type:
                    fail('ambiguous key type in authorized_keys; review manually')
                fail('restricted authorized_keys entry exists for this key; refusing to broaden its permissions')
        except ValueError:
            if encoded in line:
                fail('ambiguous existing entry for this public key; refusing unrestricted append')
            continue
        if encoded in line:
            fail('ambiguous existing entry for this public key; review manually')
    return found


def try_lock(path):
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        return fd
    except OSError as error:
        os.close(fd)
        if error.errno in (errno.EOPNOTSUPP, errno.ENOLCK, errno.ENOSYS, errno.EINVAL, errno.EBADF):
            return None
        raise


def main():
    args = sys.argv[1:]
    check = len(args) == 2 and args[0] == '--check'
    if not (check or len(args) == 1):
        fail('usage: keys.sh [--check] PUBLIC_KEY')
    public = args[-1]
    if '\n' in public or '\r' in public or len(public) > 16384:
        fail('one public key is required')
    parts = public.split()
    if (len(parts) < 2 or not re.fullmatch(r'ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(?:256|384|521)', parts[0])
            or not blob(parts[1])):
        fail('public key format is unsupported')
    key_blob = blob(parts[1])
    canonical = parts[0] + ' ' + base64.b64encode(key_blob).decode('ascii')
    ssh_keygen = shutil.which('ssh-keygen') or '/usr/bin/ssh-keygen'
    result = subprocess.run([ssh_keygen, '-l', '-f', '/dev/stdin'],
                            input=(canonical + '\n').encode('ascii'), stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, timeout=10, check=False)
    if result.returncode:
        fail('public key is invalid')

    home_dir = os.environ['HOME']
    if not os.path.isdir(home_dir):
        fail('home directory does not exist')
    ssh_dir = os.path.join(home_dir, '.ssh')
    auth_file = os.path.join(ssh_dir, 'authorized_keys')

    if os.path.lexists(ssh_dir) and not os.path.isdir(ssh_dir):
        fail('.ssh exists and is not a directory')
    if not os.path.isdir(ssh_dir):
        if check:
            print('SSH key policy: no existing authorized_keys conflict')
            return
        os.makedirs(ssh_dir, mode=0o700, exist_ok=True)
    if not check and (stat.S_IMODE(os.stat(ssh_dir).st_mode) & 0o077):
        os.chmod(ssh_dir, 0o700)

    lock_fd = None if check else try_lock(ssh_dir)
    try:
        if os.path.lexists(auth_file) and not os.path.isfile(auth_file):
            fail('authorized_keys exists and is not a regular file')
        if not os.path.isfile(auth_file):
            if check:
                print('SSH key policy: no existing authorized_keys conflict')
                return
            fd = os.open(auth_file, os.O_WRONLY | os.O_CREAT, 0o600)
            os.close(fd)
            os.chmod(auth_file, 0o600)
            content = b''
        else:
            if not check and (stat.S_IMODE(os.stat(auth_file).st_mode) & 0o077):
                os.chmod(auth_file, 0o600)
            if os.path.getsize(auth_file) > 1024 * 1024:
                fail('authorized_keys exceeds 1 MiB; review manually')
            with open(auth_file, 'rb') as stream:
                content = stream.read(1024 * 1024 + 1)
            if len(content) > 1024 * 1024:
                fail('authorized_keys exceeds 1 MiB; review manually')

        found = existing_match(content, parts[0], key_blob, parts[1])
        if check or found:
            print('SSH key policy: already authorized' if found else 'SSH key policy: safe to append')
            return

        addition = (b'\n' if content and not content.endswith(b'\n') else b'') + (canonical + '\n').encode('ascii')
        with open(auth_file, 'ab') as stream:
            stream.write(addition)
            stream.flush()
            os.fsync(stream.fileno())
        print('SSH key policy: public key appended; existing entries preserved')
    finally:
        if lock_fd is not None:
            os.close(lock_fd)


os.umask(0o077)
try:
    main()
except (PolicyError, OSError, KeyError, subprocess.TimeoutExpired) as error:
    message = str(error) if isinstance(error, PolicyError) else 'unsafe or unavailable key path; no existing entry was replaced'
    print('SSH key policy: ' + message, file=sys.stderr)
    sys.exit(1)
PY
