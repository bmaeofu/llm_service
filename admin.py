"""Private HTTPS application. Never mount this on the inference listener."""
from collections import deque
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path
from secrets import compare_digest, token_urlsafe
from time import monotonic

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, SecretStr, ValidationError

from config_store import Apply, Conflict, FieldError, StorageError, Store


_STATIC = Path(__file__).with_name('admin_static')
_PRIVATE = tuple(map(IPv4Network, ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')))
_COOKIE = '__Host-llm-admin'
_LIFETIME = 8 * 3600
_HEADERS = {
    'Cache-Control': 'no-store',
    'Content-Security-Policy': ("default-src 'self'; script-src 'self'; style-src 'self'; "
                                "frame-ancestors 'none'; base-uri 'none'; object-src 'none'; form-action 'self'"),
    'X-Frame-Options': 'DENY',
    'X-Content-Type-Options': 'nosniff',
    'Referrer-Policy': 'same-origin',
}


class Login(BaseModel):
    model_config = ConfigDict(extra='forbid')
    password: SecretStr


class Logout(BaseModel):
    model_config = ConfigDict(extra='forbid')


def _error(status: int, detail):
    return JSONResponse({'detail': detail}, status_code=status)


def _invalid(exc):
    # Neither validation input, arbitrary extra-field names nor exception context are public.
    details = []
    for error in exc.errors():
        path = error['loc']
        if error['type'] == 'extra_forbidden':
            path = path[:-1]
        message = {'missing': 'Pflichtfeld fehlt.', 'extra_forbidden': 'Unbekanntes Feld.'}.get(
            error['type'], 'Ungültiger Wert.')
        details.append({'loc': list(path), 'msg': message})
    return _error(422, details)


def create_admin(store: Store, ip: str, cidr: str, password: str) -> FastAPI:
    address, subnet = IPv4Address(ip), IPv4Network(cidr)
    loopback = ip == '127.0.0.1'
    if not loopback and not any(address in network for network in _PRIVATE):
        raise ValueError('LLM_ADMIN_IP muss eine private LAN-Adresse oder 127.0.0.1 sein.')
    if not any(subnet.subnet_of(network) for network in _PRIVATE) and not (loopback and subnet.is_loopback):
        raise ValueError('LLM_ADMIN_CIDR muss ein privates Netz sein.')
    if len(password.strip()) < 16:
        raise ValueError('LLM_ADMIN_PASSWORD muss mindestens 16 Zeichen enthalten.')
    expected_password = password.encode()
    host = f'{ip}:10012'
    origin = f'https://{host}'
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)
    # Only the event loop accesses these maps. Blocking SQLite writes use the worker pool.
    sessions: dict[str, float] = {}
    failures: dict[str, deque[float]] = {}

    def reject(request: Request):
        if request.scope['scheme'] != 'https' or request.headers.getlist('host') != [host] or not request.client:
            return _error(403, 'Zugriff verweigert.')
        if not loopback:
            try:
                allowed = IPv4Address(request.client.host) in subnet
            except ValueError:
                allowed = False
            if not allowed:
                return _error(403, 'Zugriff verweigert.')
        if request.method not in ('GET', 'HEAD'):
            if request.headers.getlist('origin') != [origin]:
                return _error(403, 'Ursprung nicht zulässig.')
            types = request.headers.getlist('content-type')
            if len(types) != 1 or types[0].partition(';')[0].strip().lower() != 'application/json':
                return _error(415, 'JSON erforderlich.')
        path = request.scope['path']
        if path.startswith('/api/') and path != '/api/login':
            token = request.cookies.get(_COOKIE)
            if sessions.get(token, 0) <= monotonic():
                sessions.pop(token, None)
                return _error(401, 'Anmeldung erforderlich.')
        return None

    @app.middleware('http')
    async def protect(request: Request, call_next):
        response = reject(request) or await call_next(request)
        response.headers.update(_HEADERS)
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid_body(request: Request, exc: RequestValidationError):
        return _invalid(exc)

    @app.post('/api/login')
    async def login(request: Request, body: Login):
        now = monotonic()
        peer = request.client.host
        attempts = failures.setdefault(peer, deque())
        while attempts and attempts[0] <= now - 60:
            attempts.popleft()
        if len(attempts) >= 5:
            return _error(429, 'Zu viele Fehlversuche. Bitte eine Minute warten.')
        if not compare_digest(body.password.get_secret_value().encode(), expected_password):
            attempts.append(now)
            return _error(401, 'Anmeldung fehlgeschlagen.')
        failures.pop(peer, None)
        for expired in [token for token, deadline in sessions.items() if deadline <= now]:
            del sessions[expired]
        sessions.pop(request.cookies.get(_COOKIE), None)
        token = token_urlsafe(32)
        sessions[token] = now + _LIFETIME
        response = JSONResponse({'ok': True})
        response.set_cookie(_COOKIE, token, max_age=_LIFETIME, secure=True, httponly=True, samesite='strict', path='/')
        return response

    @app.post('/api/logout')
    async def logout(request: Request, body: Logout):
        sessions.pop(request.cookies[_COOKIE], None)
        response = JSONResponse({'ok': True})
        response.delete_cookie(_COOKIE, secure=True, httponly=True, samesite='strict', path='/')
        return response

    @app.get('/api/config')
    async def config():
        return store.public()

    @app.put('/api/config')
    def apply(change: Apply):
        try:
            return store.apply(change)
        except Conflict:
            return _error(409, 'Einstellungen wurden zwischenzeitlich geändert. Bitte neu laden.')
        except StorageError:
            return _error(503, 'Speichern fehlgeschlagen. Datenbank und Hauptschlüssel prüfen.')
        except ValidationError as exc:
            return _invalid(exc)
        except FieldError as exc:
            return _error(422, [{'loc': ['body', *exc.path], 'msg': str(exc)}])
        except ValueError as exc:
            return _error(422, str(exc))

    @app.get('/')
    async def index():
        return FileResponse(_STATIC / 'index.html')

    @app.get('/app.js')
    async def script():
        return FileResponse(_STATIC / 'app.js', media_type='text/javascript')

    @app.get('/style.css')
    async def stylesheet():
        return FileResponse(_STATIC / 'style.css', media_type='text/css')

    return app
