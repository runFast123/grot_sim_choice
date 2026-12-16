import os
import re
import sys
import datetime
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

# Windows consoles default to cp1252, which cannot encode the rupee sign.
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

os.environ.setdefault("SCRIP_MASTER_AUTOLOAD", "0")  # tests stub the contract list
from server import app, parse_date_to_1980_seconds, INDEX_FILE, auth_state  # noqa: E402

def audit_html_dom():
    print("==================================================")
    print("1. AUDITING HTML DOM ID CONSISTENCY")
    print("==================================================")
    with open(os.path.join(ROOT, INDEX_FILE), "r", encoding="utf-8") as f:
        html = f.read()

    # Find IDs referenced in JS
    js_refs = set(re.findall(r"\$\(['\"]([a-zA-Z0-9_-]+)['\"]", html))
    # Find IDs defined in HTML elements
    html_ids = set(re.findall(r'id=["\']([a-zA-Z0-9_-]+)["\']', html))

    missing = [r for r in js_refs if r not in html_ids]
    print(f"Referenced DOM IDs in JS: {len(js_refs)}")
    print(f"Declared DOM IDs in HTML: {len(html_ids)}")
    if missing:
        print(f"WARNING: Missing DOM IDs referenced in JS: {missing}")
    else:
        print("PASS: All referenced DOM IDs exist in HTML elements.")
    assert len(missing) == 0, f"Found missing DOM IDs: {missing}"

def audit_simulation_algorithms():
    print("\n==================================================")
    print("2. AUDITING SIMULATION ENGINE & QUANTITATIVE MATH")
    print("==================================================")

    # Test Case A: BUY direction ladder with multiple target hits, resets, gap downs, and max position cap
    candles_buy = [
        {'dt': datetime.datetime(2026, 3, 1, 9, 15), 'o': 100.0, 'h': 101.0, 'l': 98.0, 'c': 99.0, 'v': 1000}, # Hits initial anchor 100
        {'dt': datetime.datetime(2026, 3, 1, 9, 16), 'o': 99.0, 'h': 106.0, 'l': 99.0, 'c': 105.5, 'v': 1200}, # Hits target 100+5 = 105, triggers squareoff, queues next at 105-5=100
        {'dt': datetime.datetime(2026, 3, 1, 9, 17), 'o': 105.0, 'h': 106.0, 'l': 93.0, 'c': 94.0, 'v': 1500}, # Downward move: enters 100, 95
        {'dt': datetime.datetime(2026, 3, 1, 9, 18), 'o': 94.0, 'h': 101.0, 'l': 94.0, 'c': 100.5, 'v': 1100}, # Rebound: hits target for 95 (100) and 100 (105)
        {'dt': datetime.datetime(2026, 3, 1, 9, 19), 'o': 100.5, 'h': 102.0, 'l': 100.0, 'c': 101.0, 'v': 900}
    ]

    config_buy = {'dir': 'buy', 'step': 5.0, 'square': 5.0, 'per_qty': 50, 'total_qty': 200, 'max_lots': 4, 'cost': 15.0}
    res_buy = run_engine(candles_buy, config_buy, anchor=100.0)
    print(f"BUY Simulation Result -> Trades: {len(res_buy['trades'])}, Realised: ₹{res_buy['net_realised']:.2f}, Max Drawdown: ₹{res_buy['max_dd']:.2f}")
    assert len(res_buy['trades']) >= 2, "Buy ladder must complete profitable scalps"

    # Test Case B: SHORT direction ladder
    candles_short = [
        {'dt': datetime.datetime(2026, 3, 1, 9, 15), 'o': 100.0, 'h': 102.0, 'l': 99.0, 'c': 101.0, 'v': 1000}, # Hits short anchor 100
        {'dt': datetime.datetime(2026, 3, 1, 9, 16), 'o': 101.0, 'h': 101.5, 'l': 94.0, 'c': 94.5, 'v': 1200}, # Drops to 94: hits cover target 100-5=95, queues next short at 95+5=100
        {'dt': datetime.datetime(2026, 3, 1, 9, 17), 'o': 95.0, 'h': 107.0, 'l': 95.0, 'c': 106.0, 'v': 1500}, # Rises to 107: enters short at 100, 105
        {'dt': datetime.datetime(2026, 3, 1, 9, 18), 'o': 106.0, 'h': 106.0, 'l': 98.0, 'c': 99.0, 'v': 1100}  # Drops to 98: covers 105 target at 100
    ]
    config_short = {'dir': 'short', 'step': 5.0, 'square': 5.0, 'per_qty': 50, 'total_qty': 200, 'max_lots': 4, 'cost': 15.0}
    res_short = run_engine(candles_short, config_short, anchor=100.0)
    print(f"SHORT Simulation Result -> Trades: {len(res_short['trades'])}, Realised: ₹{res_short['net_realised']:.2f}, Max Drawdown: ₹{res_short['max_dd']:.2f}")
    assert len(res_short['trades']) >= 2, "Short ladder must complete profitable scalps"

    # Test Case C: Zero Division & Edge Conditions Test (Zero trades, zero drawdown, zero capital)
    empty_res = run_engine([], config_buy, anchor=100.0)
    assert empty_res['win_rate'] == 0.0
    assert empty_res['recovery_factor'] == 0.0
    assert empty_res['return_on_capital'] == 0.0

    # Test Case D: Gap-up through the buy target (carry forward, next-day open).
    # Two lots bought at 100 and 95, target 75 points. The next day opens at
    # 200, above both targets (175, 170): both lots must exit at the open, not
    # at their 75-point levels, and the next buy is the open minus the step.
    gap_cfg = {'dir': 'buy', 'step': 5.0, 'square': 75.0, 'per_qty': 50, 'total_qty': 100, 'max_lots': 2, 'cost': 0.0}
    gap_up = [
        {'dt': datetime.datetime(2026, 3, 2, 15, 29), 'o': 101.0, 'h': 101.0, 'l': 94.0, 'c': 96.0, 'v': 1000},
        {'dt': datetime.datetime(2026, 3, 3, 9, 15), 'o': 200.0, 'h': 205.0, 'l': 199.0, 'c': 204.0, 'v': 1000},
    ]
    res_gap = run_engine(gap_up, gap_cfg, anchor=100.0)
    exits = sorted((t['entry'], t['exit'], t['reason']) for t in res_gap['trades'])
    assert exits == [(95.0, 200.0, 'GAP SQUARE-OFF @ OPEN'), (100.0, 200.0, 'GAP SQUARE-OFF @ OPEN')], exits
    assert sum(t['gross'] for t in res_gap['trades']) == (200 - 100) * 50 + (200 - 95) * 50

    # Test Case E: Gap-down through the short cover target.
    gap_cfg_short = dict(gap_cfg, dir='short')
    gap_down = [
        {'dt': datetime.datetime(2026, 3, 2, 15, 29), 'o': 99.0, 'h': 106.0, 'l': 99.0, 'c': 104.0, 'v': 1000},
        {'dt': datetime.datetime(2026, 3, 3, 9, 15), 'o': 0.5, 'h': 1.0, 'l': 0.2, 'c': 0.8, 'v': 1000},
    ]
    res_gd = run_engine(gap_down, gap_cfg_short, anchor=100.0)
    exits = sorted((t['entry'], t['exit'], t['reason']) for t in res_gd['trades'])
    assert exits == [(100.0, 0.5, 'GAP SQUARE-OFF @ OPEN'), (105.0, 0.5, 'GAP SQUARE-OFF @ OPEN')], exits

    # Test Case F: No gap -- the open is short of the target, so it still fills
    # at the 75-point level intraday.
    no_gap = [gap_up[0], dict(gap_up[1], o=150.0, h=180.0, l=149.0, c=178.0)]
    res_ng = run_engine(no_gap, gap_cfg, anchor=100.0)
    exits = sorted((t['entry'], t['exit'], t['reason']) for t in res_ng['trades'])
    assert exits == [(95.0, 170.0, 'STEP SQUARE-OFF'), (100.0, 175.0, 'STEP SQUARE-OFF')], exits
    print("PASS: Gap-up / gap-down square-offs fill at the open; normal exits at the target.")

    # Test Case G: Entry gaps. A buy level of 95 is resting overnight; the next
    # day opens at 80, so the lot fills at 80 (never traded at 95) and the
    # ladder continues from that fill (next buy 75), not from 90.
    entry_gap = [
        {'dt': datetime.datetime(2026, 3, 2, 15, 29), 'o': 101.0, 'h': 101.0, 'l': 99.0, 'c': 100.0, 'v': 1000},
        {'dt': datetime.datetime(2026, 3, 3, 9, 15), 'o': 80.0, 'h': 82.0, 'l': 78.0, 'c': 81.0, 'v': 1000},
    ]
    res_eg = run_engine(entry_gap, dict(gap_cfg, total_qty=150, max_lots=3), anchor=100.0)
    assert [(p['entry'], p['gap']) for p in res_eg['positions']] == [(100.0, False), (80.0, True)], res_eg['positions']

    # Test Case H: Short entry gap-up. Short level 105 resting; opens at 120.
    entry_gap_s = [
        {'dt': datetime.datetime(2026, 3, 2, 15, 29), 'o': 99.0, 'h': 101.0, 'l': 99.0, 'c': 100.0, 'v': 1000},
        {'dt': datetime.datetime(2026, 3, 3, 9, 15), 'o': 120.0, 'h': 122.0, 'l': 118.0, 'c': 121.0, 'v': 1000},
    ]
    res_egs = run_engine(entry_gap_s, dict(gap_cfg_short, total_qty=150, max_lots=3), anchor=100.0)
    assert [(p['entry'], p['gap']) for p in res_egs['positions']] == [(100.0, False), (120.0, True)], res_egs['positions']
    print("PASS: Gap-down buy / gap-up short entries fill at the open and the ladder chains from the fill.")
    print("PASS: Mathematical models, order matching, and zero-division fallbacks verified.")

