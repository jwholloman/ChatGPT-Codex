import os
from datetime import datetime

import pandas as pd
import streamlit as st

import bank_data as data


st.set_page_config(page_title="European bank comparisons", layout="wide")
LABELS = {
    "cet1_pct": "CET1 (%)", "cet1_fully_loaded_pct": "Fully loaded CET1 (%)",
    "total_capital_pct": "Total capital (%)", "leverage_pct": "Leverage (%)",
    "npl_pct": "Non-performing loans (%)", "cost_to_income_pct": "Cost to income (%)",
    "assets_eur_m": "Assets (€m)", "operating_income_eur_m": "Operating income (€m)",
    "admin_expenses_eur_m": "Administrative expenses (€m)", "depreciation_eur_m": "Depreciation (€m)",
    "profit_eur_m": "Profit (€m)",
}


def period_label(period):
    return datetime.strptime(period, "%Y%m").strftime("%B %Y")


def model_available():
    if os.getenv("OPENAI_API_KEY"):
        return True
    try:
        key = st.secrets.get("OPENAI_API_KEY")
    except FileNotFoundError:
        return False
    if key:
        os.environ["OPENAI_API_KEY"] = key
    return bool(key)


st.title("European bank comparisons")
st.caption("EBA Transparency Exercise 2025 · Consolidated banking groups · September 2024 to June 2025")
try:
    with st.spinner("Loading the EBA reporting roster…"):
        roster = {r["lei"]: r for r in data.live_data() if r["period"] == data.PERIODS[-1]}
except (OSError, ValueError, RuntimeError) as exc:
    st.error(f"The EBA data could not be loaded. {exc}")
    if st.button("Retry download"):
        st.rerun()
    st.stop()

has_model = model_available()
compare_tab, ask_tab = st.tabs(["Compare banks", "Ask the agent"])
with compare_tab:
    with st.form("comparison"):
        banks = st.multiselect("Banks", sorted(roster, key=lambda lei: roster[lei]["bank"]),
                               default=[lei for lei, r in roster.items() if r["bank"] in
                                        {"BNP Paribas", "Banco Santander, S.A."}],
                               format_func=lambda lei: f"{roster[lei]['bank']} · {roster[lei]['country']}")
        left, right = st.columns(2)
        country = left.selectbox("Additional peers", [""] + sorted({r["country"] for r in roster.values()}),
                                 format_func=lambda c: f"Reporting country · {c}" if c else "Selected banks only")
        period = right.selectbox("Reporting period", list(reversed(data.PERIODS)), format_func=period_label)
        metrics = st.multiselect("Financial metrics", list(LABELS), ["cet1_pct", "cost_to_income_pct"],
                                 format_func=LABELS.get)
        research = st.checkbox("Look up reported cost of risk and management commentary", disabled=not has_model,
                               help="Uses OpenAI web search for each selected bank and each additional country peer.")
        if not has_model:
            st.caption("Configure OPENAI_API_KEY in the app secrets to enable disclosure research and the agent.")
        run = st.form_submit_button("Compare banks", type="primary")
    if run:
        st.session_state.pop("comparison_result", None)
        st.session_state.pop("disclosures", None)
        if not banks or not (metrics or research):
            st.warning("Choose at least one bank and one metric or disclosure lookup.")
        else:
            try:
                with st.spinner("Calculating bank and peer figures…"):
                    selected_metrics = metrics + (["cost_of_risk_pct"] if research else [])
                    evidence = data.comparison_data(banks, country, selected_metrics, period)
                    st.session_state.comparison_result = evidence
                if research:
                    with st.spinner("Searching bank disclosures…"):
                        st.session_state.disclosures = data.disclosure_commentary("Explain the selected metrics.", evidence)
            except (OSError, ValueError, RuntimeError) as exc:
                st.error(f"The comparison could not finish. {exc}")
    if "comparison_result" in st.session_state:
        report = st.session_state.comparison_result
        st.subheader(f"Results for {period_label(report['period'])}")
        columns = ["bank", "country", "group", "ytd_quarters"] + [m for m in report["requested_metrics"] if m in LABELS]
        frame = pd.DataFrame(report["rows"])[columns].rename(columns={
            "bank":"Bank", "country":"Country", "group":"Group", "ytd_quarters":"Fiscal YTD quarters", **LABELS})
        st.dataframe(frame, hide_index=True, width="stretch")
        st.download_button("Download comparison CSV", frame.to_csv(index=False).encode("utf-8-sig"),
                           f"banks-{report['period']}.csv", "text/csv")
        if report["peer_country"] and report["peer_statistics"]:
            st.subheader(f"Other {report['peer_country']} banks")
            st.table([{"Metric": LABELS[m], "Median": s["median"],
                       "Reporting banks": f"{s['reporting']} / {s['eligible']}"}
                      for m, s in report["peer_statistics"].items()])
        st.caption(" · ".join(f"[EBA {url.rsplit('/',1)[1]}]({url})" for url in report["sources"]))
        if "disclosures" in st.session_state:
            st.subheader("Bank disclosures")
            st.markdown(st.session_state.disclosures)

with ask_tab:
    with st.form("question"):
        question = st.text_area("Ask a financial question", placeholder="How does Santander compare with its Spanish peers on CET1, NPL ratio and cost of risk, and why?")
        submitted = st.form_submit_button("Ask the agent", disabled=not has_model)
    if not has_model:
        st.info("The app owner can enable the agent by adding OPENAI_API_KEY to the app secrets.")
    if submitted:
        st.session_state.pop("answer", None)
        if question.strip():
            try:
                with st.spinner("Checking available bank data and sources…"):
                    st.session_state.answer = data.ask(question.strip())
            except (OSError, RuntimeError, ValueError) as exc:
                st.error(f"The agent could not complete this question. {exc}")
        else:
            st.warning("Enter a question first.")
    if "answer" in st.session_state:
        st.markdown(st.session_state.answer)
