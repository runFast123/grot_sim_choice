import os
import io
import csv
import json
import time
import base64
import datetime
import ipaddress
import re
import tempfile
import threading
import html as html_lib
import functools
import hashlib
import requests
from flask import Flask, request, jsonify, send_from_directory
from flask_cors import CORS

# Avoid importing choice_api.__init__ eagerly: it pulls in pandas/numpy via
# indicators.py, which stalls startup and inflates serverless cold starts.
HAS_CHOICE_PKG = False
BASE_URL_OMNE = "https://finxomne.choiceindia.com"
BASE_URL_FINX = "https://finx.choiceindia.com"

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
INDEX_FILE = "index.html"
app = Flask(__name__, static_folder=BASE_DIR)
CORS(app)

SESSION_FILE = os.path.join(BASE_DIR, ".choice_session.json")
SECRETS_FILE = os.path.join(BASE_DIR, "secrets.json")
DEFAULT_BASE_URL = BASE_URL_OMNE

# Choice sessions follow the Indian trading day, so "today" is always IST --
# never the host clock (Vercel runs on UTC, five and a half hours behind).
IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30), "IST")


def ist_now():
    return datetime.datetime.now(IST)


def ist_today():
    return ist_now().date().isoformat()

# Only these files may be served by the static catch-all route. Everything else
# (server.py, secrets.json, .choice_session.json, *.log, ...) stays private.
PUBLIC_STATIC_EXTENSIONS = {".html", ".css", ".js", ".mjs", ".map", ".svg", ".png", ".jpg", ".jpeg", ".gif", ".ico", ".webp", ".woff", ".woff2", ".ttf", ".csv"}
PRIVATE_STATIC_NAMES = {"secrets.json", "server.py", "requirements.txt", "vercel.json"}

# In-memory session store & client
scrip_master = None
scrip_master_error = ""
scrip_master_load_seconds = None
# Held while a download runs, so concurrent requests wait for one download
# instead of each starting their own.
scrip_master_lock = threading.Lock()
choice_client = None

# Vercel / AWS Lambda freeze the process between requests, so a background
# thread started in one request never finishes on its own there. Requests that
# need the contract list load it themselves (or wait for the load in progress).
IS_SERVERLESS = bool(os.environ.get("VERCEL") or os.environ.get("AWS_LAMBDA_FUNCTION_NAME"))
# How long a request that needs the contract list waits for it to load.
SCRIP_MASTER_WAIT_SECONDS = float(os.environ.get("SCRIP_MASTER_WAIT_SECONDS", "50"))
SCRIP_MASTER_URL = "https://scripmaster.choiceindia.com/scripmaster/SCRIP_MASTER_{date}.csv"
# Columns the app reads. The CSV has ~24; keeping these cuts memory and parse time.
SCRIP_COLUMNS = ("Exchange", "Segment", "Token", "UnderlyingToken", "Symbol", "SecName", "SecDesc",
                 "Series", "Instrument", "Expiry", "OptionType", "StrikePrice", "PriceDivisor",
                 "MarketLot", "PriceUnit", "QtyUnit")


def scrip_master_loading():
    return scrip_master_lock.locked()


