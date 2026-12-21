# ─────────────────────────────────────────────
# dashboard.py — Single file, no external imports
# Run with: streamlit run dashboard.py
# ─────────────────────────────────────────────

import os
import base64
import hashlib
import pyotp
import requests
import pandas as pd
import plotly.graph_objects as go
import streamlit as st
import time
from datetime import date
from urllib.parse import parse_qs, urlparse
from plotly.subplots import make_subplots
import numpy as np
from scipy.stats import norm
from scipy.optimize import brentq
from fyers_apiv3 import fyersModel


# ─────────────────────────────────────────────
# CONFIG — edit these or set as env variables
# ─────────────────────────────────────────────

CLIENT_ID       = os.environ.get("FYERS_CLIENT_ID",  "YOUR_APP_ID-100")
SECRET_KEY      = os.environ.get("FYERS_SECRET_KEY", "YOUR_SECRET_KEY")
TOKEN_FILE      = "access_token.txt"
REFRESH_SECONDS = 10

# ─────────────────────────────────────────────
# AUTO TOKEN (TOTP)
# ─────────────────────────────────────────────

def get_secret(key):
    try:
        if key in st.secrets:
            return str(st.secrets[key])
    except Exception:
        pass
    return os.environ.get(key, "")

def b64(value):
    return base64.b64encode(str(value).encode()).decode()

def generate_token(client_id, secret_key, username, pin, totp_key):
    """All credentials passed explicitly — never reads st.secrets inside cached context."""
    redirect_uri = "http://127.0.0.1:8080/"

    try:
        s = requests.Session()
        r1 = s.post("https://api-t2.fyers.in/vagator/v2/send_login_otp_v2",
                    json={"fy_id": b64(username), "app_id": "2"}, timeout=10)
        if r1.status_code == 429:
            return None, "Rate limited by Fyers (429). Wait ~60s then click Refresh Token."
        try:
            r1d = r1.json()
        except Exception:
            return None, f"Step 1 bad response (status {r1.status_code}): {r1.text[:200]}"
        if r1d.get("s") != "ok":
            return None, f"Step 1 failed: {r1d}"

        totp_code = pyotp.TOTP(totp_key).now()
        r2 = s.post("https://api-t2.fyers.in/vagator/v2/verify_otp",
                    json={"request_key": r1d["request_key"], "otp": totp_code}, timeout=10)
        r2d = r2.json()
        if r2d.get("s") != "ok":
            return None, f"Step 2 failed: {r2d}"

        r3 = s.post("https://api-t2.fyers.in/vagator/v2/verify_pin_v2",
                    json={"request_key": r2d["request_key"], "identity_type": "pin", "identifier": b64(pin)}, timeout=10)
        r3d = r3.json()
        if r3d.get("s") != "ok":
            return None, f"Step 3 failed: {r3d}"

        app_id = client_id.split("-")[0]
        r4 = s.post("https://api-t1.fyers.in/api/v3/token", json={
            "fyers_id": username, "app_id": app_id, "redirect_uri": redirect_uri,
            "appType": "100", "code_challenge": "", "state": "sample",
            "scope": "", "nonce": "", "response_type": "code", "create_cookie": True
        }, headers={"Authorization": f"Bearer {r3d['data']['access_token']}"}, timeout=10)
        r4d = r4.json()
        if r4d.get("s") != "ok":
            return None, f"Step 4 failed: {r4d}"

        data = r4d.get("data", {})
        auth_code = (
            data.get("auth")
            or parse_qs(urlparse(r4d.get("Url", "")).query).get("auth_code", [None])[0]
            or parse_qs(urlparse(data.get("url", "")).query).get("auth_code", [None])[0]
        )
        if not auth_code:
            return None, f"Step 4: no auth_code in response: {r4d}"

        # New Fyers API: exchange auth_code via validate-authcode using SHA-256 app hash
        app_id_hash = hashlib.sha256(f"{app_id}:{secret_key}".encode()).hexdigest()
        r5 = s.post("https://api-t1.fyers.in/api/v3/validate-authcode", json={
            "grant_type": "authorization_code",
            "appIdHash": app_id_hash,
            "code": auth_code,
        }, timeout=10)
        r5d = r5.json()
        token = r5d.get("access_token")
        if not token:
            # Fallback: try legacy SDK exchange
            session = fyersModel.SessionModel(
                client_id=client_id, secret_key=secret_key,
                redirect_uri=redirect_uri, response_type="code", grant_type="authorization_code"
            )
            session.set_token(auth_code)
            r5d = session.generate_token()
            token = r5d.get("access_token")
        if not token:
            return None, f"Step 5 failed: {r5d}"
        return token, None
    except Exception as e:
        return None, f"Exception: {str(e)}"

# ─────────────────────────────────────────────
# FYERS CLIENT
# ─────────────────────────────────────────────

def load_fyers_from_file():
    if not os.path.exists(TOKEN_FILE):
        raise FileNotFoundError("Token file not found")
    with open(TOKEN_FILE) as f:
        token = f.read().strip()
    return fyersModel.FyersModel(client_id=get_secret("FYERS_CLIENT_ID") or CLIENT_ID, token=token, log_path="")

@st.cache_resource
def _cached_generate_token(client_id, secret_key, username, pin, totp_key):
    """Cached token generator. Args are passed explicitly so st.secrets is read
    in normal Streamlit context (not inside cache thread where it silently fails).
    Returns (token_or_None, error_or_None) — caches failures too to stop retry storm."""
    # Try persisted token file first (avoids login on warm restarts)
    try:
        with open(TOKEN_FILE) as f:
            token = f.read().strip()
        if token:
            return token, None
    except FileNotFoundError:
        pass
    # Auto-generate via TOTP
    token, error = generate_token(client_id, secret_key, username, pin, totp_key)
    if token:
        try:
            with open(TOKEN_FILE, "w") as f:
                f.write(token)
        except Exception:
            pass
        return token, None
    return None, error  # cached failure — stops retry storm

def get_shared_token():
    """Reads secrets in Streamlit context, then calls the cached generator."""
    client_id  = get_secret("FYERS_CLIENT_ID")
    secret_key = get_secret("FYERS_SECRET_KEY")
    username   = get_secret("FYERS_USERNAME")
    pin        = get_secret("FYERS_PIN")
    totp_key   = get_secret("FYERS_TOTP_KEY")

    missing = [k for k, v in {
        "FYERS_CLIENT_ID": client_id, "FYERS_SECRET_KEY": secret_key,
        "FYERS_USERNAME": username, "FYERS_PIN": pin, "FYERS_TOTP_KEY": totp_key,
    }.items() if not v]
    if missing:
        return None, f"Missing credentials: {', '.join(missing)}"

    return _cached_generate_token(client_id, secret_key, username, pin, totp_key)

def get_fyers_client():
    token, error = get_shared_token()
    if not token:
        st.error(f"❌ Login failed: {error}")
        return None
    cid = get_secret("FYERS_CLIENT_ID") or CLIENT_ID
    return fyersModel.FyersModel(client_id=cid, token=token, log_path="")

# ─────────────────────────────────────────────
# EXPIRY FETCHER — cached per token
# ─────────────────────────────────────────────

_UNDERLYING_SYM = {
    "SENSEX":    "BSE:SENSEX-INDEX",
    "BANKEX":    "BSE:BANKEX-INDEX",
    "NIFTY":     "NSE:NIFTY50-INDEX",
    "BANKNIFTY": "NSE:NIFTYBANK-INDEX",
    "FINNIFTY":  "NSE:FINNIFTY-INDEX",
    "MIDCPNIFTY":"NSE:MIDCPNIFTY-INDEX",
    # MCX commodities — option chain symbol format (big contracts)
    "CRUDEOIL":  "MCX:CRUDEOIL-INDEX",
    "GOLD":      "MCX:GOLD-INDEX",
    "SILVER":    "MCX:SILVER-INDEX",
    "NATURALGAS":"MCX:NATURALGAS-INDEX",
    # MCX mini contracts — same -INDEX symbology format
    "CRUDEOILM":  "MCX:CRUDEOILM-INDEX",
    "GOLDM":      "MCX:GOLDM-INDEX",
    "SILVERM":    "MCX:SILVERM-INDEX",
    "NATURALGASM":"MCX:NATURALGASM-INDEX",
}

_MONTHS = ["JAN","FEB","MAR","APR","MAY","JUN","JUL","AUG","SEP","OCT","NOV","DEC"]

EXPIRY_CACHE_FILE = "expiry_cache.json"

def _load_expiry_cache():
    """Load today's expiry cache from file. Returns {} if missing or stale."""
    try:
        import json
        with open(EXPIRY_CACHE_FILE) as f:
            data = json.load(f)
        if data.get("date") == date.today().isoformat() and data.get("version") == 2:
            return data.get("expiries", {})
    except Exception:
        pass
    return {}

def _save_expiry_cache(expiries: dict):
    """Persist expiries to file with today's date stamp."""
    import json
    try:
        with open(EXPIRY_CACHE_FILE, "w") as f:
            json.dump({"date": date.today().isoformat(), "version": 2, "expiries": expiries}, f)
    except Exception:
        pass

@st.cache_resource
def _fetch_expiries_from_fyers(client_id, token, fyers_sym):
    """Hits Fyers option chain API. Returns (dict, error_str).

    Honors API's `expiry_flag` field ('M' = monthly, 'W' = weekly) when present;
    falls back to last-day-of-month inference if the flag is missing.
    """
    from collections import defaultdict
    try:
        fyers = fyersModel.FyersModel(client_id=client_id, token=token, log_path="")
        resp = fyers.optionchain(data={"symbol": fyers_sym, "strikecount": 1, "timestamp": ""})
        if not (resp and resp.get("s") == "ok"):
            return {}, f"optionchain API returned: {resp}"
        raw = resp.get("data", {}).get("expiryData", [])

        parsed = []
        for entry in raw:
            if not isinstance(entry, dict): continue
            d = entry.get("date", "")
            flag = (entry.get("expiry_flag") or "").upper()
            try:
                dd, mm, yyyy = d.split("-")
                dd, mm, yyyy = int(dd), int(mm), int(yyyy)
            except Exception:
                continue
            yy  = yyyy % 100
            mon = _MONTHS[mm - 1]
            parsed.append((yy, mm, dd, mon, flag))

        by_month = defaultdict(list)
        for yy, mm, dd, mon, _flag in parsed:
            by_month[(yy, mm)].append(dd)
        last_of_month = {k: max(v) for k, v in by_month.items()}

        result = {}
        for yy, mm, dd, mon, flag in parsed:
            if flag == "M":
                is_monthly = True
            elif flag == "W":
                is_monthly = False
            else:
                is_monthly = (dd == last_of_month[(yy, mm)])
            if is_monthly:
                code  = f"M{yy:02d}{mm:02d}{dd:02d}"
                label = f"{dd:02d} {mon} {yy:02d} (M)"
            else:
                code  = f"W{yy:02d}{mm:02d}{dd:02d}"
                label = f"{dd:02d} {mon} {yy:02d} (W)"
            result[label] = code
        return result, None
    except Exception as e:
        return {}, str(e)

@st.cache_resource(ttl=24*3600)
def _fetch_mcx_expiries_from_symmaster(commodity):
    """Fallback for MCX: enumerate monthly option expiries from the public symbol master JSON.

    Per Fyers docs (https://public.fyers.in/sym_details/MCX_COM_sym_master.json),
    each key is a tradable symbol like `MCX:CRUDEOIL25DEC5500CE`. We parse out the
    {YY}{MMM} substring between the commodity name and the strike/CE/PE suffix.
    MCX commodity options are monthly only.
    """
    import re, urllib.request, json as _json
    url = "https://public.fyers.in/sym_details/MCX_COM_sym_master.json"
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            data = _json.loads(r.read().decode("utf-8"))
    except Exception as e:
        return {}, f"symbol-master fetch failed: {e}"

    pat = re.compile(rf"^MCX:{re.escape(commodity.upper())}(\d{{2}})({'|'.join(_MONTHS)})\d+(?:CE|PE)$")
    found = set()
    for key in data.keys():
        m = pat.match(str(key).upper())
        if m:
            found.add((int(m.group(1)), m.group(2)))

    if not found:
        return {}, f"no MCX:{commodity} option symbols found in MCX_COM_sym_master.json"

    sortable = sorted(found, key=lambda t: (t[0], _MONTHS.index(t[1])))
    result = {}
    for yy, mon in sortable:
        code  = f"{yy:02d}{mon}"
        label = f"-- {mon} {yy:02d} (M)"
        result[label] = code
    return result, None


def get_expiries_for(exchange, underlying):
    """Returns expiry dict — served from daily file cache; hits Fyers only once per day."""
    sym = _UNDERLYING_SYM.get(underlying.upper(), f"{exchange}:{underlying}-INDEX")

    # 1. Try today's file cache (survives server restarts)
    cached = _load_expiry_cache()
    if cached.get(sym):
        return cached[sym]

    # 2. Fetch from Fyers (cached in memory for this server process)
    try:
        token, _ = get_shared_token()
        if not token:
            return {}
        cid = get_secret("FYERS_CLIENT_ID") or CLIENT_ID
        result, err = _fetch_expiries_from_fyers(cid, token, sym)

        # 3. MCX fallback — option-chain API often returns nothing for commodities.
        # Use the public MCX symbol master file as the authoritative source.
        if not result and exchange.upper() == "MCX":
            result2, err2 = _fetch_mcx_expiries_from_symmaster(underlying)
            if result2:
                result = result2
                err = None  # success via fallback
            else:
                err = f"{err}; fallback: {err2}"

        if result:
            cached[sym] = result
            _save_expiry_cache(cached)
        else:
            st.warning(f"⚠️ Expiry fetch failed for `{sym}`: {err}")
        return result
    except Exception as e:
        st.warning(f"⚠️ Expiry fetch exception for `{sym}`: {e}")
        return {}

