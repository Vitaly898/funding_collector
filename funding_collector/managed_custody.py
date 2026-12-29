"""Process-memory passphrases or legacy machine-bound envelopes; never execution authority.

The machine master and a complete backup decrypt these envelopes by design.
No SDK import, network access, or key export is performed here.
"""
import hashlib
import json
import os
from pathlib import Path
import stat
import threading
import uuid

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from .domain import Reject
from .keystore import KeyStore, _aad


class ManagedCustody:
    # Shared by the web process's strategy services, never serialized. A binding
    # includes the ciphertext digest, so replacing a key invalidates its entry.
    _passwords = {}
    _lock = threading.Lock()

    @staticmethod
    def memory_only():
        mode = os.environ.get('FC_CUSTODY_MODE', 'disk')
        if mode not in ('memory', 'disk'):
            raise Reject('invalid custody mode')
        return mode == 'memory'

    def __init__(self, root):
        self.root = Path(root) / 'managed-custody'
        self.service_root = Path(root)

    def _directory(self, create=False):
        if create:
            self.root.mkdir(mode=0o700, exist_ok=True)
        s = self.root.lstat()
        if not stat.S_ISDIR(s.st_mode) or stat.S_IMODE(s.st_mode) != 0o700 or s.st_uid != os.getuid():
            raise Reject('managed_custody_unsafe')

    def _read(self, path, limit=16384):
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, 'rb') as f:
            s = os.fstat(f.fileno())
            if (not stat.S_ISREG(s.st_mode) or stat.S_IMODE(s.st_mode) != 0o600
                    or s.st_uid != os.getuid() or s.st_nlink != 1 or s.st_size > limit):
                raise Reject('managed_custody_unsafe')
            data = f.read(limit + 1)
            if len(data) > limit:
                raise Reject('managed_custody_unsafe')
            return data

    def _atomic(self, path, data):
        # Never follow/replace an unsafe existing target, even during re-enrollment.
        if os.path.lexists(path):
            self._read(path)
        temp = self.root / ('.pending-' + uuid.uuid4().hex)
        try:
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, 'wb') as f:
                f.write(data); f.flush(); os.fsync(f.fileno())
            os.replace(temp, path)
            fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            temp.unlink(missing_ok=True)

    def _master(self, create=False):
        path = self.root / 'master'
        if not os.path.lexists(path):
            if not create or any(self.root.glob('slot-*.json')):
                raise Reject('managed_master_missing')
            self._atomic(path, os.urandom(32))
        master = self._read(path, 32)
        if len(master) != 32:
            raise Reject('managed_master_corrupt')
        return master

    def binding(self, slot):
        if type(slot) is not int or slot not in (0, 1):
            raise Reject('invalid_leg')
        directory = self.service_root / f'vault-{slot}'
        # Hash exact bounded file bytes, not a reserialized document.
        raw = self._read(directory / 'key.json', 8192)
        vault = KeyStore(directory)
        identity = vault.identity()
        return json.dumps(dict(version=1, slot=slot, vault_sha256=hashlib.sha256(raw).hexdigest(),
                               identity=_aad(identity).decode()), sort_keys=True, separators=(',', ':')).encode()

    def enroll(self, slot, password):
        binding = self.binding(slot)
        if self.memory_only():
            with self._lock:
                if self._passwords.setdefault(binding, password) != password:
                    raise Reject('managed_custody_conflict')
            return
        self._directory(create=True)
        master = self._master(create=True)
        # Authenticate all prior envelopes before any update: a damaged/swapped
        # master must never silently become the key for newly enrolled state.
        for path in self.root.glob('slot-*.json'):
            raw = json.loads(self._read(path))
            AESGCM(master).decrypt(bytes.fromhex(raw['nonce']), bytes.fromhex(raw['ciphertext']), raw['binding'].encode())
        target = self.root / f'slot-{slot}.json'
        if os.path.lexists(target):
            if self.password(slot) != password:
                raise Reject('managed_custody_conflict')
            return
        nonce = os.urandom(12)
        encrypted = AESGCM(master).encrypt(nonce, password.encode(), binding)
        self._atomic(self.root / f'slot-{slot}.json', json.dumps(dict(version=1, binding=binding.decode(),
                     nonce=nonce.hex(), ciphertext=encrypted.hex()), sort_keys=True).encode())

    def password(self, slot):
        try:
            if self.memory_only():
                binding = self.binding(slot)
                with self._lock:
                    return self._passwords[binding]
            self._directory()
            master = self._master()
            raw = json.loads(self._read(self.root / f'slot-{slot}.json'))
            binding = self.binding(slot)
            if set(raw) != {'version', 'binding', 'nonce', 'ciphertext'} or raw['version'] != 1 or raw['binding'] != binding.decode():
                raise ValueError()
            nonce = bytes.fromhex(raw['nonce'])
            if len(nonce) != 12:
                raise ValueError()
            value = AESGCM(master).decrypt(nonce, bytes.fromhex(raw['ciphertext']), binding).decode()
            if not 16 <= len(value) <= 8192:
                raise ValueError()
            return value
        except Exception:
            raise Reject('managed_custody_unavailable') from None

    def forget_memory(self, slot):
        if self.memory_only():
            binding = self.binding(slot)
            with self._lock:
                self._passwords.pop(binding, None)

    def ready(self, slot):
        try:
            self.password(slot)
            return True
        except Exception:
            return False