def run_engine(candles, config, anchor=100.0):
    positions = []
    pending_levels = [anchor]
    trades = []
    max_qty_used = 0
    cumulative_qty = 0
    last_square_off = None
    grot_peak = 0.0
    max_grot_dd = 0.0
    peak_capital = 0.0

    def level_key(lvl): return round(float(lvl), 6)
    def net_qty(): return sum(p['qty'] for p in positions)
    def open_pnl(price): return sum((price - p['entry']) * (1 if p['side'] == 'buy' else -1) * p['qty'] for p in positions)
    def queue_level(lvl):
        key = level_key(lvl)
        if not any(level_key(x) == key for x in pending_levels) and not any(level_key(p['entry']) == key for p in positions):
            pending_levels.append(lvl)

    def add_entry(level, b, gap=False):
        nonlocal max_qty_used, cumulative_qty, peak_capital
        room = config['total_qty'] - net_qty()
        qty = config['per_qty']
        if room < qty or any(level_key(p['entry']) == level_key(level) for p in positions):
            return False
        positions.append({'side': config['dir'], 'entry': level, 'entry_time': b['dt'], 'qty': qty, 'level': level, 'gap': gap})
        cumulative_qty += qty
        max_qty_used = max(max_qty_used, net_qty())
        curr_cap = sum(p['entry'] * p['qty'] for p in positions)
        peak_capital = max(peak_capital, curr_cap)
        queue_level(level - config['step'] if config['dir'] == 'buy' else level + config['step'])
        return True

    def close_one(p, price, b, reason):
        gross = (price - p['entry']) * (1 if p['side'] == 'buy' else -1) * p['qty']
        net = gross - config['cost']
        trades.append({**p, 'exit': price, 'exit_time': b['dt'], 'gross': gross, 'net': net, 'reason': reason})
        positions.remove(p)

    def process_targets(b):
        nonlocal last_square_off, pending_levels
        blocked = set()
        latest_target = None
        for p in list(positions):
            target = p['entry'] + config['square'] if p['side'] == 'buy' else p['entry'] - config['square']
            hit = b['h'] >= target if p['side'] == 'buy' else b['l'] <= target
            if hit:
                # A gap past the target never traded there: fill at the open.
                gap = b['o'] > target if p['side'] == 'buy' else b['o'] < target
                fill = b['o'] if gap else target
                if latest_target is None:
                    latest_target = fill
                else:
                    latest_target = max(latest_target, fill) if config['dir'] == 'buy' else min(latest_target, fill)
                close_one(p, fill, b, 'GAP SQUARE-OFF @ OPEN' if gap else 'STEP SQUARE-OFF')
        if latest_target is not None:
            last_square_off = latest_target
            pending_levels = []
            chase = latest_target - config['step'] if config['dir'] == 'buy' else latest_target + config['step']
            while any(level_key(p['entry']) == level_key(chase) for p in positions):
                chase = chase - config['step'] if config['dir'] == 'buy' else chase + config['step']
            blocked.add(level_key(chase))
            queue_level(chase)
        return blocked

    def process_entries(b, blocked, resting=frozenset()):
        safety = 0
        while net_qty() + config['per_qty'] <= config['total_qty'] and safety < config['max_lots'] * 3:
            safety += 1
            curr_pending = [lvl for lvl in pending_levels if not any(level_key(p['entry']) == level_key(lvl) for p in positions)]
            curr_pending.sort(reverse=(config['dir'] == 'buy'))
            target_lvl = None
            for lvl in curr_pending:
                if level_key(lvl) not in blocked and (b['l'] <= lvl if config['dir'] == 'buy' else b['h'] >= lvl):
                    target_lvl = lvl
                    break
            if target_lvl is None:
                break
            pending_levels.remove(target_lvl)
            # A level resting before the bar opened that the open gapped past fills at the open.
            gap = level_key(target_lvl) in resting and (b['o'] < target_lvl if config['dir'] == 'buy' else b['o'] > target_lvl)
            if not add_entry(b['o'] if gap else target_lvl, b, gap):
                break

    for b in candles:
        resting = {level_key(x) for x in pending_levels}
        blocked = process_targets(b)
        process_entries(b, blocked, resting)
        cur_grot = sum(t['net'] for t in trades) + open_pnl(b['c'])
        grot_peak = max(grot_peak, cur_grot)
        max_grot_dd = max(max_grot_dd, grot_peak - cur_grot)

    net_realised = sum(t['net'] for t in trades)
    wins = len([t for t in trades if t['net'] > 0])
    win_rate = (wins / len(trades) * 100.0) if trades else 0.0
    return_on_cap = (net_realised / peak_capital * 100.0) if peak_capital > 0 else 0.0
    recovery_factor = (net_realised / max_grot_dd) if max_grot_dd > 0 else 0.0

    return {
        'trades': trades,
        'positions': positions,
        'net_realised': net_realised,
        'max_qty_used': max_qty_used,
        'max_dd': max_grot_dd,
        'win_rate': win_rate,
        'return_on_capital': return_on_cap,
        'recovery_factor': recovery_factor
    }

