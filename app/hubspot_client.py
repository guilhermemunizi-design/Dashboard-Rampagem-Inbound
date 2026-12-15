"""Cliente HubSpot: deals em rampagem (2 pipelines) + proprietarios (owners).

Fatos confirmados em producao (descobertos consultando a API real):
- Pipeline "B2B Inbound Ramp" = 917374722
  - Estagio "5. Ramping" = 1480136798 (empresa fez 1a CFT e esta rampando)
  - Data-ancora (dia 0) = hs_v2_date_entered_1480136798
- Pipeline "B2B Website Table" = 917378965
  - Nao tem estagio de ramping nem data de CFT. O estagio de conclusao e
    "Self Onboarding" = 1403595783 (141 deals, data de entrada 100% preenchida),
    usado como data-ancora (proxy do inicio de operacao).
- Meta mensal ("Potencial Mes") = share_vs_potencial_total. E o unico campo de
  potencial preenchido de forma consistente (os demais candidatos:
  potencial_mes_99, potencial_de_corridas, corridas_potencial_99app etc.
  estavam quase todos vazios).
- Proprietario do deal = hubspot_owner_id, resolvido via /crm/v3/owners.
"""
from __future__ import annotations

import requests
import streamlit as st

HUBSPOT_BASE_URL = "https://api.hubapi.com"

PIPELINES = [
    {
        "key": "inbound",
        "label": "B2B Inbound Ramp",
        "pipeline_id": "917374722",
        "stage_id": "1480136798",
        "anchor_property": "hs_v2_date_entered_1480136798",
        "anchor_description": "entrada no estagio '5. Ramping' (1a CFT)",
    },
    {
        "key": "website",
        "label": "B2B Website Table",
        "pipeline_id": "917378965",
        "stage_id": "1403595783",
        "anchor_property": "hs_v2_date_entered_1403595783",
        "anchor_description": "entrada em 'Self Onboarding' (proxy do inicio de operacao)",
    },
]

BASE_DEAL_PROPERTIES = ["dealname", "share_vs_potencial_total", "hubspot_owner_id"]


def _get_token() -> str:
    token = st.secrets.get("HUBSPOT_TOKEN")
    if not token:
        raise RuntimeError("HUBSPOT_TOKEN nao configurado em .streamlit/secrets.toml")
    return token


def _headers() -> dict:
    return {
        "Authorization": f"Bearer {_get_token()}",
        "Content-Type": "application/json",
    }


