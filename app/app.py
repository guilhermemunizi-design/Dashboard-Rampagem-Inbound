"""Dashboard de Rampagem B2B - 99.

Fontes: HubSpot (pipelines B2B Inbound Ramp + B2B Website Table, com owners)
+ B2B Performance (dim_company + dim_reporttaxijob).
Ver ramping_metrics.py para as regras de negocio e hubspot_client.py para os
campos/estagios do CRM confirmados.
"""
from zoneinfo import ZoneInfo

import altair as alt
import pandas as pd
import streamlit as st

from data_loader import (
    company_filter_summary,
    load_companies,
    load_rides_daily,
    load_rides_daily_from_api,
    using_full_company_base,
    using_full_rides_base,
)
from b2b_api_client import B2BSessionExpired
from hubspot_client import get_ramping_companies
from ramping_metrics import MILESTONE_DAYS, build_ramping_table

STATUS_COLORS = {"verde": "#0ca30c", "amarelo": "#fab219", "vermelho": "#d03b3b"}
STATUS_LABELS = {"verde": "No alvo", "amarelo": "Atencao", "vermelho": "Abaixo da meta"}
SERIES_BLUE = "#2a78d6"
MUTED = "#898781"
NO_DATA = "#e1e0d9"

# Meta de 90 dias por responsavel (corridas acumuladas da carteira na janela
# de 90 dias a partir do dia 0 de cada conta). None = meta ainda nao definida.
OWNER_GOALS_90D = {
    "Daniela Mirales Lário": None,
}

PIPELINE_VIEW_LABELS = {
    "B2B Inbound Ramp": "Ramp — B2B Inbound Ramp",
    "B2B Website Table": "Table — B2B Website Table",
}

st.set_page_config(page_title="Rampagem B2B", layout="wide")


# Corridas podem comecar antes da data de fechamento registrada no HubSpot;
# busca essa margem para tras para achar a data correta da 1a corrida.
FIRST_RIDE_LOOKBACK_DAYS = 180

# Bump quando mudar o schema/regras do DataFrame de load_full_dataset: entra
# como argumento do st.cache_data para invalidar o cache quando so os modulos
# importados (ramping_metrics, data_loader...) mudam de uma versao para outra.
DATA_SCHEMA_VERSION = 2


def _ramping_company_window(hubspot_rows: list[dict], companies_master: pd.DataFrame):
    """Empresas (companyid) e o inicio da janela de busca de corridas na API."""
    hub = pd.DataFrame(hubspot_rows)
    if hub.empty:
        return (), None
    hub_ids = pd.to_numeric(hub["hubspot_company_id"], errors="coerce").dropna()
    ids = (
        companies_master.loc[companies_master["hubspotid"].isin(hub_ids), "companyid"]
        .dropna()
        .astype(int)
        .unique()
        .tolist()
    )
    cft_dates = pd.to_datetime(hub["cft_date"], errors="coerce", utc=True).dt.tz_localize(None)
    earliest = cft_dates.min()
    if earliest is None or pd.isna(earliest):
        return tuple(sorted(ids)), None
    return tuple(sorted(ids)), earliest - pd.Timedelta(days=FIRST_RIDE_LOOKBACK_DAYS)


@st.cache_data(ttl=900)
def load_full_dataset(
    as_of_date: str,
    data_version: int,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame, dict]:
    companies_master = load_companies()
    hubspot_rows = get_ramping_companies()
    as_of = pd.Timestamp(as_of_date)

    rides_info = {"source": "parquet", "failed": (), "error": ""}
    companyids, first_cft = _ramping_company_window(hubspot_rows, companies_master)
    if companyids and first_cft is not None and pd.notna(first_cft):
        try:
            rides_daily, failed = load_rides_daily_from_api(
                companyids, first_cft.strftime("%Y-%m-%d"), as_of.strftime("%Y-%m-%d")
            )
            rides_info.update(source="api", failed=failed)
        except B2BSessionExpired as exc:
            rides_daily = load_rides_daily()
            rides_info.update(error=str(exc))
    else:
        rides_daily = load_rides_daily()
        rides_info.update(error="sem empresas em rampagem para consultar na API")

    matched, unmatched = build_ramping_table(hubspot_rows, companies_master, rides_daily, as_of)

    hub = pd.DataFrame(hubspot_rows)
    if hub.empty:
        empty_totals = pd.DataFrame(columns=["pipeline_label", "deals_no_crm", "empresas_no_crm"])
        empty_owners = pd.DataFrame(
            columns=["pipeline_label", "owner_name", "negocios_no_crm", "empresas_no_crm", "empresas_cruzadas"]
        )
        return matched, unmatched, empty_totals, empty_owners, rides_info
    totals = (
        hub.groupby("pipeline_label")
        .agg(deals_no_crm=("deal_id", "nunique"), empresas_no_crm=("hubspot_company_id", "nunique"))
        .reset_index()
    )
    por_owner = hub.groupby(["pipeline_label", "owner_name"]).agg(
        negocios_no_crm=("deal_id", "nunique"),
        empresas_no_crm=("hubspot_company_id", "nunique"),
    )
    cruzadas = matched.groupby(["pipeline_label", "owner_name"])["companyid"].nunique()
    por_owner = por_owner.join(cruzadas.rename("empresas_cruzadas")).fillna({"empresas_cruzadas": 0})
    por_owner = por_owner.reset_index().sort_values(["pipeline_label", "negocios_no_crm"], ascending=[True, False])
    return matched, unmatched, totals, por_owner, rides_info


