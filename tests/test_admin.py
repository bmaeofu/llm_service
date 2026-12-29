import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

import admin
from config_store import Store


IP = '192.168.178.9'
CIDR = '192.168.178.0/24'
ORIGIN = f'https://{IP}:10012'
PASSWORD = 'Passwort-für-die-Tests'
SECRET = 'SENTINEL-provider-secret-12345'


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / 'state', tmp_path / 'private')


def _client(app, peer='192.168.178.15', origin=ORIGIN):
    return TestClient(app, base_url=origin, headers={'Origin': origin}, client=(peer, 1337))


@pytest.fixture
def client(store):
    with _client(admin.create_admin(store, IP, CIDR, PASSWORD)) as client:
        yield client


def _login(client):
    response = client.post('/api/login', json={'password': PASSWORD})
    assert response.status_code == 200
    return response.headers['set-cookie']


def test_isolated_and_session_protected(client, monkeypatch):
    monkeypatch.setattr(admin, 'monotonic', lambda: 100)
    for path in ('/v1/config', '/health', '/docs', '/openapi.json'):
        assert client.get(path).status_code == 404
    denied = client.get('/api/config')
    assert denied.status_code == 401
    assert denied.headers['cache-control'] == 'no-store'
    assert "frame-ancestors 'none'" in denied.headers['content-security-policy']
    assert "script-src 'self'" in denied.headers['content-security-policy']
    assert client.put('/api/config', json={}).status_code == 401
    cookie = _login(client).lower()
    for flag in ('secure', 'httponly', 'samesite=strict', 'path=/', 'max-age=28800'):
        assert flag in cookie
    assert client.get('/api/config').status_code == 200
    old = dict(client.cookies)
    assert client.post('/api/logout', json={}).status_code == 200
    client.cookies.update(old)
    assert client.get('/api/config').status_code == 401
    _login(client)
    monkeypatch.setattr(admin, 'monotonic', lambda: 28900)
    assert client.get('/api/config').status_code == 401


def test_public_shell_and_assets_only(client):
    for path, mime in [('/', 'text/html'), ('/app.js', 'text/javascript'), ('/style.css', 'text/css')]:
        response = client.get(path)
        assert response.status_code == 200 and response.headers['content-type'].startswith(mime)
        assert response.headers['cache-control'] == 'no-store'
        assert 'access-control-allow-origin' not in response.headers
    assert client.get('/config_store.py').status_code == 404


def test_peer_host_origin_and_json_required(client, store):
    login = '/api/login'
    body = {'password': PASSWORD}
    for headers in ({'Host': 'other:10012'}, {'Origin': 'http://192.168.178.9:10012'}, {'Origin': 'null'}):
        assert client.post(login, headers=headers, json=body).status_code == 403
    with _client(client.app, '10.0.0.1') as outsider:
        assert outsider.post(login, headers={'X-Forwarded-For': IP}, json=body).status_code == 403
    assert client.post(login, data=body).status_code == 415
    _login(client)
    del client.headers['origin']
    assert client.put('/api/config', json={}).status_code == 403
    assert client.post('/api/logout', json={}).status_code == 403
    assert client.post(login, json=body).status_code == 403
    local = admin.create_admin(store, '127.0.0.1', '127.0.0.0/8', PASSWORD)
    with _client(local, '172.17.0.1', 'https://127.0.0.1:10012') as nat:
        _login(nat)
        assert nat.get('/api/config', headers={'Host': 'localhost:10012'}).status_code == 403


@pytest.mark.parametrize('ip,cidr,password', [
    ('0.0.0.0', CIDR, PASSWORD), ('203.0.113.1', CIDR, PASSWORD), (IP, '0.0.0.0/0', PASSWORD),
    (IP, CIDR, 'short'), (IP, CIDR, ' ' * 16),
])
def test_unsafe_admin_settings_rejected(store, ip, cidr, password):
    with pytest.raises(ValueError):
        admin.create_admin(store, ip, cidr, password)


def test_failed_login_window_per_peer(client, monkeypatch):
    monkeypatch.setattr(admin, 'monotonic', lambda: 0)
    for _ in range(5):
        response = client.post('/api/login', json={'password': SECRET})
        assert response.status_code == 401 and SECRET not in response.text
    assert client.post('/api/login', json={'password': PASSWORD}).status_code == 429
    with _client(client.app, '192.168.178.16') as other:
        _login(other)
    monkeypatch.setattr(admin, 'monotonic', lambda: 60)
    _login(client)


