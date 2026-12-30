"""One writer for the encrypted routing registry and its live snapshot."""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from threading import Lock

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from routing import PLOT_OUTPUT_LIMITS, Routes, RoutingConfig, compile_routes, starter_config


class SecretUpdate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    provider_id: str
    ref: str
    value: SecretStr


class Apply(BaseModel):
    model_config = ConfigDict(extra='forbid')
    revision: int = Field(strict=True, ge=0)
    config: RoutingConfig
    secret_updates: list[SecretUpdate] = Field(default_factory=list)


class FieldError(ValueError):
    def __init__(self, path: tuple[str | int, ...], message: str):
        super().__init__(message)
        self.path = path


class Conflict(RuntimeError):
    pass


class StorageError(RuntimeError):
    pass


_RESTORE = 'Routing storage unavailable; restore routing.sqlite and its matching master.key from backup.'


def _cipher(path: Path, *, initialize: bool = False) -> AESGCM:
    if initialize and not path.exists():
        # Creation runs before the listeners start; never change process umask at runtime.
        previous = os.umask(0o077)
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        finally:
            os.umask(previous)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(AESGCM.generate_key(bit_length=256))
            stream.flush()
            os.fsync(stream.fileno())
    key = path.read_bytes()
    if len(key) != 32:
        raise StorageError(_RESTORE)
    return AESGCM(key)


def _bindings(config: RoutingConfig):
    for i, provider in enumerate(config.providers):
        for j, key in enumerate(provider.keys):
            yield (provider.id, key.ref), key, ('config', 'providers', i, 'keys', j)


def _binding(identity, key) -> bytes:
    # Key.origin is canonicalized by routing.origin on input.
    return json.dumps([*identity, key.origin]).encode()


def _manifest(revision: int, public: str, rows: dict) -> bytes:
    # Authenticate public settings and the exact credential set, even for local-only installs.
    entries = [(p, ref, nonce.hex(), data.hex()) for (p, ref), (nonce, data) in sorted(rows.items())]
    return json.dumps(['settings', revision, public, entries]).encode()


def _initialize(db, cipher):
    db.execute('''CREATE TABLE settings (
        id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL,
        config TEXT NOT NULL, nonce BLOB NOT NULL, tag BLOB NOT NULL)''')
    db.execute('''CREATE TABLE credentials (
        provider_id TEXT NOT NULL, ref TEXT NOT NULL, nonce BLOB NOT NULL, ciphertext BLOB NOT NULL,
        PRIMARY KEY(provider_id, ref))''')
    nonce = os.urandom(12)
    tag = cipher.encrypt(nonce, b'', _manifest(0, '', {}))
    db.execute("INSERT INTO settings VALUES (1, 0, '', ?, ?)", (nonce, tag))


def _load(db, cipher):
    record = db.execute('SELECT revision, config, nonce, tag FROM settings WHERE id=1').fetchone()
    if not record:
        raise StorageError(_RESTORE)
    revision, public, nonce, tag = record
    rows = {(p, ref): (n, data) for p, ref, n, data in db.execute(
        'SELECT provider_id, ref, nonce, ciphertext FROM credentials')}
    try:
        cipher.decrypt(nonce, tag, _manifest(revision, public, rows))
        config = RoutingConfig.model_validate_json(public) if revision else starter_config()
        secrets = {identity: cipher.decrypt(*rows[identity], _binding(identity, key)).decode()
                   for identity, key, _ in _bindings(config) if revision}
    except (InvalidTag, ValueError, TypeError, KeyError, AttributeError):
        raise StorageError(_RESTORE) from None
    return revision, config, secrets, rows


def _resolve(change: Apply, previous: RoutingConfig, retained: dict):
    old = {identity: key.origin for identity, key, _ in _bindings(previous)}
    updates = {}
    for index, update in enumerate(change.secret_updates):
        identity = update.provider_id, update.ref
        if identity in updates:
            raise FieldError(('secret_updates', index, 'value'), 'Schlüssel mehrfach gesetzt.')
        updates[identity] = update.value.get_secret_value()
    secrets = {}
    for identity, key, path in _bindings(change.config):
        if identity in secrets:
            raise FieldError((*path, 'ref'), 'Doppelte Schlüsselreferenz.')
        if identity in updates:
            value = updates[identity]
        elif identity in retained and old[identity] == key.origin:
            value = retained[identity]
        else:
            raise FieldError((*path, 'origin'), 'API-Schlüssel für diesen Ursprung neu eingeben.')
        secrets[identity] = value
        key.has_secret = True
    if updates.keys() - secrets.keys():
        raise FieldError(('secret_updates',), 'Unbekannte Schlüsselreferenz.')
    return secrets, updates


