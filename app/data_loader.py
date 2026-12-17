"""Carrega e agrega as bases B2B Performance (corridas) e dim_company.

A base de corridas (dim_reporttaxijob) e pesada (~2M linhas / ~800MB em CSV),
entao o agregado diario por empresa e pre-calculado uma vez e salvo em parquet
(ver scripts/build_rides_cache.py). O app so le o parquet.
"""
from __future__ import annotations

import glob
import os
import re

import pandas as pd
import streamlit as st

from b2b_api_client import B2BSessionExpired, b2b_get

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
RIDES_CACHE_PATH = os.path.join(CACHE_DIR, "rides_daily.parquet")

# dim_company: preferir base completa (mesmo padrao de pastas usado pelo
# dim_reporttaxijob); cair para a amostra xlsx se a base completa nao existir.
COMPANY_FULL_DIR_CANDIDATES = [
    os.path.join(PROJECT_ROOT, "Base completa biztobiz.dim_company"),
]
COMPANY_SAMPLE_XLSX = os.path.join(PROJECT_ROOT, "Base biztobiz.dim_company.xlsx")

RIDES_FULL_DIR = os.path.join(PROJECT_ROOT, "Base completa biztobiz.dim_reporttaxijob")
RIDES_SAMPLE_XLSX = os.path.join(PROJECT_ROOT, "Base biztobiz.dim_reporttaxijob.xlsx")


def using_full_company_base() -> bool:
    return any(os.path.isdir(d) for d in COMPANY_FULL_DIR_CANDIDATES)


def using_full_rides_base() -> bool:
    return os.path.isdir(RIDES_FULL_DIR)


# "id", "name" e "hubspotid" sao obrigatorios (chave de cruzamento com o HubSpot).
# "is_test", "status" e "documentid" sao opcionais: se ausentes, o recurso
# correspondente e simplesmente pulado.
REQUIRED_COMPANY_COLS = ["id", "name", "hubspotid"]
OPTIONAL_COMPANY_COLS = ["is_test", "status", "documentid", "year", "month", "day"]

TEST_NAME_PATTERN = r"(test|teste|homolog|sandbox|demo\b|fake|exemplo)"
VALID_CNPJ = r"\d{14}"


def _is_test_account(name: str | None, documentid: str | None, is_test_flag: str | None) -> bool:
    """Conta de teste: flag explicita, nome com padrao de teste, ou CNPJ invalido.

    A base atual nao traz a coluna is_test, entao o nome/CNPJ sao a unica forma
    de identificar registros de teste. Em auditoria na base real: 86 nomes com
    padrao de teste e 71 CNPJs fora do formato de 14 digitos, com apenas 1 caso
    em que so o CNPJ acusa (que tambem e registro de teste).
    """
    if str(is_test_flag).strip().lower() == "true":
        return True
    if re.search(TEST_NAME_PATTERN, str(name or ""), re.IGNORECASE):
        return True
    doc = str(documentid or "").strip()
    if doc and doc.lower() != "nan":
        if not re.fullmatch(VALID_CNPJ, doc) or doc == "0" * 14:
            return True
    return False


def _read_company_file(path: str) -> pd.DataFrame:
    """Le um csv ou xlsx de dim_company, validando que as colunas obrigatorias existem."""
    if path.lower().endswith(".csv"):
        header_df = pd.read_csv(path, nrows=0, dtype=str)
    else:
        header_df = pd.read_excel(path, nrows=0, dtype=str)
    missing = [c for c in REQUIRED_COMPANY_COLS if c not in header_df.columns]
    if missing:
        raise ValueError(
            f"O arquivo '{os.path.basename(path)}' nao tem as colunas obrigatorias {missing}. "
            f"Colunas encontradas: {list(header_df.columns)}. "
            "Peca a extracao completa de dim_company com pelo menos estas colunas: "
            f"{REQUIRED_COMPANY_COLS}."
        )
    usecols = REQUIRED_COMPANY_COLS + [c for c in OPTIONAL_COMPANY_COLS if c in header_df.columns]
    if path.lower().endswith(".csv"):
        df = pd.read_csv(path, usecols=usecols, dtype=str)
    else:
        df = pd.read_excel(path, usecols=usecols, dtype=str)
    for col in OPTIONAL_COMPANY_COLS:
        if col not in df.columns:
            df[col] = None
    return df


def _latest_snapshot(df: pd.DataFrame) -> pd.DataFrame:
    """A base completa vem particionada por dia (colunas year/month/day): um
    snapshot por empresa por dia. Mantem so o snapshot mais recente de cada id;
    linhas corrompidas sem a data do snapshot (year nulo) sao descartadas junto.
    Arquivo sem a particao (ex.: snapshot ja enxuto) passa direto.
    """
    if not {"year", "month", "day"}.issubset(df.columns):
        return df
    if df["year"].isna().all():
        return df
    df = df.dropna(subset=["year", "month", "day"])
    return df.sort_values(["year", "month", "day"]).groupby("id", as_index=False).tail(1)


@st.cache_data(ttl=3600, show_spinner="Carregando empresas (dim_company)...")
def _load_companies_raw() -> pd.DataFrame:
    for d in COMPANY_FULL_DIR_CANDIDATES:
        if os.path.isdir(d):
            files = sorted(glob.glob(os.path.join(d, "*.csv"))) + sorted(glob.glob(os.path.join(d, "*.xlsx")))
            if not files:
                raise FileNotFoundError(
                    f"A pasta '{d}' existe mas nao tem nenhum arquivo .csv ou .xlsx dentro."
                )
            frames = [_latest_snapshot(_read_company_file(f)) for f in files]
            return pd.concat(frames, ignore_index=True).drop_duplicates("id", keep="last")
    return _read_company_file(COMPANY_SAMPLE_XLSX)


