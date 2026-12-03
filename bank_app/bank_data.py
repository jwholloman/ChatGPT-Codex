"""EU bank benchmarking CLI. Run python benchmark.py --help."""
import calendar
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse
import csv
import io
import json
import math
import os
import statistics
import sys
import re
import unicodedata
import zipfile
import xml.etree.ElementTree as ET
from functools import lru_cache
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

DEFAULT_COMPARISON_METRICS = ("cet1_pct", "npl_pct", "cost_of_risk_pct")

BASE = "https://www.eba.europa.eu/assets/TE2025/Full_database/883401/"
SOURCE = BASE + "tr_oth.csv"
PERIODS = ["202409", "202412", "202503", "202506"]
EU = set("AT BE BG HR CY CZ DE DK EE ES FI FR GR HU IE IT LT LU LV MT NL PL PT RO SE SI SK".split())
# EBA's TR2025 data dictionary. Ratios in the source are fractions.
ITEMS = {
    "cet1_pct": "2520140", "cet1_fully_loaded_pct": "2520146",
    "total_capital_pct": "2520142", "leverage_pct": "2520905",
    "assets_eur_m": "2521010", "operating_income_eur_m": "2520316",
    "admin_expenses_eur_m": "2520317", "depreciation_eur_m": "2520318",
    "profit_eur_m": "2520335",
}
EFF = "cost_to_income_pct"
METRICS = [*ITEMS, EFF]
FLOWS = {"operating_income_eur_m", "admin_expenses_eur_m", "depreciation_eur_m", "profit_eur_m"}
FORMULA = "100 * (administrative expenses + depreciation) / net operating income"
def online_file(name):
    request = Request(BASE + name, headers={"User-Agent": "Mozilla/5.0 (EBA bank benchmarking)"})
    return urlopen(request, timeout=120)


def load_roster():
    """Read the three roster columns in the release's first worksheet."""
    with online_file("TR_Metadata.xlsx") as response:
        workbook = io.BytesIO(response.read())
    roster = {}
    with zipfile.ZipFile(workbook) as archive:
        strings = ["".join(node.itertext()) for node in
                   ET.fromstring(archive.read("xl/sharedStrings.xml")).findall("{*}si")]
        sheet = ET.fromstring(archive.read("xl/worksheets/sheet1.xml"))
        for row in sheet.findall(".//{*}sheetData/{*}row"):
            cells = {}
            for cell in row.findall("{*}c"):
                column = cell.attrib["r"].rstrip("0123456789")
                if column in {"A", "C", "D"} and cell.get("t") == "s":
                    cells[column] = strings[int(cell.findtext("{*}v"))]
            country, lei, bank = (cells.get(c) for c in ("A", "C", "D"))
            if row.get("r") == "2" and (country, lei, bank) != ("Country", "LEI_Code", "Name"):
                raise ValueError("Unexpected EBA roster headers")
            if country in EU | {"NO", "LI", "IS"} and lei and bank:
                if lei in roster:
                    raise ValueError(f"Duplicate institution {lei}")
                roster[lei] = (country, bank)
    return roster