class ChoiceScripMaster:
    """
    Pandas-free Choice Scrip Master: downloads the day's CSV (in parallel byte
    ranges when the server allows it), keeps only the columns the app uses and
    indexes futures/options by (segment, symbol) so lookups do not scan all
    ~155k rows. Falls back to the newest copy cached on disk when Choice's
    server cannot be reached.
    """

    CACHE_PREFIX = "choice_scrip_master_"

    def __init__(self):
        self.all_rows = []
        self.by_symbol = {}
        self.is_loaded = False
        self.loaded_date = ""      # date in the CSV's file name, e.g. 08Dec2026
        self.loaded_on = None      # local date this copy was loaded
        self.last_error = ""
        self.from_stale_cache = False

    def _cache_path(self, date_str):
        return os.path.join(tempfile.gettempdir(), f"{self.CACHE_PREFIX}{date_str}.csv")

    def _parse_text(self, csv_text):
        reader = csv.reader(io.StringIO(csv_text))
        try:
            header = [h.strip() for h in next(reader)]
        except StopIteration:
            return []
        cols = [(name, header.index(name)) for name in SCRIP_COLUMNS if name in header]
        if "Token" not in header:
            return []
        token_at = header.index("Token")
        rows = []
        for rec in reader:
            if len(rec) <= token_at or not rec[token_at].strip():
                continue
            width = len(rec)
            rows.append({name: (rec[i].strip() if i < width else "") for name, i in cols})
        return rows

    def _use(self, rows, date_str):
        index = {}
        for row in rows:
            instrument = row.get("Instrument", "").upper()
            if instrument.startswith("FUT") or instrument in OPTION_INSTRUMENTS:
                key = (row.get("Segment", ""), row.get("Symbol", "").upper())
                index.setdefault(key, []).append(row)
        self.all_rows = rows
        self.by_symbol = index
        self.loaded_date = date_str
        self.loaded_on = datetime.date.today()
        self.is_loaded = True

    def is_stale(self):
        """Loaded on an earlier day, so it misses today's new contracts."""
        return bool(self.is_loaded and (self.from_stale_cache or self.loaded_on != datetime.date.today()))

    def _download(self, url):
        """Return the file's bytes, or None on 404. Parallel ranges when possible."""
        headers = {"User-Agent": "Mozilla/5.0"}
        size = 0
        try:
            head = requests.head(url, headers=headers, timeout=(5, 10))
            if head.status_code == 404:
                return None
            if head.ok and "bytes" in head.headers.get("Accept-Ranges", ""):
                size = int(head.headers.get("Content-Length") or 0)
        except (requests.RequestException, ValueError):
            size = 0

        if size > 4_000_000:
            parts = 6
            step = size // parts + 1
            ranges = [(i, min(i + step, size) - 1) for i in range(0, size, step)]
            chunks = [None] * len(ranges)

            def grab(n, start, end):
                r = requests.get(url, headers=dict(headers, Range=f"bytes={start}-{end}"), timeout=(5, 40))
                if r.status_code == 206 and len(r.content) == end - start + 1:
                    chunks[n] = r.content

            threads = [threading.Thread(target=grab, args=(n, s, e), daemon=True) for n, (s, e) in enumerate(ranges)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(45)
            if all(c is not None for c in chunks):
                return b"".join(chunks)
            # Any part failed: fall through to one plain download.

        resp = requests.get(url, headers=headers, timeout=(5, 60))
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.content

    def _read_cache(self, path):
        try:
            if os.path.exists(path) and os.path.getsize(path) > 100_000:
                with open(path, "r", encoding="utf-8", errors="ignore") as f:
                    return self._parse_text(f.read())
        except Exception:
            pass
        return []

    def fetch(self):
        self.last_error = ""
        now = datetime.datetime.now()
        for days_back in range(3):
            date_str = (now - datetime.timedelta(days=days_back)).strftime("%d%b%Y")
            cache_file = self._cache_path(date_str)

            rows = self._read_cache(cache_file)
            if rows:
                self._use(rows, date_str)
                return True

            url = SCRIP_MASTER_URL.format(date=date_str)
            for attempt in range(2):
                try:
                    body = self._download(url)
                    if body is None:
                        break  # not published for this date; try the day before
                    csv_text = body.decode("utf-8", errors="ignore")
                    rows = self._parse_text(csv_text)
                    if not rows:
                        self.last_error = f"Empty scrip master CSV ({date_str})"
                        break
                    self._use(rows, date_str)
                    try:
                        tmp = cache_file + ".part"
                        with open(tmp, "w", encoding="utf-8", errors="ignore") as f:
                            f.write(csv_text)
                        os.replace(tmp, cache_file)
                        self._prune_cache(keep=cache_file)
                    except Exception:
                        pass
                    return True
                except Exception as e:
                    self.last_error = str(e) or type(e).__name__
                    time.sleep(0.5 * (attempt + 1))

        # Choice unreachable: an older copy still resolves every contract that
        # has not expired since, which beats having no contract list at all.
        for path in self._cached_files():
            rows = self._read_cache(path)
            if rows:
                date_str = os.path.basename(path)[len(self.CACHE_PREFIX):-4]
                self._use(rows, date_str)
                self.from_stale_cache = True
                return True

        if not self.last_error:
            self.last_error = "Could not download Choice Scrip Master CSV."
        return False

    def _cached_files(self):
        folder = tempfile.gettempdir()
        try:
            names = [n for n in os.listdir(folder) if n.startswith(self.CACHE_PREFIX) and n.endswith(".csv")]
        except OSError:
            return []
        paths = [os.path.join(folder, n) for n in names]
        return sorted(paths, key=lambda p: os.path.getmtime(p), reverse=True)

    def _prune_cache(self, keep):
        for path in self._cached_files()[3:]:
            if path != keep:
                try:
                    os.remove(path)
                except OSError:
                    pass
auth_state = {
    "logged_in": False,
    # Env values are trimmed: hosting dashboards often keep a pasted trailing newline.
    "vendor_id": os.environ.get("CHOICE_VENDOR_ID", "").strip(),
    "api_key": os.environ.get("CHOICE_API_KEY", "").strip(),
    "session_id": os.environ.get("CHOICE_SESSION_ID", "").strip(),
    # IST date the session was issued; a session only counts on that day.
    "session_date": ist_today() if os.environ.get("CHOICE_SESSION_ID") else "",
    "access_token": os.environ.get("CHOICE_ACCESS_TOKEN", ""),
    "mobile_no": os.environ.get("CHOICE_MOBILE", "").strip(),
    "base_url": os.environ.get("CHOICE_BASE_URL", DEFAULT_BASE_URL).strip().rstrip("/") or DEFAULT_BASE_URL,
    "last_otp": "",
    "user_details": {}
}

# Popular presets for quick symbol selection
DEFAULT_SCRIPS = [
    {"symbol": "NIFTY 50", "name": "Nifty 50 Index", "segment_id": 1, "token": 26000, "exchange": "NSE-CM", "type": "INDEX", "lot": 1},
    {"symbol": "BANKNIFTY", "name": "Nifty Bank Index", "segment_id": 1, "token": 26009, "exchange": "NSE-CM", "type": "INDEX", "lot": 1},
    {"symbol": "FINNIFTY", "name": "Nifty Financial Services", "segment_id": 1, "token": 26037, "exchange": "NSE-CM", "type": "INDEX", "lot": 1},
    {"symbol": "MIDCPNIFTY", "name": "Nifty Midcap Select", "segment_id": 1, "token": 26074, "exchange": "NSE-CM", "type": "INDEX", "lot": 1},
    {"symbol": "SENSEX", "name": "BSE Sensex Index", "segment_id": 3, "token": 1, "exchange": "BSE-CM", "type": "INDEX", "lot": 1},
    {"symbol": "RELIANCE", "name": "Reliance Industries Ltd", "segment_id": 1, "token": 2885, "exchange": "NSE-CM", "type": "EQUITY", "lot": 1},
    {"symbol": "TCS", "name": "Tata Consultancy Services", "segment_id": 1, "token": 11536, "exchange": "NSE-CM", "type": "EQUITY", "lot": 1},
    {"symbol": "HDFCBANK", "name": "HDFC Bank Ltd", "segment_id": 1, "token": 1333, "exchange": "NSE-CM", "type": "EQUITY", "lot": 1},
    {"symbol": "ICICIBANK", "name": "ICICI Bank Ltd", "segment_id": 1, "token": 4963, "exchange": "NSE-CM", "type": "EQUITY", "lot": 1},
    {"symbol": "INFY", "name": "Infosys Ltd", "segment_id": 1, "token": 1594, "exchange": "NSE-CM", "type": "EQUITY", "lot": 1},
    {"symbol": "SBIN", "name": "State Bank of India", "segment_id": 1, "token": 3045, "exchange": "NSE-CM", "type": "EQUITY", "lot": 1},
    {"symbol": "TATAMOTORS", "name": "Tata Motors Ltd", "segment_id": 1, "token": 3456, "exchange": "NSE-CM", "type": "EQUITY", "lot": 1},
    {"symbol": "AXISBANK", "name": "Axis Bank Ltd", "segment_id": 1, "token": 5900, "exchange": "NSE-CM", "type": "EQUITY", "lot": 1},
    {"symbol": "KOTAKBANK", "name": "Kotak Mahindra Bank", "segment_id": 1, "token": 1922, "exchange": "NSE-CM", "type": "EQUITY", "lot": 1},
    {"symbol": "LT", "name": "Larsen & Toubro Ltd", "segment_id": 1, "token": 11483, "exchange": "NSE-CM", "type": "EQUITY", "lot": 1}
]
# MCX commodities (GOLD, SILVER, CRUDEOIL, ...) are not listed here: every
# futures expiry has its own token, so a fixed token goes stale within a month.
# /api/scrip/resolve picks the nearest live contract from the scrip master.

MCX_SEGMENT = "5"
MCX_FUTURES_SYMBOLS = {"GOLD", "GOLDM", "GOLDTEN", "GOLDPETAL", "GOLDGUINEA",
                       "SILVER", "SILVERM", "SILVERMIC", "SILVER100",
                       "CRUDEOIL", "CRUDEOILM", "NATURALGAS", "NATGASMINI", "COPPER", "ZINC"}
OPTION_INSTRUMENTS = {"OPTFUT", "OPTIDX", "OPTSTK", "OPTCUR", "OPTBLN"}
UNIT_IN_GRAMS = {"GRMS": 1.0, "GRAMS": 1.0, "GMS": 1.0, "KGS": 1000.0, "KG": 1000.0}

def parse_expiry(value):
    """Scrip master expiries look like '04DEC26'. Returns a date or None."""
    return _parse_expiry_text(str(value or "").strip().upper())

@functools.lru_cache(maxsize=4096)
def _parse_expiry_text(text):
    if not text:
        return None
    for fmt in ("%d%b%y", "%d%b%Y"):
        try:
            return datetime.datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None

def _parse_unit(text):
    """'10  GRMS ' -> (10.0, 'GRMS'); 'KGS  ' -> (1.0, 'KGS')."""
    match = re.match(r"\s*([\d.]+)?\s*([A-Za-z]+)", str(text or ""))
    if not match:
        return None, ""
    return float(match.group(1) or 1), match.group(2).upper()

def contract_multiplier(row):
    """
    Rupees of P&L per one-rupee move for one lot. MCX quotes GOLD per 10 g but
    trades it in 1 kg lots, so one lot moves 100x the quoted price; SILVER is
    quoted per kg in 30 kg lots, so 30x. MarketLot alone (1 for GOLD) would
    understate gold P&L a hundredfold.
    """
    try:
        lot = float(row.get("MarketLot") or 1)
    except (TypeError, ValueError):
        lot = 1.0
    price_qty, price_unit = _parse_unit(row.get("PriceUnit"))
    _, qty_unit = _parse_unit(row.get("QtyUnit"))
    if not price_qty or not price_unit or not qty_unit:
        return max(1, int(round(lot)))
    if price_unit in UNIT_IN_GRAMS and qty_unit in UNIT_IN_GRAMS:
        mult = lot * UNIT_IN_GRAMS[qty_unit] / (price_qty * UNIT_IN_GRAMS[price_unit])
    elif price_unit == qty_unit:
        mult = lot / price_qty
    else:
        mult = lot
    return max(1, int(round(mult)))

def scrip_row_to_result(row):
    expiry = parse_expiry(row.get("Expiry"))
    instrument = str(row.get("Instrument") or "").strip()
    return {
        "symbol": str(row.get("Symbol") or "").strip(),
        "name": str(row.get("SecName") or row.get("SecDesc") or "").strip(),
        "segment_id": int(row.get("Segment") or 1),
        "token": int(row.get("Token")),
        "exchange": str(row.get("Exchange") or "").strip(),
        "type": instrument or str(row.get("Series") or "EQUITY").strip(),
        "expiry": expiry.isoformat() if expiry else "",
        "lot": contract_multiplier(row)
    }

def _candidate_rows(segment, symbols, rows=None):
    """Rows to scan: the given rows, else the master's (segment, symbol) index."""
    if rows is not None:
        return rows
    master = scrip_master
    index = getattr(master, "by_symbol", None)
    if index is None:
        return getattr(master, "all_rows", [])
    found = []
    for sym in symbols:
        found.extend(index.get((str(segment), sym), []))
    return found

def nearest_future(symbol, segment=MCX_SEGMENT, today=None, rows=None):
    """The live futures contract for symbol with the closest expiry, or None."""
    today = today or datetime.date.today()
    symbol = str(symbol or "").strip().upper()
    rows = _candidate_rows(segment, [symbol], rows)
    best, best_expiry = None, None
    for row in rows:
        if str(row.get("Segment", "")).strip() != segment:
            continue
        if str(row.get("Symbol", "")).strip().upper() != symbol:
            continue
        if not str(row.get("Instrument", "")).strip().upper().startswith("FUT"):
            continue
        expiry = parse_expiry(row.get("Expiry"))
        if not expiry or expiry < today:
            continue
        if best_expiry is None or expiry < best_expiry:
            best, best_expiry = row, expiry
    return best

# Cash segments and the derivatives segment that trades their underlyings.
# A user who picks NIFTY on NSE Cash and then asks for a CE gets NSE F&O.
DERIVATIVE_SEGMENT_FOR = {"1": "2", "3": "4"}
DERIVATIVE_SEGMENTS = {"2", "4", "5", "13"}
# Index names as the cash segment spells them -> the derivatives symbol
INDEX_ALIASES = {
    "NIFTY 50": "NIFTY", "NIFTY50": "NIFTY",
    "NIFTY BANK": "BANKNIFTY", "BANK NIFTY": "BANKNIFTY",
    "NIFTY FIN SERVICE": "FINNIFTY", "NIFTY FINANCIAL SERVICES": "FINNIFTY",
    "NIFTY MIDCAP SELECT": "MIDCPNIFTY", "NIFTY MID SELECT": "MIDCPNIFTY",
    "NIFTY NEXT 50": "NIFTYNXT50", "BSE SENSEX": "SENSEX", "S&P BSE SENSEX": "SENSEX",
}

def strike_of(row):
    """StrikePrice is stored in paise-like units: divide by PriceDivisor."""
    try:
        raw = float(row.get("StrikePrice") or -1)
        divisor = float(row.get("PriceDivisor") or 1) or 1.0
    except (TypeError, ValueError):
        return None
    if raw <= 0:
        return None
    return round(raw / divisor, 4)

def option_type_of(row):
    value = str(row.get("OptionType") or "").strip().upper()
    return value if value in ("CE", "PE") else ""

def contract_result(row):
    """scrip_row_to_result plus the option fields the strike picker needs."""
    result = scrip_row_to_result(row)
    result["option_type"] = option_type_of(row)
    result["strike"] = strike_of(row)
    return result

def derivative_segment(segment):
    segment = str(segment or "").strip()
    return DERIVATIVE_SEGMENT_FOR.get(segment, segment)

def contract_rows(symbol, segment, today=None, rows=None):
    """
    Live futures/options rows for an underlying in a derivatives segment.
    Accepts the names the cash segment uses ("NIFTY 50", "GOLD FUT 2026-12-04")
    and returns (resolved_symbol, rows). Expired contracts are left out.
    """
    today = today or datetime.date.today()
    segment = derivative_segment(segment)
    raw = re.sub(r"\s+", " ", str(symbol or "").strip().upper())
    candidates = []
    for cand in (INDEX_ALIASES.get(raw), raw, raw.split(" ")[0] if raw else ""):
        if cand and cand not in candidates:
            candidates.append(cand)
    rows = _candidate_rows(segment, candidates, rows)
    by_symbol = {cand: [] for cand in candidates}
    for row in rows:
        if str(row.get("Segment", "")).strip() != segment:
            continue
        sym = str(row.get("Symbol", "")).strip().upper()
        if sym not in by_symbol:
            continue
        instrument = str(row.get("Instrument", "")).strip().upper()
        if not (instrument.startswith("FUT") or instrument in OPTION_INSTRUMENTS):
            continue
        expiry = parse_expiry(row.get("Expiry"))
        if not expiry or expiry < today:
            continue
        by_symbol[sym].append(row)
    for cand in candidates:
        if by_symbol[cand]:
            return cand, by_symbol[cand]
    return (candidates[0] if candidates else ""), []

def build_chain(symbol, segment, today=None, rows=None):
    """Expiries (nearest first) with the future's token and the listed strikes."""
    resolved, found = contract_rows(symbol, segment, today=today, rows=rows)
    expiries = {}
    for row in found:
        expiry = parse_expiry(row.get("Expiry"))
        entry = expiries.setdefault(expiry, {"expiry": expiry.isoformat(), "future": None, "strikes": set()})
        instrument = str(row.get("Instrument", "")).strip().upper()
        if instrument.startswith("FUT"):
            entry["future"] = contract_result(row)
        else:
            strike = strike_of(row)
            if strike is not None and option_type_of(row):
                entry["strikes"].add(strike)
    chain = []
    for expiry in sorted(expiries):
        entry = expiries[expiry]
        entry["strikes"] = sorted(entry["strikes"])
        chain.append(entry)
    return resolved, chain

def find_contract(symbol, segment, expiry, kind, strike=None, today=None, rows=None):
    """
    The live contract for symbol/expiry and kind FUT, CE or PE (+ strike).
    Returns (row, nearby_strikes): nearby_strikes lists the closest listed
    strikes when the requested one does not exist.
    """
    kind = str(kind or "").strip().upper()
    want_expiry = None
    if expiry:
        try:
            want_expiry = datetime.date.fromisoformat(str(expiry).strip())
        except ValueError:
            want_expiry = parse_expiry(expiry)
    _, found = contract_rows(symbol, segment, today=today, rows=rows)
    if want_expiry:
        found = [r for r in found if parse_expiry(r.get("Expiry")) == want_expiry]
    else:
        found = sorted(found, key=lambda r: parse_expiry(r.get("Expiry")))
    if kind == "FUT":
        for row in found:
            if str(row.get("Instrument", "")).strip().upper().startswith("FUT"):
                return row, []
        return None, []
    options = [r for r in found if option_type_of(r) == kind and strike_of(r) is not None]
    if strike is None or not options:
        return None, []
    for row in options:
        if abs(strike_of(row) - float(strike)) < 1e-6:
            return row, []
    listed = sorted({strike_of(r) for r in options}, key=lambda s: abs(s - float(strike)))
    return None, sorted(listed[:6])

def encode_mobile(mobile_no: str) -> str:
    return base64.b64encode(str(mobile_no).strip().encode('utf-8')).decode('utf-8')

def extract_credentials(req_data=None, req_obj=None):
    """
    Extracts Choice credentials from multiple sources:
    1. Request JSON payload
    2. Request HTTP headers (X-Vendor-Id, X-Api-Key, X-Session-Id, etc.)
    3. Environment variables (CHOICE_VENDOR_ID, CHOICE_API_KEY, etc.)
    4. In-memory auth_state & session file fallback
    """
    data = req_data or {}
    headers = req_obj.headers if req_obj else {}

    vendor_id = (
        data.get("vendor_id")
        or headers.get("X-Vendor-Id")
        or headers.get("VendorId")
        or os.environ.get("CHOICE_VENDOR_ID", "")
        or auth_state.get("vendor_id", "")
    )
    if vendor_id:
        vendor_id = str(vendor_id).strip()

    api_key = (
        data.get("api_key")
        or headers.get("X-Api-Key")
        or headers.get("X-Bearer")
        or headers.get("Bearer")
        or os.environ.get("CHOICE_API_KEY", "")
        or auth_state.get("api_key", "")
    )
    if api_key:
        api_key = str(api_key).strip()

    # The server's own session only counts on the IST day it was issued, so an
    # app left running overnight reports "logged out" instead of sending a dead
    # session. (CHOICE_SESSION_ID is seeded into auth_state at startup; reading
    # it here as well let a stale env value override a fresh login.)
    session_id = (
        data.get("session_id")
        or headers.get("X-Session-Id")
        or (auth_state.get("session_id", "") if session_is_current() else "")
    )
    if not session_id and headers.get("Authorization"):
        auth_hdr = headers.get("Authorization", "").strip()
        if auth_hdr.lower().startswith("sessionid "):
            session_id = auth_hdr[10:].strip()
        elif auth_hdr.lower().startswith("bearer "):
            if not api_key:
                api_key = auth_hdr[7:].strip()
        else:
            session_id = auth_hdr
    if session_id:
        session_id = str(session_id).strip()

    access_token = (
        data.get("access_token")
        or headers.get("X-Access-Token")
        or auth_state.get("access_token", "")
        or api_key
    )

    mobile_no = (
        data.get("mobile_no")
        or headers.get("X-Mobile-No")
        or os.environ.get("CHOICE_MOBILE", "")
        or auth_state.get("mobile_no", "")
    )
    if mobile_no:
        mobile_no = str(mobile_no).strip()

    base_url = (
        data.get("base_url")
        or headers.get("X-Base-Url")
        or os.environ.get("CHOICE_BASE_URL", "")
        or auth_state.get("base_url", DEFAULT_BASE_URL)
    )
    base_url = str(base_url).strip().rstrip("/") if base_url else DEFAULT_BASE_URL

    return {
        "vendor_id": vendor_id or "",
        "api_key": api_key or "",
        "session_id": session_id or "",
        "access_token": access_token or "",
        "mobile_no": mobile_no or "",
        "base_url": base_url or DEFAULT_BASE_URL,
        "logged_in": bool(session_id and vendor_id)
    }

def _is_public_ip(ip_str):
    try:
        addr = ipaddress.ip_address(str(ip_str or "").strip())
        return not (addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_reserved or addr.is_multicast)
    except ValueError:
        return False


def _extract_public_client_ip(req_obj):
    if not req_obj:
        return ""
    candidates = [
        req_obj.headers.get("X-Forwarded-For", "").split(",")[0].strip(),
        req_obj.headers.get("X-Real-IP", "").strip(),
        req_obj.headers.get("CF-Connecting-IP", "").strip(),
        getattr(req_obj, "remote_addr", "") or "",
    ]
    for cand in candidates:
        if cand and _is_public_ip(cand):
            return cand
    return ""


def jwt_expiry_info(token):
    """Inspect a Choice JWT API key's exp and CliIPAddress claims without verifying signature."""
    info = {"expired": False, "expires_at": "", "ip": ""}
    tok = str(token or "").strip()
    parts = tok.split(".")
    if len(parts) < 2:
        return info
    try:
        payload_b64 = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(payload_b64).decode("utf-8"))
        if not isinstance(payload, dict):
            return info
        info["ip"] = str(payload.get("CliIPAddress") or "").strip()
        exp = payload.get("exp")
        if exp is not None:
            exp_ts = float(exp)
            dt = datetime.datetime.fromtimestamp(exp_ts)
            info["expires_at"] = dt.strftime("%Y-%m-%d %H:%M:%S")
            info["expired"] = time.time() > exp_ts
    except Exception:
        pass
    return info