def _draft(client):
    _login(client)
    result = client.get('/api/config').json()
    assert result['revision'] == 0 and not result['configured']
    config = result['config']
    updates = []
    for provider in config['providers']:
        hosted = [e for e in provider['endpoints'] if e['api'] != 'ollama']
        if not hosted:
            continue
        endpoint = urlsplit(hosted[0]['base_url'])
        ref = provider['id'] + '-key'
        provider['keys'] = [{'ref': ref, 'project': 'shared', 'enabled': True, 'name': 'Test',
                             'origin': f'{endpoint.scheme}://{endpoint.netloc}', 'has_secret': False}]
        updates.append({'provider_id': provider['id'], 'ref': ref, 'value': SECRET + ref})
        for model in config['models']:
            if any(model['endpoint'] == e['id'] for e in hosted):
                model['key_refs'] = [ref]
    return {'revision': 0, 'config': config, 'secret_updates': updates}


def _apply(client, payload):
    response = client.put('/api/config', json=payload)
    assert response.status_code == 200, response.text
    assert SECRET not in response.text
    assert response.json() == client.get('/api/config').json()
    return response.json()


def test_encrypted_round_trip_and_live_revision(client, store, tmp_path, caplog):
    payload = _draft(client)
    assert store.snapshot() == (0, None)
    first = _apply(client, payload)
    assert first['configured'] and first['revision'] == 1
    assert all(k['has_secret'] for p in first['config']['providers'] for k in p['keys'])
    old = store.snapshot()
    assert old[0] == 1 and old[1] is not None
    assert client.put('/api/config', json=payload).status_code == 409
    first['config']['tasks'][0]['name'] = 'Bearbeitet'
    _apply(client, {'revision': 1, 'config': first['config']})
    assert store.snapshot()[0] == 2 and store.snapshot()[1] is not old[1]
    assert old[0] == 1
    for path in (tmp_path / 'state').iterdir():
        assert SECRET.encode() not in path.read_bytes()
    key = tmp_path / 'private' / 'master.key'
    assert len(key.read_bytes()) == 32
    if os.name == 'posix':
        assert key.stat().st_mode & 0o777 == 0o600
    restored = Store(tmp_path / 'state', tmp_path / 'private')
    revision, routes = restored.snapshot()
    assert revision == 2
    assert [binding.credentials for binding in routes.tasks['decision']] == [
        (u['value'],) for u in payload['secret_updates']]
    assert SECRET not in caplog.text


def test_validation_is_redacted_and_atomic(client, store):
    payload = _draft(client)
    updates = payload['secret_updates']
    for invalid in [dict(payload, secret_updates=[]), dict(payload, secret_updates=updates + updates),
                    dict(payload, secret_updates=[dict(u, value=' ') for u in updates]),
                    dict(payload, secret_updates=[dict(u, value=SECRET) for u in updates]),
                    dict(payload, revision=SECRET), dict(payload, **{SECRET: SECRET}),
                    dict(payload, config=dict(payload['config'], password=SECRET))]:
        response = client.put('/api/config', json=invalid)
        assert response.status_code == 422 and SECRET not in response.text
        assert store.snapshot() == (0, None)
    first = _apply(client, payload)
    old = store.snapshot()
    provider = next(p for p in first['config']['providers'] if p['keys'])
    for endpoint in provider['endpoints']:
        endpoint['base_url'] = 'https://new.example' + urlsplit(endpoint['base_url']).path
    provider['keys'][0]['origin'] = 'https://new.example'
    changed = {'revision': 1, 'config': first['config']}
    response = client.put('/api/config', json=changed)
    assert response.status_code == 422
    assert response.json()['detail'][0]['loc'] == ['body', 'config', 'providers', 0, 'keys', 0, 'origin']
    assert store.snapshot() == old
    changed['secret_updates'] = [dict(updates[0], value=SECRET + '-replacement')]
    assert _apply(client, changed)['revision'] == 2


def test_disabled_secret_retained_then_deleted(client, store, tmp_path):
    payload = _draft(client)
    first = _apply(client, payload)
    config = first['config']
    provider = config['providers'][0]
    key = provider['keys'][0]
    identity = provider['id'], key['ref']
    with closing(sqlite3.connect(tmp_path / 'state' / 'routing.sqlite')) as db:
        def ciphertext():
            return db.execute('SELECT nonce, ciphertext FROM credentials WHERE provider_id=? AND ref=?',
                              identity).fetchone()

        initial = ciphertext()
        assert initial is not None
        key['enabled'] = False
        key['has_secret'] = False
        key['origin'] += ':443'
        changed = {'revision': 1, 'config': config}
        assert client.put('/api/config', json=changed).status_code == 422
        provider['enabled'] = False
        next(task for task in config['tasks'] if task['id'] == 'chat')['enabled'] = False
        second = _apply(client, changed)
        assert second['config']['providers'][0]['keys'][0]['has_secret']
        assert ciphertext() == initial
        provider['keys'].clear()
        changed['revision'] = 2
        assert client.put('/api/config', json=changed).status_code == 422
        for model in config['models']:
            if identity[1] in model['key_refs']:
                model['key_refs'].remove(identity[1])
        _apply(client, changed)
        assert ciphertext() is None
        assert store.snapshot()[0] == 3