@lru_cache(maxsize=1)
def live_data():
    """Download once per process; all comparisons in this run share one release."""
    roster = load_roster()
    if len(roster) != 119:
        raise ValueError(f"Expected 119 institutions in pinned release, found {len(roster)}")
    rows = {(p, lei): dict(period=p, country=c, lei=lei, bank=b)
            for p in PERIODS for lei, (c, b) in roster.items()}
    codes = {v: k for k, v in ITEMS.items()}
    observed = set()
    with online_file("tr_oth.csv") as source, io.TextIOWrapper(source, encoding="utf-8-sig", newline="") as stream:
        for raw in csv.DictReader(stream):
            lei, period, metric = raw["LEI_Code"], raw["Period"], codes.get(raw["Item"])
            if lei not in roster or metric is None:
                continue
            if any(raw[d] != "0" for d in ("ASSETS_FV","ASSETS_Stages","Exposure","Financial_instruments")):
                continue
            row = rows[period, lei]
            if raw["NSA"] != row["country"] or metric in row:
                raise ValueError(f"Conflicting source row {lei}/{period}/{metric}")
            observed.add(metric)
            if metric in FLOWS:
                quarters = raw["n_quarters"]
                if row.setdefault("quarters", quarters) != quarters:
                    raise ValueError("Inconsistent income reporting window")
            value = float(raw["Amount"]) if raw["Amount"].strip() else None
            if value is not None and not math.isfinite(value):
                raise ValueError("Non-finite source amount")
            row[metric] = value * 100 if value is not None and metric.endswith("_pct") else value
    if observed != set(ITEMS):
        raise ValueError("Missing source items")
    for row in rows.values():
        admin, dep, income = (row.get(k) for k in ("admin_expenses_eur_m","depreciation_eur_m","operating_income_eur_m"))
        if admin is not None and dep is not None and income is not None and income > 0:
            row[EFF] = 100 * (admin + dep) / income
    return tuple(rows.values())


def benchmark(metric, period="202506", scope="EU", country="", bank="", limit=10, order="default", quarters=0):
    """Rank one metric and show peer statistics before narrowing to matching banks."""
    if metric not in METRICS or period not in PERIODS or scope not in ("EU","EEA"):
        raise ValueError("Unknown metric, period or scope")
    if order not in ("default","asc","desc") or not 1 <= limit <= 119 or quarters not in range(5):
        raise ValueError("Invalid order, limit or quarters")
    peers = [r for r in live_data() if r["period"] == period and
             (scope == "EEA" or r["country"] in EU) and
             (not country or r["country"] == country.upper()) and
             (not quarters or r.get("quarters") == str(quarters))]
    valid = [r[metric] for r in peers if r.get(metric) is not None]
    ascending = order == "asc" or (order == "default" and metric == EFF)
    values = sorted(valid, reverse=not ascending)
    ranks = {v: i for i,v in reversed(list(enumerate(values, 1)))}
    result = []
    for r in peers:
        if bank.casefold() not in r["bank"].casefold() and bank.upper() != r["lei"] and bank:
            continue
        v = r.get(metric)
        result.append(dict(bank=r["bank"], lei=r["lei"], country=r["country"], value=v,
                           rank=ranks.get(v), ytd_quarters=r.get("quarters")))
    result.sort(key=lambda r: (r["rank"] or 1000, r["bank"]))
    return dict(metric=metric, unit="%" if metric.endswith("_pct") else "EUR million",
                period=period, scope=scope, country=country or "all", quarters_filter=quarters or "all",
                order="ascending" if ascending else "descending", eligible=len(peers), reporting=len(valid),
                peer_median=statistics.median(valid) if valid else None, matches=len(result),
                rows=result[:limit], source=SOURCE, source_item=ITEMS.get(metric) or
                f"{FORMULA} [2520317, 2520318, 2520316]")


@lru_cache(maxsize=1)
def loan_balances():
    """TR2025 NPE template, total loans and non-performing loans in EUR million."""
    balances = {}
    print("Reading the EBA credit-risk release (123 MB) for NPL ratios...", file=sys.stderr, flush=True)
    with online_file("tr_cre.csv") as source, io.TextIOWrapper(source, encoding="utf-8-sig", newline="") as stream:
        for r in csv.DictReader(stream):
            status = r["Perf_Status"]
            if r["Item"] != "2520603" or status not in {"0", "2"}:
                continue
            if any(r[k] != "0" for k in ("Portfolio","Country","Country_rank","Exposure","Status","NACE_codes")):
                continue
            key = (r["LEI_Code"], r["Period"], status)
            if key in balances:
                raise ValueError(f"Duplicate loan balance for {key}")
            balances[key] = float(r["Amount"]) if r["Amount"].strip() else None
    return balances


def normalized_name(name):
    letters = unicodedata.normalize("NFKD", name.casefold())
    return " ".join(re.findall(r"[a-z0-9]+", "".join(c for c in letters if not unicodedata.combining(c))))


