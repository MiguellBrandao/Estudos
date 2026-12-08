"""Servidor de autorização OAuth 2.1 para o conector do Claude.

O Claude regista-se sozinho (registo dinâmico de clientes), envia a estudante para
/login, ela escreve a palavra-passe de acesso e o Claude recebe tokens de curta
duração que se renovam automaticamente. Tudo fica no Postgres (tokens guardados
só como hash), por isso sobrevive a redeploys.
"""
import hashlib
import hmac
import html
import json
import secrets
import time
from collections import defaultdict, deque

from mcp.server.auth.provider import (
    AccessToken, AuthorizationCode, AuthorizationParams, AuthorizeError, RefreshToken, TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse

from . import config, db

ACCESS_TTL = 60 * 60                 # 1 hora
REFRESH_TTL = 60 * 60 * 24 * 90      # 90 dias (renova-se a cada uso)
CODE_TTL = 5 * 60
PENDING_TTL = 15 * 60

SCHEMA = """
CREATE TABLE IF NOT EXISTS oauth_clients (
    client_id  text PRIMARY KEY,
    info       jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS oauth_pending (
    id         text PRIMARY KEY,
    client_id  text NOT NULL,
    params     jsonb NOT NULL,
    expires_at double precision NOT NULL
);
CREATE TABLE IF NOT EXISTS oauth_codes (
    code_hash  text PRIMARY KEY,
    data       jsonb NOT NULL,
    expires_at double precision NOT NULL
);
CREATE TABLE IF NOT EXISTS oauth_tokens (
    token_hash text PRIMARY KEY,
    kind       text NOT NULL,          -- access | refresh
    client_id  text NOT NULL,
    grant_id   text NOT NULL,          -- liga o access ao refresh do mesmo login
    scopes     jsonb NOT NULL,
    resource   text,
    expires_at bigint NOT NULL
);
CREATE INDEX IF NOT EXISTS oauth_tokens_grant ON oauth_tokens (grant_id);
"""


def init():
    with db.conn() as c:
        c.execute(SCHEMA)


def _h(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class Provider:
    # ---- clientes (registo dinâmico) ----
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        with db.conn() as c:
            row = c.execute("SELECT info FROM oauth_clients WHERE client_id=%s", (client_id,)).fetchone()
        return OAuthClientInformationFull.model_validate(row["info"]) if row else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        with db.conn() as c:
            c.execute("INSERT INTO oauth_clients (client_id, info) VALUES (%s, %s) "
                      "ON CONFLICT (client_id) DO UPDATE SET info=excluded.info",
                      (client_info.client_id, client_info.model_dump_json()))

    # ---- autorização: manda a estudante para a página de login ----
    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        rid = secrets.token_urlsafe(32)
        with db.conn() as c:
            c.execute("DELETE FROM oauth_pending WHERE expires_at < %s", (time.time(),))
            c.execute("INSERT INTO oauth_pending VALUES (%s, %s, %s, %s)",
                      (rid, client.client_id, params.model_dump_json(), time.time() + PENDING_TTL))
        return f"https://{config.PUBLIC_HOST}/login?req={rid}"

    async def load_authorization_code(self, client, authorization_code: str) -> AuthorizationCode | None:
        with db.conn() as c:
            row = c.execute("SELECT data, expires_at FROM oauth_codes WHERE code_hash=%s",
                            (_h(authorization_code),)).fetchone()
        if not row or row["expires_at"] < time.time():
            return None
        code = AuthorizationCode.model_validate(row["data"])
        return code if code.client_id == client.client_id else None

    async def exchange_authorization_code(self, client, authorization_code: AuthorizationCode) -> OAuthToken:
        with db.conn() as c:
            gone = c.execute("DELETE FROM oauth_codes WHERE code_hash=%s RETURNING 1",
                             (_h(authorization_code.code),)).fetchone()
        if not gone:  # código já usado
            raise TokenError("invalid_grant", "authorization code already used")
        return self._issue(client.client_id, authorization_code.scopes, authorization_code.resource,
                           secrets.token_hex(16))

    # ---- refresh ----
    async def load_refresh_token(self, client, refresh_token: str) -> RefreshToken | None:
        row = self._load(refresh_token, "refresh")
        if not row or row["client_id"] != client.client_id:
            return None
        return RefreshToken(token=refresh_token, client_id=row["client_id"], scopes=row["scopes"],
                            expires_at=row["expires_at"], resource=row["resource"])

    async def exchange_refresh_token(self, client, refresh_token: RefreshToken, scopes: list[str]) -> OAuthToken:
        with db.conn() as c:
            row = c.execute("DELETE FROM oauth_tokens WHERE token_hash=%s AND kind='refresh' RETURNING grant_id",
                            (_h(refresh_token.token),)).fetchone()
            if not row:
                raise TokenError("invalid_grant", "refresh token revoked")
            c.execute("DELETE FROM oauth_tokens WHERE grant_id=%s", (row["grant_id"],))
        return self._issue(client.client_id, scopes or refresh_token.scopes, refresh_token.resource, row["grant_id"])

    # ---- verificação em cada pedido ----
    async def load_access_token(self, token: str) -> AccessToken | None:
        row = self._load(token, "access")
        if not row:
            return None
        return AccessToken(token=token, client_id=row["client_id"], scopes=row["scopes"],
                           expires_at=row["expires_at"], resource=row["resource"], subject="estudante")

    async def revoke_token(self, token) -> None:
        with db.conn() as c:
            row = c.execute("SELECT grant_id FROM oauth_tokens WHERE token_hash=%s", (_h(token.token),)).fetchone()
            if row:
                c.execute("DELETE FROM oauth_tokens WHERE grant_id=%s", (row["grant_id"],))

    async def exchange_identity_assertion(self, client, params):
        raise TokenError("unsupported_grant_type", "not supported")

    # ---- auxiliares ----
    def _load(self, token: str, kind: str):
        with db.conn() as c:
            row = c.execute("SELECT * FROM oauth_tokens WHERE token_hash=%s AND kind=%s", (_h(token), kind)).fetchone()
        if not row or row["expires_at"] < time.time():
            return None
        return row

    def _issue(self, client_id: str, scopes: list[str], resource: str | None, grant_id: str) -> OAuthToken:
        access, refresh = secrets.token_urlsafe(40), secrets.token_urlsafe(48)
        now = int(time.time())
        with db.conn() as c, c.transaction():
            c.execute("DELETE FROM oauth_tokens WHERE expires_at < %s", (now,))
            for tok, kind, ttl in ((access, "access", ACCESS_TTL), (refresh, "refresh", REFRESH_TTL)):
                c.execute("INSERT INTO oauth_tokens VALUES (%s,%s,%s,%s,%s,%s,%s)",
                          (_h(tok), kind, client_id, grant_id, json.dumps(scopes), resource, now + ttl))
        return OAuthToken(access_token=access, token_type="Bearer", expires_in=ACCESS_TTL,
                          refresh_token=refresh, scope=" ".join(scopes) if scopes else None)


provider = Provider()

# ---------- página de login ----------

_failures: dict[str, deque] = defaultdict(deque)
MAX_FAILURES = 8            # por IP, em 15 minutos


def _blocked(ip: str) -> bool:
    q = _failures[ip]
    while q and q[0] < time.time() - 900:
        q.popleft()
    return len(q) >= MAX_FAILURES


def _page(rid: str, client_name: str, error: str = "") -> HTMLResponse:
    err = f'<p class="err">{html.escape(error)}</p>' if error else ""
    return HTMLResponse(f"""<!DOCTYPE html>
<html lang="pt-PT"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Estudos UAb — autorizar acesso</title>
<style>
 body{{font-family:-apple-system,system-ui,sans-serif;background:#f4f2ee;margin:0;display:grid;place-items:center;min-height:100vh;color:#1f1d1a}}
 main{{background:#fff;padding:2rem;border-radius:14px;box-shadow:0 4px 24px rgba(0,0,0,.08);width:min(360px,90vw)}}
 h1{{font-size:1.25rem;margin:0 0 .5rem}} p{{color:#5b5750;line-height:1.45;font-size:.95rem}}
 input{{width:100%;box-sizing:border-box;padding:.75rem;border:1px solid #d6d2ca;border-radius:8px;font-size:1rem;margin:.5rem 0 1rem}}
 button{{width:100%;padding:.75rem;border:0;border-radius:8px;background:#c96442;color:#fff;font-size:1rem;cursor:pointer}}
 .err{{color:#b42318;font-weight:600}}
</style></head><body><main>
<h1>Estudos UAb</h1>
<p><strong>{html.escape(client_name)}</strong> quer aceder aos teus cursos. Escreve a palavra-passe de acesso para autorizar.</p>
{err}
<form method="post" action="/login">
 <input type="hidden" name="req" value="{html.escape(rid)}">
 <input type="password" name="password" placeholder="Palavra-passe de acesso" autofocus required autocomplete="current-password">
 <button type="submit">Autorizar</button>
</form></main></body></html>""", headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY"})


def _pending(rid: str):
    with db.conn() as c:
        row = c.execute("SELECT * FROM oauth_pending WHERE id=%s AND expires_at > %s", (rid, time.time())).fetchone()
        client = c.execute("SELECT info FROM oauth_clients WHERE client_id=%s",
                           (row["client_id"],)).fetchone() if row else None
    if not row or not client:
        return None, None
    return row, client["info"].get("client_name") or "Uma aplicação"


async def login(request: Request):
    if request.method == "GET":
        rid = request.query_params.get("req", "")
        row, name = _pending(rid)
        if not row:
            return HTMLResponse("<p>Pedido expirado. Volta ao Claude e tenta ligar o conector outra vez.</p>",
                                status_code=400)
        return _page(rid, name)

    form = await request.form()
    rid = str(form.get("req", ""))
    row, name = _pending(rid)
    if not row:
        return HTMLResponse("<p>Pedido expirado. Volta ao Claude e tenta ligar o conector outra vez.</p>",
                            status_code=400)
    ip = request.headers.get("x-forwarded-for", request.client.host if request.client else "?").split(",")[0].strip()
    if _blocked(ip):
        return _page(rid, name, "Demasiadas tentativas. Espera 15 minutos.")
    if not hmac.compare_digest(_h(str(form.get("password", ""))), _h(config.ACCESS_PASSWORD)):
        _failures[ip].append(time.time())
        return _page(rid, name, "Palavra-passe errada.")

    params = AuthorizationParams.model_validate_json(json.dumps(row["params"]))
    code = secrets.token_urlsafe(32)
    data = AuthorizationCode(code=code, scopes=params.scopes or [], expires_at=time.time() + CODE_TTL,
                             client_id=row["client_id"], code_challenge=params.code_challenge,
                             redirect_uri=params.redirect_uri,
                             redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
                             resource=params.resource, subject="estudante")
    with db.conn() as c:
        c.execute("DELETE FROM oauth_pending WHERE id=%s", (rid,))
        c.execute("INSERT INTO oauth_codes VALUES (%s, %s, %s)",
                  (_h(code), data.model_dump_json(), data.expires_at))
    return RedirectResponse(construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state),
                            status_code=302)
