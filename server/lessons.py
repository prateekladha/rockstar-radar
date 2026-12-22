"""What the owner's own closed trades say, in plain sentences (2026-12-21: "learning from the data ... and showing it").

Only counting: every line compares one group of trades with ALL the others, always with how many there are, and says when
there are too few to mean much. The groups are fixed here - never searched for the best-looking one - so a line can also
say that something made no difference. Nothing in the platform acts on it."""
from __future__ import annotations

from datetime import timezone

FEW = 30                 # fewer trades than this in either group: "early sign"
APP = {'auto': 'ORB', 'auto_smc': 'SMC'}
WHO = {'ORB': 'ORB', 'SMC': 'SMC', 'both': 'Started by the app, enlarged by you', 'you': 'Placed by you'}
OVER = 1.2               # as the over-risk message: clearly more than the limit


def _rs(v: float) -> str:
    return ('+' if v > 0 else '−' if v < 0 else '') + f'₹{abs(round(v)):,}'


def _group(rows: list) -> dict:
    return {'n': len(rows), 'net': round(sum(r['net'] for r in rows), 2), 'won': sum(r['net'] > 0 for r in rows)}


def _trades(n: int) -> str:
    return f'{n} trade' + ('' if n == 1 else 's')


def build(rows: list) -> dict:
    """`rows`: one dict per closed trade - net (after charges), charges, risk (rupees at the first stop, or None), limit
    (the owner's rupees per trade for that kind of trade, or None), minute (entry, minutes after midnight IST), who
    ('ORB' | 'SMC' | 'you' | 'both': started by the app, enlarged in FYERS)."""
    out = []
    if not rows:
        return {'trades': 0, 'lines': []}

    def compare(key, title, picked, others, text):
        few = min(len(picked), len(others)) < FEW
        out.append({'key': key, 'title': title, 'text': text, 'group': _group(picked), 'rest': _group(others), 'few': few})

    sized = [r for r in rows if r['risk'] and r['limit']]
    big = [r for r in sized if r['risk'] > r['limit'] * OVER]
    ok = [r for r in sized if r['risk'] <= r['limit'] * OVER]
    if big and ok:
        b, k = _group(big), _group(ok)
        compare('size', 'Too big', big, ok, f"{_trades(b['n'])} risked clearly more than today's limit for one trade: {_rs(b['net'])}. "
                f"The {_trades(k['n'])} at or near it: {_rs(k['net'])}."
                + (f" ({_trades(len(rows) - len(sized))} left out: the first stop was not recorded.)" if len(sized) < len(rows) else ''))
    early = [r for r in rows if r['minute'] is not None and 555 <= r['minute'] < 570]
    late = [r for r in rows if r['minute'] is not None and r['minute'] >= 570]
    if early and late:
        e, l = _group(early), _group(late)
        compare('early', 'Before 9:30', early, late, f"{_trades(e['n'])} in the first 15 minutes: {_rs(e['net'])}. "
                f"The {_trades(l['n'])} after that: {_rs(l['net'])}.")
    who = {w: [r for r in rows if r['who'] == w] for w in WHO}
    parts = [f"{WHO[w]}: {_rs(_group(g)['net'])} ({_trades(len(g))})" for w, g in who.items() if g]
    if len(parts) > 1:
        out.append({'key': 'who', 'title': 'Who picked it', 'text': '. '.join(parts) + '.',
                    'few': min(len(g) for g in who.values() if g) < FEW})
    wins, losses = [r['net'] for r in rows if r['net'] > 0], [-r['net'] for r in rows if r['net'] <= 0]
    if wins and losses and sum(losses):
        w, l = sum(wins) / len(wins), sum(losses) / len(losses)
        need, have = 100 * l / (w + l), 100 * len(wins) / len(rows)
        digits = 1 if round(need) == round(have) else 0
        if max(w, l) >= 5:
            out.append({'key': 'balance', 'title': 'Wins against losses', 'few': len(rows) < FEW,
                    'text': f'Your average win is ₹{round(w):,} and your average loss ₹{round(l):,}. With these you must win '
                            f'{need:.{digits}f} in 100 to break even; you win {have:.{digits}f}.'})
    paid = sum(r['charges'] for r in rows)
    if paid:
        out.append({'key': 'charges', 'title': 'Charges', 'few': False,
                    'text': f'Charges took ₹{round(paid):,}, about ₹{round(paid / len(rows)):,} a trade. Before them the result was '
                            f"{_rs(sum(r['net'] for r in rows) + paid)}, after them {_rs(sum(r['net'] for r in rows))}."})
    return {'trades': len(rows), 'lines': out}