def resolve_bank(name, roster, country):
    term = normalized_name(name)
    if not term:
        raise ValueError("Enter a bank name or LEI.")
    exact = [r for r in roster if term in (normalized_name(r["bank"]), r["lei"].lower())]
    matches = exact or [r for r in roster if term in normalized_name(r["bank"]) or
                         term == "".join(w[0] for w in normalized_name(r["bank"]).split() if len(w) > 1)]
    if len(matches) > 1 and country:
        matches = [r for r in matches if r["country"] == country] or matches
    if len(matches) != 1:
        choices = ", ".join(f"{r['bank']} ({r['country']}, {r['lei']})" for r in matches)
        raise ValueError(f"Cannot uniquely match {name!r}. " + (f"Choose a full name or LEI: {choices}" if choices else "Enter one bank per line in BANK_NAMES, or separate quoted list entries with commas. You can also use a legal name or LEI."))
    return matches[0]


def disclosure_for_bank(bank, period, include_cost, question):
    """Fetch one dated disclosure. Keep unverified or unavailable entries visible."""
    year, month = int(period[:4]), int(period[4:])
    date = f"{calendar.month_name[month]} {year}"
    quarter = month // 3
    window = {1:"Q1", 2:"H1", 3:"9M", 4:"FY"}[quarter]
    subject = "reported group cost of risk (value, units, measurement window) and management's explanation" if include_cost else "management's explanation of the requested financial metrics"
    prompt = (f"Find {bank['bank']} ({bank['country']}) {date} / {window} {year} {subject}. "
              f"Only cite the issuer's official results for the period ending {date} or its regulatory filing. "
              f"Begin with the reporting period {date}. Give at most three sentences, citing sources inline. "
              "Give management's stated drivers for the requested ratios where documented. "
              "Report only this bank. Exclude peer comparisons, forecasts and other reporting periods. "
              "If you cannot verify it, say unavailable.")
    web_tool = {"type":"web_search"}
    # Spanish consolidated issuers file with CNMV. Restrict results to filings and issuer sites.
    if bank["country"] == "ES":
        web_tool["filters"] = {"allowed_domains":["cnmv.es", "santander.com", "bbva.com", "bankinter.com",
            "caixabank.com","grupbancsabadell.com","abanca.com","unicajabanco.com","kutxabank.com",
            "ibercaja.com","bcc.es","grupocooperativocajamar.es"]}
    prompt += " Requested metrics: " + question
    payload = dict(model=os.getenv("OPENAI_MODEL", "gpt-4.1-mini"), store=False,
                   tools=[{"type":"web_search"}], tool_choice="required", input=prompt)
    req = Request("https://api.openai.com/v1/responses", data=json.dumps(payload).encode(),
                  headers={"Content-Type":"application/json","Authorization":"Bearer " +
                           (os.environ["OPENAI_API_KEY"])})
    with urlopen(req, timeout=120) as response:
        output = json.load(response)["output"]
    parts = [p for item in output if item["type"] == "message" for p in item["content"] if p["type"] == "output_text"]
    links = list(dict.fromkeys(a["url"] for p in parts for a in p.get("annotations", []) if a["type"] == "url_citation"))
    narrative = " ".join(p["text"] for p in parts)
    allowed = web_tool.get("filters", {}).get("allowed_domains", [])
    hosts = [urlparse(link).hostname or "" for link in links]
    if not links or (allowed and any(not any(h == d or h.endswith("." + d) for d in allowed) for h in hosts)):
        return "Unavailable (no qualifying issuer or regulatory citation)."
    prose = re.sub(r"https?://[^\s)]+", "", narrative)
    date_patterns = [rf"{calendar.month_name[month]}\s+(?:\d{{1,2}},?\s+)?{year}",
                     rf"(?:Q{quarter}|{window})\s*[-/]?\s*{year}", rf"{year}[-/]{month:02}"]
    written_window = {1:"first quarter", 2:"first half|first six months|second quarter",
                      3:"first nine months|third quarter", 4:"full year|fourth quarter"}[quarter]
    date_patterns.append(rf"(?:{written_window})(?: of)?\s+{year}")
    if (not any(re.search(pat, prose, re.I) for pat in date_patterns)
            or any(int(y) > year for y in re.findall(r"\b20\d{2}\b", prose))):
        return "Unavailable (reporting period could not be matched)."
    return narrative + "\n" + "\n".join(links)