def render_pipeline_coverage(scope: pd.DataFrame, unmatched: pd.DataFrame, totals: pd.DataFrame, por_owner: pd.DataFrame):
    """Quanto de cada pipeline do HubSpot entrou de fato nos indicadores."""
    rows = []
    for _, t in totals.iterrows():
        total = int(t["empresas_no_crm"])
        crossed = (
            int(scope.loc[scope["pipeline_label"] == t["pipeline_label"], "companyid"].nunique())
            if "companyid" in scope.columns
            else 0
        )
        rows.append(
            {
                "Pipeline": t["pipeline_label"],
                "Deals no CRM": int(t["deals_no_crm"]),
                "Empresas no CRM": total,
                "Empresas cruzadas": crossed,
                "Cobertura": f"{(crossed / total * 100):.0f}%" if total else "—",
            }
        )
    with st.expander("Cobertura dos pipelines do HubSpot", expanded=False):
        st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)
        st.markdown("**Por responsável (negócios no CRM x empresas que entraram nos indicadores)**")
        owners_df = por_owner.rename(
            columns={
                "pipeline_label": "Pipeline",
                "owner_name": "Responsável",
                "negocios_no_crm": "Negócios no CRM",
                "empresas_no_crm": "Empresas no CRM",
                "empresas_cruzadas": "Empresas nos indicadores",
            }
        )
        owners_df["Empresas nos indicadores"] = owners_df["Empresas nos indicadores"].astype(int)
        st.dataframe(owners_df, width="stretch", hide_index=True)
        st.caption(
            "Responsáveis com 0 empresas nos indicadores aparecem aqui, mas não no filtro: os "
            "negócios deles estão em empresas que não existem na base B2B (registro duplicado no "
            "HubSpot) ou que ainda não têm corridas registradas."
        )
        stats = company_filter_summary()
        criterio = (
            "flag is_test"
            if stats["usa_coluna_is_test"]
            else "nome com padrão de teste ou CNPJ inválido (a base não traz a coluna is_test)"
        )
        st.caption(
            f"{stats['contas_de_teste_removidas']} conta(s) de teste removida(s) de "
            f"{stats['total']} registros de dim_company — critério: {criterio}."
        )
        if not unmatched.empty:
            st.caption(
                f"{len(unmatched)} negócio(s) sem dado suficiente para calcular a rampagem, "
                "por três motivos possíveis: deal sem empresa associada no HubSpot, sem "
                "'Previsão de fechamento' preenchida (sem dia 0 para calcular a régua), ou "
                "sem empresa correspondente em dim_company (registro duplicado no HubSpot, "
                "ou hubspotid ainda não cadastrado na base B2B)."
            )
            unmatched_display = unmatched[
                ["company_name", "owner_name", "pipeline_label", "hubspot_company_id", "motivo"]
            ].copy()
            unmatched_display["motivo"] = unmatched_display["motivo"].map(
                {
                    "sem_empresa_hubspot": "Deal sem empresa associada no HubSpot",
                    "sem_closedate": "Sem Previsão de fechamento no HubSpot",
                    "sem_dim_company": "Sem cadastro em dim_company",
                }
            )
            unmatched_display.columns = ["Empresa", "Responsável", "Pipeline", "ID HubSpot", "Motivo"]
            st.dataframe(
                unmatched_display,
                width="stretch",
                hide_index=True,
            )