def _first_stops(db, orders: list) -> dict:
    """{order id: the stop at the moment of the fill}, from the decision log. A live row the app placed keeps only its
    CURRENT stop, which the owner's later moves overwrite: judged by that, a winner whose stop was tightened would look
    like a small trade and the same trade lost would look too big."""
    from .models import DecisionLog
    ids = [o.id for o in orders if o.init_stop is None]
    out: dict = {}
    for i in range(0, len(ids), 500):
        for r in db.query(DecisionLog).filter(DecisionLog.order_id.in_(ids[i:i + 500]), DecisionLog.kind == 'fill').order_by(
                DecisionLog.id.desc()):
            out[r.order_id] = (r.data or {}).get('stop')
    return out


def known_limit(db, user, order):
    """The owner's rupees per trade for the pages: today's, or - before the morning balance is read (at night, no login
    yet) - worked out from the last balance on record, so a lesson never vanishes overnight. Display only: Confirm, the
    engine and the over-risk message keep using today's true figure."""
    from .models import AccountDay
    from .routers.trading import _risk_limit
    limit, pct, _ = _risk_limit(db, user, order)
    if limit is not None or not pct:
        return limit
    last = (db.query(AccountDay.intraday).filter(AccountDay.user_id == user.id, AccountDay.intraday > 0,
                                                 AccountDay.mode == (getattr(user, 'trading_mode', None) or 'paper'))
            .order_by(AccountDay.day.desc()).first())
    return float(last[0]) * float(pct) / 100 if last else None


def rows_from(db, user, orders: list, mode: str = '') -> list:
    """The trades as `build` wants them. The limit is the owner's limit TODAY (earlier ones are not kept), and only when
    the page shows the account they are trading on; shares added in FYERS count in full, at the first stop."""
    from radar.utils import IST
    from . import charges
    from .routers.trading import net_pnl
    rates = charges.config_rates()
    limits: dict = {}
    practice = bool(user.sim_enabled)
    if practice or mode != (getattr(user, 'trading_mode', None) or 'paper'):
        limits = {True: None, False: None}
    first = _first_stops(db, orders)
    out = []
    for o in orders:
        kind = o.source == 'auto_smc'
        if kind not in limits:
            limits[kind] = known_limit(db, user, o)
        entry, stop = o.fill_price if o.fill_price is not None else o.entry, o.init_stop if o.init_stop is not None else first.get(o.id)
        per = (float(entry) - float(stop)) * (1 if o.side == 'LONG' else -1) if entry is not None and stop is not None else 0
        at = o.filled_at or o.created_at
        ist = at.replace(tzinfo=at.tzinfo or timezone.utc).astimezone(IST) if at else None
        net = float(net_pnl(o, rates) or 0)
        gross = float(o.gross_pnl if o.gross_pnl is not None else (o.pnl or 0))
        out.append({'net': net, 'charges': max(0.0, gross - net), 'risk': per * int(o.qty or 0) if per > 0 else None,
                    'limit': limits[kind], 'minute': ist.hour * 60 + ist.minute if ist and not practice else None,   # (practice runs at any hour)
                    'who': 'you' if o.source not in APP else 'both' if getattr(o, 'fyers_merged', 0) else APP[o.source]})
    return out


# ---- the same learning, on each row of the Trades page ---------------------------------------------------------------
_LIMITS: dict = {}            # (user id, SMC?) -> (read at, rupees | None)
_LIMIT_SECONDS = 60