def expiry_selectbox(label, opts_dict, manual_key, select_key, default_manual):
    """opts_dict = {label: fyers_code}. Stores fyers_code in session state directly."""
    if opts_dict:
        codes = list(opts_dict.values())
        code_to_label = {v: k for k, v in opts_dict.items()}
        return st.selectbox(label, codes,
            format_func=lambda c: code_to_label.get(c, c),
            key=select_key)  # session state stores the CODE, displays the label
    return st.text_input(label, value=default_manual, key=manual_key)

# ─────────────────────────────────────────────
# SYMBOL BUILDER
# ─────────────────────────────────────────────

def _weekly_symbol_candidates(exchange, underlying, expiry, option_type, strike):
    """Return possible FYERS option symbols for a weekly expiry.

    FYERS has used more than one weekly-symbol convention.  The expiry value
    in this app is kept as YYMMDD, so we can safely generate both the current
    compact form and the older numeric form and let the history API decide
    which one is valid.
    """
    ot = "CE" if option_type.upper() in ("C", "CE") else "PE"
    expiry = str(expiry).strip().upper()
    yy, mm, dd = expiry[0:2], expiry[2:4], expiry[4:6]

    # NSE weekly symbols use YYMMM (for example, 27FEB); BSE weekly
    # symbols use the numeric YYMMDD form.
    month_name = _MONTHS[int(mm) - 1]
    current = (f"{exchange}:{underlying}{yy}{month_name}{strike}{ot}"
               if exchange.upper() == "NSE"
               else f"{exchange}:{underlying}{yy}{mm}{dd}{strike}{ot}")

    # Older FYERS/NSE-style weekly form: YYMMDD.
    legacy = f"{exchange}:{underlying}{yy}{mm}{dd}{strike}{ot}"

    # Preserve order and remove duplicates.
    return list(dict.fromkeys([current, legacy]))


def build_symbol(exchange, underlying, expiry, option_type, strike):
    """Build the primary FYERS option symbol.

    Expiry selectors encode kind and full date (MYYMMDD or WYYMMDD).
    """
    ot = "CE" if option_type.upper() in ("C", "CE") else "PE"
    expiry = str(expiry).strip().upper()

    # Keep accepting legacy/manual monthly codes such as 26MAR.
    if len(expiry) == 5 and expiry[:2].isdigit() and expiry[2:] in _MONTHS:
        return f"{exchange}:{underlying}{expiry}{strike}{ot}"

    if expiry[:1] in ("M", "W"):
        kind, expiry = expiry[0], expiry[1:]
        yy, mm, dd = expiry[:2], expiry[2:4], expiry[4:6]
        if kind == "M":
            if exchange.upper() == "NSE":
                return f"{exchange}:{underlying}{yy}{mm}{int(dd)}{strike}{ot}"
            return f"{exchange}:{underlying}{yy}{_MONTHS[int(mm) - 1]}{strike}{ot}"

    # Use the current compact weekly form as the primary symbol.
    # fetch_candles() will automatically try the legacy YYMMDD form if needed.
    return _weekly_symbol_candidates(
        exchange, underlying, expiry, option_type, strike
    )[0]

# ─────────────────────────────────────────────
# FETCH CANDLES
# ─────────────────────────────────────────────

def fetch_candles(fyers, symbol, interval, date_str=None):
    """Fetch candles and automatically retry alternate weekly symbol formats."""
    if date_str is None:
        date_str = date.today().strftime("%Y-%m-%d")

    candidates = [str(symbol)]

    # Support both weekly forms:
    #   legacy  -> NSE:NIFTY26100624800CE
    #   current -> NSE:NIFTY26O0624800CE
    # For the current form, some month letters map to more than one month
    # (M=Mar/May, J=Jun/Jul, A=Apr/Aug), so try all matching legacy forms.
    import re
    symbol_upper = str(symbol).upper()

    m_legacy = re.match(
        r"^(NSE|BSE):([A-Z0-9]+)(\d{2})(\d{2})(\d{2})(\d+)(CE|PE)$",
        symbol_upper,
    )
    if m_legacy:
        exchange, underlying, yy, mm, dd, strike, ot = m_legacy.groups()
        month_letter = {
            "01": "J", "02": "F", "03": "M", "04": "A",
            "05": "M", "06": "J", "07": "J", "08": "A",
            "09": "S", "10": "O", "11": "N", "12": "D",
        }.get(mm)
        if month_letter:
            candidates.append(
                f"{exchange}:{underlying}{yy}{month_letter}{dd}{strike}{ot}"
            )

    m_current = re.match(
        r"^(NSE|BSE):([A-Z0-9]+)(\d{2})([A-Z])(\d{2})(\d+)(CE|PE)$",
        symbol_upper,
    )
    if m_current:
        exchange, underlying, yy, month_letter, dd, strike, ot = m_current.groups()
        letter_to_months = {
            "J": ("01", "06", "07"),
            "F": ("02",),
            "M": ("03", "05"),
            "A": ("04", "08"),
            "S": ("09",),
            "O": ("10",),
            "N": ("11",),
            "D": ("12",),
        }
        for mm in letter_to_months.get(month_letter, ()):
            candidates.append(
                f"{exchange}:{underlying}{yy}{mm}{dd}{strike}{ot}"
            )

    # Remove duplicates while preserving priority.
    candidates = list(dict.fromkeys(candidates))

    for candidate in candidates:
        try:
            response = fyers.history(data={
                "symbol": candidate,
                "resolution": str(interval),
                "date_format": "1",
                "range_from": date_str,
                "range_to": date_str,
                "cont_flag": "1",
            })
            if response.get("s") != "ok" or not response.get("candles"):
                continue

            df = pd.DataFrame(
                response["candles"],
                columns=["timestamp", "open", "high", "low", "close", "volume"],
            )
            if df.empty:
                continue

            df["datetime"] = (
                pd.to_datetime(df["timestamp"], unit="s")
                .dt.tz_localize("UTC")
                .dt.tz_convert("Asia/Kolkata")
                .dt.tz_localize(None)
            )
            return df.drop(columns=["timestamp"]).set_index("datetime")
        except Exception:
            continue

    return pd.DataFrame()


# ─────────────────────────────────────────────
# PAGE CONFIG
# ─────────────────────────────────────────────

st.set_page_config(page_title="NFO/BFO Spread Terminal", page_icon="📊", layout="wide", initial_sidebar_state="collapsed")

# ── CSS ───────────────────────────────────────────────────────────────
def get_theme():
    return {
        "bg":        "#f0f4f8",
        "bg2":       "#ffffff",
        "sidebar":   "#e8edf5",
        "card":      "#ffffff",
        "card_bdr":  "#cbd5e1",
        "text":      "#0f172a",
        "text2":     "#475569",
        "text3":     "#94a3b8",
        "ce":        "#059669",
        "pe":        "#dc2626",
        "diff":      "#d97706",
        "accent":    "#0284c7",
        "divider":   "#e2e8f0",
        "plot_bg":   "#f8fafc",
        "grid":      "#e2e8f0",
    }

T = get_theme()

st.markdown(f"""
<link href="https://fonts.googleapis.com/css2?family=Space+Mono:wght@400;700&family=Syne:wght@400;600;700;800&display=swap" rel="stylesheet">
<style>
    :root {{
        --bg: {T["bg"]};
        --bg2: {T["bg2"]};
        --sidebar: {T["sidebar"]};
        --card: {T["card"]};
        --card-bdr: {T["card_bdr"]};
        --text: {T["text"]};
        --text2: {T["text2"]};
        --text3: {T["text3"]};
        --ce: {T["ce"]};
        --pe: {T["pe"]};
        --diff: {T["diff"]};
        --accent: {T["accent"]};
        --divider: {T["divider"]};
    }}

    * {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif !important; }}
    code, .mono {{ font-family: "Courier New", monospace !important; }}

    .stApp {{
        background: var(--bg) !important;
        color: var(--text) !important;
    }}

    /* Sidebar */
    section[data-testid="stSidebar"] {{
        background: var(--sidebar) !important;
        border-right: 1px solid var(--card-bdr) !important;
    }}
    section[data-testid="stSidebar"] * {{
        color: var(--text) !important;
        
    }}
    section[data-testid="stSidebar"] .stSelectbox div[data-baseweb="select"] > div,
    section[data-testid="stSidebar"] .stTextInput input,
    section[data-testid="stSidebar"] .stNumberInput input {{
        background: var(--card) !important;
        border-color: var(--card-bdr) !important;
        color: var(--text) !important;
        border-radius: 6px !important;
    }}
    section[data-testid="stSidebar"] .stButton > button {{
        background: var(--accent) !important;
        color: white !important;
        border: none !important;
        border-radius: 8px !important;
        font-weight: 700 !important;
        font-size: 13px !important;
        letter-spacing: 0.5px !important;
        transition: all 0.2s !important;
    }}
    section[data-testid="stSidebar"] .stButton > button:hover {{
        opacity: 0.85 !important;
        transform: translateY(-1px) !important;
    }}

    /* Top nav */
    .top-nav {{
        display: flex;
        align-items: center;
        justify-content: space-between;
        padding: 14px 24px;
        background: var(--bg2);
        border-bottom: 1px solid var(--card-bdr);
        border-radius: 12px;
        margin-bottom: 20px;
    }}
    .nav-brand {{
        display: flex;
        align-items: center;
        gap: 12px;
    }}
    .nav-logo {{
        width: 36px; height: 36px;
        background: linear-gradient(135deg, {T["ce"]}, {T["accent"]});
        border-radius: 8px;
        display: flex; align-items: center; justify-content: center;
        font-size: 18px;
    }}
    .nav-title {{
        font-family: "Syne", sans-serif !important;
        font-size: 18px;
        font-weight: 800;
        color: var(--text);
        letter-spacing: -0.3px;
    }}
    .nav-subtitle {{
        font-size: 11px;
        color: var(--text3);
        font-family: "Space Mono", monospace !important;
        margin-top: 1px;
    }}
    .nav-pills {{
        display: flex;
        gap: 8px;
        align-items: center;
    }}
    .nav-pill {{
        padding: 5px 12px;
        border-radius: 20px;
        font-size: 11px;
        font-weight: 600;
        letter-spacing: 0.3px;
    }}
    .pill-live {{
        background: rgba(52, 211, 153, 0.15);
        color: {T["pe"]};
        border: 1px solid rgba(52, 211, 153, 0.3);
        animation: pulse 2s infinite;
    }}
    .pill-time {{
        background: var(--card);
        color: var(--text2);
        border: 1px solid var(--card-bdr);
        font-family: "Space Mono", monospace !important;
    }}
    @keyframes pulse {{
        0%, 100% {{ opacity: 1; }}
        50% {{ opacity: 0.5; }}
    }}

    /* Metric cards */
    .metrics-grid {{
        display: grid;
        grid-template-columns: repeat(4, 1fr);
        gap: 12px;
        margin-bottom: 20px;
    }}
    @media (max-width: 768px) {{
        .metrics-grid {{ grid-template-columns: repeat(2, 1fr); }}
    }}
    .metric-card {{
        background: var(--card);
        border: 1px solid var(--card-bdr);
        border-radius: 12px;
        padding: 18px 20px;
        position: relative;
        overflow: hidden;
        transition: transform 0.15s, box-shadow 0.15s;
    }}
    .metric-card:hover {{
        transform: translateY(-2px);
        box-shadow: 0 8px 24px rgba(0,0,0,0.3);
    }}
    .metric-card::before {{
        content: "";
        position: absolute;
        top: 0; left: 0; right: 0;
        height: 3px;
        border-radius: 12px 12px 0 0;
    }}
    .card-ce::before   {{ background: {T["ce"]}; }}
    .card-pe::before   {{ background: {T["pe"]}; }}
    .card-diff::before {{ background: {T["diff"]}; }}
    .card-time::before {{ background: {T["accent"]}; }}

    .metric-label {{
        font-size: 10px;
        font-weight: 700;
        letter-spacing: 1.5px;
        text-transform: uppercase;
        color: var(--text3);
        margin-bottom: 10px;
    }}
    .metric-value {{
        font-family: "Space Mono", monospace !important;
        font-size: 28px;
        font-weight: 700;
        line-height: 1;
        margin-bottom: 8px;
    }}
    .val-ce   {{ color: {T["ce"]}; }}
    .val-pe   {{ color: {T["pe"]}; }}
    .val-diff {{ color: {T["diff"]}; }}
    .val-time {{ color: {T["accent"]}; font-size: 22px; }}
    .metric-sub {{
        font-size: 10px;
        color: var(--text3);
        font-family: "Space Mono", monospace !important;
    }}
    .metric-badge {{
        position: absolute;
        top: 14px; right: 14px;
        font-size: 18px;
        opacity: 0.4;
    }}

    /* Sidebar sections */
    .sidebar-section {{
        background: var(--card);
        border: 1px solid var(--card-bdr);
        border-radius: 10px;
        padding: 14px;
        margin-bottom: 12px;
    }}
    .sidebar-title {{
        font-size: 10px;
        font-weight: 700;
        letter-spacing: 1.5px;
        text-transform: uppercase;
        color: var(--text3);
        margin-bottom: 12px;
        display: flex;
        align-items: center;
        gap: 6px;
    }}

    /* Divider */
    hr {{ border-color: var(--divider) !important; }}

    /* Expander */
    .stExpander {{
        background: var(--card) !important;
        border: 1px solid var(--card-bdr) !important;
        border-radius: 10px !important;
    }}

    /* Streamlit overrides */
    .stMarkdown p {{ color: var(--text2); }}
    .stDataFrame {{ border-radius: 10px; overflow: hidden; }}
    div[data-testid="stDecoration"] {{ display: none; }}
    
    div[data-testid="stVerticalBlock"] > div {{ gap: 0rem !important; }}
    .stSelectbox, .stTextInput, .stNumberInput {{ margin-bottom: -18px !important; }}
    .stSelectbox div[data-baseweb="select"] > div,
    .stTextInput input, .stNumberInput input {{ font-size: 13px !important; }}
    .stSelectbox label, .stTextInput label, .stNumberInput label {{ font-size: 12px !important; }}
    .stSelectbox div[data-baseweb="select"] > div,
    .stTextInput input,
    .stNumberInput input {{
        font-size: 13px !important;
    }}
    .stSelectbox label, .stTextInput label, .stNumberInput label,
    .stSelectbox [data-baseweb="select"] span {{
        font-size: 12px !important;
    }}
    
    button[data-testid="collapsedControl"] {{ display: none !important; }}
    
    section[data-testid="stSidebar"] {{ width: min(380px, 88vw) !important; min-width: min(380px, 88vw) !important; max-width: 88vw !important; }}
    div[data-baseweb="popover"] {{ left: 0 !important; right: auto !important; }}
    div[data-baseweb="calendar"] {{ left: 0 !important; right: auto !important; }}
    
    .block-container {{ padding-top: 0.5rem !important; }}
    header[data-testid="stHeader"] {{ background: transparent !important; }}
    header[data-testid="stHeader"] > * {{ display: none !important; }}
    header[data-testid="stHeader"] {{ height: 0 !important; min-height: 0 !important; }}

    /* Responsive layout */
    .block-container {{ width: 100% !important; max-width: 100% !important; padding-left: clamp(0.75rem, 2.5vw, 2rem) !important; padding-right: clamp(0.75rem, 2.5vw, 2rem) !important; }}
    .stPlotlyChart, .stDataFrame, [data-testid="stTable"] {{ max-width: 100% !important; }}
    @media (max-width: 900px) {{
        .top-nav {{ padding: 12px 16px; gap: 12px; }}
        .metrics-grid {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }}
        [data-testid="stHorizontalBlock"] {{ flex-wrap: wrap !important; gap: 0.5rem 0.75rem !important; }}
        [data-testid="stHorizontalBlock"] > [data-testid="column"] {{ flex: 1 1 calc(50% - 0.75rem) !important; min-width: min(100%, 220px) !important; }}
    }}
    @media (max-width: 560px) {{
        .top-nav {{ align-items: flex-start; flex-direction: column; padding: 12px; margin-bottom: 12px; }}
        .nav-title {{ font-size: 15px; }}
        .nav-subtitle {{ font-size: 10px; }}
        .nav-pills {{ flex-wrap: wrap; }}
        .nav-pill {{ padding: 4px 9px; font-size: 10px; }}
        .metrics-grid {{ grid-template-columns: minmax(0, 1fr); gap: 8px; }}
        .metric-card {{ padding: 14px 16px; }}
        .metric-value {{ font-size: 24px; }}
        [data-testid="stHorizontalBlock"] > [data-testid="column"] {{ flex: 1 1 100% !important; min-width: 100% !important; }}
        [data-testid="stTabs"] [role="tab"] {{ padding: 0.4rem 0.55rem; font-size: 0.8rem; }}
    }}
</style>
""", unsafe_allow_html=True)