def audit_flask_server():
    print("\n==================================================")
    print("3. AUDITING FLASK BACKEND & SERVERLESS API ENDPOINTS")
    print("==================================================")
    client = app.test_client()

    # 1. Root route
    r = client.get('/')
    assert r.status_code == 200, "Root must return 200"

    # 2. Client IP detection
    r = client.get('/api/client_ip')
    assert r.status_code == 200, "Client IP must return 200"
    assert "ip" in r.get_json(), "Must contain ip"

    # 3. Auth status endpoint. It is unauthenticated, so it may only publish
    #    booleans and non-sensitive identifiers -- never a secret, the live OTP,
    #    or the registered mobile number.
    r = client.get('/api/auth/status')
    assert r.status_code == 200, "Status must return 200"
    payload = r.get_json()
    forbidden = {"api_key", "session_id", "access_token", "last_otp", "otp", "mobile_no", "password"}
    exposed = forbidden.intersection(payload.keys())
    assert not exposed, f"/api/auth/status leaks sensitive fields: {sorted(exposed)}"

    # 4. Scrip search
    r = client.get('/api/scrip/search?query=reliance')
    assert r.status_code == 200
    res = r.get_json()
    assert res['count'] >= 1
    assert res['results'][0]['symbol'] == 'RELIANCE'

    # 5. Missing auth on historical. Isolated from whatever credentials this
    #    machine happens to hold, so the guard is always genuinely exercised and
    #    the request can never escape to the live Choice gateway.
    saved_state = dict(auth_state)
    saved_env = {k: os.environ.pop(k) for k in
                 ("CHOICE_VENDOR_ID", "CHOICE_API_KEY", "CHOICE_MOBILE",
                  "CHOICE_SESSION_ID", "CHOICE_ACCESS_TOKEN")
                 if k in os.environ}
    try:
        for key in ("vendor_id", "api_key", "mobile_no", "session_id", "access_token"):
            auth_state[key] = ""
        auth_state["logged_in"] = False
        r = client.post('/api/historical', json={"token": 26000, "from_date": "2026-03-01", "to_date": "2026-03-02"})
        assert r.status_code == 401, "Historical without auth should return 401"

        # Having vendor_id + api_key WITHOUT today's session_id must still return 401
        import base64, json as _json
        exp_past = _json.dumps({"UserId": "V1", "CliIPAddress": "203.0.113.10", "exp": 1577836800}).encode()
        expired_jwt = "eyJhbGciOiJIUzI1NiJ9." + base64.urlsafe_b64encode(exp_past).decode().rstrip("=") + ".sig"
        exp_future = _json.dumps({"UserId": "V1", "CliIPAddress": "203.0.113.10", "exp": 4102444800}).encode()
        valid_jwt = "eyJhbGciOiJIUzI1NiJ9." + base64.urlsafe_b64encode(exp_future).decode().rstrip("=") + ".sig"

        auth_state["vendor_id"] = "V1"
        auth_state["api_key"] = valid_jwt
        auth_state["mobile_no"] = "9876543210"
        auth_state["session_id"] = ""
        r = client.post('/api/historical', json={"token": 26000, "from_date": "2026-03-01", "to_date": "2026-03-02"})
        assert r.status_code == 401, f"Historical without session_id must return 401, got {r.status_code}"

        # Expired JWT detection in status, login_auto, and historical
        auth_state["api_key"] = expired_jwt
        auth_state["session_id"] = "S1"
        r = client.get('/api/auth/status')
        assert r.get_json()["api_key_expired"] is True, "status must flag expired API key JWT"
        r = client.post('/api/auth/login_auto', json={})
        assert r.status_code == 401 and r.get_json().get("api_key_expired") is True
        r = client.post('/api/historical', json={"token": 26000, "from_date": "2026-03-01", "to_date": "2026-03-02"})
        assert r.status_code == 401 and r.get_json().get("api_key_expired") is True

        # Loopback IP must not be forwarded in X-Forwarded-For / Client-IP
        import server as _srv
        with app.test_request_context('/api/historical', environ_base={'REMOTE_ADDR': '127.0.0.1'}):
            from flask import request as _req
            hdrs = _srv.get_headers({"vendor_id": "V1", "api_key": "K1", "session_id": "S1"}, req_obj=_req)
            assert "X-Forwarded-For" not in hdrs and "Client-IP" not in hdrs, f"Loopback leaked into Choice headers: {hdrs}"
        with app.test_request_context('/api/historical', headers={'X-Forwarded-For': '8.8.8.8'}):
            from flask import request as _req
            hdrs = _srv.get_headers({"vendor_id": "V1", "api_key": "K1", "session_id": "S1"}, req_obj=_req)
            assert hdrs.get("X-Forwarded-For") == "8.8.8.8"
    finally:
        auth_state.clear()
        auth_state.update(saved_state)
        os.environ.update(saved_env)

    # 6. Static catch-all must never leak source, secrets or session files
    for leak in ('server.py', 'secrets.json', '.choice_session.json', 'requirements.txt'):
        r = client.get('/' + leak)
        assert r.status_code == 404, f"Static route leaked {leak} (HTTP {r.status_code})"

    # 7. Secrets bootstrap page is reachable (the login modal links to it)
    r = client.get('/admin/bootstrap')
    assert r.status_code == 200, "/admin/bootstrap must render the secrets form"
    r = client.post('/admin/bootstrap', json={"vendor_id": "", "api_key": "", "mobile_no": ""})
    assert r.status_code == 400, "/admin/bootstrap must reject incomplete credentials"

    # 8. Date parser calculation check
    sec1 = parse_date_to_1980_seconds("2026-01-01")
    sec2 = parse_date_to_1980_seconds("2026-01-01 09:15:00")
    assert sec2 > sec1
    assert sec2 - sec1 == 9 * 3600 + 15 * 60

    print("PASS: All Flask endpoints, date parsers, and error guards functioning properly.")