def _limit(db, user, source):
    """The owner's rupees per trade for this kind of trade, read at most once a minute (the page refreshes every few s)."""
    import time
    from types import SimpleNamespace
    key = (user.id, source == 'auto_smc')
    got = _LIMITS.get(key)
    if got is None or time.monotonic() - got[0] > _LIMIT_SECONDS:
        got = _LIMITS[key] = (time.monotonic(), known_limit(db, user, SimpleNamespace(source=source or 'manual')))
    return got[1]


def _clean(db) -> None:
    """After a failed read the session refuses everything until it is rolled back. These are read-only page requests."""
    try:
        db.rollback()
    except Exception:
        pass


def on_rows(db, user, items: list, kind: str, mode: str = '') -> list:
    """`_on_rows`, or the plain rows when anything at all goes wrong: a hint never costs the page its figures. Then the
    model's card for each stock (server/model_view.py)."""
    from . import model_view
    try:
        items = _on_rows(db, user, items, kind, mode)
    except Exception as e:
        print(f'[lessons] row hints skipped: {type(e).__name__}')
        _clean(db)
    return model_view.attach(db, items)


def _on_rows(db, user, items: list, kind: str, mode: str = '') -> list:
    """Each row with `reach` (how often its target is really reached) and `too_big` ({risk, limit} when it can lose clearly
    more than the limit). kind: 'awaiting' | 'working' (measured from the order's own price) | 'open' (from the price now).
    Hints only: a row that cannot be judged simply carries none."""
    from . import reach
    practice = bool(user.sim_enabled)
    own = not practice and (mode or 'paper') == (getattr(user, 'trading_mode', None) or 'paper')
    out = []
    for i in items:
        i = dict(i)
        try:
            if i.get('kind') != 'exit':                    # (an exit order placed in FYERS opens nothing)
                now_price = i.get('ltp') if kind == 'open' else None
                at = i.get('entry') or i.get('trigger')
                if not practice and (kind != 'open' or now_price):   # (practice runs on another clock)
                    # a waiting stop order fills from its trigger; its limit price is only the worst it may pay (for `too_big`)
                    i['reach'] = reach.for_ticket(db, i, ref=now_price or ((i.get('trigger') or at) if kind == 'working' else None))
                paid = (i.get('fill_price') or at) if kind == 'open' else at
                left = int(i.get('qty') or 0) - int(i.get('booked_qty') or 0)
                per = (float(paid) - float(i['stop'])) * (1 if i.get('side') == 'LONG' else -1) if paid and i.get('stop') else 0
                limit = _limit(db, user, i.get('source')) if own and per > 0 and left > 0 else None
                if limit and per * left > limit * OVER:
                    i['too_big'] = {'risk': round(per * left), 'limit': round(limit)}
        except Exception as e:                             # never a reason for the page to fail
            print(f'[lessons] row hint skipped: {type(e).__name__}')
            _clean(db)
        out.append(i)
    return out


def on_history(db, user, orders: list, items: list, mode: str = '') -> list:
    """Closed rows with what to take from them: `learned` = ['Over today's limit (...)', 'Before 9:30', 'Enlarged by you']."""
    closed = [o for o in orders if o.status == 'closed' and o.exit_price is not None]
    try:
        facts = dict(zip((o.id for o in closed), rows_from(db, user, closed, mode))) if closed else {}
    except Exception as e:
        print(f'[lessons] history hints skipped: {type(e).__name__}')
        _clean(db)
        facts = {}
    out = []
    for i in items:
        r = facts.get(i['id'])
        said = []
        if r:
            if r['risk'] and r['limit'] and r['risk'] > r['limit'] * OVER:
                said.append(f"Over today's limit (risked ₹{round(r['risk']):,})")
            if r['minute'] is not None and 555 <= r['minute'] < 570:
                said.append('Before 9:30')
            if r['who'] == 'both':
                said.append('Enlarged by you')
        out.append({**i, 'learned': said} if said else i)
    from . import model_view
    return model_view.attach(db, out)