# ─────────────────────────────────────────────
# SIDEBAR
# ─────────────────────────────────────────────

# ─────────────────────────────────────────────
# DATE LOGIC (shared)
# ─────────────────────────────────────────────

today = date.today()
if today.weekday() == 5:
    default_date = today - pd.Timedelta(days=1)
elif today.weekday() == 6:
    default_date = today - pd.Timedelta(days=2)
else:
    default_date = today



import datetime as _dt
_now = _dt.datetime.now().strftime("%H:%M:%S")


if st.button("🔄 Refresh Token", key="refresh_token_nav", help="Clear cached token and re-authenticate"):
    _cached_generate_token.clear()
    _fetch_expiries_from_fyers.clear()
    try:
        os.remove(TOKEN_FILE)
    except FileNotFoundError:
        pass
    st.rerun()

# Show login status banner if token failed
_tok, _tok_err = get_shared_token()
if not _tok:
    if _tok_err and "Missing credentials" in _tok_err:
        st.error(
            f"❌ **Fyers credentials not configured.**\n\n"
            f"{_tok_err}\n\n"
            f"**On Streamlit Cloud:** Go to your app → ⋮ menu → **Settings → Secrets** and add:\n"
            f"```\n"
            f"FYERS_CLIENT_ID = \"XXXX-100\"\n"
            f"FYERS_SECRET_KEY = \"your_secret\"\n"
            f"FYERS_USERNAME = \"your_fy_id\"\n"
            f"FYERS_PIN = \"your_pin\"\n"
            f"FYERS_TOTP_KEY = \"your_totp_base32_key\"\n"
            f"```\n"
            f"After saving secrets, click **Refresh Token**."
        )
    elif _tok_err and "429" in _tok_err:
        st.error(f"❌ **Rate limited by Fyers.** Wait ~60 seconds then click **Refresh Token**.")
    else:
        st.error(f"❌ Login failed: {_tok_err}")
    st.stop()

st.markdown(f"""
<div class="top-nav">
    <div class="nav-brand">
        <div class="nav-logo">📊</div>
        <div>
            <div class="nav-title">NFO / BFO Spread Terminal</div>
            <div class="nav-subtitle">NFO / BFO Options Spread</div>
        </div>
    </div>
    <div class="nav-pills">
        <span class="nav-pill pill-live">● LIVE</span>
        <span class="nav-pill pill-time">{_now} IST</span>
    </div>
</div>
""", unsafe_allow_html=True)

st.markdown("""
<style>
div[data-testid="stMainBlockContainer"] > div > div > div:nth-child(1) button {
    position: fixed !important;
    top: 10px !important;
    right: 200px !important;
    z-index: 9999 !important;
    background: rgba(2,132,199,0.15) !important;
    border: 1px solid rgba(2,132,199,0.4) !important;
    color: #0284c7 !important;
    border-radius: 20px !important;
    padding: 3px 12px !important;
    font-size: 11px !important;
    font-weight: 600 !important;
}
</style>
""", unsafe_allow_html=True)

# ─────────────────────────────────────────────
# FETCH LIVE DATA
# ─────────────────────────────────────────────

def fetch_live_data(fetch_ce=True, fetch_pe=True):
    fyers = get_fyers_client()
    if fyers is None:
        return pd.DataFrame()

    with st.spinner("Fetching option & spot prices from Fyers..."):
        df_sx_ce   = fetch_candles(fyers, sym_sx_ce, candle_interval, date_str) if fetch_ce else pd.DataFrame()
        df_sx_pe   = fetch_candles(fyers, sym_sx_pe, candle_interval, date_str) if fetch_pe else pd.DataFrame()
        df_nf_ce   = fetch_candles(fyers, sym_nf_ce, candle_interval, date_str) if fetch_ce else pd.DataFrame()
        df_nf_pe   = fetch_candles(fyers, sym_nf_pe, candle_interval, date_str) if fetch_pe else pd.DataFrame()
        df_sx_spot = fetch_candles(fyers, "BSE:SENSEX-INDEX", candle_interval, date_str)
        if df_sx_spot.empty:
            df_sx_spot = fetch_candles(fyers, "BSE:SENSEX", candle_interval, date_str)
        df_nf_spot = fetch_candles(fyers, "NSE:NIFTY50-INDEX", candle_interval, date_str)
        if df_nf_spot.empty:
            df_nf_spot = fetch_candles(fyers, "NSE:NIFTY50", candle_interval, date_str)
        if df_sx_spot.empty or df_nf_spot.empty:
            st.session_state["spot_debug"] = f"SENSEX spot={len(df_sx_spot)} rows | NIFTY spot={len(df_nf_spot)} rows"
        else:
            st.session_state["spot_debug"] = ""

    if not fetch_ce and not fetch_pe:
        st.warning("Select CE, PE, or both before fetching data.")
        return pd.DataFrame()
    requested_frames = ([df_sx_ce, df_nf_ce] if fetch_ce else []) + ([df_sx_pe, df_nf_pe] if fetch_pe else [])
    if any(frame.empty for frame in requested_frames):
        requested_symbols = ([sym_sx_ce, sym_nf_ce] if fetch_ce else []) + ([sym_sx_pe, sym_nf_pe] if fetch_pe else [])
        st.warning(f"⚠️ One or more selected symbols returned no data: {' | '.join(f'`{symbol}`' for symbol in requested_symbols)}")
        return pd.DataFrame()

    df_sx_ce   = df_sx_ce[~df_sx_ce.index.duplicated(keep="last")]
    df_sx_pe   = df_sx_pe[~df_sx_pe.index.duplicated(keep="last")]
    df_nf_ce   = df_nf_ce[~df_nf_ce.index.duplicated(keep="last")]
    df_nf_pe   = df_nf_pe[~df_nf_pe.index.duplicated(keep="last")]
    df_sx_spot = df_sx_spot[~df_sx_spot.index.duplicated(keep="last")]
    df_nf_spot = df_nf_spot[~df_nf_spot.index.duplicated(keep="last")]

    active_frames = ([df_sx_ce, df_nf_ce] if fetch_ce else []) + ([df_sx_pe, df_nf_pe] if fetch_pe else [])
    common_idx = active_frames[0].index
    for frame in active_frames[1:]:
        common_idx = common_idx.intersection(frame.index)
    data = {}
    if fetch_ce:
        data["sensex_ce"] = df_sx_ce["close"].reindex(common_idx)
        data["nifty_ce"] = df_nf_ce["close"].reindex(common_idx)
    if fetch_pe:
        data["sensex_pe"] = df_sx_pe["close"].reindex(common_idx)
        data["nifty_pe"] = df_nf_pe["close"].reindex(common_idx)
    df = pd.DataFrame(data).dropna()

    # Synthetic Future = Spot + CE - PE
    if fetch_ce and fetch_pe and not df_sx_spot.empty and not df_nf_spot.empty:
        df["sensex_spot"] = df_sx_spot["close"].reindex(df.index, method="ffill")
        df["nifty_spot"]  = df_nf_spot["close"].reindex(df.index, method="ffill")
        df["synth_sensex"] = df["sensex_spot"] + df["sensex_ce"] - df["sensex_pe"]
        df["synth_nifty"]  = df["nifty_spot"]  + df["nifty_ce"]  - df["nifty_pe"]
        df["synth_ratio"]  = df["synth_sensex"] / df["synth_nifty"]

    if fetch_ce:
        df["ce_spread"] = df["sensex_ce"] - (df["nifty_ce"] * multiplier)
    if fetch_pe:
        df["pe_spread"] = df["sensex_pe"] - (df["nifty_pe"] * multiplier)
    if fetch_ce and fetch_pe:
        df["diff"] = df["ce_spread"] + df["pe_spread"]
    return df

# ─────────────────────────────────────────────
# SESSION STATE
# ─────────────────────────────────────────────

if "df" not in st.session_state:
    st.session_state.df = pd.DataFrame()
if "df_custom" not in st.session_state:
    st.session_state.df_custom = pd.DataFrame()
if "df_bfly8" not in st.session_state:
    st.session_state.df_bfly8 = pd.DataFrame()
if "df_mcx" not in st.session_state:
    st.session_state.df_mcx = pd.DataFrame()

# ─────────────────────────────────────────────
# TABS
# ─────────────────────────────────────────────

tab1, tab2, tab4, tab5 = st.tabs(["📊 Spread Dashboard", "🧮 Butterfly", "🦋 Butterfly Straddle", "🔶 MCX Spread"])

# ─────────────────────────────────────────────
# TAB 2 — CUSTOM 4-LEG BUILDER
# ─────────────────────────────────────────────