@st.cache_data(ttl=900, show_spinner="Buscando negocios no HubSpot...")
def fetch_deals_for_pipeline(pipeline_id: str, stage_id: str, anchor_property: str) -> list[dict]:
    """Retorna todos os deals de um pipeline num determinado estagio."""
    url = f"{HUBSPOT_BASE_URL}/crm/v3/objects/deals/search"
    body = {
        "filterGroups": [
            {
                "filters": [
                    {"propertyName": "pipeline", "operator": "EQ", "value": pipeline_id},
                    {"propertyName": "dealstage", "operator": "EQ", "value": stage_id},
                ]
            }
        ],
        "properties": BASE_DEAL_PROPERTIES + [anchor_property],
        "limit": 100,
    }
    results: list[dict] = []
    after = None
    while True:
        payload = dict(body)
        if after:
            payload["after"] = after
        resp = requests.post(url, headers=_headers(), json=payload, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        results.extend(data.get("results", []))
        after = data.get("paging", {}).get("next", {}).get("after")
        if not after:
            break
    return results


@st.cache_data(ttl=900, show_spinner="Resolvendo proprietarios dos negocios...")
def fetch_owners() -> dict[str, dict]:
    """Mapa owner_id -> {name, email, teams}. Paginado (a conta tem >100 owners)."""
    out: dict[str, dict] = {}
    after = None
    while True:
        url = f"{HUBSPOT_BASE_URL}/crm/v3/owners?limit=100"
        if after:
            url += f"&after={after}"
        resp = requests.get(url, headers=_headers(), timeout=30)
        resp.raise_for_status()
        data = resp.json()
        for owner in data.get("results", []):
            full_name = f"{owner.get('firstName') or ''} {owner.get('lastName') or ''}".strip()
            out[str(owner["id"])] = {
                "name": full_name or owner.get("email") or f"Owner {owner['id']}",
                "email": owner.get("email"),
                "teams": [t.get("name") for t in (owner.get("teams") or [])],
            }
        after = data.get("paging", {}).get("next", {}).get("after")
        if not after:
            break
    return out


@st.cache_data(ttl=900, show_spinner="Associando negocios as empresas...")
def fetch_company_ids_for_deals(deal_ids: tuple[str, ...]) -> dict[str, str]:
    """Mapa deal_id -> hubspot company_id (associacao primaria)."""
    if not deal_ids:
        return {}
    url = f"{HUBSPOT_BASE_URL}/crm/v4/associations/deals/companies/batch/read"
    mapping: dict[str, str] = {}
    for i in range(0, len(deal_ids), 100):
        body = {"inputs": [{"id": d} for d in deal_ids[i : i + 100]]}
        resp = requests.post(url, headers=_headers(), json=body, timeout=30)
        resp.raise_for_status()
        for item in resp.json().get("results", []):
            if item.get("to"):
                mapping[item["from"]["id"]] = item["to"][0]["toObjectId"]
    return mapping


@st.cache_data(ttl=900, show_spinner="Buscando dados das empresas no HubSpot...")
def fetch_companies(company_ids: tuple[str, ...]) -> dict[str, dict]:
    """Busca nome/dominio das empresas por id do HubSpot."""
    if not company_ids:
        return {}
    url = f"{HUBSPOT_BASE_URL}/crm/v3/objects/companies/batch/read"
    out: dict[str, dict] = {}
    for i in range(0, len(company_ids), 100):
        body = {"inputs": [{"id": c} for c in company_ids[i : i + 100]], "properties": ["name", "domain"]}
        resp = requests.post(url, headers=_headers(), json=body, timeout=30)
        resp.raise_for_status()
        for item in resp.json().get("results", []):
            out[item["id"]] = item["properties"]
    return out


def get_ramping_companies() -> list[dict]:
    """Empresas em acompanhamento de rampagem, dos dois pipelines.

    Cada item:
      hubspot_company_id, deal_id, company_name, cft_date, potencial_mes,
      owner_id, owner_name, owner_team, pipeline_key, pipeline_label,
      anchor_description
    """
    rows: list[dict] = []
    for pipe in PIPELINES:
        deals = fetch_deals_for_pipeline(pipe["pipeline_id"], pipe["stage_id"], pipe["anchor_property"])
        deal_ids = tuple(d["id"] for d in deals)
        deal_to_company = fetch_company_ids_for_deals(deal_ids)
        companies = fetch_companies(tuple(set(deal_to_company.values())))
        owners = fetch_owners()

        for deal in deals:
            props = deal["properties"]
            company_id = deal_to_company.get(deal["id"])
            if not company_id:
                continue
            owner_id = props.get("hubspot_owner_id")
            owner = owners.get(str(owner_id), {}) if owner_id else {}
            potencial = props.get("share_vs_potencial_total")
            rows.append(
                {
                    "hubspot_company_id": company_id,
                    "deal_id": deal["id"],
                    "company_name": (companies.get(company_id) or {}).get("name") or props.get("dealname"),
                    "cft_date": props.get(pipe["anchor_property"]),
                    "potencial_mes": float(potencial) if potencial else None,
                    "owner_id": str(owner_id) if owner_id else None,
                    "owner_name": owner.get("name") or "Sem responsavel",
                    "owner_team": ", ".join(owner.get("teams") or []) or "Sem time",
                    "pipeline_key": pipe["key"],
                    "pipeline_label": pipe["label"],
                    "anchor_description": pipe["anchor_description"],
                }
            )
    return rows
