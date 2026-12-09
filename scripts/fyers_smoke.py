#!/usr/bin/env python3
"""READ-ONLY FYERS smoke-test — validates the broker contract this codebase assumed (field names, auth,
rate-limit handling, and the Order-WebSocket connect) WITHOUT placing, modifying or cancelling any order.

Run it OFF-MARKET to close most of the live-validation assumptions early (only the actual SL-M order
placement + OCO round-trip genuinely needs a market order). It NEVER prints your access token.

Usage (from the repo root, with a FRESH broker login for today):
    .venv/bin/python scripts/fyers_smoke.py --email you@example.com
  or, passing creds via the environment instead of the DB:
    FYERS_APP_ID=XXXX-100 FYERS_ACCESS_TOKEN=eyJ... .venv/bin/python scripts/fyers_smoke.py --env

What it checks, and the assumption each closes:
  funds      -> fund_limit row for "Available Balance" (id 10) / equityAmount        [A: funds parsing]
  positions  -> netPositions keys incl. realized_profit / unrealized_profit / pl     [A1: broker P&L keys]
  orderbook  -> order keys incl. status / tradedPrice / orderTag ("1:" prefix)       [A: orderbook fields]
  websocket  -> connect + auth (appId:accessToken) + on_connect + subscribe(OnOrders) [B5/B7: socket]
A raised/returned 429 anywhere would surface via the resilience layer (RateLimited).  [A2]
"""
import argparse
import os
import sys
import tempfile
import threading
import time


def _creds(args):
    if args.env:
        app_id = os.environ.get('FYERS_APP_ID')
        token = os.environ.get('FYERS_ACCESS_TOKEN')
        if not (app_id and token):
            sys.exit('set FYERS_APP_ID and FYERS_ACCESS_TOKEN for --env')
        return app_id, token
    if not args.email:
        sys.exit('pass --email <you@example.com> (reads your DB broker connection) or --env')
    from server.db import SessionLocal
    from server.models import User
    from server import scanners
    from server.crypto import decrypt
    db = SessionLocal()
    u = db.query(User).filter_by(email=args.email).first()
    if u is None:
        sys.exit(f'no user {args.email}')
    own = scanners._own_broker(db, u)
    if not own or not own.token_enc:
        sys.exit('no broker connection / token for that user — log in to FYERS first')
    if not scanners._token_is_fresh_today(own):
        print('WARNING: broker token is not fresh for today — the calls will likely fail with -8/-16.')
    return own.app_id, decrypt(own.token_enc) or ''


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--email')
    ap.add_argument('--env', action='store_true')
    ap.add_argument('--socket-secs', type=int, default=8)
    args = ap.parse_args()
    app_id, token = _creds(args)
    from server import broker_orders as bo
    from server.broker_orders import _model
    print(f'app_id={app_id}  (token hidden)  — READ-ONLY, no orders will be placed\n')

    print('== funds ==')
    try:
        for r in ((_model(app_id, token).funds() or {}).get('fund_limit') or []):
            print(f"  id={r.get('id')} title={r.get('title')!r} equityAmount={r.get('equityAmount')}")
        print('  parsed available ->', bo.fetch_funds(app_id, token))
    except Exception as e:
        print('  ERROR:', repr(e))

    print('== positions ==')
    try:
        resp = _model(app_id, token).positions() or {}
        nps = resp.get('netPositions') or []
        print(f'  netPositions: {len(nps)}')
        if nps:
            print('  sample keys:', sorted(nps[0].keys()))
            print('  realized_profit present:', 'realized_profit' in nps[0],
                  '| unrealized_profit present:', 'unrealized_profit' in nps[0])
        print('  overall:', resp.get('overall'))
        print('  parsed snapshot ->', bo.broker_pnl_snapshot(app_id, token))
    except Exception as e:
        print('  ERROR:', repr(e))

    print('== orderbook ==')
    try:
        obs = (_model(app_id, token).orderbook() or {}).get('orderBook') or []
        print(f'  orders: {len(obs)}')
        if obs:
            print('  sample keys:', sorted(obs[0].keys()))
            print('  sample orderTag:', obs[0].get('orderTag'))
        print('  parsed ->', bo.fetch_orderbook(app_id, token))
    except Exception as e:
        print('  ERROR:', repr(e))

    print(f'== order websocket (connect only, {args.socket_secs}s, NO orders) ==')
    try:
        from fyers_apiv3.FyersWebsocket import order_ws
        state = {'connected': False, 'msgs': 0, 'err': None}

        def onopen():
            state['connected'] = True
            print('  on_connect -> subscribe(OnOrders)')
            sock.subscribe(data_type='OnOrders')
            sock.keep_running()

        def onmsg(m):
            state['msgs'] += 1
            print('  on_orders:', str(m)[:200])

        def onerr(e):
            state['err'] = str(e)
            print('  on_error:', str(e)[:200])

        sock = order_ws.FyersOrderSocket(
            access_token=f'{app_id}:{token}', write_to_file=False, log_path=tempfile.gettempdir(),
            on_connect=onopen, on_close=lambda m=None: print('  on_close'), on_error=onerr, on_orders=onmsg)
        threading.Thread(target=sock.connect, daemon=True).start()
        time.sleep(args.socket_secs)
        print(f'  -> connected={state["connected"]}  messages={state["msgs"]}  error={state["err"]}')
        if state['connected']:
            print('  PASS: auth + connect + subscribe work (off-market = no order events, that is expected).')
        else:
            print('  CHECK: did not connect — verify the access_token form / token freshness / network.')
    except Exception as e:
        print('  ERROR:', repr(e))

    print('\nDone. No orders were placed. Only the live SL-M placement + OCO still needs a market order.')


if __name__ == '__main__':
    main()
