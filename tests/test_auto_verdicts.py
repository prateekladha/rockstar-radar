"""P3 observability: the order engine records WHY each signal was or was not auto-traded, and the radar
shows it. Recording must never change what is traded."""
import json
import unittest
import radar.utils as radar_utils
from datetime import datetime
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from radar.utils import IST
from server import order_engine as oe
from server import scanners
from server.models import AutoVerdict, Base, Household, Order, Settings, User

NOW = datetime(2026, 12, 15, 10, 30, tzinfo=IST)
CFG = dict(json.load(open('config.json')), paper_margin_gate=False, orb_auto_top_n=2, orb_no_entry_start='', orb_no_entry_end='')  # window: ShippedOrbWindowTest


def row(sym, turnover, state='RETEST_READY', side='LONG', age=20, entry=100.0, stop=98.0, **kw):
    return {'symbol': f'NSE:{sym}-EQ', 'state': state, 'side': side, 'entry': entry, 'stop': stop, 'target': 106.0,
            'price': entry, 'turnover_cr': turnover, 'signal_age_sec': age, 'source': 'AUTO', 'provisional': False, **kw}


class AutoVerdictTest(unittest.TestCase):
    def setUp(self):
        eng = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool, future=True)
        Base.metadata.create_all(eng)
        self.db = sessionmaker(bind=eng, autoflush=False, future=True)()
        h = Household(name='h'); self.db.add(h); self.db.flush()
        self.u = User(household_id=h.id, email='t@example.test', name='T', trading_mode='paper', auto_paper_trade=1)
        self.db.add(self.u); self.db.flush()
        self.db.add(Settings(user_id=self.u.id, data={'capital_inr': 500000, 'risk_pct': 1.0}))
        self.db.commit()
        oe._VERDICTS_SAVED.clear(); oe._VERDICTS_LOADED['day'] = None
        oe._SKIPPED_OLD.update(day=None, seen=set()); oe._ENTRY_COOLDOWN.clear()
        self.rows = []
        for p in (patch('radar.utils.now_ist', return_value=NOW), patch('radar.utils.load_config', return_value=CFG),
                  patch.object(oe.scanners, 'radar_state', side_effect=lambda db, u: {'data_mode': 'live', 'all': self.rows}),
                  patch.object(oe.scanners, 'smc_state', side_effect=lambda db, u: {'opportunities': self.opps}),
                  patch.object(oe, '_parity_ctx', return_value=(None, None, 0.0, set()))):
            p.start(); self.addCleanup(p.stop)
        self.opps = []

    def verdicts(self, strategy='orb'):
        self.db.expire_all()
        return {v.symbol: (v.code, v.reason) for v in self.db.query(AutoVerdict).filter_by(strategy=strategy).all()}

    def orders(self):
        return sorted(o.symbol.split(':')[-1].replace('-EQ', '') for o in self.db.query(Order).all())

    def test_each_signal_gets_the_reason_it_was_or_was_not_traded(self):
        self.rows = [row('AAA', 900), row('BBB', 800, age=2000), row('CCC', 50),          # CCC: outside the top 2
                     row('DDD', 700, entry=None), row('EEE', 600, state='WATCH')]
        made = oe._auto_trade(self.db)
        v = self.verdicts()
        self.assertEqual(made, 1)
        self.assertEqual(self.orders(), ['AAA'])                                         # trading itself: unchanged
        self.assertEqual(v['AAA'][0], 'placed')
        self.assertEqual(v['BBB'][0], 'too_old'); self.assertIn('33 minutes old', v['BBB'][1])
        self.assertEqual(v['CCC'][0], 'not_in_list'); self.assertIn('2 most heavily traded', v['CCC'][1])
        self.assertEqual(v['DDD'][0], 'no_levels')
        self.assertNotIn('EEE', v)                                                       # not a signal: no verdict

    def test_a_specific_reason_is_not_replaced_by_too_old_and_unchanged_verdicts_are_not_rewritten(self):
        self.rows = [row('CCC', 50), row('AAA', 900), row('ZZZ', 800)]
        oe._auto_trade(self.db)
        first = {v.symbol: v.updated_at for v in self.db.query(AutoVerdict).all()}
        self.rows = [row('CCC', 50, age=5000), row('AAA', 900, age=5000), row('ZZZ', 800, age=5000)]
        with patch.object(oe, '_save_verdicts', wraps=oe._save_verdicts) as save:
            oe._auto_trade(self.db)
        self.assertEqual(self.verdicts()['CCC'][0], 'not_in_list')                       # still the real reason
        self.assertEqual(self.verdicts()['AAA'][0], 'placed')                           # what happened stays on record
        again = {v.symbol: v.updated_at for v in self.db.query(AutoVerdict).all()}
        self.assertEqual(first['CCC'], again['CCC'])                                     # not rewritten
        self.assertTrue(save.called)

    def test_manual_mode_and_account_blocks_are_explained(self):
        self.rows = [row('AAA', 900)]
        with patch.object(oe, '_exec_mode', return_value='manual'):
            self.assertEqual(oe._auto_trade(self.db), 0)
        self.assertEqual(self.verdicts()['AAA'][0], 'manual')
        with patch.object(oe, '_account_gate', return_value=(True, 'daily loss limit reached', False)):
            oe._auto_trade(self.db)
        self.assertEqual(self.verdicts()['AAA'][0], 'account'); self.assertIn('daily loss limit', self.verdicts()['AAA'][1])
        self.assertEqual(self.orders(), [])

    def test_the_waiting_note_follows_what_became_of_the_ticket(self):
        # Owner's case 2026-12-18 (FORCEMOT): confirmed and open, yet the card still said "Waiting for you to confirm".
        from datetime import timezone
        from server import scanners
        day = NOW.date().isoformat()
        for sym in ('AAA', 'BBB', 'CCC', 'DDD', 'EEE'):
            self.db.add(AutoVerdict(user_id=self.u.id, day=day, strategy='orb', symbol=sym, side='SHORT',
                                    code='awaiting', reason='Waiting for you to confirm the trade.'))
        mk = lambda sym, status, source='auto': self.db.add(Order(
            user_id=self.u.id, symbol=sym, side='SHORT', qty=1, entry=100, stop=101, status=status, source=source,
            mode='paper', created_at=NOW.astimezone(timezone.utc).replace(tzinfo=None)))
        mk('AAA', 'open'); mk('BBB', 'awaiting'); mk('CCC', 'cancelled'); mk('DDD', 'closed')
        mk('EEE', 'open', source='auto_smc')
        self.db.add(AutoVerdict(user_id=self.u.id, day=day, strategy='orb', symbol='FFF', side='SHORT', code='awaiting', reason='w'))
        self.db.add(AutoVerdict(user_id=self.u.id, day=day, strategy='orb', symbol='GGG', side='SHORT', code='awaiting', reason='w'))
        self.db.add(AutoVerdict(user_id=self.u.id, day=day, strategy='orb', symbol='HHH', side='SHORT', code='awaiting', reason='w'))
        self.db.add(AutoVerdict(user_id=self.u.id, day=day, strategy='orb', symbol='III', side='LONG', code='awaiting', reason='w'))
        mk('FFF', 'rejected')
        self.db.add(Order(user_id=self.u.id, symbol='GGG', side='SHORT', qty=1, entry=100, stop=101, status='open', source='auto', mode='live', created_at=NOW.astimezone(timezone.utc).replace(tzinfo=None)))   # the other mode
        self.db.add(Order(user_id=self.u.id, symbol='HHH', side='SHORT', qty=1, entry=100, stop=101, status='open', source='auto', mode='paper', sim=1, created_at=NOW.astimezone(timezone.utc).replace(tzinfo=None)))   # a practice row
        mk('III', 'open')                                # the other side: not this note's ticket                 # another strategy's trade says nothing about the ORB ticket
        self.db.commit()
        with patch.object(scanners, 'now_ist', return_value=NOW):
            got = scanners.auto_verdicts(self.db, self.u, 'orb')
        self.assertEqual((got['AAA']['code'], got['AAA']['reason']), ('placed', 'Confirmed: the trade is placed.'))
        self.assertEqual(got['BBB']['code'], 'awaiting')
        self.assertEqual(got['CCC']['code'], 'not_taken')
        self.assertEqual(got['DDD']['code'], 'placed'); self.assertIn('since closed', got['DDD']['reason'])
        self.assertEqual(got['EEE']['code'], 'awaiting')
        self.assertEqual(got['FFF']['code'], 'not_placed'); self.assertIn('broker rejected', got['FFF']['reason'])
        self.assertEqual(got['GGG']['code'], 'placed')        # a live-mode ticket of a paper user / paper ticket of a live user: same real context
        self.assertEqual(got['III']['code'], 'awaiting')
        # Audit F-B10 (2026-12-18): a note that claims an order ("waiting for you to confirm") with NO order in this
        # book today was written about the other book (HHH has only a practice row) - it is not shown here. The
        # HHH and practice-AAA assertions used to expect the other book's note to stay 'awaiting'.
        self.assertNotIn('HHH', got)
        self.u.sim_enabled = 1                                  # in practice: only practice rows count
        with patch.object(scanners, 'now_ist', return_value=NOW):
            sim = scanners.auto_verdicts(self.db, self.u, 'orb')
        self.assertEqual(sim['HHH']['code'], 'placed')
        self.assertNotIn('AAA', sim)                            # the real ticket's note is not a practice note
        self.u.sim_enabled = 0
        self.assertEqual(got['AAA']['side'], 'SHORT')
        self.assertEqual(scanners.auto_verdicts(self.db, self.u, 'smc'), {})
        # yesterday's ticket for the stock says nothing about today's
        self.db.query(Order).filter_by(symbol='AAA').update({'created_at': datetime(2026, 12, 14, 5, 0)}); self.db.commit()
        with patch.object(scanners, 'now_ist', return_value=NOW):
            self.assertEqual(scanners.auto_verdicts(self.db, self.u, 'orb')['AAA']['code'], 'awaiting')

    def test_recording_failure_never_breaks_trading(self):
        self.rows = [row('AAA', 900)]
        with patch('server.order_engine._save_verdicts', side_effect=lambda *a, **k: 0):
            self.assertEqual(oe._auto_trade(self.db), 1)
        # and the real saver swallows its own errors
        with patch.object(self.db, 'query', side_effect=RuntimeError('db down')):
            self.assertEqual(oe._save_verdicts(self.db, '2026-12-15', {(self.u.id, 'orb', 'QQQ'): ('LONG', 'x', 'y')}), 0)

    def test_after_a_restart_the_engine_still_knows_what_it_already_said(self):
        self.rows = [row('AAA', 900, state='WATCH'), row('BBB', 800, state='WATCH'), row('CCC', 50)]   # CCC: third of a top-2 list
        oe._auto_trade(self.db)
        self.assertEqual(self.verdicts()['CCC'][0], 'not_in_list')
        oe._VERDICTS_SAVED.clear(); oe._VERDICTS_LOADED['day'] = None                   # the process restarted
        self.rows = [row('AAA', 900, state='WATCH'), row('BBB', 800, state='WATCH'), row('CCC', 50, age=5000)]
        oe._auto_trade(self.db)
        self.assertEqual(self.verdicts()['CCC'][0], 'not_in_list')                       # not overwritten by "too old"

    def test_wording_that_moves_with_price_does_not_cause_a_write_every_pass(self):
        key = (self.u.id, 'smc', 'SSS')
        self.assertEqual(oe._save_verdicts(self.db, '2026-12-15', {key: ('LONG', 'reward_risk', 'R:R 1.41 is too low')}), 1)
        self.assertEqual(oe._save_verdicts(self.db, '2026-12-15', {key: ('LONG', 'reward_risk', 'R:R 1.43 is too low')}), 0)
        self.assertEqual(oe._save_verdicts(self.db, '2026-12-15', {key: ('LONG', 'placed', 'Trade placed.')}), 1)
        self.assertEqual(oe._save_verdicts(self.db, '2026-12-15', {key: ('LONG', 'in_position', 'Already in.')}), 0)
        self.assertEqual(self.verdicts('smc')['SSS'][0], 'placed')                       # what happened stays on record

    def test_radar_rows_carry_the_verdict_for_the_same_side_only(self):
        self.db.add(AutoVerdict(user_id=self.u.id, day=NOW.date().isoformat(), strategy='orb', symbol='CCC', side='LONG',
                                code='not_in_list', reason='Outside the list.'))
        self.db.commit()
        state = {'all': [row('CCC', 50), row('CCC2', 50), row('CCC', 50, side='SHORT')]}
        with patch.object(scanners, 'now_ist', return_value=NOW):
            out = scanners._with_auto_verdicts(self.db, self.u, state)['all']
        self.assertEqual(out[0]['auto_verdict']['code'], 'not_in_list')
        self.assertNotIn('auto_verdict', out[1])
        self.assertNotIn('auto_verdict', out[2])                                         # a different setup

    def test_smc_setup_without_a_structure_break_says_so(self):
        plan = {'side': 'LONG', 'entry': 100.0, 'stop': 98.0, 'target': 106.0, 'rr': 2.9, 'confluence': True, 'in_fresh_ob': True,
                'vwap_pct': 0.3, 'ob_touches': 0}   # passes rule D
        self.opps = [{'symbol': 'NSE:SSS-EQ', 'score': 90, 'trade': plan, 'turnover_cr': 500, 'price_time': NOW.isoformat(),
                      'structure_break': {'type': 'BOS', 'bias': 'BEARISH', 'level': 99.0, 'time': '2026-12-15T10:05:00+05:30', 'internal': True}},
                     {'symbol': 'NSE:TTT-EQ', 'score': 90, 'trade': plan, 'turnover_cr': 500, 'price_time': NOW.isoformat(),
                      'structure_break': {'type': 'CHOCH', 'bias': 'BULLISH', 'level': 99.0, 'time': '2026-12-15T10:05:00+05:30', 'internal': True}}]
        with patch.object(oe, '_exec_mode', return_value='auto'), patch.object(oe, '_before_smc_settle', return_value=False), \
             patch.object(oe, '_price_map', return_value={}):
            made = oe._auto_trade_smc(self.db)
        v = self.verdicts('smc')
        self.assertEqual(made, 1)
        self.assertEqual(self.orders(), ['TTT'])                                         # only after a break its way
        self.assertEqual(v['SSS'][0], 'no_structure_break'); self.assertIn('BOS bearish', v['SSS'][1])
        self.assertEqual(v['TTT'][0], 'placed')
        with patch.object(scanners, 'now_ist', return_value=NOW), \
             patch.object(scanners, 'smc_state', return_value={'opportunities': [dict(o) for o in self.opps]}):
            ui = scanners.smc_state_for_ui(self.db, self.u)['opportunities']
        self.assertEqual(ui[0]['auto_verdict']['code'], 'no_structure_break')


    def test_smc_rule_d_takes_only_with_vwap_and_first_return(self):
        base = {'side': 'LONG', 'entry': 100.0, 'stop': 98.0, 'target': 106.0, 'rr': 2.9, 'confluence': True, 'in_fresh_ob': True}
        brk = {'type': 'BOS', 'bias': 'BULLISH', 'level': 99.0, 'time': '2026-12-15T10:05:00+05:30', 'internal': True}
        # the skipped ones first: the per-pass budget (2 new SMC orders) would stop the loop after the two takes
        cases = {'CVW': dict(vwap_pct=-0.2, ob_touches=0), 'DUS': dict(vwap_pct=0.5, ob_touches=2),
                 'ENO': dict(vwap_pct=0.5, ob_touches=None), 'FNV': dict(vwap_pct=None, ob_touches=0),
                 'AOK': dict(vwap_pct=0.4, ob_touches=0), 'BOK': dict(vwap_pct=0.1, ob_touches=1)}
        self.opps = [{'symbol': f'NSE:{k}-EQ', 'score': 90, 'trade': dict(base, **v), 'turnover_cr': 500,
                      'price_time': NOW.isoformat(), 'structure_break': brk} for k, v in cases.items()]
        cfg = dict(radar_utils.load_config(), smc_rule_d=True)
        with patch.object(oe, '_exec_mode', return_value='auto'), patch.object(oe, '_before_smc_settle', return_value=False), \
             patch.object(oe, '_price_map', return_value={}), patch.object(radar_utils, 'load_config', return_value=cfg):
            oe._auto_trade_smc(self.db)
        v = self.verdicts('smc')
        self.assertEqual(sorted(self.orders()), ['AOK', 'BOK'])
        for k in ('CVW', 'DUS', 'ENO', 'FNV'):
            self.assertEqual(v[k][0], 'rule_d', k)
        self.assertIn('below', v['CVW'][1]); self.assertIn('2 times', v['DUS'][1])

    def test_smc_rule_d_off_leaves_smc_as_before(self):
        plan = {'side': 'LONG', 'entry': 100.0, 'stop': 98.0, 'target': 106.0, 'rr': 2.9, 'confluence': True,
                'in_fresh_ob': True, 'vwap_pct': -1.0, 'ob_touches': 5}
        self.opps = [{'symbol': 'NSE:GGG-EQ', 'score': 90, 'trade': plan, 'turnover_cr': 500, 'price_time': NOW.isoformat(),
                      'structure_break': {'type': 'BOS', 'bias': 'BULLISH', 'level': 99.0, 'time': '2026-12-15T10:05:00+05:30', 'internal': True}}]
        cfg = dict(radar_utils.load_config(), smc_rule_d=False)
        with patch.object(oe, '_exec_mode', return_value='auto'), patch.object(oe, '_before_smc_settle', return_value=False), \
             patch.object(oe, '_price_map', return_value={}), patch.object(radar_utils, 'load_config', return_value=cfg):
            oe._auto_trade_smc(self.db)
        self.assertEqual(self.orders(), ['GGG'])

    def test_the_position_limit_counts_orders_still_being_filled_across_both_strategies(self):
        # Limit 3, one position already open. ORB has four fresh signals and SMC two setups in the same pass:
        # only two more orders may be placed in total (before the fix one pass could reach 1 + 4 + 2 = 7).
        self.db.query(Settings).filter_by(user_id=self.u.id).update(
            {'data': {'capital_inr': 500000, 'risk_pct': 1.0, 'max_concurrent_positions': 3}})
        self.db.add(Order(user_id=self.u.id, symbol='NSE:OLD-EQ', side='LONG', qty=10, entry=100.0, stop=98.0,
                          status='open', source='auto', mode='paper'))
        self.db.commit()
        self.rows = [row(f'O{i}', 100 - i) for i in range(4)]
        plan = {'side': 'LONG', 'entry': 100.0, 'stop': 98.0, 'target': 106.0, 'rr': 2.9, 'confluence': True, 'in_fresh_ob': True,
                'vwap_pct': 0.3, 'ob_touches': 0}   # passes rule D
        self.opps = [{'symbol': f'NSE:S{i}-EQ', 'score': 90, 'trade': plan, 'turnover_cr': 500, 'price_time': NOW.isoformat(),
                      'structure_break': {'type': 'BOS', 'bias': 'BULLISH', 'level': 99.0,
                                          'time': '2026-12-15T10:05:00+05:30', 'internal': True}} for i in range(2)]
        with patch.object(oe, 'orb_auto_symbols', return_value=None, create=True), \
             patch.dict(CFG, orb_auto_top_n=0):
            oe._auto_trade(self.db)
        with patch.object(oe, '_exec_mode', return_value='auto'), patch.object(oe, '_before_smc_settle', return_value=False), \
             patch.object(oe, '_price_map', return_value={}):
            oe._auto_trade_smc(self.db)
        held = self.db.query(Order).filter(Order.status.in_(('open', 'pending', 'awaiting'))).count()
        self.assertEqual(held, 3)
        self.assertIn('limit of 3 open positions', ' '.join(r for _, r in self.verdicts('orb').values())
                      + ' '.join(r for _, r in self.verdicts('smc').values()))

    def test_an_smc_order_keeps_its_plan_target_with_the_shipped_settings(self):
        # config.json: no "let winners run", no moving target -> placed WITH the plan target, never moved.
        self.assertFalse(CFG['smc_runner_target']); self.assertFalse(CFG['smc_dynamic_target'])
        plan = {'side': 'LONG', 'entry': 100.0, 'stop': 98.0, 'target': 106.0, 'rr': 2.9, 'confluence': True, 'in_fresh_ob': True,
                'vwap_pct': 0.3, 'ob_touches': 0}   # passes rule D
        self.opps = [{'symbol': 'NSE:KKK-EQ', 'score': 90, 'trade': plan, 'turnover_cr': 500, 'price_time': NOW.isoformat(),
                      'structure_break': {'type': 'BOS', 'bias': 'BULLISH', 'level': 99.0,
                                          'time': '2026-12-15T10:05:00+05:30', 'internal': True}}]
        with patch.object(oe, '_exec_mode', return_value='auto'), patch.object(oe, '_before_smc_settle', return_value=False), \
             patch.object(oe, '_price_map', return_value={}):
            oe._auto_trade_smc(self.db)
            o = self.db.query(Order).filter_by(source='auto_smc').one()
            self.assertEqual(o.target, 106.0)
            o.status = 'open'; o.fill_price = 100.0; self.db.commit()
            self.opps[0]['trade'] = dict(plan, target=120.0)
            oe._auto_trade_smc(self.db)
        self.assertEqual(self.db.query(Order).filter_by(source='auto_smc').one().target, 106.0)


    def test_auto_waits_for_the_official_candle(self):
        # Owner's decision 2026-12-16: AUTO enters only after FYERS's official candle has confirmed the retest.
        self.rows = [row('AAA', 900, provisional=True)]
        self.assertEqual(oe._auto_trade(self.db), 0)
        self.assertEqual(self.orders(), [])
        self.assertEqual(self.verdicts()['AAA'][0], 'awaiting_official')
        self.rows = [row('AAA', 900)]                                   # the official candle confirmed it
        self.assertEqual(oe._auto_trade(self.db), 1)
        self.assertEqual(self.orders(), ['AAA'])


if __name__ == '__main__':
    unittest.main()
