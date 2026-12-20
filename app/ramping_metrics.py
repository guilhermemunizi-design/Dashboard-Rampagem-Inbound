"""Regras de negocio da rampagem (Demanda Dashboard, secoes 2.x + validacoes).

- Dia 0 = data da 1a corrida real da empresa, vinda do B2B Ops
  (reporttaxijob/chart: menor data com corrida na serie diaria). Enquanto a
  empresa nao tem nenhuma corrida, cai de volta para a Previsao de fechamento
  (closedate do deal no HubSpot).
- "Mes fechado" = bloco de 30 dias corridos a partir do dia 0, NAO mes
  calendario. M1 = dias 0-29, M2 = dias 30-59, M3 = dias 60-89.
- Meta de cada mes = % do "Potencial Mes" (share_vs_potencial_total):
  M1 = 50%, M2 = 75%, M3 = 100%. Do M4 em diante mantem 100%.
- Meta acumulada nos marcos (3,7,14,24,30,45,60,75,90 dias): interpolacao
  linear entre as ancoras (dia 0 = 0%, dia 30 = 50%, dia 60 = 75%,
  dia 90 = 100%). Assuncao nossa - a demanda so define os pontos de 30/60/90.
- Farol: verde >= 100% da meta do mes corrente; amarelo 70-99%; vermelho < 70%.
"""
from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

MILESTONE_DAYS = [3, 7, 14, 24, 30, 45, 60, 75, 90]
MONTH_TARGET_PCT = {1: 0.50, 2: 0.75, 3: 1.00}
DEFAULT_TARGET_PCT_AFTER_M3 = 1.00

# Ancoras de meta acumulada: (dia, % do potencial mensal)
CUMULATIVE_TARGET_ANCHORS = [(0, 0.0), (30, 0.50), (60, 0.75), (90, 1.00)]

GREEN_THRESHOLD = 1.00
YELLOW_THRESHOLD = 0.70

SOURCE_PRIORITY = {"inbound": 0, "website": 1}


@dataclass
class CompanyRamping:
    companyid: int
    hubspot_company_id: str
    company_name: str
    cft_date: pd.Timestamp
    first_ride_date: pd.Timestamp | None
    day_zero_date: pd.Timestamp
    day_zero_source: str
    potencial_mes: float
    days_since_cft: int
    rides_90d: int
    cumulative_rides: dict
    milestone_targets: dict
    month_actuals: dict
    month_targets: dict
    current_month: int
    current_month_pct: float
    status: str
    owner_id: str | None
    owner_name: str
    owner_team: str
    pipeline_key: str
    pipeline_label: str


def compute_status(pct_of_target: float) -> str:
    if pct_of_target >= GREEN_THRESHOLD:
        return "verde"
    if pct_of_target >= YELLOW_THRESHOLD:
        return "amarelo"
    return "vermelho"


def target_pct_for_month(month_number: int) -> float:
    return MONTH_TARGET_PCT.get(month_number, DEFAULT_TARGET_PCT_AFTER_M3)


def cumulative_target_pct(day: int) -> float:
    """% do potencial mensal esperado acumulado ate o dia D (interpolado)."""
    if day <= 0:
        return 0.0
    last_day, last_pct = CUMULATIVE_TARGET_ANCHORS[0]
    for anchor_day, anchor_pct in CUMULATIVE_TARGET_ANCHORS[1:]:
        if day <= anchor_day:
            span = anchor_day - last_day
            return last_pct + (anchor_pct - last_pct) * (day - last_day) / span
        last_day, last_pct = anchor_day, anchor_pct
    return CUMULATIVE_TARGET_ANCHORS[-1][1]