def audit_credential_persistence():
    """
    The two credential lifetimes must stay separate. A session file from an
    earlier day has to keep yielding vendor_id / api_key / mobile_no, otherwise
    the user is forced through /admin/bootstrap again every single calendar day
    before they can even reach the login button.
    """
    print("\n==================================================")
    print("4. AUDITING CREDENTIAL LIFETIME SEPARATION")
    print("==================================================")
    import json
    import tempfile
    import datetime as _dt
    import server

    tmp = tempfile.mkdtemp()
    saved = (server.SESSION_FILE, server.SECRETS_FILE, dict(server.auth_state))

    def reset():
        for k in server.LONG_LIVED_KEYS + ("session_id", "access_token"):
            server.auth_state[k] = ""
        server.auth_state["base_url"] = server.DEFAULT_BASE_URL
        server.auth_state["logged_in"] = False

    def write(name, obj):
        path = os.path.join(tmp, name)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(obj, f)
        return path

    try:
        server.SECRETS_FILE = os.path.join(tmp, "absent.json")

        # A session file from a previous day
        server.SESSION_FILE = write("stale.json", {
            "date": "2020-01-01", "vendor_id": "V1", "api_key": "K1",
            "mobile_no": "M1", "session_id": "SESSION_OLD", "access_token": "TOKEN_OLD"
        })
        reset()
        server.load_secrets_from_file()
        fresh = server.load_session_from_file()
        assert server.auth_state["api_key"] == "K1", "stale session file must still yield the api key"
        assert server.auth_state["vendor_id"] == "V1", "stale session file must still yield the vendor id"
        assert server.auth_state["mobile_no"] == "M1", "stale session file must still yield the mobile number"
        assert not server.auth_state["session_id"], "an expired session id must NOT be restored"
        assert fresh is False, "a stale file must not report a live session"
        print("PASS: expired session dropped, long-lived credentials retained.")

        # Today's session file
        server.SESSION_FILE = write("fresh.json", {
            "date": server.ist_today(), "vendor_id": "V1", "api_key": "K1",
            "mobile_no": "M1", "session_id": "SESSION_NEW", "access_token": "TOKEN_NEW"
        })
        reset()
        assert server.load_session_from_file() is True
        assert server.auth_state["session_id"] == "SESSION_NEW"
        print("PASS: same-day session restored without re-login.")

        # A rotated key in secrets.json must not be overwritten by the older copy
        server.SECRETS_FILE = write("secrets.json", {
            "vendor_id": "V2", "api_key": "K_ROTATED", "mobile_no": "M2"
        })
        server.SESSION_FILE = write("stale2.json", {
            "date": "2020-01-01", "vendor_id": "V1", "api_key": "K_STALE",
            "mobile_no": "M1", "session_id": "SESSION_OLD"
        })
        reset()
        server.load_secrets_from_file()
        server.load_session_from_file()
        assert server.auth_state["api_key"] == "K_ROTATED", "secrets.json must outrank the session file copy"
        print("PASS: rotated credentials outrank the cached session copy.")
    finally:
        server.SESSION_FILE, server.SECRETS_FILE = saved[0], saved[1]
        server.auth_state.clear()
        server.auth_state.update(saved[2])

def calculate_trade_cost(side, entry, exit_price, qty, config):
    model = config.get('cost_model', 'fo_futures')
    if model == 'zero':
        return 0.0
    if model == 'flat_custom':
        return float(max(0.0, config.get('cost', 0.0)))

    buy_price = entry if side == 'buy' else exit_price
    sell_price = exit_price if side == 'buy' else entry
    turnover_buy = buy_price * qty
    turnover_sell = sell_price * qty
    total_turnover = turnover_buy + turnover_sell

    base_brok = float(max(0.0, config.get('brokerage_rate', 20.0)))
    if model == 'cash_intra':
        brokerage_buy = min(base_brok, turnover_buy * 0.0003)
        brokerage_sell = min(base_brok, turnover_sell * 0.0003)
    else:
        brokerage_buy = base_brok
        brokerage_sell = base_brok
    brokerage = brokerage_buy + brokerage_sell

    stt = 0.0
    if model == 'fo_futures':
        stt = turnover_sell * 0.0002
    elif model == 'fo_options':
        stt = turnover_sell * 0.001
    elif model == 'cash_intra':
        stt = turnover_sell * 0.00025
    elif model == 'mcx_futures':
        stt = turnover_sell * 0.0001

    txn = 0.0
    if model == 'fo_futures':
        txn = total_turnover * 0.0000173
    elif model == 'fo_options':
        txn = total_turnover * 0.00035
    elif model == 'cash_intra':
        txn = total_turnover * 0.0000297
    elif model == 'mcx_futures':
        txn = total_turnover * 0.000021

    sebi = total_turnover * 0.000001
    gst = (brokerage + txn + sebi) * 0.18

    stamp = 0.0
    if model in ('fo_futures', 'mcx_futures'):
        stamp = turnover_buy * 0.00002
    elif model in ('fo_options', 'cash_intra'):
        stamp = turnover_buy * 0.00003

    total = brokerage + stt + txn + sebi + gst + stamp
    return round(total, 2)

def audit_tax_and_cost_models():
    print("\n==================================================")
    print("5. AUDITING INDIAN TAX & STATUTORY COST MODEL MATH")
    print("==================================================")
    
    # Test F&O Futures model: 65 qty @ 24000 entry, 24050 exit (₹3250 gross profit)
    c_fut = {'cost_model': 'fo_futures', 'brokerage_rate': 20.0}
    cost_fut = calculate_trade_cost('buy', 24000.0, 24050.0, 65, c_fut)
    # Expected hand-calculated:
    # buy_turnover: 1560000, sell_turnover: 1563250, total: 3123250
    # brok: 40.0, stt: 312.65, txn: 54.032225, sebi: 3.12325, gst: 17.4879855, stamp: 31.20 -> 458.49
    assert abs(cost_fut - 458.49) < 0.02, f"Futures cost mismatch: got {cost_fut}, expected 458.49"
    print(f"PASS: F&O Futures tax calculation verified (Cost: ₹{cost_fut:.2f} on ₹3.12M turnover).")

    # Test Cash Intraday model: small trade 10 shares @ ₹100 entry, ₹105 exit
    c_cash = {'cost_model': 'cash_intra', 'brokerage_rate': 20.0}
    cost_cash = calculate_trade_cost('buy', 100.0, 105.0, 10, c_cash)
    # turnover buy: 1000, sell: 1050. Brok is 0.03% (₹0.30 buy, ₹0.315 sell), NOT ₹20.
    assert cost_cash < 2.0, f"Cash intraday must apply lower of 0.03% and ₹20: got {cost_cash}"
    print(f"PASS: Cash intraday 0.03% vs ₹20 brokerage cap verified (Cost: ₹{cost_cash:.2f}).")

    # Test Zero and Flat models
    assert calculate_trade_cost('buy', 100.0, 105.0, 10, {'cost_model': 'zero'}) == 0.0
    assert calculate_trade_cost('buy', 100.0, 105.0, 10, {'cost_model': 'flat_custom', 'cost': 15.5}) == 15.5
    print("PASS: Zero and Flat custom cost overrides verified.")

    # MCX Gold: 1 lot = 100x the per-10g quote. Buy 130000 -> sell 130050.
    # buy 13,000,000, sell 13,005,000, total 26,005,000
    # brok 40, CTT 1300.50, txn 546.105, sebi 26.005, gst 18% of 612.11 = 110.1798, stamp 260.00 -> 2282.79
    cost_mcx = calculate_trade_cost('buy', 130000.0, 130050.0, 100, {'cost_model': 'mcx_futures', 'brokerage_rate': 20.0})
    assert abs(cost_mcx - 2282.79) < 0.02, f"MCX futures cost mismatch: got {cost_mcx}, expected 2282.79"
    with open(os.path.join(ROOT, INDEX_FILE), "r", encoding="utf-8") as f:
        html = f.read()
    for needle in ("model === 'mcx_futures') stt = turnoverSell * 0.0001",
                   "model === 'mcx_futures') txn = totalTurnover * 0.000021",
                   "model === 'fo_futures' || model === 'mcx_futures') stamp = turnoverBuy * 0.00002"):
        assert needle in html, f"index.html MCX cost model drifted from this audit: {needle}"
    print(f"PASS: MCX commodity futures cost verified (Cost: ₹{cost_mcx:.2f} on ₹26M turnover).")