with tab2:
    st.markdown("<div style='font-size:10px;font-weight:700;letter-spacing:1.5px;text-transform:uppercase;color:#64748b;margin-bottom:8px;'>Configure 4 Legs</div>", unsafe_allow_html=True)

    UNDERLYINGS = ["SENSEX", "BANKEX", "NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY"]
    leg_colors  = ["#f87171", "#34d399", "#60a5fa", "#fbbf24"]
    leg_labels  = ["Leg 1", "Leg 2", "Leg 3", "Leg 4"]
    leg_configs = []

    # ── Next Tuesday (NSE) and next Thursday (BSE) expiry ──
    def next_weekday_str(weekday):
        d = date.today()
        days_ahead = weekday - d.weekday()
        if days_ahead <= 0:
            days_ahead += 7
        return (d + pd.Timedelta(days=days_ahead)).strftime("%y%m%d")

    nse_exp = next_weekday_str(1)  # Tuesday
    bse_exp = next_weekday_str(3)  # Thursday

    LEG_DEFAULTS = [
        ("BSE", "SENSEX",  nse_exp, 80000, "CE", 1.0),
        ("NSE", "NIFTY", bse_exp, 24200, "CE", 3.3),
        ("BSE", "SENSEX", bse_exp, 80000, "CE", 1.0),
        ("NSE", "NIFTY",  nse_exp, 24200, "CE", 3.3),
    ]

    if "c_defaults_set" not in st.session_state:
        for i, (ex, un, ep, st_, ot, mu) in enumerate(LEG_DEFAULTS):
            st.session_state[f"c_exch_{i}"]  = ex
            st.session_state[f"c_under_{i}"] = un
            st.session_state[f"c_exp_{i}"]   = ep
            st.session_state[f"c_str_{i}"]   = float(st_)
            st.session_state[f"c_opt_{i}"]   = ot
            st.session_state[f"c_lots_{i}"]  = mu
        st.session_state["c_defaults_set"] = True

    c_row = st.columns([1.2, 1, 1, 1, 1.5])
    with c_row[0]: custom_date     = st.date_input("Date",       value=default_date,           key="c_date")
    with c_row[1]: custom_interval = st.selectbox("Interval",    [1,3,5,10,15,30,60], index=2, key="c_interval")
    with c_row[2]: c_auto          = st.checkbox("Auto Refresh", value=False,                  key="c_auto_refresh")
    with c_row[3]: c_secs          = st.slider("Sec", 5, 60, 10,                               key="c_refresh_secs")
    with c_row[4]: custom_fetch    = st.button("⟳  FETCH 4-LEG DATA", type="primary", use_container_width=True, key="c_fetch")

    # All 4 legs on 2 rows (2 legs per row), same style as Tab 1
    for row_idx in range(2):
        legs_in_row = [row_idx * 2, row_idx * 2 + 1]
        cols = st.columns([0.25, 0.5, 0.8, 0.8, 0.65, 0.65, 0.6, 0.15,
                           0.25, 0.5, 0.8, 0.8, 0.65, 0.65, 0.6])
        for j, i in enumerate(legs_in_row):
            d_exch, d_under, d_exp, d_str, d_opt, d_mult = LEG_DEFAULTS[i]
            exch_opts = ["NSE","BSE"] if d_exch == "NSE" else ["BSE","NSE"]
            und_opts  = [d_under] + [u for u in UNDERLYINGS if u != d_under]
            off = j * 8  # column offset for second leg
            cols[off].markdown(f"<div style='padding-top:28px;font-size:10px;font-weight:700;color:{leg_colors[i]};'>{leg_labels[i].upper()}</div>", unsafe_allow_html=True)
            with cols[off+1]: exch  = st.selectbox("Exchange",   exch_opts, key=f"c_exch_{i}")
            with cols[off+2]: under = st.selectbox("Underlying", und_opts,  key=f"c_under_{i}")
            _exp_opts = get_expiries_for(exch, under)
            with cols[off+3]: expiry   = expiry_selectbox("Expiry", _exp_opts, f"c_exp_man_{i}", f"c_exp_sel_{i}", d_exp)
            with cols[off+4]: strike   = st.number_input("Strike",   step=100,              key=f"c_str_{i}")
            with cols[off+5]: opt_type = st.selectbox("CE/PE",      ["CE","PE"],            key=f"c_opt_{i}")
            with cols[off+6]: mult     = st.number_input("Mult",     min_value=0.1, step=0.1, key=f"c_lots_{i}")
            if j == 0:
                cols[7].markdown("<div style='padding-top:28px;font-size:10px;color:#e2e8f0;text-align:center;'>│</div>", unsafe_allow_html=True)
            leg_configs.append({"exchange": exch, "underlying": under, "expiry": expiry,
                                "strike": int(strike), "opt_type": opt_type, "lots": mult})

    

    custom_date_str = custom_date.strftime("%Y-%m-%d")

    L = leg_configs
    def leg_name(i): return f"{L[i]['lots']}×{L[i]['underlying']} {L[i]['opt_type']}"
    st.markdown(f"""
    <div style='font-size:11px;color:#64748b;margin:4px 0 8px 0;font-family:monospace;'>
        Chart 1: &nbsp;<span style='color:#f87171'>{leg_name(0)}</span> − <span style='color:#34d399'>{leg_name(1)}</span>
        &nbsp;&nbsp;|&nbsp;&nbsp;
        <span style='color:#60a5fa'>{leg_name(2)}</span> − <span style='color:#fbbf24'>{leg_name(3)}</span>
        &nbsp;&nbsp;&nbsp;&nbsp;
        Chart 2: &nbsp;(Leg1−Leg2) + (Leg3−Leg4)
    </div>
    """, unsafe_allow_html=True)

    if custom_fetch:
        fyers = get_fyers_client()
        if fyers is None:
            st.error("Not connected to Fyers.")
        else:
            raw_series = []
            ok = True
            with st.spinner("Fetching 4-leg data..."):
                for i, leg in enumerate(leg_configs):
                    sym = build_symbol(leg["exchange"], leg["underlying"], leg["expiry"], leg["opt_type"][0], leg["strike"])
                    df_leg = fetch_candles(fyers, sym, custom_interval, custom_date_str)
                    if df_leg.empty:
                        st.warning(f"⚠️ {leg_labels[i]}: No data for `{sym}`")
                        ok = False
                        break
                    df_leg = df_leg[~df_leg.index.duplicated(keep="last")]
                    raw_series.append(df_leg["close"] * leg["lots"])

            if ok and len(raw_series) == 4:
                base_idx = raw_series[0].index
                s = [sr.reindex(base_idx, method="ffill").fillna(0) for sr in raw_series]
                spread12 = s[0] - s[1]
                spread34 = s[2] - s[3]
                combined = spread12 + spread34
                st.session_state.df_custom = pd.DataFrame({
                    "spread12": spread12,
                    "spread34": spread34,
                    "combined": combined,
                })

    df_custom = st.session_state.df_custom

    if not df_custom.empty:
        _s12  = df_custom['spread12'].iloc[-1]
        _s34  = df_custom['spread34'].iloc[-1]
        _comb = df_custom['combined'].iloc[-1]
        _s12_d  = _s12  - df_custom['spread12'].iloc[-2] if len(df_custom) > 1 else 0
        _s34_d  = _s34  - df_custom['spread34'].iloc[-2] if len(df_custom) > 1 else 0
        _comb_d = _comb - df_custom['combined'].iloc[-2] if len(df_custom) > 1 else 0
        _updated = df_custom.index[-1].strftime("%H:%M:%S")

        def _darrow(v):
            arrow = "▲" if v >= 0 else "▼"
            color = "#f87171" if v >= 0 else "#34d399"
            return f"<span style='color:{color};font-size:11px;'>{arrow} {abs(v):.2f}</span>"

        st.markdown(f"""
        <div class="metrics-grid">
            <div class="metric-card card-ce">
                <div class="metric-badge">📊</div>
                <div class="metric-label">LEG1−LEG2+LEG3−LEG4</div>
                <div class="metric-value val-ce">{_s12:+.1f}</div>
                <div class="metric-sub">Spread &nbsp; {_darrow(_s12_d)}</div>
            </div>
            <div class="metric-card card-pe">
                <div class="metric-badge">📊</div>
                <div class="metric-label">LEG5−LEG6+LEG7−LEG8</div>
                <div class="metric-value val-pe">{_s34:+.1f}</div>
                <div class="metric-sub">Spread &nbsp; {_darrow(_s34_d)}</div>
            </div>
            <div class="metric-card card-diff">
                <div class="metric-badge">⚖️</div>
                <div class="metric-label">4 LEG TOTAL</div>
                <div class="metric-value val-diff">{_comb:+.1f}</div>
                <div class="metric-sub">(Leg1−Leg2) + (Leg3−Leg4) &nbsp; {_darrow(_comb_d)}</div>
            </div>
            <div class="metric-card card-time">
                <div class="metric-badge">🕐</div>
                <div class="metric-label">LAST UPDATE</div>
                <div class="metric-value val-time">{_updated}</div>
                <div class="metric-sub">{len(df_custom)} candles</div>
            </div>
        </div>
        """, unsafe_allow_html=True)

        def make_hlines(fig, series, colors):
            h, l = series.max(), series.min()
            fig.add_hline(y=0, line_dash="dash", line_color="#444")
            fig.add_hline(y=h, line_dash="dot", line_color=colors[0], line_width=1,
                annotation_text=f"H: {h:.0f}", annotation_position="right",
                annotation_font=dict(color=colors[0], size=10))
            fig.add_hline(y=l, line_dash="dot", line_color=colors[1], line_width=1,
                annotation_text=f"L: {l:.0f}", annotation_position="right",
                annotation_font=dict(color=colors[1], size=10))

        def chart_layout(fig, title, height=380):
            fig.update_layout(
                title=dict(text=title, font=dict(size=12, color=T["text2"]), x=0),
                height=height,
                plot_bgcolor=T["plot_bg"], paper_bgcolor=T["plot_bg"],
                font=dict(color=T["text2"]),
                hovermode="x unified",
                margin=dict(l=10, r=10, t=40, b=10),
                legend=dict(bgcolor=T["card"], bordercolor=T["card_bdr"], borderwidth=1,
                    orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1),
                xaxis=dict(gridcolor=T["grid"], tickfont=dict(size=10),
                    showspikes=True, spikemode="across", spikecolor=T["text3"], spikethickness=1, spikedash="dot"),
                yaxis=dict(gridcolor=T["grid"], title="Value (₹)", tickfont=dict(size=10),
                    showspikes=True, spikemode="across", spikecolor=T["text3"], spikethickness=1, spikedash="dot"),
                hoverlabel=dict(bgcolor=T["card"], bordercolor=T["card_bdr"], font=dict(color=T["text"])),
            )

        fig1 = go.Figure()
        fig1.add_trace(go.Scatter(x=df_custom.index, y=df_custom["spread12"],
            name="Leg1−Leg2+Leg3−Leg4", line=dict(color="red", width=2),
            hovertemplate="%{x|%H:%M}<br>Leg1−Leg2: %{y:.2f}<extra></extra>"))
        fig1.add_trace(go.Scatter(x=df_custom.index, y=df_custom["spread34"],
            name="Leg5−Leg6+Leg7−Leg8", line=dict(color="green", width=2),
            hovertemplate="%{x|%H:%M}<br>Leg3−Leg4: %{y:.2f}<extra></extra>"))
        make_hlines(fig1, df_custom["spread12"], ["#f87171", "#f87171"])
        chart_layout(fig1, "Spread Chart — Leg1−Leg2  &  Leg3−Leg4")
        st.plotly_chart(fig1, use_container_width=True)

        fig2 = go.Figure()
        fig2.add_trace(go.Scatter(x=df_custom.index, y=df_custom["combined"],
            name="Combined (Leg1−Leg2) + (Leg3−Leg4)",
            line=dict(color="#818cf8", width=2.5),
            fill="tozeroy", fillcolor="rgba(129,140,248,0.08)",
            hovertemplate="%{x|%H:%M}<br>Combined: %{y:.2f}<extra></extra>"))
        make_hlines(fig2, df_custom["combined"], ["#34d399", "#f87171"])
        chart_layout(fig2, "Combined Chart — (Leg1−Leg2) + (Leg3−Leg4)")
        st.plotly_chart(fig2, use_container_width=True)
    else:
        st.info("👆 Configure your 4 legs above and click **Fetch 4-Leg Data**.")