def disclosure_commentary(question, evidence):
    def lookup(bank):
        try:
            answer = disclosure_for_bank(bank, evidence["period"], "cost_of_risk_pct" in evidence["requested_metrics"],
                                         ", ".join(evidence["requested_metrics"]))
        except (URLError, TimeoutError, ValueError, OSError) as exc:
            answer = f"Disclosure unavailable ({exc})."
        return bank["bank"] + " â€” " + answer
    with ThreadPoolExecutor(max_workers=3) as pool:
        return "\n\n".join(pool.map(lookup,evidence["rows"]))


def comparison_data(banks, peer_country="", metrics=DEFAULT_COMPARISON_METRICS, period="202506"):
    """Return a printable comparison. The country median excludes all explicitly named banks."""
    if isinstance(banks, str):
        banks = [line.strip() for line in banks.splitlines() if line.strip()]
    if not banks or period not in PERIODS or not metrics or set(metrics) - set(METRICS + ["npl_pct","cost_of_risk_pct"]):
        raise ValueError("Supply bank names, a supported period, and valid comparison metrics.")
    country = peer_country.strip().upper()
    roster = [r for r in live_data() if r["period"] == period]
    if country and country not in {r["country"] for r in roster}:
        raise ValueError(f"Unknown peer country {country}. Use an EBA country code, e.g. ES.")
    selected = {}
    for name in banks:
        r = resolve_bank(name, roster, country)
        selected[r["lei"]] = r
    peers = [r for r in roster if r["country"] == country and r["lei"] not in selected]
    numbers = [m for m in metrics if m != "cost_of_risk_pct"]
    balances = loan_balances() if "npl_pct" in numbers else {}
    records = []
    for r in [*selected.values(), *peers]:
        record = {k:r[k] for k in ("bank","lei","country")}
        record["group"] = "selected" if r["lei"] in selected else "peer"
        record["ytd_quarters"] = r.get("quarters")
        for metric in numbers:
            if metric == "npl_pct":
                total = balances.get((r["lei"], period, "0"))
                bad = balances.get((r["lei"], period, "2"))
                record[metric] = 100 * bad / total if total and total > 0 and bad is not None else None
            else:
                record[metric] = r.get(metric)
        records.append(record)
    summary = {}
    for metric in numbers:
        observed = [r[metric] for r in records if r["group"] == "peer" and r[metric] is not None]
        summary[metric] = dict(median=statistics.median(observed) if observed else None,
                               reporting=len(observed), eligible=len(peers))
    sources = [SOURCE]
    if "npl_pct" in numbers:
        sources.append(BASE + "tr_cre.csv")
    return dict(period=period, requested_metrics=list(metrics), peer_country=country, rows=records,
                peer_statistics=summary, sources=sources)


def compare_banks(banks, peer_country="", metrics=DEFAULT_COMPARISON_METRICS, period="202506",
                  question="Compare these banks and explain the differences.", explain=True):
    evidence = comparison_data(banks, peer_country, metrics, period)
    fields = [m for m in metrics if m != "cost_of_risk_pct"]
    headers = ["Bank", "Country", "Group", *[m.replace("_", " ") for m in fields]]
    lines = [f"**Reporting period {period[:4]}-{period[4:]}**", "",
             " | ".join(headers), " | ".join(["---"] * len(headers))]
    for row in evidence["rows"]:
        values = ["Unavailable" if row[m] is None else f"{row[m]:,.2f}" for m in fields]
        lines.append(" | ".join([row["bank"], row["country"], row["group"], *values]))
    if peer_country:
        medians = []
        for stats in evidence["peer_statistics"].values():
            value = "Unavailable" if stats["median"] is None else f"{stats['median']:,.2f}"
            medians.append(f"{value} ({stats['reporting']}/{stats['eligible']})")
        lines.append(" | ".join(["Other banks' median", peer_country, "peers", *medians]))
    lines.extend(["", " · ".join(f"[EBA {u.rsplit('/',1)[1]}]({u})" for u in evidence["sources"])])
    result = "\n".join(lines)
    if explain or "cost_of_risk_pct" in metrics:
        result += "\n\n" + disclosure_commentary(question, evidence)
    return result