def audit_multi_target_simultaneous_fill():
    print("\n==================================================")
    print("6. AUDITING MULTI-TARGET EXTREME CHASE RESOLUTION")
    print("==================================================")
    # A scenario where multiple positions are held and hit target on the same candle:
    # 3 BUY positions entered at 100, 95, 90.
    # Step = 5, Square = 5. Targets: 105, 100, 95.
    # Violent bar hits High 107. All 3 positions hit target!
    # Extreme target must resolve to 105 (highest exit), queuing next chase entry at 105 - 5 = 100.
    candles = [
        {'dt': datetime.datetime(2026, 3, 1, 9, 15), 'o': 100.0, 'h': 101.0, 'l': 90.0, 'c': 90.5, 'v': 1000}, # Enters 100, 95, 90
        {'dt': datetime.datetime(2026, 3, 1, 9, 16), 'o': 91.0, 'h': 107.0, 'l': 91.0, 'c': 106.0, 'v': 2000},  # Violent candle: exits all 3!
        {'dt': datetime.datetime(2026, 3, 1, 9, 17), 'o': 106.0, 'h': 106.0, 'l': 99.5, 'c': 101.0, 'v': 1000}  # Dips to 99.5: fills next chase at 100
    ]
    cfg = {'dir': 'buy', 'step': 5.0, 'square': 5.0, 'per_qty': 50, 'total_qty': 250, 'max_lots': 5, 'cost': 10.0}
    res = run_engine(candles, cfg, anchor=100.0)
    assert len(res['trades']) == 3, f"Expected 3 completed scalp trades, got {len(res['trades'])}"
    # Verify open positions: the 4th trade should be an open entry at 100
    assert len(res['positions']) == 1, f"Expected 1 open chase position at 100, got {len(res['positions'])}"
    assert res['positions'][0]['entry'] == 100.0, f"Chase entry should be 100, got {res['positions'][0]['entry']}"
    print(f"PASS: Simultaneous multi-target resolution properly anchored next chase to 100.0.")

def audit_mcx_contract_resolution():
    print("\n==================================================")
    print("7. AUDITING MCX GOLD / SILVER CONTRACT RESOLUTION")
    print("==================================================")
    import server

    def row(symbol, token, expiry, lot, price_unit, qty_unit, instrument="FUTCOM", segment="5"):
        return {"Exchange": "MCXSPOT" if segment == "6" else "MCX", "Segment": segment, "Token": str(token), "Symbol": symbol,
                "SecName": f"{symbol}|{expiry}", "SecDesc": f"{symbol}FUT", "Instrument": instrument,
                "Expiry": expiry, "MarketLot": str(lot), "PriceUnit": price_unit, "QtyUnit": qty_unit}

    # Field shapes copied from Choice's scrip master (17 Nov 2026)
    rows = [
        row("GOLD", 495213, "04DEC26", 1, "10  GRMS ", "KGS  "),
        row("GOLD", 559933, "05FEB27", 1, "10  GRMS ", "KGS  "),
        row("GOLD", 111111, "05NOV26", 1, "10  GRMS ", "KGS  "),          # already expired
        row("GOLD", 580051, "27NOV26", 1, "10  GRMS ", "KGS  ", "OPTFUT"),  # option, not a future
        row("SILVER", 495214, "04DEC26", 30, "1  KGS  ", "KGS  "),
        row("GOLDM", 575011, "04DEC26", 100, "10  GRMS ", "GRMS "),
        row("SILVERM", 483080, "30NOV26", 5, "1  KGS  ", "KGS  "),
        row("GOLD", 114, "", 1, "10  GRMS ", "KGS  ", "COM", "6"),          # spot, other segment
    ]
    today = datetime.date(2026, 11, 17)
    gold = server.nearest_future("GOLD", today=today, rows=rows)
    assert gold and gold["Token"] == "495213", f"GOLD should resolve to the Dec-26 future, got {gold and gold['Token']}"
    assert server.nearest_future("SILVER", today=today, rows=rows)["Token"] == "495214"
    assert server.nearest_future("COPPER", today=today, rows=rows) is None

    expected = {"GOLD": 100, "SILVER": 30, "GOLDM": 10, "SILVERM": 5}
    for r in rows[:7]:
        if r["Instrument"] == "FUTCOM" and r["Symbol"] in expected:
            got = server.contract_multiplier(r)
            assert got == expected[r["Symbol"]], f"{r['Symbol']} multiplier {got}, expected {expected[r['Symbol']]}"
    res = server.scrip_row_to_result(gold)
    assert res == {"symbol": "GOLD", "name": "GOLD|04DEC26", "segment_id": 5, "token": 495213,
                   "exchange": "MCX", "type": "FUTCOM", "expiry": "2026-12-04", "lot": 100}, res

    # Resolve endpoint and ranked search against the stubbed master
    class FakeMaster:
        is_loaded = True
        all_rows = rows
    client = app.test_client()
    saved = server.scrip_master
    # The endpoints compare expiries with today's date; pin it to the fixture
    # date so these December-2026 contracts are still live whenever this runs.
    real_date = datetime.date

    class FrozenDate(real_date):
        @classmethod
        def today(cls):
            return today
    datetime.date = FrozenDate
    try:
        server.scrip_master = None
        saved_wait, saved_start = server.SCRIP_MASTER_WAIT_SECONDS, server.start_scrip_master_load
        server.SCRIP_MASTER_WAIT_SECONDS = 0
        server.start_scrip_master_load = lambda refresh=False: None
        try:
            r = client.get('/api/scrip/resolve?symbol=GOLD')
            assert r.status_code == 503 and r.get_json().get("loading"), "must report the master is still loading"
        finally:
            server.SCRIP_MASTER_WAIT_SECONDS, server.start_scrip_master_load = saved_wait, saved_start
        server.scrip_master = FakeMaster()
        r = client.get('/api/scrip/resolve?symbol=SILVER')
        assert r.status_code == 200, r.get_data(as_text=True)
        data = r.get_json()["result"]
        assert data["segment_id"] == 5 and data["lot"] == 30
        r = client.get('/api/scrip/search?query=GOLD')
        tokens = [x["token"] for x in r.get_json()["results"]]
        assert 580051 not in tokens and 111111 not in tokens, "search must hide options and expired contracts"
        assert tokens[:2] == [495213, 559933], f"GOLD futures (nearest expiry first) must rank above spot: {tokens}"
    finally:
        datetime.date = real_date
        server.scrip_master = saved

    with open(os.path.join(ROOT, INDEX_FILE), "r", encoding="utf-8") as f:
        html = f.read()
    for name in ("GOLD", "SILVER"):
        assert f"selectCommodity('{name}')" in html, f"{name} preset chip missing"
    assert not any(t in open(os.path.join(ROOT, "server.py"), encoding="utf-8").read() for t in ('"token": 100001', '"token": 100002')), \
        "placeholder MCX tokens must be gone"
    print("PASS: GOLD/SILVER resolve to the nearest live future with correct per-lot multipliers.")