with tab4:
    st.markdown("<div style='font-size:10px;font-weight:700;letter-spacing:1.5px;text-transform:uppercase;color:#64748b;margin-bottom:8px;'>Configure 8 Legs</div>", unsafe_allow_html=True)

    UNDERLYINGS = ["SENSEX", "BANKEX", "NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY"]
    leg_colors  = ["#f87171","#34d399","#60a5fa","#fbbf24","#f472b6","#22d3ee","#a78bfa","#fb923c"]
    leg_labels  = ["Leg 1","Leg 2","Leg 3","Leg 4","Leg 5","Leg 6","Leg 7","Leg 8"]
    leg_configs = []

    # ── Next Tuesday (NSE) and next Thursday (BSE) expiry ──
    def next_weekday_str(weekday):
        d = date.today()
        days_ahead = weekday - d.weekday()
        if days_ahead <= 0:
            days_ahead += 7
        return (d + pd.Timedelta(days=days_ahead)).strftime("%y%m%d")

    nse_exp = next_weekday_str(1)  # Tuesday
    bse_exp = next_weekday_str(3)  # Thursday

    LEG_DEFAULTS = [
        ("BSE", "SENSEX",  nse_exp, 80000, "CE", 1.0),
        ("NSE", "NIFTY", bse_exp, 24200, "CE", 3.3),
        ("BSE", "SENSEX", bse_exp, 80000, "CE", 1.0),
        ("NSE", "NIFTY",  nse_exp, 24200, "CE", 3.3),
        ("BSE", "SENSEX",  nse_exp, 80000, "CE", 1.0),
        ("NSE", "NIFTY", bse_exp, 24200, "CE", 3.3),
        ("BSE", "SENSEX", bse_exp, 80000, "CE", 1.0),
        ("NSE", "NIFTY",  nse_exp, 24200, "CE", 3.3),
    ]

    if "b8_defaults_set" not in st.session_state:
        for i, (ex, un, ep, st_, ot, mu) in enumerate(LEG_DEFAULTS):
            st.session_state[f"b8_exch_{i}"]  = ex
            st.session_state[f"b8_under_{i}"] = un
            st.session_state[f"b8_exp_{i}"]   = ep
            st.session_state[f"b8_str_{i}"]   = float(st_)
            st.session_state[f"b8_opt_{i}"]   = ot
            st.session_state[f"b8_lots_{i}"]  = mu
        st.session_state["b8_defaults_set"] = True

    b8_row = st.columns([1.2, 1, 1, 1, 1.5])
    with b8_row[0]: custom_date     = st.date_input("Date",       value=default_date,           key="b8_date")
    with b8_row[1]: custom_interval = st.selectbox("Interval",    [1,3,5,10,15,30,60], index=2, key="b8_interval")
    with b8_row[2]: b8_auto          = st.checkbox("Auto Refresh", value=False,                  key="b8_auto_refresh")
    with b8_row[3]: b8_secs          = st.slider("Sec", 5, 60, 10,                               key="b8_refresh_secs")
    with b8_row[4]: custom_fetch    = st.button("⟳  FETCH 4-LEG DATA", type="primary", use_container_width=True, key="b8_fetch")

    # All 4 legs on 2 rows (2 legs per row), same style as Tab 1
    for row_idx in range(4):
        legs_in_row = [row_idx * 2, row_idx * 2 + 1]
        cols = st.columns([0.25, 0.5, 0.8, 0.8, 0.65, 0.65, 0.6, 0.15,
                           0.25, 0.5, 0.8, 0.8, 0.65, 0.65, 0.6])
        for j, i in enumerate(legs_in_row):
            d_exch, d_under, d_exp, d_str, d_opt, d_mult = LEG_DEFAULTS[i]
            exch_opts = ["NSE","BSE"] if d_exch == "NSE" else ["BSE","NSE"]
            und_opts  = [d_under] + [u for u in UNDERLYINGS if u != d_under]
            off = j * 8  # column offset for second leg
            cols[off].markdown(f"<div style='padding-top:28px;font-size:10px;font-weight:700;color:{leg_colors[i]};'>{leg_labels[i].upper()}</div>", unsafe_allow_html=True)
            with cols[off+1]: exch  = st.selectbox("Exchange",   exch_opts, key=f"b8_exch_{i}")
            with cols[off+2]: under = st.selectbox("Underlying", und_opts,  key=f"b8_under_{i}")
            _exp_opts = get_expiries_for(exch, under)
            with cols[off+3]: expiry   = expiry_selectbox("Expiry", _exp_opts, f"b8_exp_man_{i}", f"b8_exp_sel_{i}", d_exp)
            with cols[off+4]: strike   = st.number_input("Strike",   step=100,              key=f"b8_str_{i}")
            with cols[off+5]: opt_type = st.selectbox("CE/PE",      ["CE","PE"],            key=f"b8_opt_{i}")
            with cols[off+6]: mult     = st.number_input("Mult",     min_value=0.1, step=0.1, key=f"b8_lots_{i}")
            if j == 0:
                cols[7].markdown("<div style='padding-top:28px;font-size:10px;color:#e2e8f0;text-align:center;'>│</div>", unsafe_allow_html=True)
            leg_configs.append({"exchange": exch, "underlying": under, "expiry": expiry,
                                "strike": int(strike), "opt_type": opt_type, "lots": mult})

    

    custom_date_str = custom_date.strftime("%Y-%m-%d")

    L = leg_configs
    def leg_name(i): return f"{L[i]['lots']}×{L[i]['underlying']} {L[i]['opt_type']}"
    st.markdown(f"""
    <div style='font-size:11px;color:#64748b;margin:4px 0 8px 0;font-family:monospace;'>
        Chart 1: &nbsp;<span style='color:#f87171'>{leg_name(0)}</span> − <span style='color:#34d399'>{leg_name(1)}</span>
        &nbsp;&nbsp;|&nbsp;&nbsp;
        <span style='color:#60a5fa'>{leg_name(2)}</span> − <span style='color:#fbbf24'>{leg_name(3)}</span>
        &nbsp;&nbsp;&nbsp;&nbsp;
        Chart 2: &nbsp;(Leg1−Leg2) + (Leg3−Leg4)
    </div>
    """, unsafe_allow_html=True)

    if custom_fetch:
        fyers = get_fyers_client()
        if fyers is None:
            st.error("Not connected to Fyers.")
        else:
            raw_series = []
            ok = True
            with st.spinner("Fetching 8-leg data..."):
                for i, leg in enumerate(leg_configs):
                    sym = build_symbol(leg["exchange"], leg["underlying"], leg["expiry"], leg["opt_type"][0], leg["strike"])
                    df_leg = fetch_candles(fyers, sym, custom_interval, custom_date_str)
                    if df_leg.empty:
                        st.warning(f"⚠️ {leg_labels[i]}: No data for `{sym}`")
                        ok = False
                        break
                    df_leg = df_leg[~df_leg.index.duplicated(keep="last")]
                    raw_series.append(df_leg["close"] * leg["lots"])

            if ok and len(raw_series) == 8:
                base_idx = raw_series[0].index
                s = [sr.reindex(base_idx, method="ffill").fillna(0) for sr in raw_series]
                spread12 = (s[0]-s[1]) + (s[2]-s[3])
                spread34 = (s[4]-s[5]) + (s[6]-s[7])
                combined = spread12 + spread34
                st.session_state.df_bfly8 = pd.DataFrame({
                    "line1": spread12,
                    "line2": spread34,
                    "combined": combined,
                })

    df_bfly8 = st.session_state.df_bfly8

    if not df_bfly8.empty:
        _s12  = df_bfly8['line1'].iloc[-1]
        _s34  = df_bfly8['line2'].iloc[-1]
        _comb = df_bfly8['combined'].iloc[-1]
        _s12_d  = _s12  - df_bfly8['line1'].iloc[-2] if len(df_bfly8) > 1 else 0
        _s34_d  = _s34  - df_bfly8['line2'].iloc[-2] if len(df_bfly8) > 1 else 0
        _comb_d = _comb - df_bfly8['combined'].iloc[-2] if len(df_bfly8) > 1 else 0
        _updated = df_bfly8.index[-1].strftime("%H:%M:%S")

        def _darrow(v):
            arrow = "▲" if v >= 0 else "▼"
            color = "#f87171" if v >= 0 else "#34d399"
            return f"<span style='color:{color};font-size:11px;'>{arrow} {abs(v):.2f}</span>"

        st.markdown(f"""
        <div class="metrics-grid">
            <div class="metric-card card-ce">
                <div class="metric-badge">📊</div>
                <div class="metric-label">LEG1−LEG2+LEG3−LEG4</div>
                <div class="metric-value val-ce">{_s12:+.1f}</div>
                <div class="metric-sub">Spread &nbsp; {_darrow(_s12_d)}</div>
            </div>
            <div class="metric-card card-pe">
                <div class="metric-badge">📊</div>
                <div class="metric-label">LEG5−LEG6+LEG7−LEG8</div>
                <div class="metric-value val-pe">{_s34:+.1f}</div>
                <div class="metric-sub">Spread &nbsp; {_darrow(_s34_d)}</div>
            </div>
            <div class="metric-card card-diff">
                <div class="metric-badge">⚖️</div>
                <div class="metric-label">4 LEG TOTAL</div>
                <div class="metric-value val-diff">{_comb:+.1f}</div>
                <div class="metric-sub">(Leg1−Leg2) + (Leg3−Leg4) &nbsp; {_darrow(_comb_d)}</div>
            </div>
            <div class="metric-card card-time">
                <div class="metric-badge">🕐</div>
                <div class="metric-label">LAST UPDATE</div>
                <div class="metric-value val-time">{_updated}</div>
                <div class="metric-sub">{len(df_bfly8)} candles</div>
            </div>
        </div>
        """, unsafe_allow_html=True)

        def make_hlines(fig, series, colors):
            h, l = series.max(), series.min()
            fig.add_hline(y=0, line_dash="dash", line_color="#444")
            fig.add_hline(y=h, line_dash="dot", line_color=colors[0], line_width=1,
                annotation_text=f"H: {h:.0f}", annotation_position="right",
                annotation_font=dict(color=colors[0], size=10))
            fig.add_hline(y=l, line_dash="dot", line_color=colors[1], line_width=1,
                annotation_text=f"L: {l:.0f}", annotation_position="right",
                annotation_font=dict(color=colors[1], size=10))

        def chart_layout(fig, title, height=380):
            fig.update_layout(
                title=dict(text=title, font=dict(size=12, color=T["text2"]), x=0),
                height=height,
                plot_bgcolor=T["plot_bg"], paper_bgcolor=T["plot_bg"],
                font=dict(color=T["text2"]),
                hovermode="x unified",
                margin=dict(l=10, r=10, t=40, b=10),
                legend=dict(bgcolor=T["card"], bordercolor=T["card_bdr"], borderwidth=1,
                    orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1),
                xaxis=dict(gridcolor=T["grid"], tickfont=dict(size=10),
                    showspikes=True, spikemode="across", spikecolor=T["text3"], spikethickness=1, spikedash="dot"),
                yaxis=dict(gridcolor=T["grid"], title="Value (₹)", tickfont=dict(size=10),
                    showspikes=True, spikemode="across", spikecolor=T["text3"], spikethickness=1, spikedash="dot"),
                hoverlabel=dict(bgcolor=T["card"], bordercolor=T["card_bdr"], font=dict(color=T["text"])),
            )

        fig1 = go.Figure()
        fig1.add_trace(go.Scatter(x=df_bfly8.index, y=df_bfly8["line1"],
            name="Leg1−Leg2+Leg3−Leg4", line=dict(color="red", width=2),
            hovertemplate="%{x|%H:%M}<br>Leg1−Leg2: %{y:.2f}<extra></extra>"))
        fig1.add_trace(go.Scatter(x=df_bfly8.index, y=df_bfly8["line2"],
            name="Leg5−Leg6+Leg7−Leg8", line=dict(color="green", width=2),
            hovertemplate="%{x|%H:%M}<br>Leg3−Leg4: %{y:.2f}<extra></extra>"))
        make_hlines(fig1, df_bfly8["line1"], ["#f87171", "#f87171"])
        chart_layout(fig1, "Spread Chart — Line1 vs Line2")
        st.plotly_chart(fig1, use_container_width=True)

        fig2 = go.Figure()
        fig2.add_trace(go.Scatter(x=df_bfly8.index, y=df_bfly8["combined"],
            name="Combined (Leg1−Leg2) + (Leg3−Leg4)",
            line=dict(color="#818cf8", width=2.5),
            fill="tozeroy", fillcolor="rgba(129,140,248,0.08)",
            hovertemplate="%{x|%H:%M}<br>Combined: %{y:.2f}<extra></extra>"))
        make_hlines(fig2, df_bfly8["combined"], ["#34d399", "#f87171"])
        chart_layout(fig2, "Combined Chart — (Leg1−Leg2) + (Leg3−Leg4)")
        st.plotly_chart(fig2, use_container_width=True)
    else:
        st.info("👆 Configure your 4 legs above and click **Fetch 8-Leg Data**.")


# ─────────────────────────────────────────────
# TAB 1 — SPREAD DASHBOARD
# ─────────────────────────────────────────────

