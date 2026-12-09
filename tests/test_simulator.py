import os
import sys
import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from server import app, parse_date_to_1980_seconds, encode_mobile, DEFAULT_SCRIPS  # noqa: E402

def run_simulation_logic_test():
    sample_bars = [
        {'dt': datetime.datetime(2026, 3, 1, 9, 15), 'o': 100.0, 'h': 105.0, 'l': 99.0, 'c': 101.0, 'v': 1000},
        {'dt': datetime.datetime(2026, 3, 1, 9, 16), 'o': 101.0, 'h': 102.0, 'l': 95.0, 'c': 96.0, 'v': 1200},
        {'dt': datetime.datetime(2026, 3, 1, 9, 17), 'o': 96.0, 'h': 102.0, 'l': 94.0, 'c': 102.0, 'v': 1500},
        {'dt': datetime.datetime(2026, 3, 1, 9, 18), 'o': 102.0, 'h': 108.0, 'l': 101.0, 'c': 107.0, 'v': 1100},
        {'dt': datetime.datetime(2026, 3, 1, 9, 19), 'o': 107.0, 'h': 110.0, 'l': 104.0, 'c': 105.0, 'v': 900}
    ]

    positions = []
    pending_levels = [100.0]
    trades = []
    max_qty_used = 0
    cumulative_qty = 0
    last_square_off = None
    config = {'dir': 'buy', 'step': 5.0, 'square': 5.0, 'per_qty': 50, 'total_qty': 250, 'max_lots': 5, 'cost': 20.0}

    def level_key(lvl): return round(float(lvl), 6)
    def net_qty(): return sum(p['qty'] for p in positions)
    def open_pnl(price): return sum((price - p['entry']) * (1 if p['side'] == 'buy' else -1) * p['qty'] for p in positions)
    def queue_level(lvl):
        key = level_key(lvl)
        if not any(level_key(x) == key for x in pending_levels) and not any(level_key(p['entry']) == key for p in positions):
            pending_levels.append(lvl)

    def add_entry(level, b, gap=False):
        nonlocal max_qty_used, cumulative_qty
        room = config['total_qty'] - net_qty()
        qty = config['per_qty']
        if room < qty or any(level_key(p['entry']) == level_key(level) for p in positions):
            return False
        positions.append({'side': config['dir'], 'entry': level, 'entry_time': b['dt'], 'qty': qty, 'level': level, 'gap': gap})
        cumulative_qty += qty
        max_qty_used = max(max_qty_used, net_qty())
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

    for b in sample_bars:
        resting = {level_key(x) for x in pending_levels}
        blocked = process_targets(b)
        process_entries(b, blocked, resting)

    assert len(trades) > 0, "Should have executed at least one trade"
    assert max_qty_used <= config['total_qty'], "Quantity limit exceeded"
    print(f"Algorithm math test passed! Executed {len(trades)} trades. Peak qty: {max_qty_used}.")

def test_api_endpoints():
    client = app.test_client()
    
    # Check root route
    resp = client.get('/')
    assert resp.status_code == 200, "Root route should return 200"

    # Check client IP route
    resp = client.get('/api/client_ip')
    assert resp.status_code == 200, "Client IP route should return 200"
    assert 'ip' in resp.get_json(), "Must contain ip"
    
    # Check status route with direct payload
    resp = client.post('/api/auth/status', json={"vendor_id": "TEST_USER", "session_id": "TEST_SESS"})
    assert resp.status_code == 200, "Auth status should return 200"
    data = resp.get_json()
    assert data.get('vendor_id') == "TEST_USER", "Auth status must reflect extracted vendor_id"
    assert data.get('has_session') is True, "Auth status must detect active session"

    # Check status route with headers
    resp = client.post('/api/auth/status', headers={"X-Vendor-Id": "HDR_USER", "X-Session-Id": "HDR_SESS"})
    assert resp.status_code == 200
    data = resp.get_json()
    assert data.get('vendor_id') == "HDR_USER", "Must extract from X-Vendor-Id header"

    # Check scrip search route
    resp = client.get('/api/scrip/search?query=nifty')
    assert resp.status_code == 200, "Scrip search should return 200"
    results = resp.get_json().get('results', [])
    assert len(results) > 0, "NIFTY should be found in default scrips"

    # Input validation and missing-auth guards. These must be checked against a
    # credential-free server: with real credentials resolvable the guards are
    # skipped and the request would reach the live Choice gateway, so the suite
    # would both assert the wrong thing and fire a real LoginTOTP.
    import server as _server
    saved_state = dict(_server.auth_state)
    saved_env = {k: os.environ.pop(k) for k in
                 ("CHOICE_VENDOR_ID", "CHOICE_API_KEY", "CHOICE_MOBILE",
                  "CHOICE_SESSION_ID", "CHOICE_ACCESS_TOKEN")
                 if k in os.environ}
    try:
        for key in ("vendor_id", "api_key", "mobile_no", "session_id", "access_token"):
            _server.auth_state[key] = ""
        _server.auth_state["logged_in"] = False

        resp = client.post('/api/auth/get_client_otp', json={})
        assert resp.status_code == 400, "Empty mobile should return 400"

        resp = client.post('/api/auth/validate', json={})
        assert resp.status_code == 400, "Empty OTP should return 400"

        resp = client.post('/api/historical', json={"token": 26000})
        assert resp.status_code == 401, "Historical without vendor_id/session_id should return 401 Unauthorized"
    finally:
        _server.auth_state.clear()
        _server.auth_state.update(saved_state)
        os.environ.update(saved_env)

    print("All Flask API endpoint and serverless auth tests passed!")

if __name__ == "__main__":
    run_simulation_logic_test()
    test_api_endpoints()
    print("ALL TESTS COMPLETED SUCCESSFULLY!")