def audit_strike_price_lookup():
    print("\n==================================================")
    print("8. AUDITING STRIKE-PRICE CONTRACT LOOKUP")
    print("==================================================")
    import server

    def row(symbol, token, expiry, instrument, opt="XX", strike=-1, segment="2", lot=65, divisor=100):
        return {"Exchange": {"2": "NSEFO", "4": "BSEFO", "5": "MCX", "13": "NSECDS"}[segment], "Segment": segment,
                "Token": str(token), "Symbol": symbol, "SecName": f"{symbol}|{expiry}", "SecDesc": symbol,
                "Instrument": instrument, "Expiry": expiry, "OptionType": opt,
                "StrikePrice": str(int(round(strike * divisor))) if strike > 0 else "-1", "PriceDivisor": str(divisor),
                "MarketLot": str(lot), "PriceUnit": "", "QtyUnit": ""}

    # Field shapes copied from Choice's scrip master (Dec 2026)
    rows = [
        row("NIFTY", 58875, "29DEC26", "FUTIDX"),
        row("NIFTY", 47804, "15DEC26", "OPTIDX", "CE", 25350),
        row("NIFTY", 47805, "15DEC26", "OPTIDX", "PE", 25350),
        row("NIFTY", 47806, "15DEC26", "OPTIDX", "CE", 25400),
        row("NIFTY", 11111, "01DEC26", "OPTIDX", "CE", 25350),          # expired
        row("BANKNIFTY", 58872, "29DEC26", "FUTIDX", lot=30),
        row("SENSEX", 70001, "17DEC26", "OPTIDX", "CE", 81000, segment="4", lot=20),
        row("GOLD", 600001, "23DEC26", "OPTFUT", "CE", 130000, segment="5", lot=1),
        row("USDINR", 1584, "29DEC26", "OPTCUR", "PE", 92.5, segment="13", lot=1000, divisor=10000000),
    ]
    rows[7].update({"PriceUnit": "10  GRMS ", "QtyUnit": "KGS  "})
    today = datetime.date(2026, 12, 8)

    # Cash names map onto the derivatives symbol, cash segments onto F&O
    sym, found = server.contract_rows("NIFTY 50", "1", today=today, rows=rows)
    assert sym == "NIFTY" and {r["Token"] for r in found} == {"58875", "47804", "47805", "47806"}, (sym, found)
    assert server.contract_rows("NIFTY BANK", "2", today=today, rows=rows)[0] == "BANKNIFTY"
    assert server.contract_rows("GOLD FUT 2026-12-04", "5", today=today, rows=rows)[0] == "GOLD"

    resolved, chain = server.build_chain("NIFTY", "2", today=today, rows=rows)
    assert [e["expiry"] for e in chain] == ["2026-12-15", "2026-12-29"], chain
    assert chain[0]["strikes"] == [25350.0, 25400.0] and chain[0]["future"] is None
    assert chain[1]["future"]["token"] == 58875

    hit, _ = server.find_contract("NIFTY", "2", "2026-12-15", "PE", 25350, today=today, rows=rows)
    assert hit and hit["Token"] == "47805"
    hit, nearby = server.find_contract("NIFTY", "2", "2026-12-15", "CE", 25375, today=today, rows=rows)
    assert hit is None and nearby == [25350.0, 25400.0], nearby
    assert server.find_contract("NIFTY", "1", "", "FUT", today=today, rows=rows)[0]["Token"] == "58875"
    assert server.find_contract("SENSEX", "3", "2026-12-17", "CE", 81000, today=today, rows=rows)[0]["Token"] == "70001"
    assert server.find_contract("USDINR", "13", "2026-12-29", "PE", 92.5, today=today, rows=rows)[0]["Token"] == "1584"
    gold_ce = server.contract_result(server.find_contract("GOLD", "5", "2026-12-23", "CE", 130000, today=today, rows=rows)[0])
    assert gold_ce["lot"] == 100 and gold_ce["strike"] == 130000.0 and gold_ce["option_type"] == "CE", gold_ce

    class FakeMaster:
        is_loaded = True
        all_rows = rows
    real_date = datetime.date

    class FrozenDate(real_date):
        @classmethod
        def today(cls):
            return today
    client = app.test_client()
    saved = server.scrip_master
    datetime.date = FrozenDate
    try:
        server.scrip_master = FakeMaster()
        r = client.get('/api/scrip/chain?symbol=NIFTY%2050&segment=1')
        assert r.status_code == 200 and r.get_json()["symbol"] == "NIFTY", r.get_data(as_text=True)
        r = client.get('/api/scrip/contract?symbol=NIFTY&segment=2&type=CE&expiry=2026-12-15&strike=25350')
        assert r.status_code == 200 and r.get_json()["result"]["token"] == 47804, r.get_data(as_text=True)
        r = client.get('/api/scrip/contract?symbol=NIFTY&segment=2&type=CE&expiry=2026-12-15&strike=25375')
        assert r.status_code == 404 and r.get_json()["nearby_strikes"] == [25350.0, 25400.0]
        r = client.get('/api/scrip/contract?symbol=NIFTY&segment=2&type=CE&expiry=2026-12-15')
        assert r.status_code == 400, "a CE without a strike must be rejected"
        r = client.get('/api/scrip/chain?symbol=NIFTY&segment=1')
        assert r.status_code == 200, "cash segment 1 must map to NSE F&O"
        r = client.get('/api/scrip/chain?symbol=TCS&segment=2')
        assert r.status_code == 404

        # Preset index search (SENSEX Token 1) stays discoverable alongside ScripMaster rows
        r = client.get('/api/scrip/search?query=SENSEX')
        assert r.status_code == 200
        assert any(item["symbol"] == "SENSEX" and item["token"] == 1 for item in r.get_json()["results"])
    finally:
        datetime.date = real_date
        server.scrip_master = saved

    with open(os.path.join(ROOT, INDEX_FILE), "r", encoding="utf-8") as f:
        html = f.read()
    for needle in ('id="apiStrike"', 'id="apiExpiry"', 'id="apiInstrument"', 'value="carry"', "cash_delivery"):
        assert needle in html, f"{needle} missing from the page"
    print("PASS: strike price + expiry + CE/PE resolve to the right token in every derivatives segment.")