def compute_company_ramping(
    companyid: int,
    hubspot_company_id: str,
    company_name: str,
    cft_date: pd.Timestamp,
    potencial_mes: float,
    rides: pd.DataFrame,
    as_of: pd.Timestamp,
    owner_id: str | None = None,
    owner_name: str = "Sem responsavel",
    owner_team: str = "Sem time",
    pipeline_key: str = "inbound",
    pipeline_label: str = "B2B Inbound Ramp",
) -> CompanyRamping:
    """rides: DataFrame com colunas ride_date, ride_count para UMA empresa.

    Dia 0 = data da 1a corrida (B2B Ops); sem corrida ainda, cai para cft_date
    (Previsao de fechamento no HubSpot). Toda a regua (marcos 3..90 dias,
    meses e farol) e calculada a partir desse dia 0.
    """
    ride_dates = pd.to_datetime(rides["ride_date"])
    potencial = potencial_mes or 0

    com_corrida = rides.loc[rides["ride_count"] > 0, "ride_date"]
    first_ride_date = pd.to_datetime(com_corrida.min()).normalize() if not com_corrida.empty else None
    if first_ride_date is not None:
        day_zero = first_ride_date
        day_zero_source = "primeira_corrida"
    else:
        day_zero = cft_date.normalize()
        day_zero_source = "previsao_fechamento"

    days_since_cft = (as_of.normalize() - day_zero).days

    cumulative_rides = {}
    milestone_targets = {}
    for day in MILESTONE_DAYS:
        cutoff = day_zero + pd.Timedelta(days=day)
        if days_since_cft + 1 >= day:
            cumulative_rides[day] = int(rides.loc[ride_dates <= cutoff, "ride_count"].sum())
        else:
            cumulative_rides[day] = None
        milestone_targets[day] = round(potencial * cumulative_target_pct(day), 1)

    months_elapsed = max(1, days_since_cft // 30 + 1)
    month_actuals = {}
    month_targets = {}
    for m in range(1, months_elapsed + 1):
        start = day_zero + pd.Timedelta(days=(m - 1) * 30)
        end = day_zero + pd.Timedelta(days=m * 30)
        mask = (ride_dates >= start) & (ride_dates < end)
        month_actuals[m] = int(rides.loc[mask, "ride_count"].sum())
        month_targets[m] = round(potencial * target_pct_for_month(m), 1)

    current_month = months_elapsed
    current_target = month_targets.get(current_month, 0)
    current_actual = month_actuals.get(current_month, 0)
    current_pct = (current_actual / current_target) if current_target else 0.0

    # Corridas acumuladas na janela de 90 dias a partir do dia 0 (para a meta
    # de 90 dias do responsavel). Contas com menos de 90 dias entram com o
    # acumulado ate hoje.
    cutoff_90 = day_zero + pd.Timedelta(days=90)
    rides_90d = int(rides.loc[ride_dates <= cutoff_90, "ride_count"].sum())

    return CompanyRamping(
        companyid=companyid,
        hubspot_company_id=hubspot_company_id,
        company_name=company_name,
        cft_date=cft_date,
        first_ride_date=first_ride_date,
        day_zero_date=day_zero,
        day_zero_source=day_zero_source,
        potencial_mes=potencial_mes,
        days_since_cft=days_since_cft,
        rides_90d=rides_90d,
        cumulative_rides=cumulative_rides,
        milestone_targets=milestone_targets,
        month_actuals=month_actuals,
        month_targets=month_targets,
        current_month=current_month,
        current_month_pct=current_pct,
        status=compute_status(current_pct),
        owner_id=owner_id,
        owner_name=owner_name,
        owner_team=owner_team,
        pipeline_key=pipeline_key,
        pipeline_label=pipeline_label,
    )


UNMATCHED_COLUMNS = ["company_name", "owner_name", "pipeline_label", "hubspot_company_id", "motivo"]


def _mark_motivo(df: pd.DataFrame, motivo: str) -> pd.DataFrame:
    """Recorta so as colunas de UNMATCHED_COLUMNS (menos 'motivo') e marca o motivo.

    Garante o schema de saida de forma explicita - pd.concat de varios
    DataFrames vazios nao garante quais colunas sobrevivem entre versoes
    do pandas, entao nunca dependemos disso aqui.
    """
    out = df.reindex(columns=[c for c in UNMATCHED_COLUMNS if c != "motivo"]).copy()
    out["motivo"] = motivo
    return out


def build_ramping_table(
    companies_hubspot: list[dict],
    companies_master: pd.DataFrame,
    rides_daily: pd.DataFrame,
    as_of: pd.Timestamp,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Retorna (tabela calculada, empresas sem dado suficiente para o calculo).

    A 2a tabela junta tres motivos de exclusao, marcados em "motivo":
    - "sem_empresa_hubspot": o deal nao tem nenhuma empresa associada no
      HubSpot (deal "orfao"); nao ha hubspot_company_id para cruzar.
    - "sem_closedate": o deal nao tem a data-ancora (Previsao de fechamento)
      preenchida no HubSpot, entao nao ha dia 0 para calcular a regua.
    - "sem_dim_company": o hubspotid do deal nao existe em nenhuma linha de
      dim_company (falta de cadastro na base B2B Performance).
    """
    hub_df = pd.DataFrame(companies_hubspot)
    if hub_df.empty:
        return pd.DataFrame(), pd.DataFrame(columns=UNMATCHED_COLUMNS)

    hub_df["hubspot_company_id"] = pd.to_numeric(hub_df["hubspot_company_id"], errors="coerce")
    hub_df["cft_date"] = pd.to_datetime(hub_df["cft_date"], errors="coerce", utc=True).dt.tz_localize(None)

    sem_empresa_hubspot = _mark_motivo(hub_df[hub_df["hubspot_company_id"].isna()], "sem_empresa_hubspot")
    hub_df = hub_df.dropna(subset=["hubspot_company_id"])

    sem_closedate = _mark_motivo(hub_df[hub_df["cft_date"].isna()], "sem_closedate")
    hub_df = hub_df.dropna(subset=["cft_date"])

    # Uma empresa pode ter deals em mais de um pipeline: manter so o mais
    # prioritario (Inbound Ramp) para nao duplicar a contagem de corridas.
    hub_df["_priority"] = hub_df["pipeline_key"].map(SOURCE_PRIORITY).fillna(99)
    hub_df = hub_df.sort_values(["_priority", "cft_date"]).drop_duplicates("hubspot_company_id", keep="first")

    merged = hub_df.merge(companies_master, left_on="hubspot_company_id", right_on="hubspotid", how="inner")
    sem_dim_company = _mark_motivo(
        hub_df[~hub_df["hubspot_company_id"].isin(companies_master["hubspotid"])], "sem_dim_company"
    )

    unmatched = pd.concat(
        [sem_empresa_hubspot, sem_closedate, sem_dim_company], ignore_index=True
    ).reindex(columns=UNMATCHED_COLUMNS)

    rides_by_company = rides_daily.groupby("companyid")
    rows = []
    for _, row in merged.iterrows():
        rides = rides_by_company.get_group(row["companyid"]) if row["companyid"] in rides_by_company.groups else rides_daily.iloc[0:0]
        rows.append(
            compute_company_ramping(
                companyid=row["companyid"],
                hubspot_company_id=row["hubspot_company_id"],
                company_name=row["name"] or row["company_name"],
                cft_date=row["cft_date"],
                potencial_mes=row["potencial_mes"],
                rides=rides,
                as_of=as_of,
                owner_id=row.get("owner_id"),
                owner_name=row.get("owner_name") or "Sem responsavel",
                owner_team=row.get("owner_team") or "Sem time",
                pipeline_key=row.get("pipeline_key"),
                pipeline_label=row.get("pipeline_label"),
            ).__dict__
        )

    return pd.DataFrame(rows), unmatched
