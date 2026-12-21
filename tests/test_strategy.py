from pathlib import Path

import pytest
from conftest import T0, candle, registry, setup, spec

from ats.marketdata import MarketView
from ats.models import Timeframe
from ats.strategy import Rule, StrategyEngine, StrategyError, load_strategy

VIEW = MarketView({Timeframe.H1: [candle(0, 1, 1, 1, 1)]}, T0)


def rule(name, evaluator):
    return Rule(id=name, description="", evaluator=evaluator)


def test_shipped_strategy_is_unanswered_and_refuses_to_run():
    shipped = load_strategy(Path(__file__).parents[1] / "config/strategy.yaml")
    assert "entry_rules" in shipped.missing()
    with pytest.raises(StrategyError, match="incomplete"):
        StrategyEngine(shipped, registry())


def test_unknown_evaluator_or_proposer_refuses_to_start():
    with pytest.raises(StrategyError, match="evaluator"):
        StrategyEngine(spec(mandatory=[rule("a", "ghost")]), registry())
    with pytest.raises(StrategyError, match="proposer"):
        StrategyEngine(spec(proposer="ghost"), registry())


@pytest.mark.parametrize("bad", ["no", "boom"])
def test_failed_or_crashing_mandatory_rule_blocks_even_with_confirmations(bad):
    engine = StrategyEngine(
        spec(mandatory=[rule("m", bad)], confirmations=[rule("c", "yes")]), registry()
    )
    verdict = engine.evaluate(VIEW, setup())
    assert not verdict.authorised
    assert verdict.failed_mandatory == ("m",)


def test_minimum_confirmations_and_optional_filters():
    engine = StrategyEngine(
        spec(
            confirmations=[rule("c1", "yes"), rule("c2", "no")],
            minimum_confirmations=2,
            optional_filters=[rule("o", "no")],
        ),
        registry(),
    )
    assert not engine.evaluate(VIEW, setup()).authorised
    engine = StrategyEngine(spec(optional_filters=[rule("o", "no")]), registry())
    verdict = engine.evaluate(VIEW, setup())
    assert verdict.authorised and not verdict.results["o"].passed


def test_hash_tracks_every_change_and_engine_stamps_provenance():
    assert spec().content_hash == spec().content_hash
    assert spec().content_hash != spec(minimum_reward_to_risk="3").content_hash
    engine = StrategyEngine(spec(), registry(lambda v, s, k: setup(h="forged")))
    assert engine.propose(VIEW, "t:EURUSD").strategy_hash == spec().content_hash
