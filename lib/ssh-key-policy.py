#!/usr/bin/env python3
"""Validate or create a controller deployment key; never silently replace it.

Only public key material reaches stdout. Symlinks and SUDO_USER-owned keys are
allowed; overly permissive private key modes are fixed to 0600 with a warning.
"""
import base64
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile


class PolicyError(Exception):
    pass


def fail(message):
    raise PolicyError(message)


def public_parts(data):
    try:
        text = data.decode('utf-8').strip()
        if '\n' in text or '\r' in text or len(text) > 16384:
            fail('public key must contain exactly one supported key')
        parts = text.split()
        if len(parts) < 2 or not re.fullmatch(r'ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(?:256|384|521)', parts[0]):
            fail('public key type or format is unsupported')
        raw = base64.b64decode(parts[1], validate=True)
        length = struct.unpack('>I', raw[:4])[0]
        if raw[4:4 + length].decode('ascii') != parts[0]:
            fail('public key type does not match its data')
        return parts[0], raw, parts[0] + ' ' + base64.b64encode(raw).decode('ascii')
    except (ValueError, UnicodeError, struct.error, IndexError):
        fail('public key format is invalid')


def validate_path(path):
    if not re.fullmatch(r'/[a-zA-Z0-9_./-]+', path) or '..' in path or path.endswith('/'):
        fail('SSH_KEY must be a plain absolute file path')
    key_path = Path(path)
    if not key_path.name:
        fail('SSH_KEY must name a file')
    return key_path


def ssh_keygen_bin():
    return shutil.which('ssh-keygen') or '/usr/bin/ssh-keygen'


def derive(key_path):
    try:
        result = subprocess.run(
            [ssh_keygen_bin(), '-y', '-P', '', '-f', str(key_path)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired):
        fail('could not inspect the deployment private key with ssh-keygen')
    if result.returncode:
        fail('private key is invalid or encrypted; an unencrypted dedicated deployment key is required')
    return public_parts(result.stdout)


def publish_public(pub_path, content):
    fd = os.open(str(pub_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w', encoding='ascii') as stream:
        stream.write(content + '\n')
        stream.flush()
        os.fsync(stream.fileno())


def check_existing_file(path, private):
    if not os.path.lexists(str(path)):
        return False
    try:
        info = os.stat(str(path))
    except FileNotFoundError:
        fail('key symlink target does not exist: ' + str(path))
    if not stat.S_ISREG(info.st_mode):
        fail('key file must be a regular file: ' + str(path))
    if not 0 < info.st_size <= (1024 * 1024 if private else 16384):
        fail('key file is empty or exceeds the size limit')
    if private:
        mode_bits = stat.S_IMODE(info.st_mode)
        if mode_bits & 0o077:
            print(
                f'SSH key policy: [WARN] private key {path} has mode {oct(mode_bits)}; fixing to 0600',
                file=sys.stderr,
            )
            try:
                os.chmod(str(path), 0o600)
            except OSError as error:
                fail(f'could not chmod 0600 on private key {path}: {error}')
    return True


def ensure(mode, path):
    if mode not in ('bootstrap', 'key'):
        fail('mode must be bootstrap or key')
    key_path = validate_path(path)
    pub_path = Path(str(key_path) + '.pub')
    parent = key_path.parent
    if parent.exists():
        if not parent.is_dir():
            fail('SSH_KEY parent must be a directory')
    elif mode == 'key':
        fail('key mode requires an existing private key')
    else:
        os.makedirs(str(parent), mode=0o700, exist_ok=True)

    has_private = check_existing_file(key_path, True)
    has_public = check_existing_file(pub_path, False)

    if not has_private:
        if has_public:
            fail('orphan public key exists; refusing to replace it or generate a conflicting pair')
        if mode == 'key':
            fail('key mode requires an existing private key')
        temp = tempfile.mkdtemp(prefix='.rise-key-', dir=str(parent))
        try:
            candidate = os.path.join(temp, 'key')
            result = subprocess.run(
                [ssh_keygen_bin(), '-q', '-t', 'ed25519', '-N', '', '-f', candidate],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=15, check=False)
            if result.returncode:
                fail('could not generate a deployment key')
            with open(candidate + '.pub', 'rb') as stream:
                canonical = public_parts(stream.read(16385))[2]
            os.chmod(candidate, 0o600)
            os.chmod(candidate + '.pub', 0o600)
            os.link(candidate, str(key_path))
            try:
                os.link(candidate + '.pub', str(pub_path))
            except BaseException:
                if os.path.lexists(str(key_path)):
                    os.unlink(str(key_path))
                raise
            return canonical
        finally:
            shutil.rmtree(temp, ignore_errors=True)

    derived = derive(key_path)
    if has_public:
        with open(str(pub_path), 'rb') as stream:
            public = public_parts(stream.read(16385))
        if public[:2] != derived[:2]:
            fail('existing public key does not match private key; files were not changed')
    else:
        publish_public(pub_path, derived[2])
    return derived[2]


def main():
    os.umask(0o077)
    if len(sys.argv) != 3:
        print('usage: ssh-key-policy.py bootstrap|key SSH_KEY', file=sys.stderr)
        return 1
    try:
        print(ensure(sys.argv[1], sys.argv[2]))
        return 0
    except (PolicyError, OSError, subprocess.TimeoutExpired) as error:
        message = str(error) if isinstance(error, PolicyError) else 'unavailable key path or key creation error; existing files were not overwritten'
        print('SSH key policy: ' + message, file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
