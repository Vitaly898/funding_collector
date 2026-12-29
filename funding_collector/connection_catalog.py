"""Reusable web connections. Legacy vaults remain in their original locations."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import uuid

from .domain import Reject
from .keystore import KeyStore, _aad
from .managed_custody import ManagedCustody

PENDING = '.connection-mutation'
RETIRED_PREFIX = '.connection-retired-'


def _bundle(identity):
    return Path('connections') / hashlib.sha256(_aad(identity)).hexdigest()


def locations(root):
    for slot in (0, 1):
        if (root / f'vault-{slot}' / 'key.json').is_file():
            yield root, slot
    directory = root / 'connections'
    if directory.exists():
        for path in sorted(directory.iterdir()):
            if not path.name.startswith('.'):
                yield path, 0


def locate(root, identity):
    path = root / _bundle(identity)
    if path.exists():
        return path, 0
    for slot in (0, 1):
        vault = root / f'vault-{slot}'
        if (vault / 'key.json').exists() and KeyStore(vault).identity() == identity:
            return root, slot
    return None


def save(root, identity, secret, password, commit):
    if locate(root, identity):
        raise Reject('connection_exists')
    directory = root / 'connections'
    directory.mkdir(mode=0o700, exist_ok=True)
    target = root / _bundle(identity)
    # Publish both the encrypted key and its matching password envelope together.
    with tempfile.TemporaryDirectory(dir=directory, prefix='.pending-') as temp:
        bundle = Path(temp) / 'bundle'
        bundle.mkdir(mode=0o700)
        KeyStore(bundle / 'vault-0').create(identity, secret, password)
        with commit():
            if not ManagedCustody.memory_only():
                ManagedCustody(bundle).enroll(0, password)
            bundle.rename(target)
            if ManagedCustody.memory_only():
                ManagedCustody(target).enroll(0, password)
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)


def _sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _move(source, target):
    if source.is_symlink() or os.path.lexists(target):
        raise Reject('unsafe connection mutation')
    source.rename(target)
    _sync_dir(source.parent)
    if source.parent != target.parent:
        _sync_dir(target.parent)


def recover_mutation(root):
    """Finish the published deletion/replacement without reopening any key."""
    for path in root.glob(RETIRED_PREFIX + '*'):
        if not re.fullmatch(re.escape(RETIRED_PREFIX) + r'[a-f0-9]{32}', path.name) or path.is_symlink():
            raise Reject('unsafe retired connection')
        shutil.rmtree(path)
    work = root / PENDING
    if work.is_symlink():
        raise Reject('unsafe connection mutation')
    if not work.exists():
        return
    with (work / 'intent.json').open() as manifest:
        record = json.load(manifest)
    source, target = record['source'], record['target']
    legacy = re.fullmatch(r'vault-([01])', source)
    bundle_pattern = r'connections/[a-f0-9]{64}'
    if (not legacy and not re.fullmatch(bundle_pattern, source)
            or target is not None and not re.fullmatch(bundle_pattern, target)
            or (root / 'connections').is_symlink()):
        raise Reject('unsafe connection mutation')
    previous = work / 'previous'
    if not previous.exists():
        _move(root / source, previous)
    if legacy:
        custody = ManagedCustody(root)
        if custody.root.exists():
            custody._directory()
            envelope = custody.root / ('slot-' + legacy[1] + '.json')
            if os.path.lexists(envelope):
                _move(envelope, work / 'previous-envelope')
    if target is not None:
        destination = root / target
        replacement = work / 'replacement'
        if replacement.exists():
            _move(replacement, destination)
        elif not (destination / 'vault-0' / 'key.json').is_file():
            raise Reject('connection replacement missing')
    # Once detached from the transaction name, cleanup can be retried safely
    # even when the new connection uses the same path as the old one.
    retired = root / (RETIRED_PREFIX + uuid.uuid4().hex)
    _move(work, retired)
    shutil.rmtree(retired)
    _sync_dir(root)


def change(root, identity, commit, *, replacement=None):
    if (root / 'connections').is_symlink():
        raise Reject('unsafe connection catalog')
    found = locate(root, identity)
    if found is None:
        raise Reject('connection_not_found')
    directory, slot = found
    vault = KeyStore(directory / f'vault-{slot}')
    if vault.identity() != identity:
        raise Reject('connection_not_found')
    source = vault.root if directory == root else directory
    with tempfile.TemporaryDirectory(prefix='.connection-draft-', dir=root) as draft:
        work = Path(draft) / 'mutation'
        work.mkdir(mode=0o700)
        target = None
        if replacement is not None:
            new_identity, secret, password = replacement
            found = locate(root, new_identity)
            if new_identity != identity and found is not None:
                raise Reject('connection_exists')
            target = _bundle(new_identity)
            bundle = work / 'replacement'
            KeyStore(bundle / 'vault-0').create(new_identity, secret, password)
            if not ManagedCustody.memory_only():
                ManagedCustody(bundle).enroll(0, password)
            _sync_dir(bundle)
        with (work / 'intent.json').open('x') as manifest:
            json.dump(dict(source=source.relative_to(root).as_posix(), target=target.as_posix() if target else None), manifest)
            manifest.flush()
            os.fsync(manifest.fileno())
        _sync_dir(work)
        with commit():
            if target:
                (root / 'connections').mkdir(mode=0o700, exist_ok=True)
            ManagedCustody(directory).forget_memory(slot)
            _move(work, root / PENDING)
            recover_mutation(root)
            if target and ManagedCustody.memory_only():
                ManagedCustody(root / target).enroll(0, password)
