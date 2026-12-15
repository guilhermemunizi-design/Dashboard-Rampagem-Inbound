"""Cliente da API do B2B Ops ("99 Empresas").

Descoberto no bundle do SPA (js/app.0a12e01c.js) e confirmado com HAR: toda
chamada leva
  authorization: <token 99_EMPRESAS_SESSION>
  cookie: b2b-sso-ticket=<ticket>       (exigido pelo b2b-workbench)
  X-B2B-Platform: ops
  didi-header-hint-content: {"location_country","biz_country_code","lang"}
  X-Company-Id: <id da empresa selecionada>
O token dura ~24h e e renovado automaticamente via POST b2x-iam/v1/admin/get_token
usando o ticket (que nao precisa de token valido). Quando o proprio ticket expira,
so uma nova captura no navegador resolve - por isso o erro explicito.
"""
from __future__ import annotations

import base64
import json
import time
import zlib

import requests
import streamlit as st

B2B_API_BASE = "https://b2b-api.99app.com/"
DEFAULT_COMPANY_ID = "1"

_TOKEN_CACHE: dict = {"token": None, "exp": 0.0}


class B2BSessionExpired(RuntimeError):
    pass


def _token_exp(token: str) -> float:
    """exp do JWT (payload comprimido com zlib); 0 se nao der para ler."""
    try:
        payload = token.split(".")[1]
        raw = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
        return float(json.loads(zlib.decompress(raw)).get("exp") or 0)
    except Exception:
        return 0.0


def _ticket() -> str:
    ticket = st.secrets.get("B2B_SSO_TICKET")
    if not ticket:
        raise B2BSessionExpired("B2B_SSO_TICKET nao configurado em .streamlit/secrets.toml")
    return ticket


def _base_headers() -> dict:
    return {
        "X-B2B-Platform": "ops",
        "didi-header-hint-content": json.dumps(
            {"location_country": "BR", "biz_country_code": "BR", "lang": "pt-BR"},
            separators=(",", ":"),
        ),
        "X-Company-Id": str(st.secrets.get("B2B_COMPANY_ID") or DEFAULT_COMPANY_ID),
    }


def _mint_token() -> str:
    resp = requests.post(
        B2B_API_BASE + "b2x-iam/v1/admin/get_token",
        headers={
            **_base_headers(),
            # o endpoint exige o header preenchido, mas nao valida o valor:
            # quem autoriza de fato e o cookie b2b-sso-ticket
            "authorization": st.secrets.get("B2B_OPS_TOKEN") or "none",
            "cookie": f"b2b-sso-ticket={_ticket()}",
        },
        timeout=30,
    )
    payload = resp.json()
    token = (payload.get("data") or {}).get("token")
    if str(payload.get("errno")) != "0" or not token:
        raise B2BSessionExpired(
            f"nao foi possivel renovar o token ({payload.get('errno')} {payload.get('errmsg')}) - "
            "recapture o cookie b2b-sso-ticket no navegador e atualize o secrets.toml"
        )
    return token


def _current_token() -> str:
    now = time.time()
    if _TOKEN_CACHE["token"] and _TOKEN_CACHE["exp"] - now > 300:
        return _TOKEN_CACHE["token"]
    token = _mint_token()
    _TOKEN_CACHE.update(token=token, exp=_token_exp(token) or now + 3600)
    return token


def _headers() -> dict:
    return {
        **_base_headers(),
        "authorization": _current_token(),
        "cookie": f"b2b-sso-ticket={_ticket()}",
    }


def _send(method: str, path: str, **kwargs) -> dict:
    resp = requests.request(
        method, B2B_API_BASE + path.lstrip("/"), headers=_headers(), timeout=60, **kwargs
    )
    return resp.json()


def b2b_request(method: str, path: str, **kwargs):
    payload = _send(method, path, **kwargs)
    if payload.get("errno") in (401, 418):
        # token pode ter sido revogado antes do exp: renova uma vez e repete
        _TOKEN_CACHE.update(token=None, exp=0.0)
        payload = _send(method, path, **kwargs)
    errno = payload.get("errno")
    if errno in (401, 418):
        raise B2BSessionExpired(
            f"sessao expirada ({errno} {payload.get('errmsg')}) - recapture token e "
            "b2b-sso-ticket no navegador e atualize o secrets.toml"
        )
    if errno is not None and str(errno) != "0":
        raise RuntimeError(
            f"B2B API {path}: errno={errno} {payload.get('errmsg')}"
        )
    return payload.get("data") or payload


def b2b_get(path: str, **params) -> dict:
    return b2b_request("GET", path, params=params)


def b2b_post(path: str, body: dict) -> dict:
    return b2b_request("POST", path, json=body)