def render_data_source_banner(rides_info: dict):
    warnings = []
    if not using_full_company_base():
        warnings.append(
            "dim_company: usando a AMOSTRA — o cruzamento com o HubSpot só funciona para as "
            "empresas dessa amostra. Carregue a base completa em 'Base completa biztobiz.dim_company/'."
        )
    if rides_info.get("source") == "api":
        failed = rides_info.get("failed") or ()
        if failed:
            warnings.append(
                f"{len(failed)} empresa(s) sem retorno na API do B2B Ops "
                f"({', '.join(str(c) for c in failed[:10])}{'…' if len(failed) > 10 else ''}); "
                "contam com 0 corridas."
            )
        else:
            st.caption("Corridas: API do B2B Ops (reporttaxijob), atualizada a cada 15 minutos.")
    else:
        if not using_full_rides_base():
            warnings.append("dim_reporttaxijob: usando a AMOSTRA de corridas.")
        warnings.append(
            "Corridas: API do B2B Ops indisponível — usando o parquet local, que pode estar "
            f"desatualizado. {rides_info.get('error', '')}".strip()
        )
    for w in warnings:
        st.warning(w)


def render_farol_legend():
    cols = st.columns(3)
    for col, status in zip(cols, ["verde", "amarelo", "vermelho"]):
        col.markdown(
            f"<div style='display:flex;align-items:center;gap:8px'>"
            f"<div style='width:14px;height:14px;border-radius:50%;background:{STATUS_COLORS[status]}'></div>"
            f"<span>{STATUS_LABELS[status]}</span></div>",
            unsafe_allow_html=True,
        )


def render_overview_chart(df: pd.DataFrame):
    chart_df = df[["company_name", "status", "current_month", "current_month_pct", "potencial_mes"]].copy()
    chart_df["status_label"] = chart_df["status"].map(STATUS_LABELS)
    chart_df["pct_display"] = (chart_df["current_month_pct"] * 100).round(1)

    chart = (
        alt.Chart(chart_df)
        .mark_bar(size=18, cornerRadiusTopLeft=4, cornerRadiusTopRight=4)
        .encode(
            x=alt.X("pct_display:Q", title="% da meta do mês atual"),
            y=alt.Y("company_name:N", title=None, sort=alt.EncodingSortField(field="pct_display", order="descending")),
            color=alt.Color(
                "status_label:N",
                scale=alt.Scale(domain=list(STATUS_LABELS.values()), range=list(STATUS_COLORS.values())),
                legend=alt.Legend(title="Status"),
            ),
            tooltip=[
                alt.Tooltip("company_name:N", title="Empresa"),
                alt.Tooltip("current_month:Q", title="Mês de rampagem"),
                alt.Tooltip("pct_display:Q", title="% da meta"),
                alt.Tooltip("potencial_mes:Q", title="Potencial mês"),
            ],
        )
        .properties(height=max(200, 26 * len(chart_df)))
    )
    st.altair_chart(chart, width="stretch")


