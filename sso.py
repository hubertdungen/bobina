"""Login único das apps do Pavilion-NAS: a identidade e a password são as do Authelia.

Dois caminhos, ambos sem dependências (só biblioteca padrão):

1. Atrás do Caddy (https://<app>.hubertdungen.com): o Authelia já autenticou o pedido e o
   Caddy junta Remote-User/Remote-Email + X-Sso-Token. `proxy_identity()` só confia nesses
   cabeçalhos se o X-Sso-Token bater certo com o segredo local (um cliente não o consegue
   forjar), e a app entra sem mostrar formulário nenhum.
2. LAN/meshnet (http://pavilion-nas:<porta>), onde o Caddy não está no caminho: o formulário
   de login da app valida a password no próprio Authelia (`check_login()`), com utilizador
   OU email. A password local antiga só serve se o Authelia estiver em baixo (estado "down").

Esta é a cópia de referência: as apps trazem uma cópia igual como `sso.py`
(ver README.md desta pasta). Qualquer alteração faz-se aqui e propaga-se com `sync.sh`.
"""
from __future__ import annotations

import hmac
import json
import os
import urllib.error
import urllib.request
from pathlib import Path

AUTHELIA_URL = os.environ.get("PAVILION_AUTHELIA_URL", "http://172.17.0.1:9091").rstrip("/")
AUTHELIA_HOST = os.environ.get("PAVILION_AUTHELIA_HOST", "auth.hubertdungen.com")
def _default_token_file() -> str:
    try:  # num contentor com um uid sem /etc/passwd o Path.home() levanta erro
        return str(Path.home() / ".config/pavilion-sso/proxy-token")
    except (RuntimeError, KeyError):
        return "/nonexistent/proxy-token"


TOKEN_FILE = Path(os.environ.get("PAVILION_SSO_TOKEN_FILE") or _default_token_file())
# O dono: o mesmo utilizador do Authelia. Utilizador e email levam à mesma conta em todas as apps.
OWNER = {
    "username": os.environ.get("PAVILION_SSO_USERNAME", "hubert").strip().lower(),
    "email": os.environ.get("PAVILION_SSO_EMAIL", "hubertdungen@gmail.com").strip().lower(),
}
TIMEOUT = float(os.environ.get("PAVILION_AUTHELIA_TIMEOUT", "4"))

_token_cache: tuple[float, str] = (-1.0, "")


def _proxy_secret() -> str:
    global _token_cache
    try:
        mtime = TOKEN_FILE.stat().st_mtime
    except OSError:
        return ""
    if mtime != _token_cache[0]:
        try:
            _token_cache = (mtime, TOKEN_FILE.read_text().strip())
        except OSError:
            return ""
    return _token_cache[1]


def _identity(username: str, email: str = "") -> dict[str, str]:
    username, email = username.strip().lower(), email.strip().lower()
    if username == OWNER["username"] or email == OWNER["email"] or username == OWNER["email"]:
        return dict(OWNER)
    return {"username": username, "email": email}


def proxy_identity(headers) -> dict[str, str] | None:
    """Quem o Authelia autenticou, se o pedido veio mesmo do Caddy. `headers` é um mapeamento
    de cabeçalhos HTTP (BaseHTTPRequestHandler.headers, ou qualquer objeto com .get)."""
    secret = _proxy_secret()
    token = (headers.get("X-Sso-Token") or "").strip()
    if not secret or not token or not hmac.compare_digest(token.encode(), secret.encode()):
        return None
    user = (headers.get("Remote-User") or "").strip()
    if not user:
        return None
    return _identity(user, headers.get("Remote-Email") or "")


def check_login(identifier: str, password: str, client_ip: str = "") -> tuple[str, dict[str, str] | None]:
    """Valida utilizador-ou-email + password no Authelia (firstfactor).

    Devolve ("ok", identidade), ("bad", None) se o Authelia recusou, ou ("down", None) se não
    respondeu (aí a app pode recorrer à password local)."""
    identifier = (identifier or "").strip()
    if not identifier or not password:
        return "bad", None
    body = json.dumps({"username": identifier, "password": password, "keepMeLoggedIn": False}).encode()
    headers = {
        "Content-Type": "application/json",
        "Host": AUTHELIA_HOST,
        "X-Forwarded-Proto": "https",
        "X-Forwarded-Host": AUTHELIA_HOST,
    }
    if client_ip:
        headers["X-Forwarded-For"] = client_ip
    req = urllib.request.Request(AUTHELIA_URL + "/api/firstfactor", data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            ok = resp.status == 200 and json.loads(resp.read() or b"{}").get("status") == "OK"
    except urllib.error.HTTPError as exc:
        # 401: credenciais erradas; 403: utilizador banido pelo regulation; 429/…: recusa igualmente
        return ("bad", None) if exc.code in (400, 401, 403, 429) else ("down", None)
    except (urllib.error.URLError, OSError, ValueError, TimeoutError):
        return "down", None
    return ("ok", _identity(identifier)) if ok else ("bad", None)


def alias_username(identifier: str) -> str:
    """O utilizador local que corresponde ao que se escreveu (email do dono -> «hubert»)."""
    ident = (identifier or "").strip().lower()
    return OWNER["username"] if ident in (OWNER["username"], OWNER["email"]) else ident