def test_concurrent_save_from_same_revision_only_publishes_one(client, store, tmp_path):
    payload = _draft(client)
    other = Store(tmp_path / 'state', tmp_path / 'private')
    with _client(admin.create_admin(other, IP, CIDR, PASSWORD)) as second, ThreadPoolExecutor(2) as pool:
        _login(second)
        def save(target):
            return target.put('/api/config', json=payload).status_code
        assert sorted(pool.map(save, (client, second))) == [200, 409]
    assert sorted((store.snapshot()[0], other.snapshot()[0])) == [0, 1]
    assert Store(tmp_path / 'state', tmp_path / 'private').snapshot()[0] == 1


@pytest.mark.parametrize('location', ['private', 'state'])
def test_startup_identifies_inaccessible_storage_without_suggesting_restore(tmp_path, monkeypatch, location):
    def denied(*args, **kwargs):
        if location == 'private':
            raise PermissionError(13, 'Permission denied', str(tmp_path / 'private' / 'master.key'))
        raise sqlite3.OperationalError('unable to open database file')

    monkeypatch.setattr(os if location == 'private' else sqlite3,
                        'open' if location == 'private' else 'connect', denied)
    with pytest.raises(RuntimeError) as error:
        Store(tmp_path / 'state', tmp_path / 'private')
    assert str(tmp_path / location) in str(error.value)
    assert 'restore' not in str(error.value)


def test_local_only_wrong_key_must_not_reset_registry(client, tmp_path):
    config = _draft(client)['config']
    for provider in config['providers']:
        if provider['keys']:
            provider['enabled'] = False
            provider['keys'] = []
    for model in config['models']:
        model['key_refs'] = []
    for task in config['tasks']:
        if task['id'] in ('chat', 'decision'):
            task['enabled'] = False
    _apply(client, {'revision': 0, 'config': config})
    (tmp_path / 'private' / 'master.key').write_bytes(os.urandom(32))
    with pytest.raises(RuntimeError, match='restore'):
        Store(tmp_path / 'state', tmp_path / 'private')


@pytest.mark.parametrize('damage', ['loss', 'wrong', 'ciphertext', 'config'])
def test_corruption_requires_restore(client, tmp_path, damage):
    _apply(client, _draft(client))
    key = tmp_path / 'private' / 'master.key'
    db_path = tmp_path / 'state' / 'routing.sqlite'
    if damage == 'loss':
        key.unlink()
    elif damage == 'wrong':
        key.write_bytes(os.urandom(32))
    else:
        with closing(sqlite3.connect(db_path)) as db, db:
            if damage == 'ciphertext':
                db.execute("UPDATE credentials SET ciphertext = x'00'")
            else:
                db.execute('UPDATE settings SET revision = revision + 1')
    before = db_path.read_bytes()
    with pytest.raises(RuntimeError, match='restore'):
        Store(tmp_path / 'state', tmp_path / 'private')
    assert db_path.read_bytes() == before
    if damage == 'loss':
        assert not key.exists()


def test_lost_database_not_recreated_by_live_write(client, store, tmp_path):
    payload = _draft(client)
    _apply(client, payload)
    old = store.snapshot()
    database = tmp_path / 'state' / 'routing.sqlite'
    database.rename(tmp_path / 'moved.sqlite')
    payload['revision'] = 1
    assert client.put('/api/config', json=payload).status_code == 503
    assert not database.exists()
    assert store.snapshot() == old


def test_failed_write_rolls_back_secrets_and_publication(client, store, tmp_path):
    payload = _draft(client)
    first = _apply(client, payload)
    old = store.snapshot()
    with closing(sqlite3.connect(tmp_path / 'state' / 'routing.sqlite')) as db, db:
        db.execute("CREATE TRIGGER reject BEFORE UPDATE ON settings BEGIN SELECT RAISE(FAIL, 'stop'); END")
    payload['revision'] = 1
    payload['secret_updates'][0]['value'] = SECRET + '-replacement'
    response = client.put('/api/config', json=payload)
    assert response.status_code == 503 and SECRET not in response.text
    assert store.snapshot() == old
    assert client.get('/api/config').json() == first
    assert Store(tmp_path / 'state', tmp_path / 'private').snapshot()[0] == 1