def get_headers(creds=None, req_obj=None):
    c = creds or auth_state
    headers = {
        "Content-Type": "application/json"
    }
    if c.get("vendor_id"):
        headers["VendorId"] = str(c["vendor_id"]).strip()
    if c.get("api_key"):
        headers["Bearer"] = str(c["api_key"]).strip()
    if c.get("session_id"):
        sess = str(c["session_id"]).strip()
        headers["Authorization"] = f"SessionId {sess}"

    # Forward public client IP headers (never 127.0.0.1 / private loopback)
    client_ip = _extract_public_client_ip(req_obj)
    if client_ip:
        headers["X-Forwarded-For"] = client_ip
        headers["X-Real-IP"] = client_ip
        headers["Client-IP"] = client_ip
    return headers

def init_choice_client():
    global choice_client
    choice_client = None

# Credentials have two different lifetimes and must be treated separately:
#   LONG_LIVED  issued once in the Choice portal, valid until you change them
#   DAILY       issued by ValidateTOTP, dead after the trading day
LONG_LIVED_KEYS = ("vendor_id", "api_key", "mobile_no", "base_url")

def fill_missing_credentials(data, keys=LONG_LIVED_KEYS):
    """
    Copy stored values into auth_state without clobbering a higher-priority
    source. Environment variables load first and always win, then secrets.json,
    then the session file.
    """
    env_base = os.environ.get("CHOICE_BASE_URL", "").strip()
    filled = False
    for key in keys:
        value = str(data.get(key, "") or "").strip()
        if not value:
            continue
        current = str(auth_state.get(key) or "").strip()
        # base_url is seeded with a default, so an untouched default counts as unset
        if key == "base_url" and not env_base and current == DEFAULT_BASE_URL:
            current = ""
        if not current:
            auth_state[key] = value
            filled = True
    return filled

