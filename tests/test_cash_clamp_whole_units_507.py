# tests/test_cash_clamp_whole_units_507.py
"""
Issue #507: a cash-clamped entry must keep the sizing method's unit rule.

``fixed_risk`` floors to whole shares in the sizer (#501), but the long
cash clamp (``shares = cash / price``) handed back a fractional count and
drained cash to exactly 0, so every later candidate on the bar was refused
``cash``. The clamp now floors to whole units when the method/instrument is
integer-unit and steps down one unit until cost <= cash. Methods that are
fractional by design (``fixed``) keep the fractional clamp.
"""

import os
import sys
from unittest.mock import patch

import numpy as np
import pandas as pd

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from helpers.portfolio_simulations import run_portfolio_simulation  # noqa: E402

BASE_CFG = {
    "slippage_pct": 0.0, "commission_per_share": 0.0, "execution_time": "open",
    "risk_free_rate": 0.0, "htb_rate_annual": 0.0, "volume_impact_coeff": 0.0,
    "max_pct_adv": 0.0, "target_risk_per_trade": 0.02, "max_portfolio_heat": 1.0,
    "entry_priority": "alphabetical",
    "max_new_positions_per_bar": None, "max_new_risk_per_bar": None,
    "log_entry_candidates": True, "shadow_skipped_candidates": False,
    "exclude_open_positions": False, "include_delisted": False,
    "intrabar_resolution": False, "time_stop": None,
    "gap_below_stop_on_entry": "skip",
    "short_margin_requirement": 0.0,
    "instruments": {"default_asset_class": "equity", "overrides": {}},
}
FIXED_RISK = {"position_sizing_method": "fixed_risk", "risk_per_trade": 0.05,
              "max_position_pct": 0.60}
FIXED = {"position_sizing_method": "fixed"}
STOP10 = {"type": "percentage", "value": 0.10}


def _flat(px, n=5, volume=1e9):
    idx = pd.bdate_range("2024-01-02", periods=n)
    idx.name = "Datetime"
    c = np.full(n, float(px))
    return pd.DataFrame({"Open": c, "High": c, "Low": c, "Close": c,
                         "Volume": float(volume)}, index=idx)


def _run(prices, cfg_over, alloc=0.10, side=1, capital=1_000.0, volumes=None):
    data, sigs = {}, {}
    for sym, px in prices.items():
        df = _flat(px, volume=(volumes or {}).get(sym, 1e9))
        data[sym] = df
        s = pd.Series(0.0, index=df.index)
        s.iloc[0] = side
        sigs[sym] = s
    with patch.dict("config.CONFIG", {**BASE_CFG, **cfg_over}, clear=False):
        return run_portfolio_simulation(
            portfolio_data=data, signals=sigs, initial_capital=capital,
            allocation_pct=alloc, spy_df=None, vix_df=None, tnx_df=None,
            stop_config=STOP10)


def _shares(res):
    return {t["Symbol"]: t["Shares"] for t in res["trade_log"]}


def _cands(res):
    return pd.DataFrame(res["entry_candidates"]).set_index("Symbol")


class TestFixedRiskLong:
    def test_issue_table_ccc_whole(self):
        # $1,000, three $30 names. Sized: floor(min(50/3, 600/30)) = 16.
        # CCC is cash-clamped: 40/30 = 1.33 -> 1 whole share (was 1.3333).
        sh = _shares(_run({"AAA": 30, "BBB": 30, "CCC": 30}, FIXED_RISK))
        assert sh == {"AAA": 16.0, "BBB": 16.0, "CCC": 1.0}

    def test_leftover_funds_cheaper_later_candidate(self):
        # After CCC's whole-share clamp $10 remains; DDD at $5 gets 2 shares.
        # Pre-fix CCC drained cash to 0 and DDD was refused "cash".
        res = _run({"AAA": 30, "BBB": 30, "CCC": 30, "DDD": 5}, FIXED_RISK)
        assert _shares(res) == {"AAA": 16.0, "BBB": 16.0, "CCC": 1.0, "DDD": 2.0}
        assert bool(_cands(res).loc["DDD", "Taken"]) is True

    def test_zero_unit_clamp_refused_cash_and_cash_kept(self):
        # $40 left, CCC at $50: the clamp floors to 0 whole shares -> refused
        # "cash" (a cash outcome; the sizer itself asked for shares), and the
        # $40 then funds DDD at $5 (8 shares).
        res = _run({"AAA": 30, "BBB": 30, "CCC": 50, "DDD": 5}, FIXED_RISK)
        c = _cands(res)
        assert bool(c.loc["CCC", "Taken"]) is False
        assert c.loc["CCC", "skipped_reason"] == "cash"
        assert _shares(res) == {"AAA": 16.0, "BBB": 16.0, "DDD": 8.0}

    def test_commission_clamp_whole_and_within_cash(self):
        # Commission pushes the early-clamped count over cash, so the separate
        # final-affordability clamp (cash_full re-clamp + one-unit step-down)
        # must run. AAA/BBB: 16 * 30.5 = 488 each -> $24 left. CCC at $12:
        # early clamp floor(24/12) = 2 shares, which cost 2 * 12.5 = $25 > $24;
        # the final clamp gives floor(24/12.5) = 1. Two cash-clamp records
        # (early + final), both on CCC. (#507 review: at $20 the early clamp
        # already gave 1 share and the final clamp never ran.)
        res = _run({"AAA": 30, "BBB": 30, "CCC": 12}, {**FIXED_RISK,
                   "commission_per_share": 0.5})
        sh = _shares(res)
        assert all(float(v).is_integer() for v in sh.values()), sh
        assert sh["CCC"] == 1.0
        assert res["sizing_diagnostics"]["clamped_by_cash"] == 2