def _milestone_rows(df: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for _, row in df.iterrows():
        for day in MILESTONE_DAYS:
            value = row["cumulative_rides"].get(day)
            target = row["milestone_targets"].get(day)
            if value is None:
                continue
            pct = (value / target) if target else 0.0
            rows.append(
                {
                    "company_name": row["company_name"],
                    "dia": day,
                    "corridas_acumuladas": value,
                    "meta_acumulada": target,
                    "pct_meta": pct,
                    "status_label": STATUS_LABELS["verde" if pct >= 1 else ("amarelo" if pct >= 0.7 else "vermelho")],
                    "pct_display": f"{pct * 100:.0f}%",
                }
            )
    return pd.DataFrame(rows)


def render_single_company_milestones(df: pd.DataFrame):
    """Barras verticais do % da meta atingido em cada marco, com referência em 100%."""
    chart_df = _milestone_rows(df)
    if chart_df.empty:
        st.info("Nenhum marco atingido ainda para esta empresa.")
        return

    chart_df = chart_df.copy()
    chart_df["pct_meta_capped"] = (chart_df["pct_meta"] * 100).round(0)

    bars = (
        alt.Chart(chart_df)
        .mark_bar(size=32, cornerRadiusTopLeft=4, cornerRadiusTopRight=4)
        .encode(
            x=alt.X("dia:O", title="Dias desde o início da rampagem", sort="ascending"),
            y=alt.Y("pct_meta_capped:Q", title="% da meta atingido"),
            color=alt.Color(
                "status_label:N",
                title="Atingimento",
                scale=alt.Scale(domain=list(STATUS_LABELS.values()), range=list(STATUS_COLORS.values())),
            ),
            tooltip=[
                alt.Tooltip("dia:O", title="Dia"),
                alt.Tooltip("corridas_acumuladas:Q", title="Corridas acumuladas"),
                alt.Tooltip("meta_acumulada:Q", title="Meta acumulada"),
                alt.Tooltip("pct_display:N", title="% da meta"),
            ],
        )
    )
    labels = bars.mark_text(align="center", dy=-6, color="#52514e", fontSize=11).encode(
        text=alt.Text("pct_display:N"), y=alt.Y("pct_meta_capped:Q")
    )
    target_line = alt.Chart(pd.DataFrame({"y": [100]})).mark_rule(
        strokeDash=[4, 3], color="#52514e", strokeWidth=2
    ).encode(y="y:Q")

    st.altair_chart(
        (bars.encode() + target_line + labels).properties(height=320), width="stretch"
    )
    st.caption("Barras coloridas pelo farol de atingimento · Linha tracejada = 100% da meta.")


def render_multi_company_heatmap(df: pd.DataFrame):
    """Heatmap empresa x marco, colorido pelo farol — mostra rapido onde cada conta atrasou."""
    chart_df = _milestone_rows(df)
    if chart_df.empty:
        st.info("Nenhuma empresa atingiu marcos ainda.")
        return

    heat = (
        alt.Chart(chart_df)
        .mark_rect(stroke="#fcfcfb", strokeWidth=2)
        .encode(
            x=alt.X("dia:O", title="Dias desde o início da rampagem"),
            y=alt.Y("company_name:N", title=None, sort=alt.EncodingSortField(field="pct_meta", op="mean", order="descending")),
            color=alt.Color(
                "status_label:N",
                scale=alt.Scale(domain=list(STATUS_LABELS.values()), range=list(STATUS_COLORS.values())),
                legend=alt.Legend(title="Atingimento no marco"),
            ),
            tooltip=[
                alt.Tooltip("company_name:N", title="Empresa"),
                alt.Tooltip("dia:O", title="Dia"),
                alt.Tooltip("corridas_acumuladas:Q", title="Corridas acumuladas"),
                alt.Tooltip("meta_acumulada:Q", title="Meta acumulada"),
                alt.Tooltip("pct_display:N", title="% da meta"),
            ],
        )
        .properties(height=max(300, 20 * df["company_name"].nunique()))
    )
    st.altair_chart(heat, width="stretch")
    st.caption(
        "Cada célula é o atingimento acumulado naquele marco. Células vazias = marco ainda não alcançado."
    )


def render_owner_summary(df: pd.DataFrame):
    summary = (
        df.groupby(["owner_name", "owner_team"])
        .agg(
            empresas=("companyid", "nunique"),
            no_alvo=("status", lambda s: int((s == "verde").sum())),
            atencao=("status", lambda s: int((s == "amarelo").sum())),
            abaixo=("status", lambda s: int((s == "vermelho").sum())),
            pct_medio=("current_month_pct", lambda s: round(s.mean() * 100, 1)),
            realizado_90d=("rides_90d", "sum"),
        )
        .reset_index()
        .sort_values("empresas", ascending=False)
    )
    summary["meta_90d"] = summary["owner_name"].map(OWNER_GOALS_90D)
    summary["pct_meta_90d"] = [
        (realizado / meta) if pd.notna(meta) and meta else None
        for realizado, meta in zip(summary["realizado_90d"], summary["meta_90d"])
    ]

    display = pd.DataFrame(
        {
            "Responsável": summary["owner_name"],
            "Time": summary["owner_team"],
            "Empresas": summary["empresas"],
            "No alvo": summary["no_alvo"],
            "Atenção": summary["atencao"],
            "Abaixo": summary["abaixo"],
            "% médio da meta": summary["pct_medio"],
            "Realizado 90 dias": summary["realizado_90d"].astype(int),
            "Meta 90 dias": summary["meta_90d"].map(
                lambda v: f"{v:,.0f}".replace(",", ".") if pd.notna(v) and v else "—"
            ),
            "% da meta 90 dias": summary["pct_meta_90d"].map(
                lambda v: f"{v * 100:.0f}%" if v is not None else "—"
            ),
        }
    )
    st.dataframe(display, width="stretch", hide_index=True)
    st.caption(
        "Realizado 90 dias = soma das corridas das empresas da carteira na janela de 90 dias a "
        "partir do dia 0 (1ª corrida) de cada conta; contas com menos de 90 dias entram com o "
        "acumulado até hoje. Meta 90 dias = meta estipulada por responsável (corridas) — "
        "'—' quando ainda não definida."
    )


def render_detail_table(df: pd.DataFrame):
    display_df = df[
        ["company_name", "owner_name", "pipeline_label", "potencial_mes", "days_since_cft",
         "current_month", "current_month_pct", "status"]
    ].copy()
    display_df.insert(
        4, "qtd_corridas", [r["month_actuals"].get(r["current_month"], 0) for _, r in df.iterrows()]
    )
    if "cft_date" in df.columns:
        display_df.insert(1, "cft_date", df["cft_date"].dt.strftime("%d/%m/%Y"))
    if "first_ride_date" in df.columns:
        display_df.insert(
            2,
            "first_ride_date",
            df["first_ride_date"].map(
                lambda d: d.strftime("%d/%m/%Y") if pd.notna(d) else "—"
            ),
        )
    for day in MILESTONE_DAYS:
        display_df[f"{day}d"] = [r["cumulative_rides"].get(day) for _, r in df.iterrows()]
    display_df["current_month_pct"] = (display_df["current_month_pct"] * 100).map(lambda v: f"{v:.1f}%")
    display_df["status"] = display_df["status"].map(STATUS_LABELS)
    display_df.columns = (
        ["Empresa", "Previsão de fechamento", "1ª corrida (B2B Ops)", "Responsável", "Pipeline",
         "Potencial mês", "Qtd de corridas", "Dias desde início", "Mês de rampagem", "% da meta", "Status"]
        + [f"{d}d" for d in MILESTONE_DAYS]
    )
    st.dataframe(display_df, width="stretch", hide_index=True)


def main():
    st.title("Acompanhamento de Rampagem — B2B")
    st.caption(
        "Dia 0 = 1ª corrida da empresa (série diária do B2B Ops); enquanto não houver "
        "corrida, usa a Previsão de fechamento (closedate) do HubSpot. Mês fechado = bloco "
        "de 30 dias corridos a partir do dia 0. Marcos 3d..90d = corridas acumuladas desde o dia 0."
    )

    with st.spinner("Calculando métricas de rampagem..."):
        # Data de corte no fuso do Brasil: o Streamlit Cloud roda em UTC e
        # apos as 21h (horario de Brasilia) o dia UTC ja e o seguinte, o que
        # mudava os dias decorridos e os marcos em relacao ao localhost.
        as_of = pd.Timestamp.now(tz=ZoneInfo("America/Sao_Paulo")).tz_localize(None).normalize()
        df, unmatched, totals, por_owner, rides_info = load_full_dataset(str(as_of), DATA_SCHEMA_VERSION)

    render_data_source_banner(rides_info)
    render_pipeline_coverage(df, unmatched, totals, por_owner)

    if df.empty:
        st.error(
            "Nenhuma empresa cruzou entre HubSpot e a base B2B Performance. Verifique a base "
            "completa de dim_company e a cobertura de hubspotid."
        )
        return

    st.sidebar.header("Filtros")
    all_pipelines = sorted(totals["pipeline_label"].dropna().unique().tolist())
    selected_pipeline = st.sidebar.radio(
        "Visão",
        all_pipelines,
        format_func=lambda p: PIPELINE_VIEW_LABELS.get(p, p),
    )

    df_view = df[df["pipeline_label"] == selected_pipeline]
    if df_view.empty:
        st.warning(
            f"Nenhuma empresa do pipeline '{selected_pipeline}' cruzou com a base B2B Performance "
            "(dim_company) ainda — veja a seção 'Cobertura dos pipelines do HubSpot' para o motivo "
            "de cada negócio (sem Previsão de fechamento, sem cadastro em dim_company ou deal sem "
            "empresa associada)."
        )
        return

    owners = sorted(df_view["owner_name"].unique().tolist())
    selected_owners = st.sidebar.multiselect("Responsável (Inside Sales)", owners, default=owners)

    scope = df_view[df_view["owner_name"].isin(selected_owners)]
    if scope.empty:
        st.warning("Nenhuma empresa nos filtros selecionados.")
        return

    company_options = ["Todas"] + sorted(scope["company_name"].unique().tolist())
    selected_company = st.sidebar.selectbox("Empresa", company_options)

    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("Empresas", scope["companyid"].nunique())
    c2.metric("No alvo", int((scope["status"] == "verde").sum()))
    c3.metric("Atenção", int((scope["status"] == "amarelo").sum()))
    c4.metric("Abaixo da meta", int((scope["status"] == "vermelho").sum()))
    c5.metric("Responsáveis", scope["owner_name"].nunique())

    render_farol_legend()

    filtered = scope if selected_company == "Todas" else scope[scope["company_name"] == selected_company]

    st.subheader("Visão geral — % da meta do mês atual por empresa")
    render_overview_chart(filtered)

    st.subheader("Desempenho por responsável (Inside Sales)")
    render_owner_summary(scope)

    st.subheader("Detalhe por empresa")
    render_detail_table(filtered)


if __name__ == "__main__":
    main()
