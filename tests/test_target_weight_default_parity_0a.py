"""Default-path parity for the target-weight engine (PR #574 audit, test-quality gap).

Phase 0A (zachisit/july-backtester-private-strategies-2#2) added opt-in options
to :func:`helpers.target_weight_portfolio.simulate_target_weights`. With every
option at its default the engine must stay **byte-identical** to the engine on
``origin/main`` before the PR.

``tests/fixtures/target_weight_portfolio_main_0b8f5927.py`` is a verbatim copy
of ``helpers/target_weight_portfolio.py`` at ``0b8f5927`` (``git show
0b8f5927:helpers/target_weight_portfolio.py``), loaded under a private module
name. Seeded randomised inputs (prices, targets with zero weights, costs,
bands, capital, weight- and exposure-band bases) are run through both, in all
three settlement modes, and the ledger, fills and restrictions are compared
with ``check_exact=True``.
"""
import importlib.util
import os
import sys

import numpy as np
import pandas as pd
import pytest

from helpers import target_weight_portfolio as current

FROZEN_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures",
                           "target_weight_portfolio_main_0b8f5927.py")


def _load_frozen():
    spec = importlib.util.spec_from_file_location("_tw_frozen_main_0b8f5927", FROZEN_PATH)
    module = importlib.util.module_from_spec(spec)
    # dataclasses resolve string annotations through sys.modules.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


frozen = _load_frozen()

SESSIONS = pd.bdate_range("2023-01-03", periods=60)
# One settlement map for every run (the calendar build is the slow part); both
# engines receive the same map, and one test below checks the derived map too.
SETTLE = {d: SESSIONS[min(i + 2, len(SESSIONS) - 1)] + pd.Timedelta(days=3)
          for i, d in enumerate(SESSIONS)}


def _inputs(seed: int, exposure_basis: bool):
    rng = np.random.default_rng(seed)
    n_risk = int(rng.integers(1, 5))
    risk = [f"R{j}" for j in range(n_risk)]
    syms = risk + ["CASH"]
    n = len(SESSIONS)
    close = 20 * np.exp(np.cumsum(rng.normal(0, .03, (n, len(syms))), axis=0))
    close[:, -1] = 100 * np.cumprod(1 + rng.uniform(0, 2e-4, n))
    opens = close * np.exp(rng.normal(0, .01, (n, len(syms))))
    opens[:, -1] = close[:, -1]
    w = rng.dirichlet(np.ones(n_risk + 1), n)[:, :n_risk]
    w[rng.random((n, n_risk)) < .3] = 0.0                       # zero weights
    hold = rng.random(n) < .5                                    # sticky targets
    for i in range(1, n):
        if hold[i]:
            w[i] = w[i - 1]
    exposure = None
    if exposure_basis:
        # band_basis="exposure" needs at most one risk product per session.
        pick = rng.integers(0, n_risk, n)
        lvl = np.where(rng.random(n) < .25, 0.0, rng.uniform(.1, .9, n))
        w = np.zeros((n, n_risk))
        w[np.arange(n), pick] = lvl
        exposure = {s: float(rng.choice([-1.0, -.5, 1.0, 2.0])) for s in risk}
    targets = pd.DataFrame(w, index=SESSIONS, columns=risk)
    cost = {s: float(rng.choice([0.0, 1.0, 5.0, 15.0, 40.0])) for s in syms}
    kw = dict(exposure=exposure, band=float(rng.choice([0.0, .01, .02, .1])),
              cost_bps=cost, initial_capital=float(rng.choice([1.0, 1000.0, 1e6])))
    return (pd.DataFrame(opens, index=SESSIONS, columns=syms),
            pd.DataFrame(close, index=SESSIONS, columns=syms), targets, risk, kw)


def _assert_identical(a, b):
    pd.testing.assert_frame_equal(a.ledger, b.ledger, check_exact=True)
    pd.testing.assert_frame_equal(a.fills, b.fills, check_exact=True)
    pd.testing.assert_frame_equal(a.restrictions, b.restrictions, check_exact=True)
    assert a.settlement_map == b.settlement_map
    assert a.symbols == b.symbols and a.settlement == b.settlement
    assert a.initial_capital == b.initial_capital


@pytest.mark.parametrize("settlement", ["settled_only", "gfv_aware", "immediate"])
@pytest.mark.parametrize("exposure_basis", [False, True])
def test_default_path_is_byte_identical_to_origin_main(settlement, exposure_basis):
    """40 seeds x 2 band bases x 3 settlement modes = 240 exact comparisons."""
    for seed in range(40):
        opens, closes, targets, risk, kw = _inputs(seed, exposure_basis)
        settle = None if settlement == "immediate" else SETTLE
        a = current.simulate_target_weights(opens, closes, targets, risk, "CASH",
                                            settlement=settlement, settle_map=settle, **kw)
        b = frozen.simulate_target_weights(opens, closes, targets, risk, "CASH",
                                           settlement=settlement, settle_map=settle, **kw)
        _assert_identical(a, b)
        # Nothing of Phase 0A leaks into a default run.
        assert a.events.empty


@pytest.mark.parametrize("settlement", ["settled_only", "gfv_aware"])
def test_default_path_with_the_derived_settlement_calendar(settlement):
    opens, closes, targets, risk, kw = _inputs(123, False)
    a = current.simulate_target_weights(opens, closes, targets, risk, "CASH",
                                        settlement=settlement, **kw)
    b = frozen.simulate_target_weights(opens, closes, targets, risk, "CASH",
                                       settlement=settlement, **kw)
    _assert_identical(a, b)


def test_default_refusals_are_unchanged():
    """Inputs the old engine refused are still refused by the default path."""
    opens, closes, targets, risk, kw = _inputs(5, False)
    over = targets.copy()
    over.iloc[3] = 1.0 / len(risk) + 1e-9                 # sums above 1 + 1e-12
    for mod in (current, frozen):
        with pytest.raises(ValueError, match="borrowing"):
            mod.simulate_target_weights(opens, closes, over, risk, "CASH", **kw)
    # Issue #594 (M26): a sum of 1 + 5e-13 passes the validator's 1e-12 tolerance,
    # but the default path's basket check still refuses it, as main's engine did.
    # Only the Phase 0A options accept it.
    near = targets.copy()
    row = near.iloc[3].to_numpy(dtype=float)
    near.iloc[3] = row / row.sum() * (1 + 5e-13)
    for mod in (current, frozen):
        with pytest.raises(mod.FundingViolation, match="Basket would require leverage"):
            mod.simulate_target_weights(opens, closes, near, risk, "CASH", settle_map=SETTLE, **kw)
    gappy = opens.copy()
    gappy.iloc[4, 0] = np.nan
    for mod in (current, frozen):
        with pytest.raises(ValueError, match="finite and positive"):
            mod.simulate_target_weights(gappy, closes, targets, risk, "CASH", **kw)