with tab1:
    # ── Controls ──
    st.markdown("<div style='font-size:10px;font-weight:700;letter-spacing:1.5px;text-transform:uppercase;color:#64748b;margin-bottom:4px;'>⚙ Settings</div>", unsafe_allow_html=True)
    r0 = st.columns([1.2, 1, 1, 1, 1, 1, 1, 1.5])
    with r0[0]: selected_date  = st.date_input("Date", value=default_date, key="date_inp")
    with r0[1]: multiplier     = st.number_input("Ratio", value=3.3, step=0.1, min_value=0.1, key="mult")
    with r0[2]: candle_interval= st.selectbox("Interval (min)", [1, 3, 5, 10, 15, 30, 60], index=2, key="interval")
    with r0[3]: show_diff      = st.checkbox("4-Leg Chart", value=True, key="show_diff")
    with r0[4]: auto_refresh   = st.checkbox("Auto Refresh", value=False, key="auto_ref")
    with r0[5]: refresh_secs   = st.slider("Refresh (sec)", 5, 60, REFRESH_SECONDS, key="ref_sec")
    with r0[6]: st.markdown("<div style='height:28px'></div>", unsafe_allow_html=True)
    with r0[7]: fetch_btn      = st.button("⟳  FETCH DATA", use_container_width=True, type="primary", key="fetch_btn")

    side_cols = st.columns([1, 1, 6])
    with side_cols[0]: fetch_ce = st.checkbox("Fetch CE", value=True, key="fetch_ce")
    with side_cols[1]: fetch_pe = st.checkbox("Fetch PE", value=True, key="fetch_pe")

    date_str = selected_date.strftime("%Y-%m-%d")

    # Both legs on one row: L1-label | exch | under | ce-exp | pe-exp | ce-str | pe-str | gap | L2-label | exch | under | ce-exp | pe-exp | ce-str | pe-str
    legs_row = st.columns([0.25, 0.5, 0.8, 0.8, 0.8, 0.65, 0.65, 0.15, 0.25, 0.5, 0.8, 0.8, 0.8, 0.65, 0.65])
    legs_row[0].markdown("<div style='padding-top:28px;font-size:10px;font-weight:700;letter-spacing:1px;color:#dc2626;'>LEG 1</div>", unsafe_allow_html=True)
    with legs_row[1]:  sensex_exchange   = st.selectbox("Exchange",   ["BSE","NSE"],                                                           index=0, key="sx_exch")
    with legs_row[2]:  sensex_underlying = st.selectbox("Underlying",  ["SENSEX","BANKEX","NIFTY","BANKNIFTY","FINNIFTY","MIDCPNIFTY"],         index=0, key="sx_under")
    _sx_opts = get_expiries_for(sensex_exchange, sensex_underlying)
    with legs_row[3]:  sensex_ce_expiry  = expiry_selectbox("CE Expiry", _sx_opts, "sx_ce_man", "sx_ce_sel", "260312")
    with legs_row[4]:  sensex_pe_expiry  = expiry_selectbox("PE Expiry", _sx_opts, "sx_pe_man", "sx_pe_sel", "260312")
    with legs_row[5]:  sensex_ce_strike  = st.number_input("CE Strike", value=80000, step=100, key="sx_ce_str")
    with legs_row[6]:  sensex_pe_strike  = st.number_input("PE Strike", value=80000, step=100, key="sx_pe_str")
    legs_row[7].markdown("<div style='padding-top:28px;font-size:10px;color:#e2e8f0;text-align:center;'>│</div>", unsafe_allow_html=True)
    legs_row[8].markdown("<div style='padding-top:28px;font-size:10px;font-weight:700;letter-spacing:1px;color:#0284c7;'>LEG 2</div>", unsafe_allow_html=True)
    with legs_row[9]:  nifty_exchange    = st.selectbox("Exchange",   ["NSE","BSE"],                                                           index=0, key="nf_exch")
    with legs_row[10]: nifty_underlying  = st.selectbox("Underlying",  ["NIFTY","BANKNIFTY","FINNIFTY","MIDCPNIFTY","SENSEX","BANKEX"],         index=0, key="nf_under")
    _nf_opts = get_expiries_for(nifty_exchange, nifty_underlying)
    with legs_row[11]: nifty_ce_expiry   = expiry_selectbox("CE Expiry", _nf_opts, "nf_ce_man", "nf_ce_sel", "260310")
    with legs_row[12]: nifty_pe_expiry   = expiry_selectbox("PE Expiry", _nf_opts, "nf_pe_man", "nf_pe_sel", "260310")
    with legs_row[13]: nifty_ce_strike   = st.number_input("CE Strike", value=24800, step=50, key="nf_ce_str")
    with legs_row[14]: nifty_pe_strike   = st.number_input("PE Strike", value=24800, step=50, key="nf_pe_str")

    st.divider()

    # ── Symbols ──
    sym_sx_ce = build_symbol(sensex_exchange, sensex_underlying, sensex_ce_expiry, "C", int(sensex_ce_strike))
    sym_sx_pe = build_symbol(sensex_exchange, sensex_underlying, sensex_pe_expiry, "P", int(sensex_pe_strike))
    sym_nf_ce = build_symbol(nifty_exchange,  nifty_underlying,  nifty_ce_expiry,  "C", int(nifty_ce_strike))
    sym_nf_pe = build_symbol(nifty_exchange,  nifty_underlying,  nifty_pe_expiry,  "P", int(nifty_pe_strike))

    # Do not automatically fetch on the first page load.
    # The selected weekly expiry/symbols may still be settling after the
    # expiry dropdown is populated, and today's candles may not exist yet.
    # Fetch only when the user explicitly presses FETCH DATA; after a
    # successful fetch, the existing Auto Refresh block can take over.
    if fetch_btn:
        st.session_state.df = fetch_live_data(fetch_ce, fetch_pe)
    df = st.session_state.df

    if df.empty:
        st.info("👆 Set your options above and click **Fetch Data**.")
    else:
        latest   = df.iloc[-1]
        has_ce = "ce_spread" in df.columns
        has_pe = "pe_spread" in df.columns
        ce_val   = latest["ce_spread"] if has_ce else None
        pe_val   = latest["pe_spread"] if has_pe else None
        diff_val = latest["diff"] if has_ce and has_pe else None
        updated  = df.index[-1].strftime("%H:%M:%S")
        is_today = date_str == date.today().strftime("%Y-%m-%d")

        ce_delta  = ce_val - df["ce_spread"].iloc[-2] if has_ce and len(df) > 1 else 0
        pe_delta  = pe_val - df["pe_spread"].iloc[-2] if has_pe and len(df) > 1 else 0
        diff_delta= diff_val - df["diff"].iloc[-2] if has_ce and has_pe and len(df) > 1 else 0

        def delta_html(v):
            arrow = "▲" if v >= 0 else "▼"
            color = "#f87171" if v >= 0 else "#34d399"
            return f"<span style='color:{color};font-size:11px;font-family:Space Mono'>{arrow} {abs(v):.2f}</span>"

        synth_val = f"{latest['synth_ratio']:.4f}" if "synth_ratio" in df.columns and pd.notna(latest.get("synth_ratio")) else "N/A"

        st.markdown(f"""
        <div class="metrics-grid">
            {f'''<div class="metric-card card-ce"><div class="metric-badge">📈</div><div class="metric-label">CE SPREAD</div><div class="metric-value val-ce">{ce_val:+.1f}</div><div class="metric-sub">{sensex_underlying} CE − {nifty_underlying} CE &times;{multiplier} &nbsp; {delta_html(ce_delta)}</div></div>''' if has_ce else ''}
            {f'''<div class="metric-card card-pe"><div class="metric-badge">📉</div><div class="metric-label">PE SPREAD</div><div class="metric-value val-pe">{pe_val:+.1f}</div><div class="metric-sub">{sensex_underlying} PE − {nifty_underlying} PE &times;{multiplier} &nbsp; {delta_html(pe_delta)}</div></div>''' if has_pe else ''}
            {f'''<div class="metric-card card-diff"><div class="metric-badge">⚖️</div><div class="metric-label">4 LEG TOTAL</div><div class="metric-value val-diff">{diff_val:+.1f}</div><div class="metric-sub">CE + PE combined &nbsp; {delta_html(diff_delta)}</div></div>''' if has_ce and has_pe else ''}
            {f'''<div class="metric-card card-time"><div class="metric-badge">🔢</div><div class="metric-label">SYNTHETIC FUT - MULTIPLIER</div><div class="metric-value val-time">{synth_val}</div><div class="metric-sub">{'LIVE' if is_today else 'HISTORICAL'} &nbsp;·&nbsp; {updated}</div></div>''' if has_ce and has_pe else ''}
        </div>
        """, unsafe_allow_html=True)

        has_synth = "synth_ratio" in df.columns and df["synth_ratio"].notna().any()

        # Determine rows
        show_diff_active = show_diff and has_ce and has_pe
        n_rows = 1 + int(show_diff_active) + int(has_synth)
        if n_rows == 3:
            row_heights = [0.55, 0.25, 0.20]
        elif n_rows == 2:
            row_heights = [0.70, 0.30]
        else:
            row_heights = [1.0]

        fig = make_subplots(
            rows=n_rows, cols=1,
            shared_xaxes=True,
            row_heights=row_heights,
            vertical_spacing=0.04
        )

        diff_row  = 2 if show_diff_active else None
        synth_row = (3 if show_diff_active else 2) if has_synth else None

        if has_ce:
            fig.add_trace(go.Scatter(x=df.index, y=df["ce_spread"], name="CE Spread", line=dict(color="#44ff88", width=2), hovertemplate="%{x|%H:%M}<br>CE: %{y:.2f}<extra></extra>"), row=1, col=1)
        if has_pe:
            fig.add_trace(go.Scatter(x=df.index, y=df["pe_spread"], name="PE Spread", line=dict(color="#ff4444", width=2), hovertemplate="%{x|%H:%M}<br>PE: %{y:.2f}<extra></extra>"), row=1, col=1)
        fig.add_hline(y=0, line_dash="dash", line_color="#444", row=1, col=1)

        if show_diff_active:
            fig.add_trace(go.Scatter(x=df.index, y=df["diff"], name="4 Leg", line=dict(color="#ffaa00", width=2), hovertemplate="%{x|%H:%M}<br>4 Leg: %{y:.2f}<extra></extra>"), row=diff_row, col=1)
            fig.add_hline(y=0, line_dash="dash", line_color="#444", row=diff_row, col=1)
            diff_high = df["diff"].max()
            diff_low  = df["diff"].min()
            fig.add_hline(y=diff_high, line_dash="dot", line_color="#ffaa00", line_width=1, opacity=0.5,
                annotation_text=f"H: {diff_high:.0f}", annotation_position="right",
                annotation_font=dict(color="#ffaa00", size=10), row=diff_row, col=1)
            fig.add_hline(y=diff_low, line_dash="dot", line_color="#ffaa00", line_width=1, opacity=0.5,
                annotation_text=f"L: {diff_low:.0f}", annotation_position="right",
                annotation_font=dict(color="#ffaa00", size=10), row=diff_row, col=1)

        if has_synth:
            fig.add_trace(go.Scatter(
                x=df.index, y=df["synth_ratio"], name="Synthetic Fut - Multiplier",
                line=dict(color="#818cf8", width=2),
                hovertemplate="%{x|%H:%M}<br>Synth: %{y:.4f}<extra></extra>"
            ), row=synth_row, col=1)
            ratio_high = df["synth_ratio"].max()
            ratio_low  = df["synth_ratio"].min()
            fig.add_hline(y=ratio_high, line_dash="dot", line_color="#818cf8", line_width=1, opacity=0.5,
                annotation_text=f"H: {ratio_high:.4f}", annotation_position="right",
                annotation_font=dict(color="#818cf8", size=10), row=synth_row, col=1)
            fig.add_hline(y=ratio_low, line_dash="dot", line_color="#818cf8", line_width=1, opacity=0.5,
                annotation_text=f"L: {ratio_low:.4f}", annotation_position="right",
                annotation_font=dict(color="#818cf8", size=10), row=synth_row, col=1)

        fig.update_layout(
            height=580 + (120 if has_synth else 0),
            plot_bgcolor=T["plot_bg"],
            paper_bgcolor=T["plot_bg"],
            font=dict(color=T["text2"], family="Space Mono"),
            legend=dict(
                bgcolor=T["card"], bordercolor=T["card_bdr"],
                borderwidth=1, font=dict(size=11),
                orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1
            ),
            hovermode="x unified",
            margin=dict(l=10, r=10, t=10, b=10),
            xaxis=dict(gridcolor=T["grid"], tickfont=dict(size=10)),
            yaxis=dict(gridcolor=T["grid"], title="Spread (₹)", tickfont=dict(size=10)),
            hoverlabel=dict(bgcolor=T["card"], bordercolor=T["card_bdr"], font=dict(color=T["text"])),
        )
        if show_diff_active:
            fig.update_yaxes(gridcolor=T["grid"], title_text="4 Leg", tickfont=dict(size=10), row=diff_row, col=1)
            fig.update_xaxes(gridcolor=T["grid"], tickfont=dict(size=10), row=diff_row, col=1)


        if has_synth:
            fig.update_yaxes(gridcolor=T["grid"], title_text="Synthetic Fut - Multiplier", tickfont=dict(size=10), row=synth_row, col=1)
            fig.update_xaxes(gridcolor=T["grid"], tickfont=dict(size=10), row=synth_row, col=1)

        st.plotly_chart(fig, use_container_width=True)
        if st.session_state.get("spot_debug"):
            st.warning(f"⚠️ Spot debug: {st.session_state['spot_debug']}")



    # ─────────────────────────────────────────────

# AUTO REFRESH — DEFERRED
# ─────────────────────────────────────────────
# Previously this block called st.rerun() inline. That halted script execution
# BEFORE `with tab5:` (below) could render, leaving Tab 5 permanently blank
# once Tab 1 had fetched data with Auto Refresh on. Now we just flag it and
# perform the rerun at the very END of the script.

if auto_refresh and date_str == date.today().strftime("%Y-%m-%d") and not df.empty:
    st.session_state["_main_rerun_pending"] = True


# ─────────────────────────────────────────────
# TAB 5 — MCX SPREAD

# ─────────────────────────────────────────────
# TAB 5 — MCX SPREAD DASHBOARD
# ─────────────────────────────────────────────

MCX_UNDERLYINGS_BIG  = ["SILVER", "GOLD", "CRUDEOIL", "NATURALGAS"]
MCX_UNDERLYINGS_MINI = ["SILVERM", "GOLDM", "CRUDEOILM", "NATURALGASM"]
MCX_UNDERLYINGS_ALL  = MCX_UNDERLYINGS_BIG + MCX_UNDERLYINGS_MINI

# Big-contract → mini-contract pairing for the auto-pair toggle.
MCX_BIG_TO_MINI = {
    "SILVER":     "SILVERM",
    "GOLD":       "GOLDM",
    "CRUDEOIL":   "CRUDEOILM",
    "NATURALGAS": "NATURALGASM",
}

# Typical strike & step per MCX commodity — used to seed the strike inputs sensibly.
# Big & mini share the same underlying price, so strike defaults are identical.
MCX_STRIKE_DEFAULTS = {
    "SILVER":      (235000, 5000),
    "SILVERM":     (235000, 5000),
    "GOLD":        (140000, 1000),
    "GOLDM":       (140000, 1000),
    "CRUDEOIL":    (6600,  50),
    "CRUDEOILM":   (6600,  50),
    "NATURALGAS":  (300,   5),
    "NATURALGASM": (300,   5),
}