def load_companies() -> pd.DataFrame:
    """Retorna id, name, hubspotid, status das empresas B2B (sem contas de teste)."""
    df = _load_companies_raw().copy()
    df["id"] = pd.to_numeric(df["id"], errors="coerce")
    df["hubspotid"] = pd.to_numeric(df["hubspotid"], errors="coerce")

    df["_test"] = [
        _is_test_account(n, d, f)
        for n, d, f in zip(df["name"], df["documentid"], df["is_test"])
    ]
    df = df[~df["_test"]]
    df = df.dropna(subset=["id"])
    df = df[df["hubspotid"].notna() & (df["hubspotid"] != 0)]
    # Algumas empresas estao cadastradas duas vezes com o mesmo hubspotid
    # (ex.: uma em offboarding e outra enabled). Manter uma linha por empresa
    # para o cruzamento com o HubSpot nao duplicar a conta.
    df["_status_priority"] = df["status"].map({"enabled": 0}).fillna(1)
    df = df.sort_values("_status_priority").drop_duplicates("hubspotid", keep="first")
    return df[["id", "name", "hubspotid", "status"]].rename(columns={"id": "companyid"})


def company_filter_summary() -> dict:
    """Quantas contas foram descartadas como teste/invalidas (para exibir no app)."""
    raw = _load_companies_raw()
    flags = [
        _is_test_account(n, d, f)
        for n, d, f in zip(raw["name"], raw["documentid"], raw["is_test"])
    ]
    return {
        "total": len(raw),
        "contas_de_teste_removidas": int(sum(flags)),
        "usa_coluna_is_test": raw["is_test"].notna().any(),
    }


def _read_rides_full() -> pd.DataFrame:
    files = sorted(glob.glob(os.path.join(RIDES_FULL_DIR, "*.csv")))
    with open(files[0], encoding="utf-8-sig") as fh:
        header = fh.readline().strip().split(",")

    daily_counts = []
    for idx, f in enumerate(files):
        kwargs = dict(
            usecols=["taxijobid", "companyid", "startdate"],
            chunksize=200_000,
            encoding="utf-8-sig",
            dtype=str,
            low_memory=False,
        )
        reader = (
            pd.read_csv(f, **kwargs)
            if idx == 0
            else pd.read_csv(f, names=header, header=None, **kwargs)
        )
        for chunk in reader:
            chunk["companyid"] = pd.to_numeric(chunk["companyid"], errors="coerce")
            chunk["ride_date"] = pd.to_datetime(chunk["startdate"], errors="coerce").dt.date
            chunk = chunk.dropna(subset=["companyid", "ride_date"])
            grouped = chunk.groupby(["companyid", "ride_date"]).size().reset_index(name="ride_count")
            daily_counts.append(grouped)

    full = pd.concat(daily_counts, ignore_index=True)
    return full.groupby(["companyid", "ride_date"], as_index=False)["ride_count"].sum()


def _read_rides_sample() -> pd.DataFrame:
    df = pd.read_excel(RIDES_SAMPLE_XLSX, usecols=["taxijobid", "companyid", "startdate"])
    df["ride_date"] = pd.to_datetime(df["startdate"], errors="coerce").dt.date
    df = df.dropna(subset=["companyid", "ride_date"])
    return df.groupby(["companyid", "ride_date"], as_index=False).size().rename(columns={"size": "ride_count"})


def build_rides_cache() -> pd.DataFrame:
    """Recalcula o parquet de corridas diarias por empresa. Roda uma vez (ou
    quando a base de corridas for atualizada) via scripts/build_rides_cache.py.
    """
    df = _read_rides_full() if using_full_rides_base() else _read_rides_sample()
    os.makedirs(CACHE_DIR, exist_ok=True)
    df.to_parquet(RIDES_CACHE_PATH, index=False)
    return df


@st.cache_data(ttl=3600, show_spinner="Carregando corridas diarias...")
def load_rides_daily() -> pd.DataFrame:
    if not os.path.exists(RIDES_CACHE_PATH):
        return build_rides_cache()
    return pd.read_parquet(RIDES_CACHE_PATH)


@st.cache_data(ttl=900, show_spinner="Buscando corridas no B2B Ops...")
def load_rides_daily_from_api(
    companyids: tuple[int, ...], start_date: str, end_date: str
) -> tuple[pd.DataFrame, tuple[int, ...]]:
    """Corridas por empresa/dia direto da API do B2B Ops (reporttaxijob/chart).

    Retorna (tabela com companyid/ride_date/ride_count, empresas que falharam).
    B2BSessionExpired sobe direto: sessao expirada nao pode virar zero silencioso.
    """
    frames: list[pd.DataFrame] = []
    failed: list[int] = []
    for companyid in companyids:
        try:
            data = b2b_get(
                "b2b-workbench/v2/reporttaxijob/chart",
                companyId=int(companyid),
                startDate=start_date,
                endDate=end_date,
            )
        except B2BSessionExpired:
            raise
        except Exception:
            failed.append(int(companyid))
            continue
        series = data.get("series") or []
        if series:
            frames.append(
                pd.DataFrame(
                    {
                        "companyid": int(companyid),
                        "ride_date": [item.get("date") for item in series],
                        "ride_count": [int(item.get("amount") or 0) for item in series],
                    }
                )
            )

    if frames:
        rides = pd.concat(frames, ignore_index=True)
        rides["ride_date"] = pd.to_datetime(rides["ride_date"], errors="coerce").dt.date
        rides = rides.dropna(subset=["companyid", "ride_date"])
    else:
        rides = pd.DataFrame(columns=["companyid", "ride_date", "ride_count"])
    return rides, tuple(failed)

