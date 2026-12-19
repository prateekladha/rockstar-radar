"""Per-user alerts: a RETEST READY that was sent and then stopped being true is withdrawn, and a real
retest later the same day is announced again (it used to be dropped as a duplicate). The stand-down is
tied to the setup that was alerted: the row must have changed AFTER the alert went out."""
import unittest
from datetime import timedelta
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from radar.utils import now_ist
from server import alerting
from server.models import AlertConfig, AlertDelivery, Base, Household, Order, User

SYM = 'NSE:BEL-EQ'
BEFORE = -3      # the row reached its state 3 seconds ago: before the alert about it is recorded
GONE = dict(entry=None, stop=None, target=None)


def row(state, age=30, changed=5, **kw):
    """`changed`: when the row last changed state, in seconds from now. The default (+5) stands for "after
    every alert recorded so far"; a negative value is in the past."""
    return {'symbol': SYM, 'side': 'LONG', 'state': state, 'underlying_state': state, 'score': 80,
            'signal_age_sec': age, 'entry': 419.5, 'stop': 416.4, 'target': 428.0, 'net_rr': 2.1,
            'state_changed_at': (now_ist() + timedelta(seconds=changed)).isoformat(), **kw}


class StandDownTest(unittest.TestCase):
    def setUp(self):
        eng = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool, future=True)
        Base.metadata.create_all(eng)
        self.db = sessionmaker(bind=eng, autoflush=False, future=True)()
        h = Household(name='h'); self.db.add(h); self.db.flush()
        self.u = User(household_id=h.id, email='t@example.test', name='T'); self.db.add(self.u); self.db.flush()
        self.db.add(AlertConfig(user_id=self.u.id, enabled=1, states=['RETEST_READY'], telegram_token_enc='x',
                                telegram_chat_id='1'))
        self.db.commit()
        self.sent = []
        for p in (patch.object(alerting, 'decrypt', return_value='TOK'),
                  patch.object(alerting, '_in_quiet_hours', return_value=False),
                  patch.object(alerting, 'send_telegram',
                               side_effect=lambda text, **kw: self.sent.append(text) or {'ok': True, 'message': 'sent'})):
            p.start(); self.addCleanup(p.stop)

    def _sweep(self, r):
        return alerting.dispatch(self.db, self.u, {'all': [r]})

    def _alerted(self):
        self.assertEqual(self._sweep(row('RETEST_READY', changed=BEFORE)), 1)

    def test_withdrawn_then_a_real_retest_is_announced_again(self):
        self._alerted()
        self.assertEqual(self._sweep(row('RETEST_READY', changed=BEFORE)), 0)       # not repeated
        self.assertEqual(self._sweep(row('CONFIRMED', age=400, retest_withdrawn=True, **GONE)), 1)
        self.assertIn('withdrawn', self.sent[-1]); self.assertIn('BEL', self.sent[-1])
        self.assertEqual(self._sweep(row('CONFIRMED', age=420, retest_withdrawn=True, **GONE)), 0)   # told once
        self.assertEqual(self._sweep(row('RETEST_READY')), 1)                       # the real one is sent
        self.assertIn('RETEST READY', self.sent[-1])
        self.assertEqual(len(self.sent), 3)

    def test_every_withdrawal_is_told_and_the_history_of_what_was_sent_is_kept(self):
        self._alerted()
        self.assertEqual(self._sweep(row('FAILED', age=40)), 1)
        self.assertIn('Stand down', self.sent[-1])
        self.assertEqual(self._sweep(row('RETEST_READY')), 1)                       # announced again...
        self.assertEqual(self._sweep(row('EXPIRED', age=40, changed=10)), 1)        # ...and withdrawn again: told
        states = sorted(d.state.split('@')[0] for d in self.db.query(AlertDelivery).all())
        self.assertEqual(states, ['RETEST_READY', 'RETEST_READY', 'STAND_DOWN', 'STAND_DOWN'])   # nothing erased
        self.assertFalse(self.db.query(AlertDelivery).filter_by(state='RETEST_READY').count())   # and re-armed

    def test_an_alert_that_was_never_delivered_is_re_armed_without_a_message(self):
        self._alerted()
        rec = self.db.query(AlertDelivery).one(); rec.ok = 0; self.db.commit()     # Telegram had refused it
        self.assertEqual(self._sweep(row('CONFIRMED', age=400, retest_withdrawn=True)), 0)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self._sweep(row('RETEST_READY')), 1)

    def test_a_breakout_retracted_by_a_late_official_candle_is_stood_down(self):
        # REST far behind: the RETRACTED event is stamped with the breakout BAR's time (age 1200s, long
        # before the alert), but it HAPPENED just now - the user must be told.
        self._alerted()
        self.assertEqual(self._sweep(row('RETRACTED', age=1200, **GONE)), 1)
        self.assertIn('did not hold', self.sent[-1])

    def test_a_row_from_another_feed_or_another_setup_does_not_trigger_a_stand_down(self):
        self._alerted()
        long_ago = dict(changed=-4000)                                              # that row last changed long ago
        # the feed switched (own scanner <-> household / practice): same stock merely CONFIRMED there
        self.assertEqual(self._sweep(row('CONFIRMED', age=4000, **long_ago)), 0)
        # ...or CONFIRMED there after a withdrawal of ITS OWN, earlier in the day
        self.assertEqual(self._sweep(row('CONFIRMED', age=4000, retest_withdrawn=True, **long_ago)), 0)
        # ...or dead there since long before the alert
        self.assertEqual(self._sweep(row('FAILED', age=7000, **long_ago)), 0)
        # ...or a setup on the other side
        self.assertEqual(self._sweep(row('FAILED', age=30, side='SHORT')), 0)
        # ...or a feed that does not say when the row changed
        self.assertEqual(self._sweep({**row('FAILED', age=30), 'state_changed_at': None}), 0)
        # and flipping back to the original feed does not re-announce the same retest
        self.assertEqual(self._sweep(row('RETEST_READY', age=900, changed=-900)), 0)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.db.query(AlertDelivery).filter_by(state='RETEST_READY').count(), 1)

    def test_withdrawn_and_replaced_between_two_sweeps_is_announced_as_a_new_signal(self):
        self._alerted()
        self.assertEqual(self._sweep(row('RETEST_READY', age=150, changed=BEFORE)), 0)   # the same signal: no repeat
        self.assertEqual(self._sweep(row('RETEST_READY', age=15, entry=421.0)), 1)       # became ready after the alert
        self.assertEqual(len(self.sent), 2)

    def test_a_still_valid_retest_is_left_alone(self):
        self._alerted()
        self.assertEqual(self._sweep(row('RETEST_READY', age=900, changed=BEFORE)), 0)
        self.assertEqual(len(self.sent), 1)

    # --- a standing retest INVALIDATED by a later bar (ran away / closed through its stop) can happen hours
    # after the alert: told only within 60 minutes of the alert, or while a semi ticket for it still awaits
    # the user's Confirm; otherwise retired and recorded without a message.
    def _alerted_at(self, minutes_ago):
        self._alerted()
        d = self.db.query(AlertDelivery).filter_by(state='RETEST_READY').one()
        d.sent_at = d.sent_at - timedelta(minutes=minutes_ago)
        self.db.commit()

    def test_invalidation_within_an_hour_of_the_alert_is_told(self):
        self._alerted_at(30)
        self.assertEqual(self._sweep(row('EXPIRED', age=1800, retest_invalidated=True, **GONE)), 1)
        self.assertIn('Stand down', self.sent[-1])

    def test_invalidation_hours_later_is_recorded_silently(self):
        self._alerted_at(180)
        self.assertEqual(self._sweep(row('RETRACTED', age=10800, retest_invalidated=True, **GONE)), 0)
        self.assertEqual(len(self.sent), 1)                                  # only the original alert
        notes = self.db.query(AlertDelivery).filter(AlertDelivery.state.like('STAND_DOWN%')).all()
        self.assertEqual(len(notes), 1)                                      # recorded...
        self.assertEqual(notes[0].ok, 0)
        self.assertIn('not sent', notes[0].detail)
        self.assertFalse(self.db.query(AlertDelivery).filter_by(state='RETEST_READY').count())   # ...and re-armed
        self.assertEqual(self._sweep(row('RETRACTED', age=10820, retest_invalidated=True, changed=20, **GONE)), 0)
        self.assertEqual(len(self.sent), 1)

    def test_invalidation_hours_later_is_told_while_a_semi_ticket_awaits(self):
        self._alerted_at(180)
        self.db.add(Order(user_id=self.u.id, symbol=SYM, side='LONG', qty=10, entry=419.5, stop=416.4,
                          target=428.0, status='awaiting', source='auto'))
        self.db.commit()
        self.assertEqual(self._sweep(row('EXPIRED', age=10800, retest_invalidated=True, **GONE)), 1)
        self.assertIn('Stand down', self.sent[-1])

    def test_an_awaiting_ticket_for_another_stock_or_side_does_not_count(self):
        self._alerted_at(180)
        self.db.add(Order(user_id=self.u.id, symbol=SYM, side='SHORT', qty=10, status='awaiting', source='auto'))
        self.db.add(Order(user_id=self.u.id, symbol='NSE:HAL-EQ', side='LONG', qty=10, status='awaiting', source='auto'))
        self.db.commit()
        self.assertEqual(self._sweep(row('EXPIRED', age=10800, retest_invalidated=True, **GONE)), 0)

    def test_other_stand_downs_are_still_told_however_late(self):
        self._alerted_at(180)
        self.assertEqual(self._sweep(row('RISK_FAIL', age=10800, **GONE)), 1)    # the retest's own official copy


if __name__ == '__main__':
    unittest.main()