def audit_scrip_master_loading():
    """The contract list must load on demand (serverless), index by symbol and
    fall back to a cached copy when Choice cannot be reached."""
    import server
    import tempfile
    header = ",".join(["Exchange", "Segment", "ISIN", "Token", "UnderlyingToken", "Symbol", "SecName", "SecDesc",
                       "Series", "Instrument", "Expiry", "OptionType", "StrikePrice", "PriceDivisor", "MarketLot",
                       "PriceTick", "LowPriceRange", "HighPriceRange", "FaceValue", "PriceUnit", "QtyUnit",
                       "DeliveryUnit", "MaxOrderLots", ""])
    lines = [header]
    lines.append("NSE,1,INE002A01018,2885,0,RELIANCE,RELIANCE INDUSTRIES,RELIANCE,EQ,      ,,  ,0,100,1,5,0,0,10,,,,1,")
    for i in range(3000):  # big enough to pass the 100 KB cache-size check
        strike = 2000000 + i * 5000
        lines.append(f"NFO,2,,{70000 + i},26000,NIFTY,NIFTY|15DEC26|{strike}|CE,NIFTY 15DEC26 CE,XX,OPTIDX,15DEC26,CE,{strike},100,65,5,0,0,0,,,,1,")
    lines.append("NFO,2,,58875,26000,NIFTY,NIFTY|15DEC26,NIFTY 15DEC26 FUT,XX,FUTIDX,15DEC26,XX,-1,100,65,5,0,0,0,,,,1,")
    csv_text = "\n".join(lines) + "\n"

    master = server.ChoiceScripMaster()
    rows = master._parse_text(csv_text)
    assert len(rows) == 3002 and rows[0]["Symbol"] == "RELIANCE" and "ISIN" not in rows[0], "compact parse"
    master._use(rows, "08Dec2026")
    assert len(master.by_symbol[("2", "NIFTY")]) == 3001, "futures/options indexed by (segment, symbol)"
    assert ("1", "RELIANCE") not in master.by_symbol, "cash rows are not indexed"
    assert not master.is_stale()

    # A request with no list loaded downloads it itself (as on Vercel), once,
    # even when several requests arrive together.
    calls = []

    class FakeDownload(server.ChoiceScripMaster):
        def fetch(self):
            calls.append(1)
            time.sleep(0.3)
            self._use(self._parse_text(csv_text), "08Dec2026")
            return True

    saved = (server.scrip_master, server.ChoiceScripMaster, server.SCRIP_MASTER_WAIT_SECONDS)
    server.scrip_master = None
    server.ChoiceScripMaster = FakeDownload
    server.SCRIP_MASTER_WAIT_SECONDS = 10
    real_date = datetime.date

    class FrozenDate(real_date):
        @classmethod
        def today(cls):
            return real_date(2026, 12, 8)
    datetime.date = FrozenDate
    try:
        import threading as _th
        client = app.test_client()
        codes = []
        workers = [_th.Thread(target=lambda: codes.append(client.get('/api/scrip/chain?symbol=NIFTY&segment=2').status_code))
                   for _ in range(4)]
        for w in workers:
            w.start()
        for w in workers:
            w.join(15)
        assert codes == [200] * 4, f"requests must wait for the list instead of failing: {codes}"
        assert len(calls) == 1, f"one download for concurrent requests, got {len(calls)}"
        r = client.get('/api/scrip/status')
        body = r.get_json()
        assert r.status_code == 200 and body["loaded"] and body["contracts"] == 3002, body
        r = client.get('/api/scrip/contract?symbol=NIFTY&segment=2&type=FUT&expiry=2026-12-15')
        assert r.status_code == 200 and r.get_json()["result"]["token"] == 58875, r.get_data(as_text=True)
    finally:
        datetime.date = real_date
        server.scrip_master, server.ChoiceScripMaster, server.SCRIP_MASTER_WAIT_SECONDS = saved

    # Choice unreachable: fall back to the newest cached copy on disk.
    folder = tempfile.mkdtemp()
    saved_tmp = tempfile.gettempdir
    saved_dl = server.ChoiceScripMaster._download
    try:
        tempfile.gettempdir = lambda: folder
        with open(os.path.join(folder, "choice_scrip_master_01Dec2026.csv"), "w", encoding="utf-8") as f:
            f.write(csv_text)

        def offline(self, url):
            raise server.requests.ConnectionError("offline")
        server.ChoiceScripMaster._download = offline
        saved_sleep = server.time.sleep
        server.time.sleep = lambda s: None
        try:
            m = server.ChoiceScripMaster()
            assert m.fetch() and m.from_stale_cache and m.loaded_date == "01Dec2026", "stale cache fallback"
            assert m.is_stale(), "a stale copy must be refreshed later"
        finally:
            server.time.sleep = saved_sleep
    finally:
        tempfile.gettempdir = saved_tmp
        server.ChoiceScripMaster._download = saved_dl
    print("PASS: contract list loads on demand, once, indexed, with an offline fallback.")