class TestFixedLongUnchanged:
    def test_issue_table_fixed_is_fractional_by_design(self):
        # fixed is fractional by design: BBB keeps the 13.3333 clamp and CCC
        # is refused "cash" (no leftover after a fractional clamp).
        res = _run({"AAA": 30, "BBB": 30, "CCC": 30}, FIXED, alloc=0.60)
        sh = _shares(res)
        assert sh["AAA"] == 20.0
        assert abs(sh["BBB"] - 400 / 30) < 1e-9
        assert "CCC" not in sh
        assert _cands(res).loc["CCC", "skipped_reason"] == "cash"


class TestFixedRiskShort:
    def test_equity_short_clamp_whole(self):
        # Same book short (-2) with 100% collateral so cash binds. Shares stay
        # whole through the clamp and the $10 leftover funds DDD (2 shares).
        res = _run({"AAA": 30, "BBB": 30, "CCC": 30, "DDD": 5},
                   {**FIXED_RISK, "short_margin_requirement": 1.0}, side=-2)
        sh = _shares(res)
        assert sh, res["entry_candidates"]
        assert all(float(v).is_integer() for v in sh.values()), sh
        assert sh["CCC"] == 1.0
        assert sh["DDD"] == 2.0


# #507 review (P2): the ADV cap runs after the cash clamp and could cut a
# cash-clamped whole count back to a fraction (1 -> 0.5 shares, filled).
ADV = {**FIXED_RISK, "max_pct_adv": 0.001}
SHORT_ADV = {**ADV, "short_margin_requirement": 1.0}


class TestCashThenAdvLong:
    def test_combined_caps_stay_whole(self):
        # $40 left after AAA/BBB. CCC at $5 sizes 100 -> cash clamp 8 whole
        # -> ADV 2,500 * 0.001 = 2.5 -> floored to 2 (pre-fix 2.5 filled).
        res = _run({"AAA": 30, "BBB": 30, "CCC": 5}, ADV,
                   volumes={"CCC": 2_500})
        assert _shares(res)["CCC"] == 2.0
        d = res["sizing_diagnostics"]
        assert d["clamped_by_cash"] >= 1 and d["clamped_by_adv"] >= 1

    def test_reviewer_repro_floors_to_zero_refused_adv(self):
        # Shardul's repro: CCC at $31, ADV 500 * 0.001 = 0.5. Cash clamps to
        # 1 share, ADV cuts to 0.5 -> 0 whole units -> refused "adv" (pre-fix
        # 0.5 shares filled).
        res = _run({"AAA": 30, "BBB": 30, "CCC": 31}, ADV,
                   volumes={"CCC": 500})
        assert "CCC" not in _shares(res)
        c = _cands(res)
        assert bool(c.loc["CCC", "Taken"]) is False
        assert c.loc["CCC", "skipped_reason"] == "adv"

    def test_adv_only_cut_unchanged(self):
        # No cash bind (one $30 name, 16 shares = $480 of $1,000): the ADV-only
        # cut keeps its existing fractional size 7,500 * 0.001 = 7.5.
        res = _run({"AAA": 30}, ADV, volumes={"AAA": 7_500})
        assert _shares(res)["AAA"] == 7.5
        assert res["sizing_diagnostics"].get("clamped_by_cash", 0) == 0


class TestCashThenAdvShort:
    def test_combined_caps_stay_whole(self):
        res = _run({"AAA": 30, "BBB": 30, "CCC": 5}, SHORT_ADV, side=-2,
                   volumes={"CCC": 2_500})
        assert _shares(res)["CCC"] == 2.0
        d = res["sizing_diagnostics"]
        assert d["clamped_by_cash"] >= 1 and d["clamped_by_adv"] >= 1

    def test_reviewer_repro_floors_to_zero_refused_adv(self):
        res = _run({"AAA": 30, "BBB": 30, "CCC": 31}, SHORT_ADV, side=-2,
                   volumes={"CCC": 500})
        assert "CCC" not in _shares(res)
        c = _cands(res)
        assert bool(c.loc["CCC", "Taken"]) is False
        assert c.loc["CCC", "skipped_reason"] == "adv"

    def test_adv_only_cut_unchanged(self):
        res = _run({"AAA": 30}, SHORT_ADV, side=-2, volumes={"AAA": 7_500})
        assert _shares(res)["AAA"] == 7.5


class TestCashClampWithPointValue:
    """#507 x #525: a cash_full long with point_value != 1 is clamped on the
    per-unit cost that carries point_value, and the clamp still floors to
    whole units under fixed_risk."""

    def test_pv_long_clamp_whole_on_pv_unit_cost(self):
        # $40 left for CCC at $10 with point_value 2 -> $20 per unit -> 2 whole
        # units (not 4 = 40/10, which ignores point_value, nor 2.0 + a fraction).
        cfg = {**FIXED_RISK,
               "instruments": {"default_asset_class": "equity",
                               "overrides": {"CCC": {"point_value": 2.0}}}}
        res = _run({"AAA": 30, "BBB": 30, "CCC": 10}, cfg)
        sh = _shares(res)
        assert sh["CCC"] == 2.0
        assert sh["AAA"] == 16.0 and sh["BBB"] == 16.0