with tab5:
    # ── PROOF-OF-LIFE BANNER ─────────────────────────────────────────────
    # If you see this banner, the Tab 5 code block IS running.
    # If you do NOT see this banner, the whole tab is failing to render
    # (Streamlit error, indentation issue, or you're looking at the wrong tab).
    import datetime as _dt
    st.markdown(
        f"<div style='background:#fef3c7;border:2px solid #f59e0b;"
        f"padding:8px 12px;border-radius:6px;margin:0 0 10px 0;"
        f"font-family:monospace;font-size:12px;color:#92400e;'>"
        f"✅ <b>TAB 5 IS RENDERING</b> &nbsp;·&nbsp; "
        f"rerun at {_dt.datetime.now().strftime('%H:%M:%S')} "
        f"·&nbsp; if you see this, the code block is alive."
        f"</div>",
        unsafe_allow_html=True,
    )

    # ── Diagnostic log: must come FIRST so it survives any later exception ──
    _mcx_logs = []
    def _mcxlog(msg):
        line = str(msg)
        _mcx_logs.append(line)
        try:
            print(f"[MCX] {line}", flush=True)
        except Exception:
            pass

    _mcxlog(f"── tab5 render start · today={date.today().isoformat()} ──")

    # Collapsible diagnostic log — closed by default. Click to expand.
    # Lives inside an st.empty() so we can rewrite the whole expander on every
    # _refresh_log_top() call as more entries accumulate.
    _mcx_log_slot = st.empty()
    with _mcx_log_slot.container():
        with st.expander("🪵 MCX Diagnostic Log", expanded=False):
            st.code("(MCX log — will update as the tab renders)", language="text")

    st.markdown(
        "<div style='font-size:10px;font-weight:700;letter-spacing:1.5px;"
        "text-transform:uppercase;color:#64748b;margin-bottom:4px;'>⚙ MCX Settings</div>",
        unsafe_allow_html=True,
    )

    def _refresh_log_top():
        with _mcx_log_slot.container():
            with st.expander("🪵 MCX Diagnostic Log", expanded=False):
                st.code(
                    "\n".join(_mcx_logs) if _mcx_logs else "(no log entries)",
                    language="text",
                )

    # ── Top control row ──
    mcx_r0 = st.columns([1.1, 0.9, 0.9, 0.9, 1.0, 1.4])
    with mcx_r0[0]: mcx_date     = st.date_input("Date",          value=default_date,            key="mcx_date")
    with mcx_r0[1]: mcx_interval = st.selectbox("Interval (min)", [1, 3, 5, 10, 15, 30, 60], index=2, key="mcx_interval")
    with mcx_r0[2]: mcx_auto     = st.checkbox("Auto Refresh",    value=False,                   key="mcx_auto_ref")
    with mcx_r0[3]: mcx_ref_secs = st.slider("Refresh (sec)",     5, 60, REFRESH_SECONDS,        key="mcx_ref_sec")
    with mcx_r0[4]: mcx_pair_mini = st.checkbox(
        "🔗 Pair Mini", value=True, key="mcx_pair_mini",
        help="When ON, LEG 2 is auto-set to the MINI of LEG 1 (e.g., SILVER → SILVERM). "
             "When OFF, LEG 2 can be any of the 8 contracts."
    )
    with mcx_r0[5]: mcx_fetch_btn = st.button("⟳  FETCH MCX DATA", use_container_width=True, type="primary", key="mcx_fetch_btn")

    mcx_side_cols = st.columns([1, 1, 6])
    with mcx_side_cols[0]: mcx_fetch_ce = st.checkbox("Fetch CE", value=True, key="mcx_fetch_ce")
    with mcx_side_cols[1]: mcx_fetch_pe = st.checkbox("Fetch PE", value=True, key="mcx_fetch_pe")

    mcx_date_str = mcx_date.strftime("%Y-%m-%d")

    # ── Leg configuration row — exchange fixed to MCX for both legs ──
    mcx_legs = st.columns([0.2, 0.75, 0.75, 0.75, 0.65, 0.65,
                            0.12,
                            0.2, 0.75, 0.75, 0.75, 0.65, 0.65])

    # --- LEG 1 ---
    mcx_legs[0].markdown(
        "<div style='padding-top:26px;font-size:10px;font-weight:700;"
        "letter-spacing:1px;color:#dc2626;'>LEG 1<br>"
        "<span style='color:#f59e0b;font-size:9px;'>MCX</span></div>",
        unsafe_allow_html=True,
    )
    with mcx_legs[1]:
        # LEG 1 is always one of the BIG contracts. (The mini sits in LEG 2.)
        mcx_l1_under = st.selectbox("Underlying", MCX_UNDERLYINGS_ALL, index=0, key="mcx_l1_under")

    # Expiries via the existing get_expiries_for — it already handles MCX:CRUDEOIL-INDEX
    _mcx_l1_opts = get_expiries_for("MCX", mcx_l1_under)
    _l1_sym = _UNDERLYING_SYM.get(mcx_l1_under.upper(), f"MCX:{mcx_l1_under}-INDEX")
    _mcxlog(f"LEG1 underlying={mcx_l1_under} (chain-symbol={_l1_sym}) → "
            f"{len(_mcx_l1_opts)} expiries: {list(_mcx_l1_opts.keys())[:6]}")
    _refresh_log_top()

    with mcx_legs[2]:
        mcx_l1_ce_exp = expiry_selectbox(
            "CE Expiry", _mcx_l1_opts, "mcx_l1_ce_man", "mcx_l1_ce_sel", ""
        )
    with mcx_legs[3]:
        mcx_l1_pe_exp = expiry_selectbox(
            "PE Expiry", _mcx_l1_opts, "mcx_l1_pe_man", "mcx_l1_pe_sel", ""
        )
    _l1_def, _l1_step = MCX_STRIKE_DEFAULTS.get(mcx_l1_under, (5000, 50))
    with mcx_legs[4]:
        mcx_l1_ce_str = st.number_input(
            "CE Strike", value=_l1_def, step=_l1_step, key=f"mcx_l1_ce_str_{mcx_l1_under}"
        )
    with mcx_legs[5]:
        mcx_l1_pe_str = st.number_input(
            "PE Strike", value=_l1_def, step=_l1_step, key=f"mcx_l1_pe_str_{mcx_l1_under}"
        )

    # divider
    mcx_legs[6].markdown(
        "<div style='padding-top:26px;font-size:10px;color:#e2e8f0;text-align:center;'>│</div>",
        unsafe_allow_html=True,
    )

    # --- LEG 2 ---
    mcx_legs[7].markdown(
        "<div style='padding-top:26px;font-size:10px;font-weight:700;"
        "letter-spacing:1px;color:#0284c7;'>LEG 2<br>"
        "<span style='color:#f59e0b;font-size:9px;'>MCX</span></div>",
        unsafe_allow_html=True,
    )
    with mcx_legs[8]:
        if mcx_pair_mini:
            # Auto-paired: LEG 2 is forced to the MINI of LEG 1.
            mcx_l2_under = MCX_BIG_TO_MINI.get(mcx_l1_under, MCX_UNDERLYINGS_MINI[0])
            st.markdown(
                "<div style='font-size:11px;color:#64748b;'>Underlying</div>"
                f"<div style='padding:6px 0 0 0;font-size:14px;font-weight:600;color:#0284c7;'>"
                f"🔗 {mcx_l2_under} <span style='font-size:9px;color:#94a3b8;'>(auto)</span></div>",
                unsafe_allow_html=True,
            )
        else:
            # Free pick from any of the 8 (big + mini).
            mcx_l2_under = st.selectbox(
                "Underlying", MCX_UNDERLYINGS_ALL,
                index=MCX_UNDERLYINGS_ALL.index(MCX_BIG_TO_MINI.get(mcx_l1_under, MCX_UNDERLYINGS_MINI[0])),
                key="mcx_l2_under_free",
            )

    _mcx_l2_opts = get_expiries_for("MCX", mcx_l2_under)
    _l2_sym = _UNDERLYING_SYM.get(mcx_l2_under.upper(), f"MCX:{mcx_l2_under}-INDEX")
    _mcxlog(f"LEG2 underlying={mcx_l2_under} (chain-symbol={_l2_sym}) → "
            f"{len(_mcx_l2_opts)} expiries: {list(_mcx_l2_opts.keys())[:6]}")
    _refresh_log_top()

    with mcx_legs[9]:
        mcx_l2_ce_exp = expiry_selectbox(
            "CE Expiry", _mcx_l2_opts, "mcx_l2_ce_man", "mcx_l2_ce_sel", ""
        )
    with mcx_legs[10]:
        mcx_l2_pe_exp = expiry_selectbox(
            "PE Expiry", _mcx_l2_opts, "mcx_l2_pe_man", "mcx_l2_pe_sel", ""
        )
    _l2_def, _l2_step = MCX_STRIKE_DEFAULTS.get(mcx_l2_under, (5000, 50))
    with mcx_legs[11]:
        mcx_l2_ce_str = st.number_input(
            "CE Strike", value=_l2_def, step=_l2_step, key=f"mcx_l2_ce_str_{mcx_l2_under}"
        )
    with mcx_legs[12]:
        mcx_l2_pe_str = st.number_input(
            "PE Strike", value=_l2_def, step=_l2_step, key=f"mcx_l2_pe_str_{mcx_l2_under}"
        )

    # ── LEG 2 multiplier row ──
    # spread_CE = L1_CE − (CE_ratio × L2_CE);   spread_PE = L1_PE − (PE_ratio × L2_PE)
    # Recomputed on every render — change the ratio and the chart updates without re-fetching.
    mcx_ratio_row = st.columns([0.2, 4.5, 1, 1, 0.5])
    mcx_ratio_row[0].markdown(
        "<div style='padding-top:30px;font-size:10px;font-weight:700;"
        "letter-spacing:1px;color:#0284c7;'>⚖<br>L2</div>",
        unsafe_allow_html=True,
    )
    mcx_ratio_row[1].markdown(
        f"<div style='padding-top:30px;font-size:11px;color:#64748b;'>"
        f"Spread CE = <b style='color:#059669;'>{mcx_l1_under} CE</b> − "
        f"<b style='color:#0284c7;'>CE&nbsp;Ratio × {mcx_l2_under} CE</b><br>"
        f"Spread PE = <b style='color:#dc2626;'>{mcx_l1_under} PE</b> − "
        f"<b style='color:#0284c7;'>PE&nbsp;Ratio × {mcx_l2_under} PE</b>"
        f"</div>",
        unsafe_allow_html=True,
    )
    with mcx_ratio_row[2]:
        mcx_l2_ce_ratio = st.number_input(
            "CE Ratio", value=1.00, step=0.05, min_value=0.0,
            format="%.2f", key="mcx_l2_ce_ratio",
            help="Multiplier applied to LEG 2 CE before subtracting from LEG 1 CE.",
        )
    with mcx_ratio_row[3]:
        mcx_l2_pe_ratio = st.number_input(
            "PE Ratio", value=1.00, step=0.05, min_value=0.0,
            format="%.2f", key="mcx_l2_pe_ratio",
            help="Multiplier applied to LEG 2 PE before subtracting from LEG 1 PE.",
        )
    _mcxlog(f"Ratios → CE={mcx_l2_ce_ratio} PE={mcx_l2_pe_ratio}")

    st.divider()

    # ── Show which symbols will be built (debug info — hidden unless expiry available) ──
    _l1_ce_exp_ok = bool(mcx_l1_ce_exp and mcx_l1_ce_exp.strip())
    _l1_pe_exp_ok = bool(mcx_l1_pe_exp and mcx_l1_pe_exp.strip())
    _l2_ce_exp_ok = bool(mcx_l2_ce_exp and mcx_l2_ce_exp.strip())
    _l2_pe_exp_ok = bool(mcx_l2_pe_exp and mcx_l2_pe_exp.strip())
    _all_exp_ok = (
        (not mcx_fetch_ce or (_l1_ce_exp_ok and _l2_ce_exp_ok))
        and (not mcx_fetch_pe or (_l1_pe_exp_ok and _l2_pe_exp_ok))
    )
    _mcxlog(f"Expiry selections → L1 CE={mcx_l1_ce_exp!r} PE={mcx_l1_pe_exp!r} | "
            f"L2 CE={mcx_l2_ce_exp!r} PE={mcx_l2_pe_exp!r}")
    _mcxlog(f"All expiries OK? {_all_exp_ok} "
            f"(L1CE={_l1_ce_exp_ok} L1PE={_l1_pe_exp_ok} L2CE={_l2_ce_exp_ok} L2PE={_l2_pe_exp_ok})")

    if _all_exp_ok:
        _sym_l1_ce = build_symbol("MCX", mcx_l1_under, mcx_l1_ce_exp, "C", int(mcx_l1_ce_str))
        _sym_l1_pe = build_symbol("MCX", mcx_l1_under, mcx_l1_pe_exp, "P", int(mcx_l1_pe_str))
        _sym_l2_ce = build_symbol("MCX", mcx_l2_under, mcx_l2_ce_exp, "C", int(mcx_l2_ce_str))
        _sym_l2_pe = build_symbol("MCX", mcx_l2_under, mcx_l2_pe_exp, "P", int(mcx_l2_pe_str))
        st.markdown(
            f"<div style='font-size:10px;color:#64748b;font-family:monospace;margin-bottom:6px;'>"
            f"Symbols: "
            f"<span style='color:#059669;'>{_sym_l1_ce}</span> · "
            f"<span style='color:#dc2626;'>{_sym_l1_pe}</span> &nbsp;|&nbsp; "
            f"<span style='color:#0284c7;'>{_sym_l2_ce}</span> · "
            f"<span style='color:#0284c7;'>{_sym_l2_pe}</span>"
            f"</div>",
            unsafe_allow_html=True,
        )
    else:
        st.info("⏳ Waiting for expiry data from Fyers… Select underlying and expiry will populate automatically.")

    # ── Fetch on button click ONLY (no auto-fetch on empty) ──
    def _fetch_mcx_data():
        _mcxlog("── FETCH started ──")
        if not mcx_fetch_ce and not mcx_fetch_pe:
            st.warning("Select CE, PE, or both before fetching MCX data.")
            return pd.DataFrame()
        if not _all_exp_ok:
            _mcxlog("ABORT: expiries not all set.")
            st.warning("⚠️ Expiry not set. Please wait for expiry dropdown to populate.")
            return pd.DataFrame()
        fyers = get_fyers_client()
        if fyers is None:
            _mcxlog("ABORT: get_fyers_client() returned None (login/token failure).")
            return pd.DataFrame()
        _mcxlog("Fyers client OK.")
        sym_l1_ce = build_symbol("MCX", mcx_l1_under, mcx_l1_ce_exp, "C", int(mcx_l1_ce_str))
        sym_l1_pe = build_symbol("MCX", mcx_l1_under, mcx_l1_pe_exp, "P", int(mcx_l1_pe_str))
        sym_l2_ce = build_symbol("MCX", mcx_l2_under, mcx_l2_ce_exp, "C", int(mcx_l2_ce_str))
        sym_l2_pe = build_symbol("MCX", mcx_l2_under, mcx_l2_pe_exp, "P", int(mcx_l2_pe_str))
        _mcxlog(f"Symbols built: {sym_l1_ce} | {sym_l1_pe} | {sym_l2_ce} | {sym_l2_pe}")
        _mcxlog(f"Fetching candles: interval={mcx_interval} date={mcx_date_str}")
        with st.spinner("Fetching MCX option data from Fyers…"):
            df_l1_ce = fetch_candles(fyers, sym_l1_ce, mcx_interval, mcx_date_str) if mcx_fetch_ce else pd.DataFrame()
            df_l1_pe = fetch_candles(fyers, sym_l1_pe, mcx_interval, mcx_date_str) if mcx_fetch_pe else pd.DataFrame()
            df_l2_ce = fetch_candles(fyers, sym_l2_ce, mcx_interval, mcx_date_str) if mcx_fetch_ce else pd.DataFrame()
            df_l2_pe = fetch_candles(fyers, sym_l2_pe, mcx_interval, mcx_date_str) if mcx_fetch_pe else pd.DataFrame()
        _mcxlog(f"Rows returned → L1CE={len(df_l1_ce)} L1PE={len(df_l1_pe)} "
                f"L2CE={len(df_l2_ce)} L2PE={len(df_l2_pe)}")
        requested = ([(sym_l1_ce, df_l1_ce), (sym_l2_ce, df_l2_ce)] if mcx_fetch_ce else []) + ([(sym_l1_pe, df_l1_pe), (sym_l2_pe, df_l2_pe)] if mcx_fetch_pe else [])
        missing = [n for n, d in requested if d.empty]
        if missing:
            _mcxlog(f"ABORT: empty data for {missing}")
            st.warning(f"⚠️ No data returned for: `{'` | `'.join(missing)}`")
            return pd.DataFrame()
        for _d in [d for _, d in requested]:
            _d.drop_duplicates(keep="last", inplace=True)
        active_frames = [d for _, d in requested]
        active_frames = [d[~d.index.duplicated(keep="last")] for d in active_frames]
        common = active_frames[0].index
        for frame in active_frames[1:]:
            common = common.intersection(frame.index)
        _mcxlog(f"Common timestamps across selected series: {len(common)}")
        if common.empty:
            _mcxlog("ABORT: no overlapping timestamps.")
            st.warning("⚠️ No overlapping timestamps across all 4 series.")
            return pd.DataFrame()
        data = {}
        if mcx_fetch_ce:
            data.update({"l1_ce": df_l1_ce["close"].reindex(common), "l2_ce": df_l2_ce["close"].reindex(common)})
        if mcx_fetch_pe:
            data.update({"l1_pe": df_l1_pe["close"].reindex(common), "l2_pe": df_l2_pe["close"].reindex(common)})
        out = pd.DataFrame(data).dropna()
        # Spreads are applied at render-time (so ratio edits redraw instantly).
        _mcxlog(f"SUCCESS: built raw frame with {len(out)} rows (ratios applied at render).")
        return out

    _mcxlog(f"Fetch button pressed? {bool(mcx_fetch_btn)}")
    if mcx_fetch_btn:
        st.session_state.df_mcx = _fetch_mcx_data()

    df_mcx = st.session_state.df_mcx
    _mcxlog(f"df_mcx in session_state: {len(df_mcx)} rows (empty={df_mcx.empty})")

    # ── Apply ratios at render-time so the chart redraws when CE/PE Ratio changes,
    # without re-hitting the Fyers API.
    if not df_mcx.empty:
        df_mcx = df_mcx.copy()
        if {"l1_ce", "l2_ce"}.issubset(df_mcx.columns):
            df_mcx["ce_spread"] = df_mcx["l1_ce"] - df_mcx["l2_ce"] * mcx_l2_ce_ratio
        if {"l1_pe", "l2_pe"}.issubset(df_mcx.columns):
            df_mcx["pe_spread"] = df_mcx["l1_pe"] - df_mcx["l2_pe"] * mcx_l2_pe_ratio

    # ── Results ──
    if df_mcx.empty:
        if not mcx_fetch_btn:
            st.info("👆 Select underlyings + strikes above, then click **Fetch MCX Data**.")
    else:
        latest_mcx   = df_mcx.iloc[-1]
        mcx_has_ce = "ce_spread" in df_mcx.columns
        mcx_has_pe = "pe_spread" in df_mcx.columns
        mcx_ce_val   = latest_mcx["ce_spread"] if mcx_has_ce else None
        mcx_pe_val   = latest_mcx["pe_spread"] if mcx_has_pe else None
        mcx_updated  = df_mcx.index[-1].strftime("%H:%M:%S")
        mcx_ce_delta = mcx_ce_val - df_mcx["ce_spread"].iloc[-2] if mcx_has_ce and len(df_mcx) > 1 else 0
        mcx_pe_delta = mcx_pe_val - df_mcx["pe_spread"].iloc[-2] if mcx_has_pe and len(df_mcx) > 1 else 0

        def _mcx_arrow(v):
            arrow = "▲" if v >= 0 else "▼"
            color = "#f87171" if v >= 0 else "#34d399"
            return f"<span style='color:{color};font-size:11px;font-family:\"Space Mono\",monospace;'>{arrow} {abs(v):.2f}</span>"

        # ── Metrics show only the side(s) fetched ──
        _mcx_cards = []
        if mcx_has_ce:
            _mcx_cards.append(f'<div class="metric-card card-ce"><div class="metric-badge">📈</div><div class="metric-label">CE SPREAD</div><div class="metric-value val-ce">{mcx_ce_val:+.2f}</div><div class="metric-sub">{mcx_l1_under} CE &minus; {mcx_l2_ce_ratio:g}×{mcx_l2_under} CE &nbsp; {_mcx_arrow(mcx_ce_delta)}</div></div>')
        if mcx_has_pe:
            _mcx_cards.append(f'<div class="metric-card card-pe"><div class="metric-badge">📉</div><div class="metric-label">PE SPREAD</div><div class="metric-value val-pe">{mcx_pe_val:+.2f}</div><div class="metric-sub">{mcx_l1_under} PE &minus; {mcx_l2_pe_ratio:g}×{mcx_l2_under} PE &nbsp; {_mcx_arrow(mcx_pe_delta)}</div></div>')
        _mcx_cards.append(f'<div class="metric-card card-time"><div class="metric-badge">🕐</div><div class="metric-label">LAST UPDATE</div><div class="metric-value val-time">{mcx_updated}</div><div class="metric-sub">{"LIVE" if mcx_date_str == date.today().strftime("%Y-%m-%d") else "HISTORICAL"} &nbsp;&middot;&nbsp; {len(df_mcx)} candles</div></div>')
        st.markdown(f'<div class="metrics-grid" style="grid-template-columns:repeat({len(_mcx_cards)},minmax(0,1fr));">{"".join(_mcx_cards)}</div>', unsafe_allow_html=True)

        # ── Two separate chart sub-tabs ──
        _mcx_ct_ce, _mcx_ct_pe = st.tabs(["📈 CE Spread Chart", "📉 PE Spread Chart"])

        def _mcx_layout(fig, title, height=480):
            fig.update_layout(
                title=dict(text=title, font=dict(size=12, color=T["text2"]), x=0),
                height=height,
                plot_bgcolor=T["plot_bg"], paper_bgcolor=T["plot_bg"],
                font=dict(color=T["text2"], family="Space Mono"),
                hovermode="x unified",
                margin=dict(l=10, r=10, t=40, b=10),
                legend=dict(
                    bgcolor=T["card"], bordercolor=T["card_bdr"], borderwidth=1,
                    orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1,
                ),
                xaxis=dict(
                    gridcolor=T["grid"], tickfont=dict(size=10),
                    showspikes=True, spikemode="across",
                    spikecolor=T["text3"], spikethickness=1, spikedash="dot",
                ),
                yaxis=dict(
                    gridcolor=T["grid"], title="Spread (₹)", tickfont=dict(size=10),
                    showspikes=True, spikemode="across",
                    spikecolor=T["text3"], spikethickness=1, spikedash="dot",
                ),
                hoverlabel=dict(
                    bgcolor=T["card"], bordercolor=T["card_bdr"], font=dict(color=T["text"])
                ),
            )

        def _mcx_hlines(fig, series, color):
            h, l = series.max(), series.min()
            fig.add_hline(y=0, line_dash="dash", line_color="#555")
            fig.add_hline(
                y=h, line_dash="dot", line_color=color, line_width=1, opacity=0.65,
                annotation_text=f"H: {h:.2f}", annotation_position="right",
                annotation_font=dict(color=color, size=10),
            )
            fig.add_hline(
                y=l, line_dash="dot", line_color=color, line_width=1, opacity=0.65,
                annotation_text=f"L: {l:.2f}", annotation_position="right",
                annotation_font=dict(color=color, size=10),
            )

        _ce_label = f"{mcx_l1_under} CE − {mcx_l2_ce_ratio:g}×{mcx_l2_under} CE"
        _pe_label = f"{mcx_l1_under} PE − {mcx_l2_pe_ratio:g}×{mcx_l2_under} PE"

        with _mcx_ct_ce:
            if mcx_has_ce:
                fig_ce = go.Figure()
                fig_ce.add_trace(go.Scatter(
                    x=df_mcx.index, y=df_mcx["ce_spread"],
                    name=_ce_label,
                    line=dict(color="#44ff88", width=2.5),
                    fill="tozeroy", fillcolor="rgba(68,255,136,0.07)",
                    hovertemplate="%{x|%H:%M}<br>CE Spread: %{y:.2f}<extra></extra>",
                ))
                _mcx_hlines(fig_ce, df_mcx["ce_spread"], "#44ff88")
                _mcx_layout(fig_ce, f"MCX CE Spread — {_ce_label}")
                st.plotly_chart(fig_ce, use_container_width=True)

                with st.expander("📋 CE Spread Data (last 20 candles)"):
                    _d_ce = pd.DataFrame({
                        f"L1 {mcx_l1_under} CE ({mcx_l1_ce_exp})":               df_mcx["l1_ce"].astype(float),
                        f"L2 {mcx_l2_under} CE ({mcx_l2_ce_exp})":                df_mcx["l2_ce"].astype(float),
                        f"L2×{mcx_l2_ce_ratio:g}":                                (df_mcx["l2_ce"] * mcx_l2_ce_ratio).astype(float),
                        "CE Spread":                                              df_mcx["ce_spread"].astype(float),
                    }).tail(20).round(2)
                    _d_ce.index = _d_ce.index.strftime("%H:%M")
                    # Avoid pandas Styler — PyArrow on Python 3.14 fails on Styler's
                    # internal display dataframe even when the source columns are unique.
                    st.dataframe(_d_ce, use_container_width=True)

            else:
                st.info("Fetch CE to display this side.")

        with _mcx_ct_pe:
            if mcx_has_pe:
                fig_pe = go.Figure()
                fig_pe.add_trace(go.Scatter(
                    x=df_mcx.index, y=df_mcx["pe_spread"],
                    name=_pe_label,
                    line=dict(color="#ff4444", width=2.5),
                    fill="tozeroy", fillcolor="rgba(255,68,68,0.07)",
                    hovertemplate="%{x|%H:%M}<br>PE Spread: %{y:.2f}<extra></extra>",
                ))
                _mcx_hlines(fig_pe, df_mcx["pe_spread"], "#ff4444")
                _mcx_layout(fig_pe, f"MCX PE Spread — {_pe_label}")
                st.plotly_chart(fig_pe, use_container_width=True)

                with st.expander("📋 PE Spread Data (last 20 candles)"):
                    _d_pe = pd.DataFrame({
                        f"L1 {mcx_l1_under} PE ({mcx_l1_pe_exp})":               df_mcx["l1_pe"].astype(float),
                        f"L2 {mcx_l2_under} PE ({mcx_l2_pe_exp})":                df_mcx["l2_pe"].astype(float),
                        f"L2×{mcx_l2_pe_ratio:g}":                                (df_mcx["l2_pe"] * mcx_l2_pe_ratio).astype(float),
                        "PE Spread":                                              df_mcx["pe_spread"].astype(float),
                    }).tail(20).round(2)
                    _d_pe.index = _d_pe.index.strftime("%H:%M")
                    st.dataframe(_d_pe, use_container_width=True)

            else:
                st.info("Fetch PE to display this side.")

    _mcxlog("── tab5 render end ──")
    _refresh_log_top()

    # ── MCX Auto Refresh — flag for deferred rerun ──
    if mcx_auto and mcx_date_str == date.today().strftime("%Y-%m-%d") and not df_mcx.empty:
        st.session_state["_mcx_rerun_pending"] = True


# ─────────────────────────────────────────────
# DEFERRED AUTO-REFRESH — runs AFTER all tabs have rendered.
# Tab 1 / Tab 3 / Tab 5 each set a *_rerun_pending flag in session_state.
# We honor them here so no tab can short-circuit the rendering of another.
# ─────────────────────────────────────────────

_any_refresh = (
    st.session_state.pop("_main_rerun_pending", False)
    or st.session_state.pop("_mcx_rerun_pending", False)
)
if _any_refresh:
    # Sleep once for the *shortest* configured interval (refresh_secs from Tab 1
    # is the canonical one), then refetch live tab-1 data and rerun.
    try:
        time.sleep(refresh_secs)
    except Exception:
        time.sleep(5)
    try:
        st.session_state.df = fetch_live_data(fetch_ce, fetch_pe)
    except Exception:
        pass
    st.rerun()