def audit_session_keeping():
    """Logins must survive a new server copy, renew themselves daily and after
    Choice drops the session, and never fire OTP logins in a loop."""
    print("\n==================================================")
    print("10. AUDITING SESSION KEEPING & DAILY AUTO-LOGIN")
    print("==================================================")
    import base64
    import json as _json
    import tempfile
    import datetime as _dt
    from unittest import mock
    import requests as _requests
    import server

    exp_future = _json.dumps({"UserId": "V1", "exp": 4102444800}).encode()
    valid_jwt = "eyJhbGciOiJIUzI1NiJ9." + base64.urlsafe_b64encode(exp_future).decode().rstrip("=") + ".sig"
    exp_past = _json.dumps({"UserId": "V1", "exp": 1577836800}).encode()
    expired_jwt = "eyJhbGciOiJIUzI1NiJ9." + base64.urlsafe_b64encode(exp_past).decode().rstrip("=") + ".sig"

    class FakeResp:
        def __init__(self, code, body):
            self.status_code, self._body = code, body
            self.text = body if isinstance(body, str) else _json.dumps(body)
        def json(self):
            if isinstance(self._body, str):
                raise ValueError("not json")
            return self._body

    choice = {"calls": [], "valid": set(), "issued": 0, "net_fail": 0, "chart_401": False}

    def fake_post(url, json=None, headers=None, timeout=None):
        name = url.rsplit("/", 1)[-1]
        choice["calls"].append(name)
        if name == "LoginTOTP":
            if choice["net_fail"]:
                choice["net_fail"] -= 1
                raise _requests.ConnectionError("simulated outage")
            return FakeResp(200, {"Status": "Success"})
        if name == "GetClientLoginTOTP":
            return FakeResp(200, {"Response": "123456"})
        if name == "ValidateTOTP":
            choice["issued"] += 1
            sid = f"SESS{choice['issued']}"
            choice["valid"].add(sid)
            return FakeResp(200, {"Status": "Success", "Response": {"SessionId": sid, "AccessToken": "AT"}})
        if name == "ChartData":
            sid = (headers or {}).get("Authorization", "").replace("SessionId ", "")
            if choice["chart_401"] or sid not in choice["valid"]:
                return FakeResp(401, "Session expired")
            return FakeResp(200, {"Status": "Success", "Response": {"PriceDivisor": 1,
                                  "lstChartHistory": ["1000,1,2,0.5,1.5,10"]}})
        raise AssertionError(f"unexpected Choice call {url}")

    def logins():
        return choice["calls"].count("ValidateTOTP")

    tmp = tempfile.mkdtemp()
    saved = (server.SESSION_FILE, server.SECRETS_FILE, dict(server.auth_state), dict(server.auto_login_state),
             server._last_relogin, server._relogin_blocked_day, server.AUTO_LOGIN_RETRY_DELAYS)
    hist = {"token": 26000, "from_date": "2026-03-01", "to_date": "2026-03-02"}
    try:
        server.SESSION_FILE = os.path.join(tmp, "session.json")
        server.SECRETS_FILE = os.path.join(tmp, "secrets.json")
        server.AUTO_LOGIN_RETRY_DELAYS = (0, 0)
        server.auth_state.update(vendor_id="V1", api_key=valid_jwt, mobile_no="9876543210",
                                 base_url="https://choice.test")
        server.clear_session()
        with mock.patch.object(server.requests, "post", fake_post):
            # 1. 1-Click Login: secrets stay server-side, a session cookie is issued.
            client = app.test_client()
            r = client.post("/api/auth/login_auto", json={})
            body = r.get_json()
            assert r.status_code == 200 and body["logged_in"] is True, body
            leaked = {"api_key", "session_id", "access_token", "otp"} & set(body)
            assert not leaked and "123456" not in body["message"], f"login response leaks {leaked}"
            assert server.SESSION_COOKIE in r.headers.get("Set-Cookie", ""), "login must set the session cookie"
            assert "HttpOnly" in r.headers["Set-Cookie"]
            print("PASS: 1-Click Login keeps the session id, OTP and API key on the server and sets an HttpOnly cookie.")

            # 2. A new server copy (Vercel) starts with an empty memory: the cookie restores the session.
            server.clear_session()
            r = client.get("/api/auth/status")
            assert r.get_json()["logged_in"] is True, "a new server copy must restore today's session from the cookie"
            before = logins()
            r = client.post("/api/historical", json=hist)
            assert r.status_code == 200 and logins() == before, "restored session must fetch without a new login"
            # A fresh copy whose env values carry a pasted trailing newline must still read the cookie.
            server.auth_state.update(vendor_id="V1\n", api_key=valid_jwt + " \n")
            server.clear_session()
            assert client.get("/api/auth/status").get_json()["logged_in"] is True, \
                "padded env credentials must not break cookie restore"
            server.auth_state.update(vendor_id="V1", api_key=valid_jwt)
            print("PASS: a fresh server copy restores today's session from the cookie (no new login, no logout).")

            # 3. A tampered or yesterday's cookie is ignored, and yesterday's in-memory session is not 'logged in'.
            server.clear_session()
            forged = app.test_client()
            forged.set_cookie(server.SESSION_COOKIE, "forged.value.sig")
            assert forged.get("/api/auth/status").get_json()["logged_in"] is False
            old = server._session_serializer().dumps({"sid": "SESS1", "date": "2020-01-01", "vid": "V1"})
            stale = app.test_client()
            stale.set_cookie(server.SESSION_COOKIE, old)
            assert stale.get("/api/auth/status").get_json()["logged_in"] is False
            server.auth_state.update(session_id="SESS1", session_date="2020-01-01")
            assert server.extract_credentials({})["session_id"] == "", "yesterday's session must not be sent to Choice"
            print("PASS: forged / previous-day cookies and an overnight in-memory session are rejected.")

            # 4. First data request of the day logs in by itself.
            server.clear_session()
            fresh = app.test_client()
            before = logins()
            r = fresh.post("/api/historical", json=hist)
            assert r.status_code == 200 and logins() == before + 1, r.get_json()
            assert server.session_is_current()
            print("PASS: the first candle fetch of the day logs in automatically.")

            # 5. Choice drops the session mid-day: one re-login, request repeated; cooldown stops loops.
            server._last_relogin = 0.0
            choice["valid"].clear()
            before = logins()
            r = fresh.post("/api/historical", json=hist)
            assert r.status_code == 200 and logins() == before + 1, "a 401 must trigger one re-login and a retry"
            choice["valid"].clear()
            r = fresh.post("/api/historical", json=hist)
            assert r.status_code == 401 and logins() == before + 1, "re-login is rate-limited by the cooldown"
            print("PASS: a dropped session is renewed once and the request retried; the cooldown prevents OTP loops.")

            # 6. If a fresh session is rejected too (e.g. Static IP mismatch), stop re-logging in for the day.
            server._last_relogin = 0.0
            choice["chart_401"] = True
            before = logins()
            fresh.post("/api/historical", json=hist)
            assert logins() == before + 1 and server._relogin_blocked_day == server.ist_today()
            server._last_relogin = 0.0
            fresh.post("/api/historical", json=hist)
            assert logins() == before + 1, "no more re-logins once a fresh session was rejected too"
            choice["chart_401"] = False
            server._relogin_blocked_day = ""
            print("PASS: a 401 that a new session cannot fix pauses automatic re-login until tomorrow.")

            # 7. Network blip: retried; expired key: refused locally, no OTP sent.
            server.clear_session()
            choice["net_fail"] = 1
            before = logins()
            server.perform_login("test", attempts=3)
            assert logins() == before + 1 and server.session_is_current(), "a transient failure must be retried"
            server.clear_session()
            server.auth_state["api_key"] = expired_jwt
            calls_before = len(choice["calls"])
            try:
                server.perform_login("test", attempts=3)
                raise AssertionError("expired key must fail")
            except server.LoginError as e:
                assert e.permanent and e.extra.get("api_key_expired")
            assert len(choice["calls"]) == calls_before, "an expired key must not send any OTP request"
            server.auth_state["api_key"] = valid_jwt
            print("PASS: network failures are retried; an expired API key fails fast without sending an OTP.")

            # 8. Scheduler: weekdays at the configured time, once per day, backs off and stops on permanent errors.
            def tick(y, m, d, hh, mm):
                server.run_scheduled_login(_dt.datetime(y, m, d, hh, mm, tzinfo=server.IST))
            server.clear_session()
            server.auto_login_state.update(day="", runs_today=0, last_failed_at=0.0, stop_for_today=False)
            before = logins()
            tick(2026, 12, 14, 8, 44)                     # Monday, before 08:45
            assert logins() == before, "no login before the configured time"
            assert server.auto_login_state["next_run"].startswith("Mon 14-Dec 08:45")
            tick(2026, 12, 14, 8, 45)
            assert logins() == before + 1, "logs in at the configured time"
            tick(2026, 12, 14, 9, 30)
            assert logins() == before + 1, "only once a day while the session is live"
            assert server.auto_login_state["next_run"].startswith("Tue 15-Dec 08:45")
            server.clear_session()
            tick(2026, 12, 19, 10, 0)                     # Saturday
            assert logins() == before + 1, "no login at the weekend"
            assert server.auto_login_state["next_run"].startswith("Mon 21-Dec 08:45")
            choice["net_fail"] = 3                          # all three tries fail
            tick(2026, 12, 21, 8, 50)
            st = server.auto_login_state
            assert st["runs_today"] == 1 and st["last_failed_at"] and not st["stop_for_today"]
            tick(2026, 12, 21, 8, 51)
            assert st["runs_today"] == 1, "waits before retrying a failed scheduled login"
            st["last_failed_at"] -= server.AUTO_LOGIN_RETRY_MINUTES * 60
            tick(2026, 12, 21, 9, 6)
            assert st["runs_today"] == 2 and server.session_is_current(), "retries after the wait and succeeds"
            server.clear_session()
            server.auth_state["api_key"] = expired_jwt
            st.update(day="", runs_today=0, last_failed_at=0.0, stop_for_today=False)
            tick(2026, 12, 22, 8, 50)
            assert st["stop_for_today"] and st["next_run"].startswith("Wed 23-Dec 08:45")
            assert st["last_result"] == "failed" and "expired" in st["last_error"]
            server.auth_state["api_key"] = valid_jwt
            print("PASS: scheduler logs in on weekdays at 08:45 IST, once a day, retries after 15 min, stops on an expired key.")

            # 9. Saving a different API key drops the old account's session.
            server.store_session("SESSX", "AT")
            client.post("/admin/bootstrap", json={"vendor_id": "V1", "api_key": valid_jwt + "x",
                                                  "mobile_no": "9876543210", "base_url": "https://choice.test"})
            assert not server.session_is_current(), "a new API key must not keep the old session"
            print("PASS: saving new credentials clears the previous session.")
    finally:
        (server.SESSION_FILE, server.SECRETS_FILE, auth, auto,
         server._last_relogin, server._relogin_blocked_day, server.AUTO_LOGIN_RETRY_DELAYS) = saved
        server.auth_state.clear(); server.auth_state.update(auth)
        server.auto_login_state.clear(); server.auto_login_state.update(auto)

if __name__ == "__main__":
    audit_html_dom()
    audit_simulation_algorithms()
    audit_flask_server()
    audit_credential_persistence()
    audit_tax_and_cost_models()
    audit_multi_target_simultaneous_fill()
    audit_mcx_contract_resolution()
    audit_strike_price_lookup()
    audit_scrip_master_loading()
    audit_session_keeping()
    print("\n==================================================")
    print("🎉 DEEP SYSTEM AUDIT COMPLETE — ALL CHECKS PASSED!")
    print("==================================================")
