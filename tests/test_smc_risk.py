"""SMC sizes with its own, smaller risk per trade (smc_risk_pct), never more than the general risk_pct."""
from server.order_engine import _smc_risk_pct


def test_smc_uses_its_own_smaller_risk():
    assert _smc_risk_pct({}, {'risk_pct': 1.5, 'smc_risk_pct': 0.5}) == 0.5
    assert _smc_risk_pct({'smc_risk_pct': 0.75}, {'risk_pct': 1.5, 'smc_risk_pct': 0.5}) == 0.75   # user's own wins


def test_never_more_than_the_general_risk():
    assert _smc_risk_pct({'risk_pct': 0.3}, {'risk_pct': 1.5, 'smc_risk_pct': 0.5}) == 0.3
    assert _smc_risk_pct({'smc_risk_pct': 3.0}, {'risk_pct': 1.5}) == 1.5


def test_falls_back_to_the_general_risk_when_unset_or_invalid():
    assert _smc_risk_pct({}, {'risk_pct': 1.5}) == 1.5
    assert _smc_risk_pct({'smc_risk_pct': ''}, {'risk_pct': 1.5}) == 1.5
    assert _smc_risk_pct({'smc_risk_pct': 'x'}, {'risk_pct': 1.5}) == 1.5
    assert _smc_risk_pct({'smc_risk_pct': 0}, {'risk_pct': 1.5}) == 1.5