def ask(question):
    key = os.environ["OPENAI_API_KEY"]
    model = os.getenv("OPENAI_MODEL", "gpt-4.1-mini")
    properties = {
        "metric": {"type":"string","enum":METRICS}, "period":{"type":"string","enum":PERIODS},
        "scope":{"type":"string","enum":["EU","EEA"]}, "country":{"type":"string"},
        "bank":{"type":"string","description":"Substring of published name or exact LEI"},
        "order":{"type":"string","enum":["default","asc","desc"]},
        "limit":{"type":"integer","minimum":1,"maximum":119},
        "quarters":{"type":"integer","description":"Filter YTD reporting length, 1 to 4. Zero selects all."},
    }
    tool = dict(type="function", function=dict(name="benchmark", description=benchmark.__doc__,
                parameters=dict(type="object",properties=properties,required=["metric"],additionalProperties=False)))
    compare_tool = dict(type="function",function=dict(name="compare_banks",description="Compare named banks and optional country peers with sourced explanations.",parameters=dict(type="object",properties={
        "banks":{"type":"array","items":{"type":"string"}},
        "peer_country":{"type":"string","description":"Two-letter peer country, e.g. ES for Spanish peers. Empty for named banks only."},
        "metrics":{"type":"array","items":{"type":"string","enum":METRICS+["npl_pct","cost_of_risk_pct"]}},
        "period":properties["period"]},required=["banks","metrics"],additionalProperties=False)))
    messages = [dict(role="system",content=f"For named-bank comparisons call compare_banks with all named banks and requested metrics. Available reference periods in chronological order: {PERIODS}. For latest, always use {PERIODS[-1]}. Use only tool results for bank facts. Cite the source URL, period, units, scope and reporting count. Missing values are unavailable. Default EU, latest period. P&L amounts are cumulative over the indicated fiscal quarters. Flag differing windows. If the evidence cannot answer, say so."),
                dict(role="user",content=question)]
    for turn in range(6):
        payload = dict(model=model,messages=messages,tools=[tool,compare_tool],tool_choice="required" if turn==0 else "auto",
                       store=False)
        request = Request("https://api.openai.com/v1/chat/completions", data=json.dumps(payload).encode(),
                          headers={"Authorization":"Bearer "+key,"Content-Type":"application/json"})
        try:
            with urlopen(request, timeout=90) as response:
                message = json.load(response)["choices"][0]["message"]
        except HTTPError as exc:
            body = json.loads(exc.read()).get("error", {})
            raise RuntimeError(f"OpenAI HTTP {exc.code} ({body.get('code') or body.get('type')})") from None
        calls = message.get("tool_calls", [])
        if not calls:
            if turn and message.get("content"):
                return message["content"]
            raise ValueError("Model returned no answer or tool request")
        messages.append({k:message[k] for k in ("role","content","tool_calls") if k in message})
        for call in calls:
            if call["function"]["name"] == "compare_banks":
                return compare_banks(question=question, **json.loads(call["function"]["arguments"]))
            try:
                if call["function"]["name"] != "benchmark":
                    raise ValueError("Unknown tool")
                args = json.loads(call["function"]["arguments"])
                evidence = benchmark(**args)
            except (TypeError, ValueError) as exc:
                evidence = {"error":str(exc)}
            messages.append(dict(role="tool", tool_call_id=call["id"], content=json.dumps(evidence)))
    raise RuntimeError("Model exceeded six tool rounds")