def _save(db, cipher, change, rows, secrets, updates):
    for identity in rows.keys() - secrets.keys():
        db.execute('DELETE FROM credentials WHERE provider_id=? AND ref=?', identity)
        del rows[identity]
    for identity, key, _ in _bindings(change.config):
        if identity in updates:
            nonce = os.urandom(12)
            data = cipher.encrypt(nonce, updates[identity].encode(), _binding(identity, key))
            rows[identity] = nonce, data
            db.execute('INSERT OR REPLACE INTO credentials VALUES (?, ?, ?, ?)', (*identity, nonce, data))
    public = change.config.model_dump_json()
    revision = change.revision + 1
    nonce = os.urandom(12)
    tag = cipher.encrypt(nonce, b'', _manifest(revision, public, rows))
    result = db.execute('UPDATE settings SET revision=?, config=?, nonce=?, tag=? WHERE id=1 AND revision=?',
                        (revision, public, nonce, tag, change.revision))
    if result.rowcount != 1:
        raise Conflict


class Store:
    def __init__(self, state: Path, private: Path):
        self._writer = Lock()
        self._path = state / 'routing.sqlite'
        self._key = private / 'master.key'
        try:
            state.mkdir(parents=True, exist_ok=True)
            private.mkdir(mode=0o700, parents=True, exist_ok=True)
            initialize = not self._path.exists()
            cipher = _cipher(self._key, initialize=initialize)
            with closing(sqlite3.connect(self._path)) as db, db:
                db.execute('BEGIN IMMEDIATE')
                if initialize:
                    _initialize(db, cipher)
                revision, config, secrets, _ = _load(db, cipher)
                routes = compile_routes(config, secrets) if revision else None
        except FileNotFoundError as exc:
            if exc.filename == str(self._key):
                raise StorageError(f'Missing {self._key}. {_RESTORE}') from None
            raise StorageError(f'Missing storage path: {exc.filename}') from None
        except OSError as exc:
            raise StorageError(
                f'{exc.filename or state}: {exc.strerror}. Check mount and PUID/PGID permissions.'
            ) from None
        except sqlite3.Error as exc:
            code = getattr(exc, 'sqlite_errorname', 'SQLite error')
            if code.startswith(('SQLITE_CORRUPT', 'SQLITE_NOTADB')):
                raise StorageError(f'{self._path}: {code}. {_RESTORE}') from None
            raise StorageError(
                f'{self._path}: {code}. Check directory and database permissions, free space and locking.'
            ) from None
        except ValueError:
            raise StorageError('Stored routing configuration is invalid.') from None
        self._current = (revision, routes), config

    def snapshot(self) -> tuple[int, Routes | None]:
        return self._current[0]

    def public(self) -> dict:
        (revision, _), config = self._current
        return {'revision': revision, 'configured': revision != 0, 'config': config.model_dump(mode='json'),
                'plot_output_limits': PLOT_OUTPUT_LIMITS}

    def apply(self, change: Apply) -> dict:
        with self._writer:
            if change.revision != self.snapshot()[0]:
                raise Conflict
            try:
                uri = self._path.absolute().as_uri() + '?mode=rw'
                with closing(sqlite3.connect(uri, uri=True)) as db, db:
                    db.execute('BEGIN IMMEDIATE')
                    cipher = _cipher(self._key)
                    revision, previous, retained, rows = _load(db, cipher)
                    if revision != change.revision:
                        raise Conflict
                    secrets, updates = _resolve(change, previous, retained)
                    routes = compile_routes(change.config, secrets)
                    _save(db, cipher, change, rows, secrets, updates)
            except (sqlite3.Error, OSError):
                raise StorageError(_RESTORE) from None
            self._current = (revision + 1, routes), change.config
            return self.public()
