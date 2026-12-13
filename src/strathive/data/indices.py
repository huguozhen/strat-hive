"""Index identities and security attributes derived from exchange code rules.

Indices are reference series, never tradable: they stay out of the security catalog the ledger resolves
against, so no trade, holding or instruction can name one."""
import re

# Realtime coverage: the main A-share benchmarks.
MAJOR = {
    "SH.000001": "上证指数",
    "SZ.399001": "深证成指",
    "SZ.399006": "创业板指",
    "SH.000688": "科创50",
    "SH.000016": "上证50",
    "SH.000300": "沪深300",
    "SH.000905": "中证500",
    "SH.000852": "中证1000",
}


def is_index(symbol):
    """Exchange-disseminated (SH.000xxx, SZ.399xxx) or publisher-only (CSI.xxxxxx, CNI.xxxxxx) index codes."""
    return bool(re.fullmatch(r"SH\.000\d{3}|SZ\.399\d{3}|CSI\.[0-9A-Z]{6}|CNI\.\d{6}", symbol or ""))


def index_symbol(code):
    """A fund directory's tracking-index code as our symbol; None for publishers without a source."""
    candidates = re.split(r"[/、,，]", re.sub(r"[（(][^）)]*[）)]", "", str(code or "")))
    if len(candidates) > 1:
        return next(filter(None, map(index_symbol, candidates)), None)
    code = candidates[0].strip().upper()
    match = re.fullmatch(r"(?:(?:SH|SZ|CSI|CNI)\.)?([0-9A-Z]{6})(?:\.(?:SH|SZ|CSI|CNI))?", code)
    if not match:
        return None
    digits = match.group(1)
    if re.fullmatch(r"000\d{3}", digits):
        return f"SH.{digits}"
    if re.fullmatch(r"399\d{3}", digits):
        return f"SZ.{digits}"
    if re.fullmatch(r"9[78]\d{4}", digits):
        return f"CNI.{digits}"
    if re.fullmatch(r"9[0-6]\d{4}|H[0-9A-Z]{5}", digits):
        return f"CSI.{digits}"
    return None


def board(symbol, kind):
    """Listing board from the code prefix; funds and indices have none."""
    if kind != "stock":
        return None
    market, code = symbol.split(".")
    if market == "SH":
        return "star" if code.startswith(("688", "689")) else "main"
    return "chinext" if code.startswith(("300", "301")) else "main"


def risk_warning(name, kind):
    """ST and *ST are part of the exchange-published short name of a stock under risk warning."""
    if kind != "stock" or not name:
        return None
    text = name.replace(" ", "").upper()
    if text.startswith("*ST") or text.startswith("S*ST"):
        return "*ST"
    if text.startswith("ST") or text.startswith("SST"):
        return "ST"
    return None


def price_limit(symbol, kind, name):
    """Daily limit ratio by board and risk warning; None where there is no fixed ratio."""
    if kind == "index":
        return None
    if kind == "etf":
        return "0.10"
    warned = risk_warning(name, kind)
    if board(symbol, kind) in ("star", "chinext"):
        return "0.20"
    return "0.05" if warned else "0.10"


def describe(row):
    """Catalog row with board, risk warning and nominal limit ratio for agents."""
    kind = row.get("kind")
    return {**row, "board": board(row["symbol"], kind), "risk_warning": risk_warning(row.get("name"), kind),
            "limit_ratio": price_limit(row["symbol"], kind, row.get("name"))}