def save_session_to_file():
    """Persist the daily session, and mirror the long-lived credentials so a
    date rollover cannot strand the user without an API key."""
    try:
        data = {
            "date": auth_state.get("session_date") or ist_today(),
            "vendor_id": auth_state["vendor_id"],
            "api_key": auth_state["api_key"],
            "session_id": auth_state["session_id"],
            "access_token": auth_state["access_token"],
            "mobile_no": auth_state["mobile_no"],
            "base_url": auth_state["base_url"]
        }
        with open(SESSION_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
    except Exception as e:
        print(f"Failed to save session to file: {e}")

    if auth_state.get("vendor_id") and auth_state.get("api_key"):
        try:
            save_secrets_to_file(
                auth_state["vendor_id"],
                auth_state["api_key"],
                auth_state.get("mobile_no", ""),
                auth_state.get("base_url", DEFAULT_BASE_URL)
            )
        except Exception as e:
            # Read-only filesystem (Vercel). Env vars are the supported path there.
            print(f"Could not mirror credentials to secrets.json: {e}")

def load_session_from_file():
    """
    Restore auth state from the cached session file.

    The file mixes both lifetimes. The long-lived credentials are recovered
    unconditionally -- gating them on the date stamp meant every calendar
    rollover threw away a perfectly valid API key and forced a full re-bootstrap
    before the user could even reach the login button. Only session_id and
    access_token are date-gated, because Choice really does expire those daily.
    """
    if not os.path.exists(SESSION_FILE):
        return False
    try:
        # utf-8-sig tolerates a byte-order mark written by Windows editors
        with open(SESSION_FILE, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
    except Exception as e:
        print(f"Failed to load session from file: {e}")
        return False
    if not isinstance(data, dict):
        return False

    fill_missing_credentials(data)

    session_is_today = (
        data.get("date") == ist_today()
        and bool(data.get("session_id"))
    )
    if session_is_today:
        auth_state["session_id"] = str(data.get("session_id", "") or "")
        auth_state["session_date"] = data["date"]
        auth_state["access_token"] = str(data.get("access_token", "") or "")
        auth_state["logged_in"] = bool(auth_state["session_id"])

    init_choice_client()
    return session_is_today

def load_secrets_from_file():
    """
    Load long-lived Choice credentials (vendor id / api key / mobile) written by
    the /admin/bootstrap route. Environment variables always win over this file.
    """
    if not os.path.exists(SECRETS_FILE):
        return False
    try:
        with open(SECRETS_FILE, "r", encoding="utf-8-sig") as f:
            content = f.read().strip()
        data = json.loads(content) if content else {}
        if not isinstance(data, dict):
            return False
        fill_missing_credentials(data)
        return True
    except Exception as e:
        print(f"Failed to load secrets.json: {e}")
    return False

def save_secrets_to_file(vendor_id, api_key, mobile_no, base_url):
    data = {
        "vendor_id": vendor_id,
        "api_key": api_key,
        "mobile_no": mobile_no,
        "base_url": base_url
    }
    with open(SECRETS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)

# Env vars are already in auth_state. Layer secrets.json under them, then the
# session file -- which also carries long-lived credentials for anyone who
# logged in before /admin/bootstrap existed.
load_secrets_from_file()
load_session_from_file()

# ---------------------------------------------------------------------------
# Keeping the Choice session alive
#
# Why logins used to "drop":
#   * Vercel runs many short-lived copies of this server. The session lived only
#     in the memory of the copy that handled the login (the session file cannot
#     be written there), so the next copy -- after a few idle minutes, or on the
#     next status poll -- had no session and the page flipped to "logged out".
#     The session now also rides in a signed, HttpOnly cookie that any copy can
#     restore it from.
#   * When Choice ended a session (new trading day, or a login elsewhere) the
#     server kept sending the dead one and only reported 401. It now logs in
#     again by itself (at most once per RELOGIN_COOLDOWN_SECONDS) and retries.
#   * Nothing logged in for the new day. A scheduler (desktop / local server)
#     logs in every weekday at GROT_AUTO_LOGIN_TIME IST, and the first data
#     request of the day logs in on its own where a scheduler cannot run.
# ---------------------------------------------------------------------------
SESSION_COOKIE = "grot_session"
SESSION_COOKIE_MAX_AGE = 20 * 3600
AUTO_LOGIN_ENABLED = os.environ.get("GROT_AUTO_LOGIN", "1") != "0"
AUTO_LOGIN_TIME = os.environ.get("GROT_AUTO_LOGIN_TIME", "08:45")
AUTO_LOGIN_LAST_TIME = "23:30"           # MCX closes 23:30; no point logging in later
AUTO_LOGIN_ATTEMPTS = 3                  # per scheduled login; each try sends Choice's OTP SMS
AUTO_LOGIN_RETRY_DELAYS = (5, 20)        # seconds between those tries
AUTO_LOGIN_RETRY_MINUTES = 15            # wait after a failed scheduled login before the next
AUTO_LOGIN_MAX_RUNS_PER_DAY = 4          # then stop for the day instead of spamming OTPs
RELOGIN_COOLDOWN_SECONDS = 600           # at most one automatic re-login per 10 min after a 401
SCHEDULER_TICK_SECONDS = 30              # wall-clock check, so sleep/hibernate cannot skip a day

login_lock = threading.Lock()
_scheduler_started = False
_last_relogin = 0.0
auto_login_state = {
    "enabled": AUTO_LOGIN_ENABLED,
    "time": AUTO_LOGIN_TIME,
    "scheduler": False,
    "day": "",
    "runs_today": 0,
    "last_failed_at": 0.0,
    "stop_for_today": False,
    "next_run": "",
    "last_attempt": "",
    "last_result": "",
    "last_error": "",
    "last_reason": "",
}


class LoginError(Exception):
    """A failed Choice login. permanent=True means retrying cannot help today
    (missing credentials, expired API key, key/IP rejected by Choice)."""

    def __init__(self, message, status=400, permanent=False, **extra):
        super().__init__(message)
        self.message = message
        self.status = status
        self.permanent = permanent
        self.extra = extra


def session_is_current():
    return bool(auth_state.get("session_id")) and auth_state.get("session_date") == ist_today()


def store_session(session_id, access_token):
    auth_state["session_id"] = str(session_id)
    auth_state["access_token"] = str(access_token or "")
    auth_state["session_date"] = ist_today()
    auth_state["logged_in"] = True
    init_choice_client()
    save_session_to_file()


def clear_session():
    auth_state["session_id"] = ""
    auth_state["access_token"] = ""
    auth_state["session_date"] = ""
    auth_state["logged_in"] = False


def server_credentials():
    return {
        "vendor_id": str(auth_state.get("vendor_id") or "").strip(),
        "api_key": str(auth_state.get("api_key") or "").strip(),
        "mobile_no": str(auth_state.get("mobile_no") or "").strip(),
        "base_url": str(auth_state.get("base_url") or DEFAULT_BASE_URL).strip().rstrip("/"),
    }


def _json_or_empty(resp):
    try:
        body = resp.json()
        return body if isinstance(body, dict) else {}
    except ValueError:
        return {}


def _choice_login_once(creds):
    """LoginTOTP -> GetClientLoginTOTP -> ValidateTOTP. Returns (session_id, access_token)."""
    encoded_mobile = encode_mobile(creds["mobile_no"])
    headers = {"VendorId": creds["vendor_id"], "Bearer": creds["api_key"], "Content-Type": "application/json"}
    base_url = creds["base_url"]
    try:
        r1 = requests.post(f"{base_url}/api/OpenAPIV1/LoginTOTP", json={"MobileNo": encoded_mobile}, headers=headers, timeout=15)
        r2 = requests.post(f"{base_url}/api/OpenAPIV1/GetClientLoginTOTP", json={"MobileNo": encoded_mobile}, headers=headers, timeout=15)
    except requests.RequestException as e:
        raise LoginError(f"Could not reach Choice ({type(e).__name__}). Check the internet connection.", 502)
    r2_data = _json_or_empty(r2) if r2.status_code == 200 else {}
    otp = r2_data.get("Response")
    if not otp:
        detail = r2_data.get("Message") or (r2.text or "")[:200] or f"HTTP {r2.status_code}"
        if 401 in (r1.status_code, r2.status_code):
            raise LoginError(
                f"Choice rejected the API Key / Client ID (HTTP 401: {detail}). Generate a fresh API key in the "
                f"Choice FinX portal (its Static IP must match this PC's public IP) and save it again.",
                401, permanent=True)
        raise LoginError(f"Could not get the login OTP from Choice: {detail}", 502 if r2.status_code >= 500 else 400)

    try:
        r3 = requests.post(f"{base_url}/api/OpenAPIV1/ValidateTOTP", json={"MobileNo": encoded_mobile, "OTP": str(otp)}, headers=headers, timeout=15)
    except requests.RequestException as e:
        raise LoginError(f"Could not reach Choice ({type(e).__name__}) while confirming the OTP.", 502)
    r3_data = _json_or_empty(r3) if r3.status_code == 200 else {}
    res_data = r3_data.get("Response", {})
    session_id = (res_data.get("SessionId") or res_data.get("session_id")) if isinstance(res_data, dict) else res_data
    if not session_id:
        detail = r3_data.get("Message") or (r3.text or "")[:200] or f"HTTP {r3.status_code}"
        raise LoginError(f"Choice did not accept the OTP (ValidateTOTP): {detail}", 502 if r3.status_code >= 500 else 400)
    access_token = res_data.get("AccessToken") if isinstance(res_data, dict) else ""
    auth_state["last_otp"] = str(otp)
    return str(session_id), str(access_token or creds["api_key"])


def perform_login(reason, creds=None, attempts=1, only_if_needed=False):
    """
    The one place that logs in to Choice. Serialised by login_lock so two
    callers (scheduler, a page request, a 401 recovery) never fire two OTPs at
    once; with only_if_needed a caller that waited simply reuses the session
    the other one just made. Transient failures are retried; permanent ones are
    not. Raises LoginError on failure.
    """
    with login_lock:
        if only_if_needed and session_is_current():
            return {"already": True}
        creds = creds or server_credentials()
        auto_login_state["last_attempt"] = ist_now().strftime("%Y-%m-%d %H:%M:%S IST")
        auto_login_state["last_reason"] = reason
        try:
            if not (creds.get("mobile_no") and creds.get("vendor_id") and creds.get("api_key")):
                raise LoginError(
                    "No Choice credentials saved yet. Enter the Client ID, API Key and mobile number "
                    "(desktop app window or /admin/bootstrap).", 400, permanent=True, needs_bootstrap=True)
            key_info = jwt_expiry_info(creds["api_key"])
            if key_info["expired"]:
                raise LoginError(
                    f"Your Choice API key expired on {key_info['expires_at']}. Generate a new API key in the "
                    f"Choice FinX portal and save it (desktop app window or /admin/bootstrap).",
                    401, permanent=True, api_key_expired=True)

            for key in LONG_LIVED_KEYS:
                if creds.get(key):
                    auth_state[key] = creds[key]
            last_error = None
            for attempt in range(max(1, attempts)):
                try:
                    session_id, access_token = _choice_login_once(creds)
                    break
                except LoginError as e:
                    last_error = e
                    if e.permanent or attempt == attempts - 1:
                        raise
                    time.sleep(AUTO_LOGIN_RETRY_DELAYS[min(attempt, len(AUTO_LOGIN_RETRY_DELAYS) - 1)])
            else:  # pragma: no cover - loop always breaks or raises
                raise last_error
            store_session(session_id, access_token)
        except LoginError as e:
            auto_login_state["last_result"] = "failed"
            auto_login_state["last_error"] = e.message
            print(f"Choice login failed ({reason}): {e.message}")
            raise
        auto_login_state["last_result"] = "ok"
        auto_login_state["last_error"] = ""
        print(f"Choice login OK ({reason}) for {ist_today()}")
        return {"already": False}


SESSION_REJECTED_RE = re.compile(r"session|unauthori[sz]ed|not\s+logged|login\s+required", re.I)
_relogin_blocked_day = ""


def relogin_did_not_help():
    """A fresh session was rejected too, so the session is not the problem
    (usually the API key's Static IP). Stop re-logging in -- each login sends an
    OTP SMS -- until tomorrow."""
    global _relogin_blocked_day
    _relogin_blocked_day = ist_today()
    print("Choice still returns 401 with a fresh session; automatic re-login paused until tomorrow.")


def relogin_after_rejection(reason):
    """Choice rejected the session we hold. Log in again, at most once per cooldown."""
    global _last_relogin
    if (not AUTO_LOGIN_ENABLED or _relogin_blocked_day == ist_today()
            or time.time() - _last_relogin < RELOGIN_COOLDOWN_SECONDS):
        return False
    _last_relogin = time.time()
    clear_session()
    try:
        perform_login(reason, attempts=1)
        return True
    except LoginError:
        return False


def can_auto_login():
    creds = server_credentials()
    return AUTO_LOGIN_ENABLED and bool(creds["vendor_id"] and creds["api_key"] and creds["mobile_no"])


# ----- session cookie: lets every server copy (Vercel) share the day's session
def _session_serializer():
    from itsdangerous import URLSafeTimedSerializer
    # Trimmed exactly as the login path trims them: env values pasted into a
    # host's settings often carry a trailing newline, and a copy of the server
    # that keyed the cookie on the raw value could never read it back.
    creds = server_credentials()
    vendor, key = creds["vendor_id"], creds["api_key"]
    if not vendor or not key:
        return None
    # Keyed on the stored API key: a new key invalidates every old cookie.
    secret = hashlib.sha256(f"grot-session-v1|{vendor}|{key}".encode("utf-8")).hexdigest()
    return URLSafeTimedSerializer(secret, salt="choice-session")


def _read_session_cookie(serializer):
    raw = request.cookies.get(SESSION_COOKIE)
    if not raw or serializer is None:
        return None
    try:
        data = serializer.loads(raw, max_age=SESSION_COOKIE_MAX_AGE)
    except Exception:
        return None
    if (not isinstance(data, dict) or not data.get("sid") or data.get("date") != ist_today()
            or data.get("vid") != server_credentials()["vendor_id"]):
        return None
    return data


@app.before_request
def restore_session_from_cookie():
    if session_is_current():
        return
    data = _read_session_cookie(_session_serializer())
    if data:
        auth_state["session_id"] = data["sid"]
        auth_state["session_date"] = data["date"]
        auth_state["access_token"] = auth_state.get("access_token") or auth_state.get("api_key", "")
        auth_state["logged_in"] = True


@app.after_request
def remember_session_in_cookie(resp):
    if not request.path.startswith("/api/"):
        return resp
    serializer = _session_serializer()
    if serializer is None:
        return resp
    secure = request.is_secure or request.headers.get("X-Forwarded-Proto", "") == "https"
    if session_is_current():
        payload = {"sid": auth_state["session_id"], "date": auth_state["session_date"],
                   "vid": server_credentials()["vendor_id"]}
        current = _read_session_cookie(serializer)
        if current != payload:
            resp.set_cookie(SESSION_COOKIE, serializer.dumps(payload), max_age=SESSION_COOKIE_MAX_AGE,
                            httponly=True, samesite="Lax", secure=secure, path="/")
    elif request.cookies.get(SESSION_COOKIE):
        resp.delete_cookie(SESSION_COOKIE, path="/", samesite="Lax", secure=secure, httponly=True)
    return resp


# ----- daily scheduler (desktop app / local server; serverless has none)
def _hhmm(text, fallback):
    try:
        hh, mm = (int(x) for x in str(text).strip().split(":")[:2])
        return datetime.time(hh, mm)
    except (ValueError, TypeError):
        return fallback


def auto_login_window():
    return _hhmm(AUTO_LOGIN_TIME, datetime.time(8, 45)), _hhmm(AUTO_LOGIN_LAST_TIME, datetime.time(23, 30))


def next_auto_login_at(now=None):
    """The next weekday login time strictly after `now` (IST)."""
    now = now or ist_now()
    start, _ = auto_login_window()
    day = now.date()
    for _ in range(8):
        candidate = datetime.datetime.combine(day, start, tzinfo=IST)
        if day.weekday() < 5 and candidate > now:
            return candidate
        day += datetime.timedelta(days=1)
    return None


def auto_login_due(now=None):
    """True when the scheduler should log in now."""
    now = now or ist_now()
    start, end = auto_login_window()
    st = auto_login_state
    if not can_auto_login() or session_is_current() or st["stop_for_today"]:
        return False
    if now.weekday() >= 5 or not (start <= now.time().replace(tzinfo=None) <= end):
        return False
    if st["runs_today"] >= AUTO_LOGIN_MAX_RUNS_PER_DAY:
        return False
    return time.time() - st["last_failed_at"] >= AUTO_LOGIN_RETRY_MINUTES * 60 or not st["last_failed_at"]


def run_scheduled_login(now=None):
    """One scheduler tick: roll the day over, log in if due, refresh next_run."""
    now = now or ist_now()
    st = auto_login_state
    today = now.date().isoformat()
    if st["day"] != today:
        st.update(day=today, runs_today=0, last_failed_at=0.0, stop_for_today=False)
    if auto_login_due(now):
        st["runs_today"] += 1
        try:
            perform_login("daily auto-login", attempts=AUTO_LOGIN_ATTEMPTS, only_if_needed=True)
        except LoginError as e:
            st["last_failed_at"] = time.time()
            st["stop_for_today"] = e.permanent
    end_of_day = datetime.datetime.combine(now.date(), datetime.time(23, 59), tzinfo=IST)
    if not can_auto_login():
        nxt = None
    elif session_is_current() or st["stop_for_today"] or st["runs_today"] >= AUTO_LOGIN_MAX_RUNS_PER_DAY:
        nxt = next_auto_login_at(end_of_day)
    elif st["last_failed_at"]:
        nxt = now + datetime.timedelta(seconds=max(0, AUTO_LOGIN_RETRY_MINUTES * 60 - (time.time() - st["last_failed_at"])))
    else:
        nxt = next_auto_login_at(now)
    st["next_run"] = nxt.strftime("%a %d-%b %H:%M IST") if nxt else ""


def _auto_login_loop():
    while True:
        try:
            run_scheduled_login()
        except Exception as e:  # the loop must never die
            print(f"Auto-login scheduler error: {e}")
        time.sleep(SCHEDULER_TICK_SECONDS)


def start_auto_login_scheduler():
    """Start the daily login thread once. Not on serverless hosts, where the
    process is frozen between requests; there the first request logs in."""
    global _scheduler_started
    if _scheduler_started or IS_SERVERLESS or not AUTO_LOGIN_ENABLED:
        return False
    _scheduler_started = True
    auto_login_state["scheduler"] = True
    threading.Thread(target=_auto_login_loop, name="choice-auto-login", daemon=True).start()
    return True

# Choice Scrip Master loading. A request that needs the contract list waits
# for it (loading it itself if nothing else is), so it works on serverless
# hosts where a background thread is frozen between requests.
def _load_scrip_master_now():
    """Download + parse. The caller must hold scrip_master_lock."""
    global scrip_master, scrip_master_error, scrip_master_load_seconds
    started = time.time()
    try:
        print("Scrip Master: fetching Choice contract list...")
        master = ChoiceScripMaster()
        if master.fetch():
            scrip_master = master
            scrip_master_error = ""
            scrip_master_load_seconds = round(time.time() - started, 2)
            note = " (older cached copy: Choice unreachable)" if master.from_stale_cache else ""
            print(f"Scrip Master: loaded {len(master.all_rows)} contracts ({master.loaded_date}) "
                  f"in {scrip_master_load_seconds}s{note}.")
            if master.from_stale_cache:
                scrip_master_error = master.last_error
            return True
        scrip_master_error = master.last_error or "Could not download Choice Scrip Master."
    except Exception as e:
        scrip_master_error = str(e) or type(e).__name__
    print(f"Scrip Master: load failed: {scrip_master_error}")
    return False


def _master_ready(master=None):
    return bool(getattr(master if master is not None else scrip_master, "is_loaded", False))


def _background_load(refresh=False):
    if not scrip_master_lock.acquire(blocking=False):
        return  # a load is already running
    try:
        current = scrip_master
        if refresh:
            if _master_ready(current) and not current.is_stale():
                return
            # On failure scrip_master is left as it was, so yesterday's
            # list keeps serving until a refresh succeeds.
            _load_scrip_master_now()
        elif not _master_ready():
            _load_scrip_master_now()
    finally:
        scrip_master_lock.release()


_last_refresh_attempt = 0.0


def start_scrip_master_load(refresh=False):
    global _last_refresh_attempt
    if refresh:
        # At most one refresh attempt every 10 minutes.
        if time.time() - _last_refresh_attempt < 600:
            return
        _last_refresh_attempt = time.time()
    threading.Thread(target=_background_load, kwargs={"refresh": refresh}, daemon=True).start()


def get_scrip_master(wait=None):
    """
    The loaded contract list, or None. With wait > 0 a request blocks until the
    list is loaded (doing the download itself when no other thread is).
    """
    wait = SCRIP_MASTER_WAIT_SECONDS if wait is None else wait
    master = scrip_master
    if _master_ready(master):
        stale = getattr(master, "is_stale", None)
        if callable(stale) and stale() and not scrip_master_loading():
            start_scrip_master_load(refresh=True)
        return master
    if wait <= 0:
        if not scrip_master_loading():
            start_scrip_master_load()
        return None
    if scrip_master_lock.acquire(timeout=wait):
        try:
            if not _master_ready():
                _load_scrip_master_now()
        finally:
            scrip_master_lock.release()
    return scrip_master if _master_ready() else None


def ensure_scrip_master_loading():
    """Kick off a background load (used at startup). Returns True if already loaded."""
    if _master_ready():
        return True
    if not scrip_master_loading():
        start_scrip_master_load()
    return False


# Start downloading at import so the list is usually ready before anyone asks.
# On serverless this only gives a head start; requests finish the job.
# SCRIP_MASTER_AUTOLOAD=0 (used by the tests) skips it.
if os.environ.get("SCRIP_MASTER_AUTOLOAD", "1") != "0":
    ensure_scrip_master_loading()

@app.route("/")
def serve_index():
    return send_from_directory(BASE_DIR, INDEX_FILE)

@app.route("/<path:path>")
def serve_static(path):
    """Serve front-end assets only. Never expose source, secrets or session files."""
    name = os.path.basename(path)
    ext = os.path.splitext(name)[1].lower()
    if name.startswith(".") or name in PRIVATE_STATIC_NAMES or ext not in PUBLIC_STATIC_EXTENSIONS:
        return jsonify({"status": "error", "message": "Not found"}), 404
    return send_from_directory(BASE_DIR, path)

BOOTSTRAP_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Configure server secrets · GROT Scalper</title>
<style>
 body{{margin:0;background:#F1F5F9;color:#0F172A;font:14px/1.55 'Segoe UI',system-ui,sans-serif;display:flex;justify-content:center;padding:32px 16px}}
 .card{{background:#fff;border:1px solid #E2E8F0;border-radius:12px;padding:24px;max-width:520px;width:100%;box-shadow:0 10px 15px -3px rgba(0,0,0,.08)}}
 h1{{margin:0 0 4px;font-size:19px}}
 p.lead{{margin:0 0 18px;color:#475569;font-size:13px}}
 label{{display:block;margin:12px 0 4px;font-size:12px;font-weight:700;color:#475569}}
 input,select{{width:100%;padding:9px 10px;border:1px solid #E2E8F0;border-radius:6px;font:inherit;background:#F8FAFC;color:#0F172A}}
 button{{margin-top:18px;width:100%;padding:11px;border:0;border-radius:8px;background:#0153B8;color:#fff;font-weight:700;font-size:14px;cursor:pointer}}
 .msg{{margin-bottom:14px;padding:10px 12px;border-radius:8px;font-size:12.5px}}
 .ok{{background:rgba(5,150,105,.08);border:1px solid rgba(5,150,105,.22);color:#059669}}
 .warn{{background:rgba(217,119,6,.08);border:1px solid rgba(217,119,6,.22);color:#B45309}}
 a{{color:#0153B8}}
</style></head><body><div class="card">
<h1>Configure server secrets</h1>
<p class="lead">Stored in <code>secrets.json</code> next to <code>server.py</code> and never sent to the browser.
Environment variables (<code>CHOICE_VENDOR_ID</code>, <code>CHOICE_API_KEY</code>, <code>CHOICE_MOBILE</code>) take priority over this file
and are the only option on read-only hosts such as Vercel.</p>
{message}
<form method="post">
 <label for="vendor_id">Client ID / Vendor ID</label>
 <input id="vendor_id" name="vendor_id" value="{vendor_id}" placeholder="e.g. M12345" autocomplete="off" required>
 <label for="api_key">API Key (Bearer)</label>
 <input id="api_key" name="api_key" type="password" value="{api_key}" placeholder="Your Choice API key" autocomplete="off" required>
 <label for="mobile_no">Registered mobile number</label>
 <input id="mobile_no" name="mobile_no" value="{mobile_no}" placeholder="e.g. 9876543210" autocomplete="off" required>
 <label for="base_url">Gateway</label>
 <select id="base_url" name="base_url">
  <option value="{omne}"{sel_omne}>finxomne.choiceindia.com</option>
  <option value="{finx}"{sel_finx}>finx.choiceindia.com</option>
 </select>
 <button type="submit">Save secrets</button>
</form>
<p class="lead" style="margin:16px 0 0"><a href="/">&larr; Back to the simulator</a></p>
</div></body></html>"""

def render_bootstrap_page(message_html=""):
    base = auth_state.get("base_url") or DEFAULT_BASE_URL
    if not message_html and auth_state.get("api_key"):
        key_info = jwt_expiry_info(auth_state.get("api_key"))
        if key_info["expired"]:
            message_html = (
                f'<div class="msg warn">Your saved Choice API key expired on '
                f'<b>{html_lib.escape(key_info["expires_at"])}</b>. '
                f'Generate a new API key in the Choice FinX portal and save it below.</div>'
            )
    return BOOTSTRAP_PAGE.format(
        message=message_html,
        vendor_id=html_lib.escape(auth_state.get("vendor_id", "")),
        api_key=html_lib.escape(auth_state.get("api_key", "")),
        mobile_no=html_lib.escape(auth_state.get("mobile_no", "")),
        omne=BASE_URL_OMNE,
        finx=BASE_URL_FINX,
        sel_omne=" selected" if base == BASE_URL_OMNE else "",
        sel_finx=" selected" if base == BASE_URL_FINX else ""
    )

@app.route("/admin/bootstrap", methods=["GET", "POST"])
def admin_bootstrap():
    """Enter the Choice credentials that the server keeps on its own side."""
    if request.method == "GET":
        return render_bootstrap_page()

    data = request.get_json(silent=True) or request.form or {}
    vendor_id = str(data.get("vendor_id", "")).strip()
    api_key = str(data.get("api_key", "")).strip()
    mobile_no = str(data.get("mobile_no", "")).strip()
    base_url = str(data.get("base_url", "")).strip().rstrip("/") or DEFAULT_BASE_URL

    if not vendor_id or not api_key or not mobile_no:
        msg = '<div class="msg warn">Client ID, API Key and mobile number are all required.</div>'
        return render_bootstrap_page(msg), 400

    # A different account or key cannot keep the old account's session.
    if (vendor_id, api_key) != (auth_state.get("vendor_id"), auth_state.get("api_key")):
        clear_session()
    auth_state["vendor_id"] = vendor_id
    auth_state["api_key"] = api_key
    auth_state["mobile_no"] = mobile_no
    auth_state["base_url"] = base_url
    init_choice_client()

    try:
        save_secrets_to_file(vendor_id, api_key, mobile_no, base_url)
        msg = '<div class="msg ok">Saved. Go back to the simulator and press <b>1-Click Login</b>.</div>'
    except Exception as e:
        msg = (f'<div class="msg warn">Held in memory for this process only &mdash; '
               f'secrets.json could not be written ({html_lib.escape(str(e))}). '
               f'On Vercel use environment variables instead.</div>')

    if request.is_json:
        return jsonify({"status": "success", "message": "Secrets stored", "vendor_id": vendor_id})
    return render_bootstrap_page(msg)

@app.route("/api/auth/status", methods=["GET", "POST"])
def auth_status():
    data = request.get_json(silent=True) or {}
    creds = extract_credentials(data, request)
    client_ip = _extract_public_client_ip(request)
    key_info = jwt_expiry_info(creds.get("api_key"))
    # This endpoint is unauthenticated, so it reports state as booleans only.
    # It must never carry the api key, session id, access token, the live OTP,
    # or the registered mobile number. auth_validate still reads last_otp from
    # auth_state server-side; it just is not published here.
    return jsonify({
        "status": "success",
        "logged_in": creds["logged_in"],
        "vendor_id": creds["vendor_id"],
        "has_session": bool(creds["session_id"]),
        "has_credentials": bool(creds["vendor_id"] and creds["api_key"] and creds["mobile_no"]),
        "api_key_expired": key_info["expired"],
        "api_key_expires_at": key_info["expires_at"],
        "api_key_ip": key_info["ip"],
        "scrip_master_loaded": _master_ready(),
        "scrip_master_loading": scrip_master_loading(),
        "scrip_master_error": scrip_master_error,
        "base_url": creds["base_url"],
        "client_ip": client_ip,
        "auto_login": {k: auto_login_state[k] for k in
                       ("enabled", "time", "scheduler", "next_run", "last_attempt", "last_result", "last_error")},
    })

@app.route("/api/client_ip", methods=["GET"])
def get_client_ip():
    return jsonify({"status": "success", "ip": _extract_public_client_ip(request)})

@app.route("/api/auth/get_client_otp", methods=["POST"])
def auth_get_client_otp():
    """
    Executes:
    1. LoginTOTP (initiate login challenge)
    2. GetClientLoginTOTP (retrieve the actual OTP generated by Choice)
    """
    data = request.get_json(silent=True) or {}
    creds = extract_credentials(data, request)
    mobile_no = creds["mobile_no"]
    vendor_id = creds["vendor_id"]
    api_key = creds["api_key"]
    base_url = creds["base_url"]

    if not mobile_no:
        return jsonify({"status": "error", "message": "Registered mobile number is required"}), 400
    if not vendor_id:
        return jsonify({"status": "error", "message": "Vendor ID / Client ID is required"}), 400
    if not api_key:
        return jsonify({"status": "error", "message": "API Key / Bearer token is required"}), 400

    key_info = jwt_expiry_info(api_key)
    if key_info["expired"]:
        return jsonify({
            "status": "error",
            "api_key_expired": True,
            "message": f"Your Choice API key expired on {key_info['expires_at']}. Generate a new API key in the Choice FinX portal and save it in /admin/bootstrap."
        }), 401

    auth_state["mobile_no"] = mobile_no
    auth_state["vendor_id"] = vendor_id
    auth_state["api_key"] = api_key
    auth_state["base_url"] = base_url

    encoded_mobile = encode_mobile(mobile_no)
    headers = {
        "VendorId": vendor_id,
        "Bearer": api_key,
        "Content-Type": "application/json"
    }

    # Step 1: LoginTOTP
    url_login = f"{base_url}/api/OpenAPIV1/LoginTOTP"
    payload = {"MobileNo": encoded_mobile}
    
    try:
        resp1 = requests.post(url_login, json=payload, headers=headers, timeout=15)
        resp1_json = resp1.json() if resp1.status_code == 200 else {}
    except Exception as e:
        resp1_json = {"Error": str(e)}

    # Step 2: GetClientLoginTOTP (Fetches the generated OTP)
    url_get_otp = f"{base_url}/api/OpenAPIV1/GetClientLoginTOTP"
    try:
        resp2 = requests.post(url_get_otp, json=payload, headers=headers, timeout=15)
        if resp2.status_code == 200:
            resp2_json = resp2.json()
            otp = resp2_json.get("Response")
            if otp:
                auth_state["last_otp"] = str(otp)
                return jsonify({
                    "status": "success",
                    "otp": str(otp),
                    "message": f"OTP successfully retrieved via GetClientLoginTOTP: {otp}",
                    "vendor_id": vendor_id,
                    "mobile_no": mobile_no,
                    "raw_login": resp1_json,
                    "raw_otp": resp2_json
                })
            else:
                return jsonify({
                    "status": "error",
                    "message": f"GetClientLoginTOTP returned no OTP: {resp2_json.get('Message') or resp2.text}",
                    "raw": resp2_json
                }), 400
        else:
            return jsonify({
                "status": "error",
                "message": f"GetClientLoginTOTP HTTP {resp2.status_code}: {resp2.text}"
            }), resp2.status_code
    except Exception as e:
        return jsonify({
            "status": "error",
            "message": f"Failed to call GetClientLoginTOTP: {str(e)}"
        }), 500

@app.route("/api/auth/validate", methods=["POST"])
def auth_validate():
    """
    Executes ValidateTOTP to verify OTP and obtain SessionId and AccessToken
    """
    data = request.get_json(silent=True) or {}
    creds = extract_credentials(data, request)
    otp = str(data.get("otp") or data.get("totp") or auth_state.get("last_otp") or "").strip()
    mobile_no = creds["mobile_no"]
    vendor_id = creds["vendor_id"]
    api_key = creds["api_key"]
    base_url = creds["base_url"]

    if not otp:
        return jsonify({"status": "error", "message": "OTP code is required"}), 400
    if not mobile_no:
        return jsonify({"status": "error", "message": "Mobile number is required"}), 400
    if not vendor_id or not api_key:
        return jsonify({"status": "error", "message": "Vendor ID and API Key are required"}), 400

    encoded_mobile = encode_mobile(mobile_no)
    auth_state["mobile_no"] = mobile_no
    auth_state["vendor_id"] = vendor_id
    auth_state["api_key"] = api_key
    auth_state["base_url"] = base_url

    url_validate = f"{base_url}/api/OpenAPIV1/ValidateTOTP"
    payload = {
        "MobileNo": encoded_mobile,
        "OTP": str(otp)
    }
    headers = {
        "VendorId": vendor_id,
        "Bearer": api_key,
        "Content-Type": "application/json"
    }

    try:
        resp = requests.post(url_validate, json=payload, headers=headers, timeout=15)
        if resp.status_code == 200:
            resp_json = resp.json()
            if resp_json.get("Status") == "Success" or resp_json.get("Response"):
                res_data = resp_json.get("Response", {})
                if isinstance(res_data, str):
                    session_id = res_data
                    access_token = api_key
                elif isinstance(res_data, dict):
                    session_id = res_data.get("SessionId") or res_data.get("session_id")
                    access_token = res_data.get("AccessToken") or api_key
                else:
                    session_id = f"sess_{int(datetime.datetime.now().timestamp())}"
                    access_token = api_key

                auth_state["session_id"] = str(session_id)
                auth_state["access_token"] = str(access_token)
                auth_state["logged_in"] = True
                auth_state["user_details"] = resp_json

                init_choice_client()
                save_session_to_file()

                return jsonify({
                    "status": "success",
                    "message": "Choice 2FA authentication verified successfully!",
                    "session_id": str(session_id),
                    "access_token": str(access_token),
                    "vendor_id": vendor_id,
                    "api_key": api_key,
                    "mobile_no": mobile_no,
                    "base_url": base_url,
                    "logged_in": True,
                    "data": resp_json
                })
            else:
                return jsonify({
                    "status": "error",
                    "message": f"ValidateTOTP failed: {resp_json.get('Message') or resp_json}",
                    "raw": resp_json
                }), 400
        else:
            return jsonify({
                "status": "error",
                "message": f"ValidateTOTP HTTP {resp.status_code}: {resp.text}"
            }), resp.status_code
    except Exception as e:
        return jsonify({
            "status": "error",
            "message": f"ValidateTOTP connection failed: {str(e)}"
        }), 500

@app.route("/api/auth/login_auto", methods=["POST"])
def auth_login_auto():
    """
    One-click login (LoginTOTP -> GetClientLoginTOTP -> ValidateTOTP), using the
    same code path as the daily auto-login. The session id, OTP and API key stay
    on the server: the response only says whether it worked.
    """
    data = request.get_json(silent=True) or {}
    creds = extract_credentials(data, request)
    try:
        perform_login("1-Click Login", creds={k: creds[k] for k in LONG_LIVED_KEYS}, attempts=2)
    except LoginError as e:
        return jsonify({"status": "error", "message": e.message, **e.extra}), e.status
    return jsonify({
        "status": "success",
        "message": "Choice login successful. The session stays active for today, and the app logs in again automatically each trading day.",
        "vendor_id": auth_state["vendor_id"],
        "logged_in": True,
    })

@app.route("/api/auth/manual", methods=["POST"])
def auth_manual():
    """Directly configure VendorId, ApiKey and SessionId"""
    data = request.get_json(silent=True) or {}
    creds = extract_credentials(data, request)
    vendor_id = creds["vendor_id"]
    api_key = creds["api_key"]
    session_id = creds["session_id"]
    base_url = creds["base_url"]
    
    if not vendor_id or not session_id:
        return jsonify({"status": "error", "message": "VendorId and SessionId are required"}), 400
        
    auth_state["vendor_id"] = vendor_id
    auth_state["api_key"] = api_key
    auth_state["session_id"] = session_id
    auth_state["base_url"] = base_url
    auth_state["logged_in"] = True
    
    init_choice_client()
    save_session_to_file()
    
    return jsonify({
        "status": "success",
        "message": "Session credentials saved successfully.",
        "vendor_id": vendor_id,
        "api_key": api_key,
        "session_id": session_id,
        "base_url": base_url,
        "logged_in": True
    })

@app.route("/api/scrip/search", methods=["GET"])
def search_scrip():
    """Fuzzy search scrips across master (Supports Names & Tokens)"""
    query = request.args.get("query", "").strip().upper()
    segment = request.args.get("segment", "").strip()

    results = []
    today = datetime.date.today()
    wants_options = bool(re.search(r"\d|CE$|PE$", query))

    # 1. Search dynamically from Choice ScripMaster
    master = get_scrip_master() if query else None
    if query and master:
        scored = []
        for row in master.all_rows:
            d_symbol = row.get('Symbol', '').strip().upper()
            d_sec_desc = row.get('SecDesc', '').strip().upper()
            d_token = row.get('Token', '').strip()
            if not (query in d_symbol or query in d_sec_desc or query == d_token or query in d_token):
                continue
            if segment and row.get('Segment', '').strip() != segment:
                continue
            instrument = row.get('Instrument', '').strip().upper()
            is_option = instrument in OPTION_INSTRUMENTS
            # "GOLD" matches ~12,000 option rows; hide them unless the query
            # names a strike, an expiry or CE/PE.
            if is_option and not wants_options:
                continue
            expiry = parse_expiry(row.get('Expiry'))
            if expiry and expiry < today:
                continue
            # Exact symbol first, then tradable futures/cash, then spot reference
            # rates (MCXSPOT/NCDEXSPOT), then options; nearest expiry first
            is_spot = row.get('Exchange', '').strip().upper().endswith('SPOT')
            scored.append((
                0 if d_symbol == query or d_token == query else 1,
                2 if is_option else (1 if is_spot else 0),
                expiry or datetime.date.min,
                d_symbol,
                row
            ))
        scored.sort(key=lambda item: item[:4])

        for *_, row in scored[:30]:
            try:
                results.append(contract_result(row))
            except Exception:
                continue

    # 2. Include / fallback to preset scrips (e.g. SENSEX Token 1, NIFTY 50 Token 26000)
    # so index presets are never drowned out by ETFs sharing the same name.
    seen_keys = {(int(r.get("segment_id") or 0), int(r.get("token") or 0)) for r in results}
    query_lower = query.lower()
    preset_hits = []
    for s in DEFAULT_SCRIPS:
        if segment and str(s.get("segment_id")) != segment:
            continue
        if not query_lower or query_lower in s["symbol"].lower() or query_lower in s["name"].lower() or query_lower in str(s["token"]):
            key = (int(s["segment_id"]), int(s["token"]))
            if key not in seen_keys:
                preset_hits.append(s)
                seen_keys.add(key)
    if preset_hits:
        results = preset_hits + results if results else preset_hits

    return jsonify({
        "status": "success",
        "count": len(results),
        "results": results[:30]
    })

@app.route("/api/scrip/resolve", methods=["GET"])
def resolve_scrip():
    """
    Resolve a commodity name (GOLD, SILVER, ...) to its nearest live MCX
    futures contract, with the lot multiplier the simulator needs.
    """
    symbol = request.args.get("symbol", "").strip().upper()
    if not symbol:
        return jsonify({"status": "error", "message": "symbol is required"}), 400
    if not get_scrip_master():
        return _master_loading_response()
    row = nearest_future(symbol)
    if not row:
        return jsonify({"status": "error", "message": f"No live MCX futures contract found for {symbol}."}), 404
    return jsonify({"status": "success", "result": scrip_row_to_result(row)})

def _master_loading_response():
    loading = scrip_master_loading()
    if not loading:
        start_scrip_master_load()
    msg = "Choice contract list is still loading. Retrying automatically…"
    if scrip_master_error and not loading:
        msg = f"Choice contract list unavailable ({scrip_master_error}). Retrying automatically…"
    return jsonify({
        "status": "error",
        "loading": True,
        "retry_after": 3,
        "message": msg
    }), 503

@app.route("/api/scrip/status", methods=["GET"])
def scrip_status():
    """Loads the contract list (waiting for it) and reports its state. The page
    calls this on open so the list is ready before the user picks a contract."""
    wait = SCRIP_MASTER_WAIT_SECONDS if request.args.get("wait", "1") != "0" else 0
    master = get_scrip_master(wait=wait)
    body = {
        "status": "success" if master else "error",
        "loaded": bool(master),
        "loading": scrip_master_loading(),
        "contracts": len(getattr(master, "all_rows", []) or []),
        "date": getattr(master, "loaded_date", ""),
        "stale": bool(master and callable(getattr(master, "is_stale", None)) and master.is_stale()),
        "load_seconds": scrip_master_load_seconds,
        "error": scrip_master_error,
    }
    return jsonify(body), (200 if master else 503)

@app.route("/api/scrip/chain", methods=["GET"])
def scrip_chain():
    """
    Live expiries for an underlying in a derivatives segment, each with its
    future (if listed) and the strikes that have CE/PE contracts. The strike
    picker fills its Expiry and Strike lists from this.
    """
    symbol = request.args.get("symbol", "").strip()
    segment = derivative_segment(request.args.get("segment", "2"))
    if not symbol:
        return jsonify({"status": "error", "message": "symbol is required"}), 400
    if segment not in DERIVATIVE_SEGMENTS:
        return jsonify({"status": "error", "message": f"Segment {segment} has no futures or options."}), 400
    if not get_scrip_master():
        return _master_loading_response()
    resolved, chain = build_chain(symbol, segment)
    if not chain:
        return jsonify({
            "status": "error",
            "message": f"No live futures or options for {symbol.upper()} in segment {segment}. "
                       "Choice's contract list only holds contracts that have not expired."
        }), 404
    return jsonify({"status": "success", "symbol": resolved, "segment_id": int(segment), "expiries": chain})

@app.route("/api/scrip/contract", methods=["GET"])
def scrip_contract():
    """
    Resolve symbol + segment + expiry + kind (FUT / CE / PE) + strike to the
    Choice token, so the user enters a strike price instead of a token.
    """
    symbol = request.args.get("symbol", "").strip()
    segment = derivative_segment(request.args.get("segment", "2"))
    kind = request.args.get("type", "FUT").strip().upper()
    expiry = request.args.get("expiry", "").strip()
    strike_raw = request.args.get("strike", "").strip()
    if not symbol:
        return jsonify({"status": "error", "message": "symbol is required"}), 400
    if kind not in ("FUT", "CE", "PE"):
        return jsonify({"status": "error", "message": "type must be FUT, CE or PE"}), 400
    if segment not in DERIVATIVE_SEGMENTS:
        return jsonify({"status": "error", "message": f"Segment {segment} has no futures or options."}), 400
    strike = None
    if kind in ("CE", "PE"):
        try:
            strike = float(strike_raw)
        except ValueError:
            return jsonify({"status": "error", "message": "Enter a strike price for CE / PE."}), 400
        if strike <= 0:
            return jsonify({"status": "error", "message": "Strike price must be above zero."}), 400
    if not get_scrip_master():
        return _master_loading_response()
    row, nearby = find_contract(symbol, segment, expiry, kind, strike)
    if not row:
        label = f"{symbol.upper()} {expiry or ''} {'' if kind == 'FUT' else f'{strike:g} '}{kind}".replace("  ", " ")
        message = f"No live contract for {label.strip()}."
        if nearby:
            message += " Listed strikes nearby: " + ", ".join(f"{s:g}" for s in nearby)
        return jsonify({"status": "error", "message": message, "nearby_strikes": nearby}), 404
    return jsonify({"status": "success", "result": contract_result(row)})

def parse_date_to_1980_seconds(date_val: str, is_end: bool = False) -> int:
    """Calculates seconds since 1980-01-01 00:00:00 as required by Choice Historical API"""
    epoch_1980 = datetime.datetime(1980, 1, 1)
    date_str = str(date_val).strip()
    try:
        if " " in date_str:
            dt = datetime.datetime.strptime(date_str, "%Y-%m-%d %H:%M:%S")
        else:
            dt = datetime.datetime.strptime(date_str, "%Y-%m-%d")
            if is_end:
                dt = dt.replace(hour=23, minute=59, second=59)
        return int((dt - epoch_1980).total_seconds())
    except Exception:
        # Default fallback
        dt = datetime.datetime.now()
        if is_end:
            dt = dt.replace(hour=23, minute=59, second=59)
        return int((dt - epoch_1980).total_seconds())

@app.route("/api/historical", methods=["POST"])
def get_historical_candles():
    """
    Fetch historical candlestick data from Choice OpenAPI /api/OpenGraph/ChartData
    Standardizes output to [{ dt: 'YYYY-MM-DD HH:MM:SS', o, h, l, c, v }]
    """
    data = request.get_json(silent=True) or {}
    creds = extract_credentials(data, request)
    segment_id = int(data.get("segment_id", 1))
    token = data.get("token")
    from_date = data.get("from_date", "").strip()
    to_date = data.get("to_date", "").strip()
    interval = str(data.get("interval", "1")).strip()

    if not token:
        return jsonify({"status": "error", "message": "Scrip token is required"}), 400

    if not creds.get("vendor_id"):
        return jsonify({
            "status": "error",
            "message": "Choice Client ID / Vendor ID is missing. Please click 'Login' in the top bar to log in or configure your Choice credentials."
        }), 401

    if not creds.get("api_key"):
        return jsonify({
            "status": "error",
            "message": "Choice API Key is missing. Open /admin/bootstrap (or the desktop app) to store your Choice API key."
        }), 401

    key_info = jwt_expiry_info(creds.get("api_key"))
    if key_info["expired"]:
        return jsonify({
            "status": "error",
            "api_key_expired": True,
            "message": f"Your Choice API key expired on {key_info['expires_at']}. Generate a new API key in the Choice FinX portal, save it in /admin/bootstrap, and click 1-Click Login."
        }), 401

    # Sessions the server manages itself can be renewed by the server; a session
    # the caller passed in explicitly is the caller's to renew.
    server_session = not (data.get("session_id") or request.headers.get("X-Session-Id")
                          or request.headers.get("Authorization"))
    if not creds.get("session_id"):
        if not (server_session and can_auto_login()):
            return jsonify({
                "status": "error",
                "message": "No active Choice session for today. Please click 'Login' → '1-Click Login' in the top bar first."
            }), 401
        # First data request of the day (or a host with no scheduler): log in now.
        try:
            perform_login("first data request of the day", attempts=2, only_if_needed=True)
        except LoginError as e:
            return jsonify({"status": "error", "message": f"Automatic Choice login failed: {e.message}", **e.extra}), e.status
        creds = extract_credentials(data, request)

    # Direct HTTP Request with 1980 epoch dates
    from_sec = parse_date_to_1980_seconds(from_date, is_end=False)
    to_sec = parse_date_to_1980_seconds(to_date, is_end=True)

    primary_url = f"{creds['base_url']}/api/OpenGraph/ChartData"
    alt_base = "https://finx.choiceindia.com" if "finxomne" in creds['base_url'] else "https://finxomne.choiceindia.com"
    alt_url = f"{alt_base}/api/OpenGraph/ChartData"

    payload = {
        "SegmentId": segment_id,
        "Token": int(token),
        "FromDate": from_sec,
        "ToDate": to_sec,
        "Interval": interval
    }

    for attempt in range(2):
        req_headers = get_headers(creds, req_obj=request)
        urls_to_try = [primary_url, alt_url]
        last_resp_text = ""
        last_status = 500

        for current_url in urls_to_try:
            try:
                resp = requests.post(current_url, json=payload, headers=req_headers, timeout=30)
                last_status = resp.status_code
                last_resp_text = resp.text

                if resp.status_code == 200:
                    res_json = resp.json()
                    if res_json.get("Status") == "Success":
                        chart_resp = res_json.get("Response") or {}
                        history = chart_resp.get("lstChartHistory") or []
                        divisor = float(chart_resp.get("PriceDivisor", 1) or 1)
                        epoch_1980 = datetime.datetime(1980, 1, 1)

                        bars = []
                        for row in history:
                            parts = str(row).split(",")
                            if len(parts) >= 6:
                                sec_offset = int(float(parts[0]))
                                dt_obj = epoch_1980 + datetime.timedelta(seconds=sec_offset)
                                bars.append({
                                    "dt": dt_obj.strftime("%Y-%m-%d %H:%M:%S"),
                                    "o": float(parts[1]) / divisor,
                                    "h": float(parts[2]) / divisor,
                                    "l": float(parts[3]) / divisor,
                                    "c": float(parts[4]) / divisor,
                                    "v": float(parts[5])
                                })

                        if bars:
                            return jsonify({
                                "status": "success",
                                "count": len(bars),
                                "bars": bars,
                                "gateway": current_url
                            })
                        else:
                            is_avail = chart_resp.get("IsDataAvailable", False)
                            return jsonify({
                                "status": "error",
                                "message": f"Choice OpenAPI connected successfully, but returned no candles for Token {token} on Segment {segment_id} (IsDataAvailable={is_avail}).\n\nTips:\n• For NIFTY 50 Index use Token: 26000 (Segment: 1)\n• For BANKNIFTY Index use Token: 26009 (Segment: 1)\n• For SENSEX Index use Token: 1 (Segment: 3)\n• For stocks, search by name in the Symbol box.\n• Ensure the selected date range contains active market trading days.",
                                "raw": res_json
                            }), 404
                    else:
                        last_resp_text = res_json.get("Message") or res_json.get("Reason") or resp.text
                        # Choice can report a dead session as HTTP 200 + an error message.
                        last_status = 401 if SESSION_REJECTED_RE.search(str(last_resp_text)) else 400
            except Exception as e:
                last_status = 502
                last_resp_text = str(e)
                continue

        # Choice ended the session (new day, or a login elsewhere): log in again
        # once and repeat the request instead of leaving the user logged out.
        if (last_status == 401 and attempt == 0 and server_session
                and relogin_after_rejection("Choice rejected the session (401)")):
            creds = extract_credentials(data, request)
            continue
        if last_status == 401 and attempt == 1:
            relogin_did_not_help()
        break

    client_ip = _extract_public_client_ip(request)

    if last_status == 401:
        ip_note = f" (Client IP: {client_ip})" if client_ip else ""
        return jsonify({
            "status": "error",
            "message": f"Choice API 401 Unauthorized: {last_resp_text}.{ip_note} Your Choice session may have expired (click 1-Click Login) or your Choice Portal API Key static IP must match your public IP.",
            "client_ip": client_ip,
            "tried_gateways": urls_to_try
        }), 401

    return jsonify({
        "status": "error",
        "message": f"Choice API Error (HTTP {last_status}): {last_resp_text}",
        "client_ip": client_ip
    }), last_status

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    print("=" * 65)
    print(f"  GROT Dynamic Ladder Simulator Server running on http://localhost:{port}")
    print("  Choice SDK: Direct HTTP + Lightweight ScripMaster")
    print(f"  Session Status: {'Active Logged In' if auth_state['logged_in'] else 'Login Required'}")
    print("=" * 65)
    start_auto_login_scheduler()
    app.run(host="0.0.0.0", port=port, debug=False)

