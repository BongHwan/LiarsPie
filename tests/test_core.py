"""핵심 로직 테스트 (인터넷 연결 없이, 실제 주문 없이 돌아간다).

실행: python3 -m unittest discover -s tests -v
"""

import base64
import hashlib
import hmac
import json
import logging
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from mypie import (alerts, auth, backtest, combosearch, curve, indicators, keys, krx, network, pin, reports, simjob, simulation,
                   sshwatch, stoploss,
                   telegram, timeframes, toss, upbit, web)
from mypie.bot import Bot, check_account
from mypie import backup
from mypie.botlock import bot_lock
from mypie import health
from mypie.broker import Book, LiveExecutor, PaperExecutor, migrate_book
from mypie.config import DEFAULTS
from mypie.db import Database
from mypie.strategies import STOCK_STRATEGIES, STRATEGIES, create_strategy, strategy_params
from mypie.strategies.base import DayPlan, Strategy, render_text
from mypie.strategies.combo import check_rule, make_rule, normalize_rule, rule_fields
from mypie.timeutil import KST, trading_day
from mypie.upbit import OrderRejected, OrderUnknown, UpbitError, make_token
from mypie.vault import VaultError

logging.disable(logging.CRITICAL)
# 테스트 속 봇이 파이 .env의 진짜 텔레그램으로 알림을 보내지 않게 한다 (필요한 테스트는 따로 mock.patch로 바꾼다)
telegram.load = lambda: None


def candle(day, o, h, l, c):
    return {"day": day, "open": o, "high": h, "low": l, "close": c, "volume": 0}


def flat_history(n, price=100.0):
    return [candle(f"d{i:04d}", price, price, price, price) for i in range(n)]


class FakeClient:
    """업비트 대신 쓰는 가짜 거래소. 모든 주문이 가격 100원에 바로 체결된다."""

    PRICE = 100.0

    def __init__(self, krw=1_000_000.0, coins=None, reject=None, *, access_key="fake-access"):
        self.access_key = access_key
        self.krw, self.coins, self.reject = krw, dict(coins or {}), reject
        self.orders, self.filled, self.by_id = [], {}, {}
        self.attempts, self.fail_wait = 0, False

    def balance(self, currency):
        return self.krw if currency == "KRW" else self.coins.get(currency, 0.0)

    def accounts(self):
        rows = [{"currency": "KRW", "balance": str(self.krw), "locked": "0", "avg_buy_price": "0"}]
        rows += [{"currency": c, "balance": str(v), "locked": "0", "avg_buy_price": str(self.PRICE if v else 0)}
                 for c, v in self.coins.items()]
        return rows

    def key_expiry(self):
        return "2027-10-21T09:00:00+09:00"

    def place_order(self, params):
        self.attempts += 1
        if self.reject == params["side"]:
            raise OrderRejected("주문 거절 (테스트)", status=400, name="insufficient_funds")
        uuid = f"u{len(self.orders) + 1}"
        self.orders.append(params)
        self.by_id[params["identifier"]] = uuid
        coin = params["market"].split("-")[1]
        if params["side"] == "bid":
            funds = float(params["price"])
            volume, fee = funds / self.PRICE, funds * 0.0005
            self.krw -= funds + fee
            self.coins[coin] = self.coins.get(coin, 0.0) + volume
        else:
            volume = float(params["volume"])
            funds, fee = volume * self.PRICE, volume * self.PRICE * 0.0005
            self.coins[coin] -= volume
            self.krw += funds - fee
        self.filled[uuid] = {"uuid": uuid, "state": "done", "executed_volume": str(volume), "paid_fee": str(fee),
                             "trades": [{"volume": str(volume), "funds": str(funds)}]}
        return {"uuid": uuid}

    def wait_order(self, uuid):
        if self.fail_wait:
            raise UpbitError("통신 끊김 (테스트)")
        return self.filled[uuid]

    def get_order(self, uuid=None, identifier=None):
        uuid = uuid or self.by_id.get(identifier)
        if uuid is None:
            raise UpbitError("없는 주문 (테스트)", status=404, name="order_not_found")
        return self.filled[uuid]


class FakeMarket:
    """가짜 시세: 종목·판단 주기마다 직전 봉, 지금 봉의 시가, 현재가."""

    def __init__(self):
        self.price, self.bars = {}, {}

    def set(self, market, day, today_open, prev, price, tf="1d"):
        self.bars[(market, tf)] = (candle(day, today_open, today_open, today_open, price), prev)
        self.price[market] = price

    def prices(self, markets):
        missing = [m for m in markets if m not in self.price]
        if missing:
            raise UpbitError("Code not found (테스트)", status=404, name="not_found")
        return {m: self.price[m] for m in markets}

    def candles(self, market, tf="1d", count=200, to=None):
        return [] if to else list(self.bars[(market, tf)])


class TradingDayTest(unittest.TestCase):
    def test_rolls_over_at_9am_kst(self):
        self.assertEqual(trading_day(datetime(2026, 10, 21, 8, 59, 59, tzinfo=KST)), "2026-10-20")
        self.assertEqual(trading_day(datetime(2026, 10, 21, 9, 0, 0, tzinfo=KST)), "2026-10-21")


class TimeframeTest(unittest.TestCase):
    NOW = datetime(2026, 10, 21, 14, 37, 5, tzinfo=KST)                  # = 05:37 UTC

    def test_bar_keys(self):
        self.assertEqual(timeframes.bar_key("1d", self.NOW), "2026-10-21")
        self.assertEqual(timeframes.bar_key("240m", self.NOW), "2026-10-21T04:00")  # KST 13:00에 시작한 4시간봉
        self.assertEqual(timeframes.bar_key("60m", self.NOW), "2026-10-21T05:00")
        self.assertEqual(timeframes.bar_key("15m", self.NOW), "2026-10-21T05:30")
        self.assertEqual(timeframes.bar_key("1d", datetime(2026, 10, 21, 8, 0, tzinfo=KST)), "2026-10-20")

    def test_next_bar(self):
        self.assertEqual(timeframes.next_bar("60m", self.NOW).astimezone(KST).strftime("%H:%M"), "15:00")
        self.assertEqual(timeframes.next_bar("240m", self.NOW).astimezone(KST).strftime("%H:%M"), "17:00")
        self.assertEqual(timeframes.next_bar("1d", self.NOW).astimezone(KST).strftime("%d %H:%M"), "22 09:00")

    def test_minute_candles_from_upbit(self):
        raw = [{"candle_date_time_utc": "2026-10-21T05:00:00", "opening_price": 1, "high_price": 2, "low_price": 0.5,
                "trade_price": 1.5, "candle_acc_trade_volume": 3}]
        with mock.patch("mypie.upbit._get", return_value=raw) as get:
            bars = upbit.get_candles("KRW-BTC", "60m", 200, to="2026-10-21T06:00")
        self.assertEqual(bars[0]["day"], "2026-10-21T05:00")
        path, params = get.call_args[0]
        self.assertEqual((path, params["to"]), ("/candles/minutes/60", "2026-10-21T06:00:00"))

    def test_account_validation(self):
        rule, tf, stop = check_account({"strategy": "rsi"})
        self.assertEqual((rule["strategy"], tf, stop), ("rsi", "1d", 0.0))  # 주기를 안 정하면 일봉, 손절선은 안 씀
        for bad in ({"strategy": "rsi", "tf": "7m"}, {"strategy": "rsi", "stop_loss": 0.3}, {"strategy": "rsi", "sell": ["nope"]}):
            with self.assertRaises(VaultError):
                check_account(bad)


class IndicatorTest(unittest.TestCase):
    def test_sma(self):
        self.assertEqual(indicators.sma([1, 2, 3, 4], 2), 3.5)
        self.assertIsNone(indicators.sma([1], 2))

    def test_rsi_extremes(self):
        self.assertEqual(indicators.rsi(list(range(1, 30)), 14), 100.0)
        self.assertEqual(indicators.rsi(list(range(30, 1, -1)), 14), 0.0)

    def test_bollinger_flat(self):
        self.assertEqual(indicators.bollinger([5.0] * 20), (5.0, 5.0, 5.0))

    def test_macd_positive_in_uptrend(self):
        line, sig = indicators.macd([float(i) ** 1.5 for i in range(60)])
        self.assertGreater(line, 0)
        self.assertGreater(line, sig)

    def test_stochastic_at_top(self):
        values = [float(i) for i in range(30)]
        k, d = indicators.stochastic(values, values, values)
        self.assertAlmostEqual(k, 100)
        self.assertAlmostEqual(d, 100)

    def test_true_range_rma_and_linreg(self):
        self.assertEqual(indicators.true_ranges([12, 15], [8, 11], [10, 14]), [4, 5])   # 둘째 봉: 직전 종가 10 → 고가 15
        self.assertEqual(indicators.rma_series([2.0] * 5, 3), [2.0, 2.0, 2.0])
        self.assertAlmostEqual(indicators.linreg([1, 3, 5, 7], 4), 7)                   # 직선이면 마지막 값 그대로
        self.assertAlmostEqual(indicators.linreg([0, 2, 0, 2], 4), 1.6)


class StrategyTest(unittest.TestCase):
    def test_every_strategy_has_explanations(self):
        for cls in STRATEGIES.values():
            self.assertTrue(cls.label and cls.description and cls.guide, cls.name)

    def test_explanations_follow_timeframe(self):
        guide = STRATEGIES["ma_cross"].guide
        self.assertIn("최근 5일 평균 가격이 20일 평균보다", render_text(guide, 1440))
        self.assertIn("최근 5봉(1시간 15분) 평균 가격이 20봉(5시간) 평균보다", render_text(guide, 15))
        self.assertIn("다음 봉이 시작될 때", render_text(STRATEGIES["volatility_breakout"].guide, 60))
        for cls in STRATEGIES.values():
            for text in (cls.description, cls.guide):
                self.assertNotIn("{", render_text(text, 240), cls.name)   # 모르는 자리표시가 남으면 안 된다

    def test_volatility_breakout_target(self):
        plan = create_strategy("volatility_breakout", {"k": 0.5}).plan([candle("y", 90, 120, 80, 100)], 100)
        self.assertAlmostEqual(plan.buy_stop, 120)
        self.assertTrue(plan.sell_at_open)

    def test_ma_filter_skips_downtrend(self):
        hist = [candle(f"d{i}", 0, 0, 0, c) for i, c in enumerate([200, 200, 200, 200, 100])]
        plan = create_strategy("volatility_breakout_ma").plan(hist, 100)
        self.assertIsNone(plan.buy_stop)
        self.assertTrue(plan.sell_at_open)

    def test_turtle_levels(self):
        hist = flat_history(25)
        hist[-15] = candle("x", 100, 150, 100, 100)   # 20일 안의 최고가
        hist[-12] = candle("y", 100, 100, 50, 100)    # 10일 밖이라 무시돼야 할 최저가
        plan = create_strategy("turtle").plan(hist, 100)
        self.assertEqual(plan.buy_stop, 150)
        self.assertEqual(plan.sell_stop, 100)

    def test_ma_cross(self):
        up = [candle(f"d{i}", 0, 0, 0, float(i)) for i in range(30)]
        self.assertTrue(create_strategy("ma_cross").plan(up, 0).buy_at_open)
        self.assertTrue(create_strategy("ma_cross").plan(up[::-1], 0).sell_at_open)

    def test_rsi_oversold_buys(self):
        down = [candle(f"d{i}", 0, 0, 0, float(100 - i)) for i in range(30)]
        self.assertTrue(create_strategy("rsi").plan(down, 0).buy_at_open)

    def test_momentum(self):
        hist = [candle(f"d{i}", 0, 0, 0, float(100 + i)) for i in range(40)]
        self.assertTrue(create_strategy("momentum").plan(hist, 0).buy_at_open)

    def test_supertrend_follows_trend(self):
        up = [candle(f"d{i}", 100 + i, 101 + i, 99 + i, 100 + i) for i in range(40)]
        self.assertTrue(create_strategy("supertrend").plan(up, 0).buy_at_open)
        crash = up + [candle(f"c{i}", 70, 71, 69, 70) for i in range(3)]       # 아래 선을 뚫고 마감
        self.assertTrue(create_strategy("supertrend").plan(crash, 0).sell_at_open)

    def test_smart_money_follows_structure_breaks(self):
        zigzag = [100 + 2 * i + 5 * math.sin(i * math.pi / 4) for i in range(60)]   # 고점·저점이 점점 높아짐
        up = [candle(f"d{i}", p, p + 1, p - 1, p) for i, p in enumerate(zigzag)]
        down = [candle(f"d{i}", 300 - p, 301 - p, 299 - p, 300 - p) for i, p in enumerate(zigzag)]
        strategy = create_strategy("smart_money", {"swing": 2})
        self.assertTrue(strategy.plan(up, 0).buy_at_open)
        self.assertTrue(strategy.plan(down, 0).sell_at_open)

    def test_squeeze_momentum_buys_breakout_and_sells_when_power_fades(self):
        flat = [candle(f"f{i}", 100, 101, 99, 100) for i in range(40)]          # 좁게 뭉친 구간 (스퀴즈)
        strategy = create_strategy("squeeze_momentum")
        self.assertFalse(strategy.plan(flat, 0).buy_at_open)
        burst = flat + [candle(f"b{i}", p, p + 1, p - 1, p) for i, p in enumerate((105, 112, 120))]
        self.assertTrue(strategy.plan(burst, 0).buy_at_open)
        fade = burst + [candle(f"x{i}", p, p + 1, p - 1, p) for i, p in enumerate((112, 104))]
        self.assertTrue(strategy.plan(fade, 0).sell_at_open)

    def test_not_enough_data_does_nothing(self):
        for name in STRATEGIES:
            if name == "buy_and_hold":
                continue
            plan = create_strategy(name).plan([], 100)
            self.assertFalse(plan.buy_at_open, name)
            self.assertIsNone(plan.buy_stop, name)

    def test_params_from_config(self):
        cfg = {"strategy": {"name": "volatility_breakout", "k": 0.3}, "params": {"rsi": {"period": 7}}}
        self.assertEqual(strategy_params(cfg, "volatility_breakout"), {"k": 0.3})
        self.assertEqual(strategy_params(cfg, "rsi"), {"period": 7})


class BacktestTest(unittest.TestCase):
    def test_calmar_zero_and_short_period(self):
        self.assertEqual(backtest.score(dict(cagr=0.0, mdd=0), "calmar"), 0)
        for mdd in (-0.1, -0.5):
            self.assertEqual(backtest.score(dict(cagr=None, total_return=0.02, mdd=mdd), "calmar"), 0.02)

    def test_buy_and_hold_matches_price_change(self):
        candles = [candle(f"d{i:03d}", 100.0 + i, 100.0 + i, 100.0 + i, 100.0 + i) for i in range(100)]
        r = backtest.simulate(create_strategy("buy_and_hold"), candles, 0.0005, warmup=10)
        self.assertAlmostEqual(r["total_return"], 199 / (110 * 1.0005) - 1)
        self.assertEqual(r["trades"], 0)
        self.assertAlmostEqual(r["exposure"], 1.0)

    def test_volatility_breakout_round_trip(self):
        candles = flat_history(3) + [candle("buy", 100, 130, 100, 125), candle("sell", 125, 125, 125, 125)]
        r = backtest.simulate(create_strategy("volatility_breakout", {"k": 0.5}), candles, 0.0, warmup=3)
        self.assertEqual(r["trades"], 1)
        self.assertAlmostEqual(r["total_return"], 0.25)
        self.assertEqual(r["win_rate"], 1.0)

    def test_rank_strategies_returns_all_sorted(self):
        candles = [candle(f"d{i:03d}", 100.0 + i % 7, 103.0 + i % 7, 98.0 + i % 7, 101.0 + i % 7) for i in range(200)]
        results = backtest.rank_strategies(candles, 0.0005)
        self.assertEqual(len(results), len(STRATEGIES))
        self.assertEqual([r["rank"] for r in results], list(range(1, len(STRATEGIES) + 1)))
        returns = [r["total_return"] for r in results]
        self.assertEqual(returns, sorted(returns, reverse=True))

    def test_rank_period_runs_only_recent_bars_and_reports_fills(self):
        candles = [candle(f"d{i:03d}", 100.0 + i, 100.0 + i, 100.0 + i, 100.0 + i) for i in range(300)]
        results = backtest.rank_period(candles, 90, 0.0005)
        hold = next(r for r in results if r["name"] == "buy_and_hold")
        self.assertEqual(len(hold["detail"]["equity"]), 90)
        self.assertEqual(hold["detail"]["fills"], [{"i": 0, "side": "buy", "price": 310.0}])  # 기간 첫 봉 시가에 산다
        self.assertAlmostEqual(hold["total_return"], 399 / (310 * 1.0005) - 1)
        self.assertTrue(hold["detail"]["holding"])
        with self.assertRaises(ValueError):                             # 지표 계산용 앞부분이 모자라면 못 한다
            backtest.rank_period(candles[:100], 90, 0.0005)


class Script(Strategy):
    """정해 둔 순서대로 '보유/비보유'를 말하는 시험용 전략."""
    name = label = "script"
    window = 1

    def __init__(self, wants):
        super().__init__()
        self.wants = iter(wants)

    def plan(self, history, today_open):
        want = next(self.wants)
        return DayPlan(buy_at_open=want, sell_at_open=not want)


class StopLossTest(unittest.TestCase):
    def test_parse_and_line(self):
        self.assertEqual(stoploss.parse(None), (0.0, None))              # 안 씀
        self.assertEqual(stoploss.parse("10"), (10.0, None))
        self.assertIsNotNone(stoploss.parse(0.5)[1])                    # 너무 작으면 잡음에도 팔려서 막는다
        self.assertIsNotNone(stoploss.parse(60)[1])
        self.assertIsNotNone(stoploss.parse("x")[1])
        self.assertAlmostEqual(stoploss.line(1000, 10, 10), 90)          # 1개 100원에 샀으면 90원
        self.assertIsNone(stoploss.line(1000, 10, 0))
        self.assertIsNone(stoploss.line(0, 0, 10))

    def test_backtest_cuts_and_waits_for_a_fresh_signal(self):
        bars = [candle("d0", 100, 100, 100, 100), candle("d1", 100, 101, 99, 100),
                candle("d2", 100, 100, 80, 85),                          # 손절선(약 90원) 아래로
                candle("d3", 85, 86, 84, 85), candle("d4", 85, 86, 84, 85), candle("d5", 85, 86, 84, 85)]
        wants = [True, True, True, False, True]                          # d3엔 신호가 아직 켜져 있어도 안 산다
        r = backtest.simulate(Script(wants), bars, 0.0005, warmup=1, detail=True, stop_loss=10)
        sides = [(f["i"], f["side"], f.get("stop_loss", False)) for f in r["detail"]["fills"]]
        self.assertEqual(sides, [(0, "buy", False), (1, "sell", True), (4, "buy", False)])
        self.assertAlmostEqual(r["detail"]["fills"][1]["price"], 100 * 1.0005 * 0.9)
        plain = backtest.simulate(Script(wants), bars, 0.0005, warmup=1, detail=True)
        self.assertEqual([(f["i"], f["side"]) for f in plain["detail"]["fills"]],  # 손절이 없으면 신호대로만 (d4에 판다)
                         [(0, "buy"), (3, "sell"), (4, "buy")])

    def test_breakout_checks_stop_only_when_price_crossed_after_entry(self):
        class Breakout(Strategy):
            def plan(self, history, today_open):
                return DayPlan(buy_stop=100)

        for opening, close, expected in ((110, 105, 99), (95, 85, 90), (95, 110, None)):
            with self.subTest(opening=opening, close=close):
                bar = candle("d0", opening, 120, 80, close)
                result = backtest.simulate(Breakout(), [bar], 0, warmup=0, detail=True, stop_loss=10)
                fills = result["detail"]["fills"]
                if expected is None:
                    self.assertEqual([fill["side"] for fill in fills], ["buy"])
                else:
                    self.assertEqual([fill["side"] for fill in fills], ["buy", "sell"])
                    self.assertTrue(fills[-1]["stop_loss"])
                    self.assertAlmostEqual(fills[-1]["price"], expected)
                search_ctx = simulation.context("coin", DEFAULTS, "1d", 10)
                search_ctx["fee"] = 0
                optimized = combosearch.trade([0], [100], [0], [float("nan")],
                                              {k: [bar[k]] for k in ("open", "high", "low", "close")}, search_ctx, 0)
                self.assertEqual(optimized["trades"], result["trades"])
                self.assertAlmostEqual(optimized["total_return"], result["total_return"])

    def test_higher_strategy_stop_fires_first(self):
        class Trail(Script):
            def plan(self, history, today_open):
                return DayPlan(buy_at_open=next(self.wants), sell_stop=95)  # 전략의 이탈 가격이 손절선보다 위
        bars = [candle("d0", 100, 100, 100, 100), candle("d1", 100, 100, 100, 100), candle("d2", 100, 100, 80, 85)]
        r = backtest.simulate(Trail([True, True]), bars, 0.0, warmup=1, detail=True, stop_loss=10)
        sell = r["detail"]["fills"][-1]
        self.assertEqual((sell["price"], sell.get("stop_loss", False)), (95, False))


class ComboRuleTest(unittest.TestCase):
    def test_unknown_sell_leg_blocks_only_and_stop(self):
        from mypie import combosearch
        import math
        history = flat_history(25)
        history[-1].update(high=105, close=104)
        names = ["turtle", "new_high_52w"]
        make = lambda name: STOCK_STRATEGIES[name](None)
        for op, expected in (("and", None), ("or", 100.0)):
            rule = dict(buy=["turtle"], sell=names, sell_op=op)
            plan = make_rule(rule, make).plan(history, 104)
            self.assertFalse(plan.sell_at_open)
            self.assertEqual(plan.sell_stop, expected)
            parts = [combosearch.precompute(make(n), history + flat_history(1, 104), 25, 260) for n in names]
            at_open, stops = combosearch.sell_side(parts, op)
            self.assertFalse(at_open[0])
            self.assertEqual(None if math.isnan(stops[0]) else stops[0], expected)

    """살 때·팔 때 전략 조합 (strategies/combo.py)."""

    def test_rules_are_tidied_like_the_web_page(self):
        self.assertEqual(normalize_rule({"strategy": "rsi"}),                     # 예전 설정: 살 때·팔 때 모두 그 전략
                         {"strategy": "rsi", "buy": ["rsi"], "buy_op": "and", "sell": ["rsi"], "sell_op": "and"})
        rule = normalize_rule({"strategy": "x", "buy": ["rsi", "rsi"], "buy_op": "or", "sell": ["macd", "rsi", "ma_cross"],
                               "sell_op": "or"})
        self.assertEqual(rule, {"strategy": "rsi", "buy": ["rsi"], "buy_op": "and",   # 같은 전략 두 번은 하나로
                                "sell": ["macd", "rsi"], "sell_op": "or"})            # 한쪽에 둘까지
        self.assertEqual(rule_fields(normalize_rule({"strategy": "rsi", "sell": ["rsi"]})), {"strategy": "rsi"})
        self.assertEqual(rule_fields(rule), rule)
        self.assertIsNone(check_rule(rule, STRATEGIES)[1])
        self.assertIsNotNone(check_rule({"strategy": "rsi", "sell": ["nope"]}, STRATEGIES)[1])

    def test_simple_rule_is_the_strategy_itself(self):
        made = make_rule(normalize_rule({"strategy": "rsi"}), lambda n: STRATEGIES[n](None))
        self.assertIs(type(made), STRATEGIES["rsi"])

    def test_combo_trades_like_its_parts(self):
        def run(phase, strategy):
            prices = [100 + 10 * math.sin((i + phase) / 6) for i in range(260)]
            candles = [candle(f"d{i:03d}", p, p * 1.01, p * 0.99, p) for i, p in enumerate(prices)]
            return backtest.simulate(strategy, candles, 0.0005, 150, detail=True)

        # 팔 때 '골든크로스 또는 그냥 들고 있기'는 골든크로스만 보는 것과 같다 (그냥 들고 있기는 팔자고 하지 않음)
        rule = normalize_rule({"strategy": "ma_cross", "sell": ["ma_cross", "buy_and_hold"], "sell_op": "or"})
        combo = make_rule(rule, lambda n: STRATEGIES[n](None))
        self.assertEqual(combo.name, "combo")
        self.assertIn("팔 때", combo.label)
        raw, mixed = run(20, STRATEGIES["ma_cross"](None)), run(20, combo)
        self.assertEqual(mixed["detail"]["fills"], raw["detail"]["fills"])
        self.assertAlmostEqual(mixed["total_return"], raw["total_return"])
        # 시작할 때 이미 '보유' 상태면 조합은 새 매수 신호(안 삼 → 삼)를 기다린다
        raw, mixed = run(8, STRATEGIES["ma_cross"](None)), run(8, make_rule(rule, lambda n: STRATEGIES[n](None)))
        self.assertEqual(raw["detail"]["fills"][0]["i"], 0)
        self.assertGreater(mixed["detail"]["fills"][0]["i"], 0)

    def test_strategy_short_of_data_does_not_force_a_sell(self):
        rule = normalize_rule({"strategy": "rsi", "sell": ["ma_cross", "macd"], "sell_op": "or"})
        plan = make_rule(rule, lambda n: STRATEGIES[n](None)).plan(flat_history(10), 100.0)  # 둘 다 봉이 모자람
        self.assertFalse(plan.sell_at_open)
        self.assertIn("데이터 부족", plan.note)
        self.assertEqual(plan.signals, {"rsi": None, "ma_cross": None, "macd": None})  # 화면에 색을 칠하지 않는다

    def test_combo_tells_what_each_strategy_says_now(self):
        """계좌 카드 색: 전략마다 혼자였다면 지금 들고 있을지 (사자 True · 팔자 False)."""
        rule = normalize_rule({"strategy": "ma_cross", "sell": ["ma_cross", "buy_and_hold"], "sell_op": "or"})
        prices = [100 + 10 * math.sin(i / 6) for i in range(200)]
        history = [candle(f"d{i:03d}", p, p * 1.01, p * 0.99, p) for i, p in enumerate(prices)]
        for cut in (180, 190):  # 골든크로스가 위·아래인 두 때
            plan = make_rule(rule, lambda n: STRATEGIES[n](None)).plan(history[:cut], prices[cut])
            alone = STRATEGIES["ma_cross"](None).plan(history[:cut], prices[cut])
            self.assertEqual(plan.signals, {"ma_cross": alone.buy_at_open, "buy_and_hold": True})
        self.assertIsNone(STRATEGIES["ma_cross"](None).plan(history, prices[-1]).signals)  # 전략 하나는 화면이 계획으로 정한다


class TempDbTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "test.db")
        self.db = Database(self.path)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()


class BookTest(TempDbTest):
    def test_vault_accounts_transfer_and_remove(self):
        b = Book(self.db, "book:paper", 1_000_000)
        b.add_slot("a", "KRW-BTC", "비트코인", "rsi", "240m")
        b.add_slot("b", "KRW-BTC", "비트코인", "macd", "1d")              # 같은 코인도 여러 계좌
        self.assertEqual((b.slot("a")["name"], b.slot("b")["name"]), ("비트코인", "비트코인 2"))
        self.assertEqual((b.slot("a")["strategy"], b.slot("a")["tf"]), ("rsi", "240m"))
        b.transfer("a", 300_000)
        self.assertEqual((b.vault, b.slot("a")["krw"]), (700_000, 300_000))
        with self.assertRaises(VaultError):
            b.transfer("a", 800_000)                                    # 금고보다 많이
        with self.assertRaises(VaultError):
            b.transfer("a", -400_000)                                   # 계좌 원화보다 많이
        ex = PaperExecutor(0.0005)
        b.apply_buy("a", *ex.buy("KRW-BTC", 300_000, 100, {}), "test")
        with self.assertRaises(VaultError):
            b.remove_slot("a")                                          # 코인이 있으면 못 지운다
        trade = b.apply_sell("a", *ex.sell("KRW-BTC", b.slot("a")["coin"], 110, {}), "test")
        self.assertEqual(trade["slot"], "a")
        self.assertEqual(b.vault, 700_000)                              # 판 돈은 계좌에 남는다
        moved = b.remove_slot("a")
        self.assertAlmostEqual(b.vault, 700_000 + moved)                # 지우면 원화는 금고로
        b.deposit(-50_000)                                              # 모의투자 가상 출금
        self.assertAlmostEqual(b.data["contributions"], 950_000)

    def test_buy_sell_round_trip(self):
        book = Book(self.db, "book:paper", 0)
        book.add_slot("a", "KRW-BTC", "BTC", "rsi", "1d")
        book.slot("a")["krw"] = 100_000
        ex = PaperExecutor(0.0005)
        book.apply_buy("a", *ex.buy("KRW-BTC", 100_000, 100, {}), "test")
        trade = book.apply_sell("a", *ex.sell("KRW-BTC", book.slot("a")["coin"], 110, {}), "test")
        self.assertAlmostEqual(book.slot("a")["krw"], 100_000 / 1.0005 * 1.1 * 0.9995)
        self.assertAlmostEqual(trade["profit"], book.slot("a")["krw"] - 100_000)

    def test_live_sync_keeps_outside_coins_in_buy_and_hold_and_deposits_in_vault(self):
        b = Book(self.db, "book:live", 0)
        b.add_slot("a", "KRW-BTC", "비트코인", "volatility_breakout", "1d")
        acc = lambda krw, btc: FakeClient(krw=krw, coins={"BTC": btc, "DOGE": 5.0}).accounts()
        changes = b.sync(acc(50_000, 100.0), {"KRW-BTC": 100}, {"KRW-BTC": "비트코인"})  # DOGE는 계좌가 없어서 그대로
        hold = changes["added"][0]                                      # 원래 있던 BTC는 바이앤홀드 계좌로
        self.assertEqual((b.slot(hold)["name"], b.is_hold(hold), b.slot(hold)["coin"]),
                         ("비트코인 · 원래 있던 코인", True, 100.0))
        self.assertEqual((b.vault, b.slot("a")["coin"]), (50_000, 0.0))
        self.assertAlmostEqual(b.slot(hold)["cost"], 10_000)            # 넘겨받을 때 시세가 원가
        self.assertAlmostEqual(b.data["contributions"], 60_000)
        b.transfer("a", 20_000)
        changes = b.sync(acc(80_000, 100.0), {"KRW-BTC": 100})         # 3만 원 입금 → 금고로 (자동으로 사지 않는다)
        self.assertAlmostEqual(changes["cash"], 30_000)
        self.assertEqual((b.vault, b.slot("a")["krw"]), (60_000, 20_000))
        b.slot("a").update(coin=10.0, cost=1_000.0, avg_price=100.0)    # 봇이 산 10개 (합계 110개)
        b.sync(acc(80_000, 70.0), {"KRW-BTC": 100})                    # 밖에서 40개 팔림 → 바이앤홀드 계좌부터
        self.assertEqual((b.slot(hold)["coin"], b.slot("a")["coin"]), (60.0, 10.0))
        b.sync(acc(10_000, 70.0), {"KRW-BTC": 100})                    # 금고보다 많이 출금 → 계좌 원화에서
        self.assertEqual((b.vault, b.slot("a")["krw"]), (0.0, 10_000))

    def test_old_weight_book_is_migrated(self):
        ledger = {"krw": 0.0, "coin": 0.0, "avg_price": 0.0, "cost": 0.0, "contrib": 0.0, "hold": 0.0, "hold_cash": 0.0}
        old = {"budget": "all", "reserve": 1_000.0, "contributions": 50_000.0, "needs_sync": False, "needs_alloc": False,
               "slots": {"a": {**ledger, "market": "KRW-BTC", "krw": 40_000.0, "coin": 0.1, "cost": 9.0},
                         "x": {**ledger, "market": "KRW-ETH", "coin": 2.0}}}
        defs = {"a": {"id": "a", "market": "KRW-BTC", "strategy": "bollinger", "buy": ["bollinger", "macd"], "buy_op": "or",
                      "sell": ["momentum", "stochastic"], "sell_op": "and", "tf": "240m", "weight": 100.0,
                      "stop_loss": 10, "name": "비트코인"}}
        new = migrate_book(old, defs)
        self.assertEqual((new["vault"], new["synced"]), (1_000.0, True))  # 대기 원화 → 금고
        self.assertFalse({"budget", "reserve", "needs_alloc", "needs_sync"} & set(new))
        a = new["slots"]["a"]
        self.assertEqual((a["name"], a["tf"], a["buy"], a["stop_loss"], a["krw"], a["coin"]),
                         ("비트코인", "240m", ["bollinger", "macd"], 10, 40_000.0, 0.1))  # 원화·코인은 그대로 그 계좌 것
        self.assertEqual(new["slots"]["x"]["strategy"], "buy_and_hold")  # 설정에 없던 줄(코인만 남은 것)은 바이앤홀드


class LiveExecutorTest(TempDbTest):
    def test_buy_keeps_pending_mark_until_cleared(self):
        client = FakeClient(krw=1_000_000)
        ex = LiveExecutor(self.db, client, 0.0005, full=False)
        volume, funds, fee = ex.buy("KRW-BTC", 100_000, 100, {"slot": "a"})
        order = client.orders[0]
        self.assertEqual((order["side"], order["ord_type"], order["price"]), ("bid", "price", "99950"))
        self.assertTrue(order["identifier"].startswith("mypie-"))
        self.assertIsNotNone(ex.pending())                              # 장부에 반영할 때까지 남겨 둔다
        ex.clear_pending()
        self.assertIsNone(ex.pending())

    def test_not_enough_krw_is_rejected_before_ordering(self):
        client = FakeClient(krw=3_000)
        ex = LiveExecutor(self.db, client, 0.0005, full=False)
        with self.assertRaises(OrderRejected):
            ex.buy("KRW-BTC", 100_000, 100, {})
        self.assertEqual(client.attempts, 0)
        self.assertIsNone(ex.pending())

    def test_pending_order_is_not_looked_up_with_a_different_key(self):
        original = FakeClient()
        original.fail_wait = True
        executor = LiveExecutor(self.db, original, 0.0005)
        with self.assertRaises(OrderUnknown):
            executor.buy("KRW-BTC", 100_000, 100, {"slot": "a"})
        pending = executor.pending()
        self.assertNotIn(original.access_key, json.dumps(pending))

        other = FakeClient(access_key="different-access")
        restarted = LiveExecutor(self.db, other, 0.0005)
        with mock.patch.object(other, "get_order", wraps=other.get_order) as lookup:
            with self.assertRaisesRegex(OrderUnknown, "현재 키가 달라"):
                restarted.recover()
            lookup.assert_not_called()
        self.assertEqual(restarted.pending(), pending)

        original.fail_wait = False
        restarted.client = original
        self.assertGreater(restarted.recover()["fill"][0], 0)

    def test_unbound_pending_order_survives_not_found(self):
        executor = LiveExecutor(self.db, FakeClient(), 0.0005)
        pending = {"identifier": "legacy", "side": "bid", "market": "KRW-BTC"}
        self.db.set_state(executor.PENDING_KEY, pending)
        with self.assertRaisesRegex(OrderUnknown, "이전 버전"):
            executor.recover()
        self.assertEqual(executor.pending(), pending)

    def test_keeps_margin(self):
        client = FakeClient(krw=100_000)
        LiveExecutor(self.db, client, 0.0005).buy("KRW-BTC", 100_000, 100, {})
        self.assertEqual(client.orders[0]["price"], str(math.floor(100_000 * 0.995 / 1.0005)))


class TokenTest(unittest.TestCase):
    def test_jwt_signature_and_query_hash(self):
        token = make_token("my-access", "my-secret", {"market": "KRW-BTC", "side": "bid"})
        header, body, sig = token.split(".")
        pad = lambda s: s + "=" * (-len(s) % 4)
        payload = json.loads(base64.urlsafe_b64decode(pad(body)))
        self.assertEqual(payload["access_key"], "my-access")
        self.assertEqual(payload["query_hash"], hashlib.sha512(b"market=KRW-BTC&side=bid").hexdigest())
        self.assertEqual(payload["query_hash_alg"], "SHA512")
        expected = hmac.new(b"my-secret", f"{header}.{body}".encode(), hashlib.sha256).digest()
        self.assertEqual(base64.urlsafe_b64decode(pad(sig)), expected)


class BotFlowTest(TempDbTest):
    """가짜 시세·가짜 거래소로 봇이 하루하루 어떻게 움직이는지 확인한다."""

    D1, D2 = "2026-10-21", "2026-10-22"
    BTC_PREV = candle("2026-10-20", 90, 120, 80, 100)                   # 다음 날 목표가 = 100 + 40 × 0.5 = 120

    def setUp(self):
        super().setUp()
        self.cfg = {section: dict(values) for section, values in DEFAULTS.items()}
        self.cfg["backtest"]["days"] = 5
        self.client = FakeClient()
        self.market = FakeMarket()

    def factory(self, mode):
        if mode == "live":
            return LiveExecutor(self.db, self.client, 0.0005)
        return PaperExecutor(0.0005)

    def accounts(self, *rows, mode="paper", vault=0.0):
        """금고와 코인 계좌를 바로 만든다. 줄: (id, 종목, 전략, 원화[, {판단 주기·손절선 같은 것}])."""
        slots = {}
        for sid, market, strategy, krw, *extra in rows:
            slots[sid] = {"market": market, "name": market.split("-")[1], "strategy": strategy, "tf": "1d",
                          "krw": float(krw), "coin": 0.0, "avg_price": 0.0, "cost": 0.0,
                          "contrib": float(krw), "hold": 0.0, "hold_cash": float(krw), **(extra[0] if extra else {})}
        total = vault + sum(s["krw"] for s in slots.values())
        self.db.set_state("settings", {"mode": mode})
        self.db.set_state(f"book:{mode}", {"vault": float(vault), "slots": slots, "contributions": total,
                                           "synced": mode == "live"})
        if mode == "live":
            self.client.krw = total                                     # 업비트 실제 원화와 장부가 맞게

    def request(self, n, **r):
        self.db.set_state(f"request:{n:04d}", {"id": str(n), **r})

    def results(self):
        return [(r["ok"], r["message"]) for r in self.db.get_state("request_results") or []]

    def make_bot(self):
        return Bot(self.cfg, self.db, self.factory)

    def go(self, bot, day, steps=1, errors_ok=False, ip="1.1.1.1", hour=None):
        """day 거래일(분봉 계좌가 있으면 hour 봉 키도)에 봇을 steps번 돌린다."""
        with mock.patch("mypie.bot.trading_day", return_value=day), \
             mock.patch("mypie.bot.bar_key", side_effect=lambda tf, now=None: hour), \
             mock.patch("mypie.upbit.get_prices", side_effect=self.market.prices), \
             mock.patch("mypie.upbit.get_candles", side_effect=self.market.candles), \
             mock.patch("mypie.upbit.get_krw_markets", return_value=[]), \
             mock.patch("mypie.upbit.get_tickers", return_value=[]), \
             mock.patch("mypie.network.public_ip", return_value=ip):
            for _ in range(steps):
                try:
                    bot.step()
                except UpbitError:
                    if not errors_ok:
                        raise

    def btc(self, day, price, today_open=100, prev=None):
        self.market.set("KRW-BTC", day, today_open, prev or self.BTC_PREV, price)

    def eth(self, day, price, today_open=100):
        self.market.set("KRW-ETH", day, today_open, candle("2026-10-20", today_open, today_open, today_open, today_open), price)

    def trades(self):
        return [(t["side"], t["market"]) for t in reversed(self.db.recent_trades())]

    # ---- 모의투자 ----

    def test_old_portfolio_moves_to_vault_on_start(self):
        ledger = {"krw": 0.0, "coin": 0.0, "avg_price": 0.0, "cost": 0.0, "contrib": 0.0, "hold": 0.0, "hold_cash": 0.0}
        self.db.set_state("settings", {"mode": "paper", "budget": 100_000, "slots": [
            {"id": "a", "market": "KRW-BTC", "strategy": "rsi", "tf": "240m", "weight": 100.0},
            {"id": "b", "market": "KRW-ETH", "strategy": "macd", "weight": 0.0}]})
        self.db.set_state("book:paper", {"budget": "paper", "reserve": 5_000.0, "contributions": 1_000_000.0,
                                         "needs_alloc": False, "slots": {"a": {**ledger, "market": "KRW-BTC", "krw": 995_000.0},
                                                                         "b": {**ledger, "market": "KRW-ETH"}}})
        bot = self.make_bot()
        self.assertEqual(self.db.get_state("settings"), {"mode": "paper"})
        self.assertEqual(bot.book.vault, 5_000)                          # 대기 원화 → 금고
        self.assertEqual([(s.id, s.market, s.rule["strategy"], s.tf) for s in bot.slots],
                         [("a", "KRW-BTC", "rsi", "240m"), ("b", "KRW-ETH", "macd", "1d")])
        self.assertEqual(bot.book.slot("a")["krw"], 995_000)             # 줄의 원화는 그대로 그 계좌 것
        self.assertIn("book:paper", self.db.get_state("backup:pre_vault"))  # 예전 장부는 백업
        self.assertEqual(self.make_bot().book.vault, 5_000)               # 다시 켜도 한 번만 옮긴다

    def test_breakout_buy_survives_restart_and_sells_next_day(self):
        self.accounts(("a", "KRW-BTC", "volatility_breakout", 100_000))
        bot = self.make_bot()
        self.btc(self.D1, 110)
        self.go(bot, self.D1)                                          # 110 < 120 대기
        self.btc(self.D1, 125)
        self.go(bot, self.D1)                                          # 125 ≥ 120 매수
        self.assertEqual(self.trades(), [("buy", "KRW-BTC")])

        restarted = self.make_bot()                                     # 같은 날 재시작해도 팔면 안 된다
        self.btc(self.D1, 126)
        self.go(restarted, self.D1)
        self.btc(self.D2, 130, today_open=130, prev=candle(self.D1, 100, 130, 100, 126))
        self.go(restarted, self.D2)                                    # 다음 날 09시 매도
        self.assertEqual(self.trades(), [("buy", "KRW-BTC"), ("sell", "KRW-BTC")])
        self.assertGreater(self.db.recent_trades()[0]["profit"], 0)

    def test_two_accounts_trade_separately_and_hold_signal_is_not_sold(self):
        self.accounts(("a", "KRW-BTC", "volatility_breakout", 500_000), ("b", "KRW-ETH", "buy_and_hold", 300_000),
                      vault=200_000)
        bot = self.make_bot()
        self.btc(self.D1, 110)
        self.eth(self.D1, 50, today_open=50)
        self.go(bot, self.D1)                                          # ETH 09시 매수 (30만), BTC 대기
        self.btc(self.D1, 125)
        self.go(bot, self.D1)                                          # BTC 돌파 매수 (50만)
        buys = {t["market"]: t["krw"] for t in self.db.recent_trades()}
        self.assertAlmostEqual(buys["KRW-ETH"], 300_000)
        self.assertAlmostEqual(buys["KRW-BTC"], 500_000)
        self.assertAlmostEqual(bot.book.vault, 200_000)                 # 금고는 그대로
        eth_coin = bot.book.slot("b")["coin"]
        self.btc(self.D2, 130, today_open=130, prev=candle(self.D1, 100, 130, 100, 126))
        self.market.set("KRW-ETH", self.D2, 55, candle(self.D1, 50, 55, 50, 55), 55)
        self.go(bot, self.D2)                                          # 다음 날 09시
        self.assertEqual(self.trades()[-1], ("sell", "KRW-BTC"))        # 변동성 돌파 계좌만 판다
        self.assertEqual(bot.book.slot("b")["coin"], eth_coin)          # '보유 유지' 계좌는 그대로
        self.assertGreater(bot.book.slot("a")["krw"], 0)                # 판 돈은 그 계좌에 남는다

    def test_transfer_is_applied_once_after_interrupted_request(self):
        self.accounts(("a", "KRW-BTC", "buy_and_hold", 0), vault=1000)
        self.request(1, action="transfer", slot="a", amount=100)
        bot = self.make_bot()
        with mock.patch.object(self.db, "delete_state", side_effect=OSError("요청 처리 중단")):
            with self.assertRaises(OSError):
                bot._handle_requests()
        self.assertEqual(bot.book.slot("a")["krw"], 0)
        self.assertEqual(self.db.get_state("book:paper")["vault"], 1000)
        self.assertIsNotNone(self.db.get_state("request:0001"))
        restarted = self.make_bot()
        restarted._handle_requests()
        restarted._handle_requests()
        self.assertEqual(restarted.book.slot("a")["krw"], 100)
        self.assertEqual(restarted.book.vault, 900)
        self.assertIsNone(self.db.get_state("request:0001"))
        self.assertEqual([ok for ok, _ in self.results()], [True])

    def test_cash_and_account_creation_survive_interrupted_request(self):
        bot = self.make_bot()
        bot.prices["KRW-BTC"] = 100
        starting_cash = bot.book.vault
        set_state = self.db.set_state

        def interrupted_result(key, value):
            if key == "request_results":
                raise OSError("요청 결과 저장 중단")
            set_state(key, value)

        requests = ({"action": "paper_cash", "amount": 200},
                    {"action": "paper_cash", "amount": -100},
                    dict(action="add", market="KRW-BTC", tf="1d", strategy="buy_and_hold", amount=50))
        for i, request in enumerate(requests, 1):
            with self.subTest(request=request):
                key = f"request:{i:04d}"
                self.request(i, **request)
                before = self.db.get_state("book:paper")
                with mock.patch.object(self.db, "set_state", side_effect=interrupted_result):
                    with self.assertRaises(OSError):
                        bot._handle_requests()
                self.assertEqual(bot.book.data, before)
                self.assertEqual(self.db.get_state("book:paper"), before)
                self.assertEqual(bot.slots, [])
                self.assertIsNotNone(self.db.get_state(key))
                bot = self.make_bot()
                bot.prices["KRW-BTC"] = 100
                bot._handle_requests()
                bot._handle_requests()
                self.assertIsNone(self.db.get_state(key))
                self.assertEqual([ok for ok, _ in self.results()], [True] * i)

        [slot] = bot.slots
        self.assertEqual(bot.book.slot(slot.id)["krw"], 50)
        self.assertEqual(bot.book.vault, starting_cash + 50)
        self.assertEqual(bot.book.data["contributions"], starting_cash + 100)

    def test_requests_add_transfer_change_and_sell_then_remove(self):
        self.accounts(vault=1_000_000)
        bot = self.make_bot()
        self.btc(self.D1, 100)
        rule = {"strategy": "rsi", "buy": ["rsi", "macd"], "buy_op": "or", "sell": ["ma_cross"], "sell_op": "and"}
        self.request(1, action="add", market="KRW-BTC", strategy="buy_and_hold", tf="1d", stop_loss=0, amount=300_000)
        self.go(bot, self.D1)                                          # 계좌가 생기고 09시 매수
        sid = bot.slots[0].id
        self.assertEqual(self.trades(), [("buy", "KRW-BTC")])
        self.assertEqual((bot.slots[0].name, bot.book.vault), ("BTC", 700_000))
        self.request(2, action="transfer", slot=sid, direction="in", amount=100_000)
        self.go(bot, self.D1)
        self.assertEqual(len(self.trades()), 1)                         # 들고 있으면 늘어난 원화로 더 사지 않는다
        self.assertEqual((bot.book.vault, bot.book.slot(sid)["krw"]), (600_000, 100_000))
        self.request(3, action="strategy", slot=sid, **rule, tf="1d", stop_loss=10)
        self.go(bot, self.D1)
        s = bot.book.slot(sid)
        self.assertEqual((bot.slots[0].rule, s["stop_loss"]), (rule, 10))
        self.assertGreater(s["coin"], 0)                                # 전략을 바꿔도 코인은 그대로
        self.request(4, action="remove", slot=sid)
        self.go(bot, self.D1)
        self.assertFalse(self.results()[-1][0])                         # 코인이 있으면 그냥은 못 지운다
        self.request(5, action="close", slot=sid)
        self.go(bot, self.D1)                                          # 팔고 빼기: 바로 다 팔고 원화를 금고로
        self.assertEqual(self.trades()[-1], ("sell", "KRW-BTC"))
        card = self.db.get_state("status")["slots"][0]
        self.assertEqual((card["sells"], card["wins"]), (1, int(card["realized"] > 0)))  # 계좌별 확정 손익
        self.assertAlmostEqual(card["realized"], self.db.trades("paper")[-1]["profit"])
        s = bot.book.slot(sid)
        self.assertEqual((s["coin"], s["krw"], bot.slots[0].closing), (0, 0, False))  # 계좌는 0원 지켜보기로 남는다
        self.assertAlmostEqual(bot.book.vault, bot.book.cash())         # 판 돈과 원화는 금고로
        self.assertIn("지켜보기", self.db.get_state("status")["slots"][0]["state_text"])
        self.request(7, action="remove", slot=sid)
        self.go(bot, self.D1)
        self.assertEqual(bot.slots, [])                                 # 0원이 된 뒤에 지우기
        self.request(6, action="add", market="KRW-NOPE", strategy="rsi", tf="1d", amount=0)
        self.go(bot, self.D1)
        self.assertFalse(self.results()[-1][0])                         # 업비트에 없는 종목

    def test_close_can_be_cancelled_before_it_runs(self):
        self.accounts(("a", "KRW-BTC", "buy_and_hold", 100_000))
        bot = self.make_bot()
        self.btc(self.D1, 100)
        self.go(bot, self.D1)
        self.request(1, action="close", slot="a")
        self.request(2, action="cancel_close", slot="a")                 # 같은 루프에서 차례로 처리된다
        self.go(bot, self.D1)
        self.assertEqual(self.trades(), [("buy", "KRW-BTC")])
        self.assertFalse(bot.slots[0].closing)

    def test_close_with_only_cash_moves_it_to_the_vault_and_keeps_the_account(self):
        self.accounts(("a", "KRW-BTC", "buy_and_hold", 100_000), ("b", "KRW-ETH", "buy_and_hold", 0), vault=5_000)
        bot = self.make_bot()
        self.btc(self.D1, 100)
        self.request(1, action="remove", slot="a")                       # 원화가 있으면 그냥은 못 지운다
        self.request(2, action="close", slot="a")                        # 코인 없이 원화만: 바로 금고로 뺀다
        self.request(3, action="remove", slot="b")                       # 0원 계좌(지켜보기): 그냥 지우기
        self.go(bot, self.D1)
        self.assertEqual(self.trades(), [])
        self.assertEqual(([s.id for s in bot.slots], bot.book.slot("a")["krw"], bot.book.vault), (["a"], 0, 105_000))
        self.assertEqual([ok for ok, _ in self.results()], [False, True, True])
        self.assertIn("원화 100,000원을 금고로 뺐어요 · 계좌는 0원 지켜보기로 남아요", self.results()[1][1])
        self.assertIn("ETH 계좌를 지웠어요", self.results()[2][1])

    def test_same_coin_in_two_accounts(self):
        self.accounts(("a", "KRW-BTC", "buy_and_hold", 100_000), ("b", "KRW-BTC", "buy_and_hold", 50_000))
        bot = self.make_bot()
        self.btc(self.D1, 100)
        self.go(bot, self.D1)
        rows = self.db.recent_trades()
        self.assertEqual(sorted((r["slot"], round(r["krw"])) for r in rows), [("a", 100_000), ("b", 50_000)])

    def test_account_without_money_only_watches(self):
        self.accounts(("a", "KRW-BTC", "buy_and_hold", 100_000), ("b", "KRW-ETH", "buy_and_hold", 0))
        bot = self.make_bot()
        self.btc(self.D1, 100)
        self.eth(self.D1, 100)
        self.go(bot, self.D1, steps=2)
        self.assertEqual(self.trades(), [("buy", "KRW-BTC")])          # 원화가 없는 계좌는 매수 신호가 나도 안 산다
        state = {x["id"]: x["state_text"] for x in self.db.get_state("status")["slots"]}
        self.assertIn("지켜보기", state["b"])
        self.assertFalse(any("최소 주문" in e["message"] for e in self.db.recent_events(20)))  # 경고도 안 한다

    def test_paper_cash_and_mode_switch(self):
        self.accounts(("a", "KRW-BTC", "rsi", 100_000))
        bot = self.make_bot()
        self.btc(self.D1, 100)
        self.request(1, action="paper_cash", amount=500_000)
        with mock.patch("mypie.bot.load_keys", return_value=None):
            self.request(2, action="mode", mode="live")
            self.go(bot, self.D1)
        self.assertEqual(bot.book.vault, 500_000)
        self.assertFalse(self.results()[-1][0])                         # 키가 없으면 실거래로 못 바꾼다
        with mock.patch("mypie.bot.load_keys", return_value=("a", "b")), \
             mock.patch("mypie.upbit.UpbitClient", return_value=self.client):
            self.request(3, action="mode", mode="live")
            self.go(bot, self.D1)
        self.assertEqual((bot.executor.mode, bot.book.key, bot.slots), ("live", "book:live", []))
        self.assertAlmostEqual(bot.book.vault, self.client.krw)          # 업비트 원화 전부가 실거래 금고로
        self.assertEqual(self.db.get_state("book:paper")["vault"], 500_000)  # 모의 금고·계좌는 따로 그대로
        self.assertEqual(self.db.get_state("key_info")["expire_at"][:10], "2027-10-21")

    def test_buy_and_sell_rule_is_saved_and_reported(self):
        rule = {"strategy": "rsi", "buy": ["rsi", "macd"], "buy_op": "or", "sell": ["ma_cross"], "sell_op": "and"}
        self.accounts(("a", "KRW-BTC", "rsi", 100_000, rule))
        bot = self.make_bot()
        self.btc(self.D1, 100)
        self.go(bot, self.D1)
        self.assertEqual((bot.slots[0].rule, bot.slots[0].strategy.name), (rule, "combo"))
        self.assertEqual(self.db.get_state("status")["slots"][0]["rule"], rule)

    def test_key_expiry_alerts_once_a_day_with_renewal_steps(self):
        self.accounts(("a", "KRW-BTC", "rsi", 100_000))
        bot = self.make_bot()
        sent = []
        bot.notifier = sent.append
        expired = upbit.UpbitError("API 키가 만료되었습니다.", 401, "expired_access_key")
        self.assertTrue(network.is_key_error(expired))
        self.assertFalse(network.is_key_error(upbit.UpbitError("잔고 부족", 400, "insufficient_funds")))
        bot._check_key_error(expired)
        bot._check_key_error(expired)                                  # 같은 날 두 번째는 조용히
        self.assertEqual(len(sent), 1)
        self.assertIn("만료", sent[0])
        self.assertIn("python3 -m mypie.keys", sent[0])                 # 갱신 방법까지
        self.assertIn("Open API 관리", sent[0])
        with mock.patch("mypie.network.public_ip", return_value="1.1.1.1"):
            bot._mark_upbit_ok()                                       # 새 키로 다시 통함
        self.assertIn("다시 연결", sent[-1])
        soon = (datetime.now(KST) + timedelta(days=7, hours=1)).isoformat()
        with mock.patch("mypie.bot.load_keys", return_value=("a", "b")), \
             mock.patch("mypie.upbit.UpbitClient.key_expiry", return_value=soon):
            bot._update_key_info(self.D2)                              # 만료 7일 전
        self.assertIn("앞으로 7일", sent[-1])
        gone = (datetime.now(KST) - timedelta(days=1)).isoformat()
        self.db.delete_state("key_alert")
        with mock.patch("mypie.bot.load_keys", return_value=("a", "b")), \
             mock.patch("mypie.upbit.UpbitClient.key_expiry", return_value=gone):
            bot._update_key_info(self.D2)                              # 이미 지났으면 '만료됐어요'
        self.assertIn("만료됐거나", sent[-1])

    def test_stop_loss_sells_and_waits_for_a_fresh_signal(self):
        self.accounts(("a", "KRW-BTC", "buy_and_hold", 100_000, {"stop_loss": 10}))
        bot = self.make_bot()
        self.btc(self.D1, 100)
        self.go(bot, self.D1)                                          # 09시 매수 (100원)
        self.assertIn("손절선 −10%", self.db.get_state("status")["slots"][0]["state_text"])
        self.btc(self.D1, 89)                                          # 손절선 약 90원 아래로 (산 날이어도 지킨다)
        self.go(bot, self.D1)
        self.assertEqual(self.trades(), [("buy", "KRW-BTC"), ("sell", "KRW-BTC")])
        self.assertIn("손절선", self.db.recent_trades()[0]["reason"])
        self.btc(self.D2, 95)
        self.go(bot, self.D2, steps=2)                                  # 바이앤홀드는 매수 신호가 안 꺼져서 다시 안 산다
        self.assertEqual(len(self.trades()), 2)
        self.assertIn("손절 뒤 쉬는 중", self.db.get_state("status")["slots"][0]["state_text"])

    def test_buy_limits_combine_slots_for_one_market(self):
        self.cfg["order"]["max_symbol_krw"] = 90_000
        self.accounts(*((sid, "KRW-BTC", "buy_and_hold", 60_000) for sid in ("a", "b", "c")))
        self.btc(self.D1, 100)
        bot = self.make_bot()
        self.go(bot, self.D1)
        self.assertEqual([t["krw"] for t in self.db.trades("paper")], [60_000, 30_000])
        self.assertEqual(bot.book.slot("c")["krw"], 60_000)
        self.assertTrue(any("종목별 최대 투자금" in e["message"] for e in self.db.recent_events()))

    def test_daily_loss_limit_stays_blocked_after_later_profit_until_next_day(self):
        from mypie import tradelimits

        self.cfg["order"]["daily_loss_krw"] = 10_000
        self.accounts(("a", "KRW-BTC", "buy_and_hold", 100_000))
        for profit in (-10_000, 20_000):
            self.db.add_trade("paper", "KRW-ETH", {"side": "sell", "price": 100, "volume": 1,
                                                   "krw": 100, "fee": 0, "profit": profit})
        bot = self.make_bot()
        self.assertFalse(bot._buy(bot.slots[0], 100, self.D1, "테스트"))
        self.assertTrue(any("실현 손실 한도" in e["message"] for e in self.db.recent_events()))
        tomorrow = (datetime.now(KST).date() + timedelta(days=1)).isoformat()
        with mock.patch.object(tradelimits, "_today", return_value=tomorrow):
            self.assertTrue(bot._buy(bot.slots[0], 100, self.D2, "테스트"))

    def test_pause_during_balance_check_leaves_open_buy_available_in_same_bar(self):
        from mypie import buycontrol

        self.accounts(("a", "KRW-BTC", "buy_and_hold", 100_000), mode="live")
        self.btc(self.D1, 100)
        bot = self.make_bot()
        get_balance = self.client.balance

        def pause_during_balance(currency):
            balance = get_balance(currency)
            buycontrol.set_paused(self.db, True)
            return balance

        with mock.patch.object(self.client, "balance", side_effect=pause_during_balance):
            self.go(bot, self.D1)
        self.assertEqual(self.client.attempts, 0)
        self.assertIsNone(bot.executor.pending())
        self.assertIsNone(bot._sstate(bot.slots[0]).get("open_done_day"))

        buycontrol.set_paused(self.db, False)
        self.go(bot, self.D1, steps=2)
        self.assertEqual(self.client.attempts, 1)
        self.assertEqual(self.trades(), [("buy", "KRW-BTC")])
        self.assertEqual(bot._sstate(bot.slots[0])["open_done_day"], self.D1)

    def test_buy_pause_persists_and_allows_recovery_and_stop_loss(self):
        self.accounts(("a", "KRW-BTC", "buy_and_hold", 100_000, {"stop_loss": 10}), mode="live")
        self.btc(self.D1, 100)
        self.db.set_state(pin.STATE_KEY, pin.make("2468"))
        self.assertEqual(web.request_coin(self.path, {"action": "pause_buy", "pin": "2468"})[0], 200)
        bot = self.make_bot()
        self.go(bot, self.D1)
        self.assertEqual(self.client.attempts, 0)
        self.assertTrue(web.build_payload(self.path)["buy_paused"])

        self.assertEqual(web.request_coin(self.path, {"action": "resume_buy", "pin": "2468"})[0], 200)
        self.client.fail_wait = True
        self.go(bot, self.D1, errors_ok=True)
        self.assertIsNotNone(bot.executor.pending())
        self.assertEqual(web.request_coin(self.path, {"action": "pause_buy", "pin": "2468"})[0], 200)
        self.client.fail_wait = False
        restarted = self.make_bot()
        self.go(restarted, self.D1)
        self.assertEqual(self.trades(), [("buy", "KRW-BTC")])
        self.btc(self.D1, 89)
        self.go(restarted, self.D1)
        self.assertEqual(self.trades(), [("buy", "KRW-BTC"), ("sell", "KRW-BTC")])
        self.assertIsNone(restarted.executor.pending())

    def test_recovered_stop_loss_keeps_buy_signal_blocked(self):
        self.accounts(("a", "KRW-BTC", "buy_and_hold", 100_000, {"stop_loss": 10}), mode="live")
        bot = self.make_bot()
        self.btc(self.D1, 100)
        self.go(bot, self.D1)
        self.assertEqual(self.trades(), [("buy", "KRW-BTC")])

        self.btc(self.D1, 89)
        self.client.fail_wait = True
        self.go(bot, self.D1, errors_ok=True)
        self.assertEqual(len(self.trades()), 1)
        self.assertEqual(bot.executor.pending()["stop_state"], {"last_stop_day": self.D1, "cut": True})

        self.client.fail_wait = False
        restarted = self.make_bot()
        self.btc(self.D2, 95)
        self.go(restarted, self.D2, steps=2)
        self.assertEqual(self.trades(), [("buy", "KRW-BTC"), ("sell", "KRW-BTC")])
        self.assertEqual(self.client.attempts, 2)
        self.assertIsNone(restarted.executor.pending())
        state = restarted._sstate(restarted.slots[0])
        self.assertTrue(state["cut"])
        self.assertEqual(state["last_stop_day"], self.D1)

    def test_sold_account_is_not_bought_back_at_the_same_open(self):
        self.accounts(("a", "KRW-BTC", "buy_and_hold", 100_000))
        bot = self.make_bot()
        self.btc(self.D1, 100)
        self.go(bot, self.D1)                                          # 09시 매수
        both = lambda strategy, history, today_open: DayPlan(buy_at_open=True, sell_at_open=True, note="둘 다")
        self.btc(self.D2, 100)
        with mock.patch.object(STRATEGIES["buy_and_hold"], "plan", both):  # 조합에서 사자·팔자가 같이 켜진 봉
            self.go(bot, self.D2, steps=2)
        self.assertEqual(self.trades(), [("buy", "KRW-BTC"), ("sell", "KRW-BTC")])  # 팔기만 하고 바로 다시 사지 않는다

    def test_status_shows_buy_and_hold_comparison(self):
        self.accounts(("a", "KRW-BTC", "rsi", 100_000))
        bot = self.make_bot()
        self.btc(self.D1, 100)
        self.go(bot, self.D1)                                          # 100원일 때 계좌에 돈이 들어옴
        self.btc(self.D1, 110)
        self.go(bot, self.D1)
        x = self.db.get_state("status")["slots"][0]
        self.assertAlmostEqual(x["hold_return_pct"], 10.0)            # 그냥 들고 있었다면 +10%
        self.assertAlmostEqual(x["hold_pnl"], 10_000)
        self.assertAlmostEqual(x["return_pct"], 0.0)                  # RSI는 아직 안 샀다
        self.assertEqual(self.db.get_state("status")["account"]["vault"], 0.0)

    def test_hourly_account_plans_every_hour_and_daily_account_is_untouched(self):
        self.accounts(("a", "KRW-BTC", "volatility_breakout", 100_000),
                      ("h", "KRW-ETH", "volatility_breakout", 100_000, {"tf": "60m"}))
        bot = self.make_bot()
        self.btc(self.D1, 110)                                           # 일봉 계좌: 목표가 120 대기
        h1, h2 = "2026-10-21T03:00", "2026-10-21T04:00"
        eth_prev = candle("2026-10-21T02:00", 90, 120, 80, 100)           # 1시간봉 목표가 120
        self.market.set("KRW-ETH", h1, 100, eth_prev, 125, tf="60m")
        self.go(bot, self.D1, hour=h1)                                    # 1시간봉 계좌만 돌파 매수
        self.assertEqual(self.trades(), [("buy", "KRW-ETH")])
        self.assertIn("다음 봉 시작", self.db.get_state("status")["slots"][1]["state_text"])
        self.market.set("KRW-ETH", h2, 130, candle(h1, 100, 130, 100, 126), 130, tf="60m")
        self.go(bot, self.D1, hour=h2)                                    # 다음 봉 시작 → 매도 (일봉은 그대로)
        self.assertEqual(self.trades(), [("buy", "KRW-ETH"), ("sell", "KRW-ETH")])
        self.assertEqual(bot.slots[0].plan_day, self.D1)
        self.assertEqual(bot.slots[1].plan_day, h2)

    # ---- 실거래 ----

    def test_invest_ratio_caps_paper_and_live_buy_budget(self):
        self.cfg["order"]["invest_ratio"] = 0.5
        self.btc(self.D1, 125)
        for mode in ("paper", "live"):
            with self.subTest(mode=mode):
                self.accounts(("a", "KRW-BTC", "buy_and_hold", 100_000), mode=mode, vault=100_000)
                bot = self.make_bot()
                self.go(bot, self.D1)
                [trade] = self.db.trades(mode)
                self.assertGreater(trade["krw"], 49_999)
                self.assertLessEqual(trade["krw"], 50_000)
                self.assertAlmostEqual(bot.book.slot("a")["krw"], 100_000 - trade["krw"])
                self.assertEqual(bot.book.vault, 100_000)
                if mode == "live":
                    self.assertEqual(self.client.orders[-1]["price"], str(int(50_000 / 1.0005)))
                self.db.delete_state("slot_state")

    def test_invest_ratio_skips_order_below_minimum(self):
        self.cfg["order"]["invest_ratio"] = 0.5
        self.accounts(("a", "KRW-BTC", "buy_and_hold", 10_000), mode="live", vault=100_000)
        self.btc(self.D1, 125)
        bot = self.make_bot()
        self.go(bot, self.D1)
        self.assertEqual(self.client.attempts, 0)
        self.assertEqual(bot.book.slot("a")["krw"], 10_000)

    def test_rejected_order_is_retried_without_pausing(self):
        self.accounts(("a", "KRW-BTC", "volatility_breakout", 50_000), mode="live", vault=950_000)
        self.client.reject = "bid"
        bot = self.make_bot()
        self.btc(self.D1, 125)
        self.go(bot, self.D1, steps=2, errors_ok=True)
        self.assertEqual(self.client.attempts, 2)                       # 멈추지 않고 다시 시도
        self.client.reject = None
        self.go(bot, self.D1)
        self.assertEqual(self.client.orders[-1]["price"], str(int(50_000 / 1.0005)))  # 그 계좌 원화만큼만
        self.assertEqual(self.db.recent_trades()[0]["mode"], "live")

    def test_power_loss_after_order_is_reconciled_and_trading_continues(self):
        self.accounts(("a", "KRW-BTC", "volatility_breakout", 100_000), mode="live")
        self.client.fail_wait = True                                    # 주문은 들어갔는데 결과를 받기 전에 끊김
        bot = self.make_bot()
        self.btc(self.D1, 125)
        self.go(bot, self.D1, errors_ok=True)
        self.assertEqual(bot.book.slot("a")["coin"], 0)                 # 장부는 아직 모름
        self.client.fail_wait = False
        clear_pending = bot.executor.clear_pending

        def interrupted_commit():
            clear_pending()
            raise OSError("체결 저장 중단")

        with mock.patch.object(bot.executor, "clear_pending", side_effect=interrupted_commit):
            with self.assertRaises(OSError):
                bot._recover()
        self.assertEqual(bot.book.slot("a")["coin"], 0)
        self.assertIsNotNone(bot.executor.pending())
        self.assertEqual(self.db.recent_trades(), [])
        rebooted = self.make_bot()                                      # 전원 복구
        self.go(rebooted, self.D1)
        self.assertEqual(self.client.attempts, 1)                       # 같은 주문을 또 내지 않는다
        self.assertGreater(rebooted.book.slot("a")["coin"], 0)
        self.assertIn("재시작 후 확인", self.db.recent_trades()[0]["reason"])
        self.assertIsNone(rebooted.executor.pending())
        rebooted._recover()
        self.assertEqual(rebooted.book.slot("a")["coin"], self.client.coins["BTC"])
        self.assertEqual(len(self.db.recent_trades()), 1)
        self.assertEqual(len(rebooted.slots), 1)                        # 장부가 맞으니 바이앤홀드 계좌가 안 생긴다

    def test_power_loss_before_order_reached_upbit(self):
        self.accounts(("a", "KRW-BTC", "volatility_breakout", 100_000), mode="live")
        bot = self.make_bot()
        self.db.set_state(LiveExecutor.PENDING_KEY, {"identifier": "mypie-lost", "side": "bid", "market": "KRW-BTC",
                                                     "slot": "a", "day": self.D1, "at": "2026-10-21 10:00:00",
                                                     "key_fingerprint": bot.executor._key_fingerprint()})
        self.btc(self.D1, 125)
        self.go(bot, self.D1)                                          # 확인 → 안 들어갔음 → 바로 정상 매수
        self.assertEqual(self.client.attempts, 1)
        self.assertGreater(bot.book.slot("a")["coin"], 0)

    def test_coins_already_in_the_account_go_to_buy_and_hold_not_the_strategy(self):
        self.accounts(("a", "KRW-BTC", "volatility_breakout", 0), mode="live")
        self.client.krw, self.client.coins = 0.0, {"BTC": 100.0}        # 계좌에 원래 BTC만 있음
        bot = self.make_bot()
        self.btc(self.D1, 110)
        self.go(bot, self.D1)
        self.assertEqual(self.trades(), [])                             # 변동성 돌파 계좌 것이 아니라서 팔지 않는다
        hold = next(s for s in bot.slots if s.id != "a")
        self.assertEqual((hold.name, hold.rule["strategy"], bot.book.slot(hold.id)["coin"]),
                         ("BTC · 원래 있던 코인", "buy_and_hold", 100.0))

    def test_deposit_goes_to_vault_and_is_not_bought(self):
        self.accounts(("a", "KRW-BTC", "volatility_breakout", 100_000), mode="live", vault=100_000)
        bot = self.make_bot()
        self.btc(self.D1, 125)
        self.go(bot, self.D1)
        self.assertEqual(self.client.orders[0]["price"], str(math.floor(100_000 / 1.0005)))  # 그 계좌 원화만큼
        self.client.krw += 50_000                                       # 보유 중에 입금
        self.go(bot, self.D1)
        self.assertEqual(len(self.client.orders), 1)                    # 알아서 사지 않는다 (계좌로 옮겨야 산다)
        self.assertAlmostEqual(bot.book.vault, 150_000, delta=1)
        self.assertAlmostEqual(bot.book.data["contributions"], 250_000, delta=1)

    def test_whole_account_money_keeps_a_small_margin(self):
        self.accounts(("a", "KRW-BTC", "volatility_breakout", 100_000), mode="live")
        bot = self.make_bot()
        self.btc(self.D1, 125)
        self.go(bot, self.D1)                                          # 계좌 원화가 업비트 원화 전부면 0.5% 남기고 산다
        self.assertEqual(self.client.orders[0]["price"], str(math.floor(100_000 * 0.995 / 1.0005)))

    def test_telegram_buttons(self):
        bot = self.make_bot()
        calls, edits = [], []
        query = lambda data, chat="1": {"id": "q", "data": data, "message": {"message_id": 7, "chat": {"id": chat}, "text": "12 (192.168.0.5)"}}
        with mock.patch.object(telegram, "call", lambda token, method, params=None, **kw: calls.append((method, params))), \
                mock.patch.object(telegram, "edit", lambda mid, text, creds, buttons=None: edits.append((mid, text, buttons))):
            ask = auth.open_ask(self.db, "192.168.0.5")
            bot._on_button(query(f"login:yes:{ask}", chat="999"), ("t", "1"), self.db)   # 남의 채팅에서 누른 건 무시
            self.assertEqual(auth.take_ask(self.db, ask, "192.168.0.5"), "wait")
            bot._on_button(query(f"login:yes:{ask}"), ("t", "1"), self.db)
            self.assertEqual(auth.take_ask(self.db, ask, "192.168.0.5"), "yes")
            self.assertEqual(edits[-1][:2], (7, "12 (192.168.0.5)\n✅ 들여보냈어요"))   # 버튼은 지운다
            self.assertIsNone(edits[-1][2])
            bot._on_button(query("view:signal"), ("t", "1"), self.db)
            self.assertIn("전략 신호", edits[-1][1])
            self.assertEqual(edits[-1][2][1], ("🔄 새로고침", "view:signal"))
        self.assertTrue(all(m == "answerCallbackQuery" for m, _ in calls))   # 누를 때마다 버튼의 '도는 중'을 끝낸다

    def test_warns_when_public_ip_changes(self):
        self.accounts(("a", "KRW-BTC", "rsi", 100_000), mode="live")
        bot = self.make_bot()
        self.btc(self.D1, 110)
        self.go(bot, self.D1, ip="1.1.1.1")                            # 업비트가 이 IP를 받아 줌
        self.assertEqual(self.db.get_state("network")["upbit_ok_ip"], "1.1.1.1")
        bot.last_ip_check = 0
        with mock.patch("mypie.bot.load_keys", return_value=("a", "b")):
            self.go(bot, self.D1, ip="2.2.2.2")
        self.assertTrue(any("IP가 바뀐" in e["message"] for e in self.db.recent_events(10)))
        # 실거래는 루프마다 업비트 잔고를 확인해서, 업비트가 새 IP도 받아 주면 경고 표시는 바로 사라진다
        self.assertEqual(self.db.get_state("network")["upbit_ok_ip"], "2.2.2.2")
        self.assertFalse(self.db.get_state("status")["network"]["ip_changed"])

    def test_live_without_keys_falls_back_to_paper(self):
        self.accounts(("a", "KRW-BTC", "rsi", 100_000), mode="live")
        with mock.patch("mypie.bot.load_keys", return_value=None):
            bot = Bot(self.cfg, self.db)
        self.assertEqual(bot.executor.mode, "paper")


class WebTest(TempDbTest):
    def setUp(self):
        super().setUp()
        self.db.set_state(pin.STATE_KEY, pin.make("2468"))
        web._pin_failures.clear()
        self.request = {"action": "add", "market": "KRW-BTC", "strategy": "rsi", "tf": "240m", "amount": 100_000}

    def tearDown(self):
        web._pin_failures.clear()
        super().tearDown()

    def test_pin_verify(self):
        stored = pin.make("1357")
        self.assertTrue(pin.verify("1357", stored))
        self.assertFalse(pin.verify("1358", stored))

    def test_control_needs_right_pin(self):
        self.assertEqual(web.request_coin(self.path, {**self.request, "pin": "0000"})[0], 403)
        self.assertEqual(web.request_coin(self.path, {**self.request, "pin": "2468"})[0], 200)
        queued = self.db.states("request:")[0][1]
        self.assertEqual((queued["action"], queued["market"], queued["tf"], queued["amount"]), ("add", "KRW-BTC", "240m", 100_000))

    def test_login_code_length_can_be_changed(self):
        self.assertEqual(web.code_digits(self.path), web.Handler.code_digits)   # 처음에는 config 값 (기본 2자리)
        act = lambda v: web.telegram_action(self.path, {"action": "digits", "value": v, "pin": "2468"})
        self.assertEqual((act(9)[0], act("x")[0], act(1)[0]), (400, 400, 400))
        self.assertEqual(web.telegram_action(self.path, {"action": "digits", "value": 6, "pin": "1111"})[0], 403)
        self.assertEqual(act(6)[0], 200)
        self.assertEqual(web.code_digits(self.path), 6)
        self.assertEqual((web.telegram_status(self.db)["digits"], web.telegram_settings(self.db)["login"]), (6, True))

    def test_default_pin_and_changing_it(self):
        self.db.delete_state(pin.STATE_KEY)                                     # 아직 안 만들었으면 기본 PIN 0000
        self.assertEqual(web.request_coin(self.path, {**self.request, "pin": "0000"})[0], 200)
        self.assertTrue(web.build_payload(self.path)["pin_default"])
        change = lambda **d: web.change_pin(self.path, d)
        self.assertEqual(change(current="0000", new="12", again="12")[0], 400)        # 너무 짧다
        self.assertEqual(change(current="0000", new="5678", again="5679")[0], 400)    # 두 번이 다르다
        self.assertEqual(change(current="1111", new="5678", again="5678")[0], 403)    # 지금 PIN이 틀렸다
        code, body = change(current="0000", new="5678", again="5678")
        self.assertEqual((code, body["pin_default"]), (200, False))
        self.assertEqual(web.request_coin(self.path, {**self.request, "pin": "0000"})[0], 403)
        self.assertEqual(web.request_coin(self.path, {**self.request, "pin": "5678"})[0], 200)
        self.assertFalse(web.build_payload(self.path)["pin_default"])
        self.assertTrue(pin.is_default(pin.make("0000")))                      # 0000으로 다시 정해도 '기본'으로 알려 준다

    def test_exchange_keys_are_checked_then_saved_only_from_home(self):
        """⚙️ 설정의 키 넣기: 집 와이파이 + PIN, 연결해 보고 되면 저장. 키는 응답에 다시 넣지 않는다."""
        saved = []

        class FakeUpbit:
            def __init__(self, access, secret):
                self.ok = secret != "wrongsecret"

            def accounts(self):
                if not self.ok:
                    raise UpbitError("invalid_access_key")
                return [{"currency": "KRW", "balance": "120000", "locked": "0"}, {"currency": "BTC", "balance": "0.1", "locked": "0"}]

            def key_expiry(self):
                return "2027-10-29T00:00:00+09:00"

        good = {"broker": "upbit", "access": "A" * 40, "secret": "S" * 40, "pin": "2468"}
        with mock.patch.object(web.upbit, "UpbitClient", FakeUpbit), \
                mock.patch.object(web, "save_keys", lambda a, s: saved.append((a, s))):
            self.assertEqual(web.save_broker_keys(self.path, good, "211.235.10.20")[0], 403)        # 집 밖 (휴대폰 통신사 IP)
            self.assertEqual(web.save_broker_keys(self.path, {**good, "pin": "1111"}, "192.168.0.5")[0], 403)
            self.assertEqual(web.save_broker_keys(self.path, {**good, "secret": "S" * 20 + "\nX=1"}, "192.168.0.5")[0], 400)
            self.assertEqual(web.save_broker_keys(self.path, {**good, "secret": "wrongsecret"}, "192.168.0.5")[0], 400)
            self.assertEqual(saved, [])                                                             # 안 되는 키는 저장하지 않는다
            code, body = web.save_broker_keys(self.path, good, "192.168.0.5")
        self.assertEqual(code, 200)
        self.assertEqual(saved, [("A" * 40, "S" * 40)])
        self.assertIn("120,000원", body["message"])
        self.assertIn("2027-10-29", body["message"])
        self.assertNotIn("S" * 40, json.dumps(body))

    def test_toss_keys_ask_which_account_when_there_are_many(self):
        written = []

        class FakeToss:
            def __init__(self, client_id, secret):
                self.account = None

            def accounts(self):
                return [{"accountSeq": 1, "accountNo": "11112222", "accountType": "BROKERAGE"},
                        {"accountSeq": 2, "accountNo": "33334444", "accountType": "BROKERAGE"}]

            def cash(self):
                return 500_000.0 if self.account == "2" else 0.0

        data = {"broker": "toss", "client_id": "C" * 30, "secret": "T" * 30, "pin": "2468"}
        with mock.patch.object(web.toss, "TossClient", FakeToss), mock.patch.object(web, "write_env", written.append):
            code, body = web.save_broker_keys(self.path, data, "127.0.0.1")
            self.assertEqual((code, body["ok"], [c["label"] for c in body["choose"]]), (200, False, ["계좌 ****2222", "계좌 ****4444"]))
            self.assertEqual(written, [])
            code, body = web.save_broker_keys(self.path, {**data, "account": "2"}, "127.0.0.1")
        self.assertEqual((code, body["ok"]), (200, True))
        self.assertIn("500,000원", body["message"])
        self.assertEqual(written, [{toss.CLIENT_ID: "C" * 30, toss.CLIENT_SECRET: "T" * 30, toss.ACCOUNT: "2"}])

    def test_locks_after_too_many_failures(self):
        for _ in range(web.MAX_PIN_FAILURES):
            web.request_coin(self.path, {**self.request, "pin": "0000"})
        self.assertEqual(web.request_coin(self.path, {**self.request, "pin": "2468"})[0], 429)

    def test_live_needs_keys_and_confirmation(self):
        live = {"action": "mode", "mode": "live", "pin": "2468"}
        with mock.patch("mypie.web.load_keys", return_value=None):
            self.assertEqual(web.request_coin(self.path, {**live, "confirm_live": True})[0], 400)
        with mock.patch("mypie.web.load_keys", return_value=("a", "b")):
            self.assertEqual(web.request_coin(self.path, live)[0], 400)           # '실제 돈' 체크 없이
            self.assertEqual(web.request_coin(self.path, {**live, "confirm_live": True})[0], 200)

    def test_rejects_bad_requests(self):
        ok = {**self.request, "pin": "2468"}
        self.assertEqual(web.request_coin(self.path, {**ok, "action": "nope"})[0], 400)
        self.assertEqual(web.request_coin(self.path, {**ok, "market": "BTC"})[0], 400)
        self.assertEqual(web.request_coin(self.path, {**ok, "tf": "7m"})[0], 400)
        self.assertEqual(web.request_coin(self.path, {**ok, "stop_loss": 0.2})[0], 400)
        self.assertEqual(web.request_coin(self.path, {**ok, "sell": ["nope"]})[0], 400)
        self.assertEqual(web.request_coin(self.path, {"action": "transfer", "slot": "a", "amount": 0, "pin": "2468"})[0], 400)
        self.assertEqual(self.db.states("request:"), [])

    def test_ranking_request(self):
        self.assertEqual(web.request_ranking(self.path, "KRW-SOL")[0], 200)
        web.request_ranking(self.path, "KRW-XRP")
        web.request_ranking(self.path, "KRW-SOL")                       # 이미 줄 서 있으면 다시 넣지 않는다
        self.assertEqual(self.db.get_state("ranking_request")["markets"], ["KRW-SOL|1d", "KRW-XRP|1d"])
        self.assertEqual(web.request_ranking(self.path, "KRW-SOL", "60m")[0], 200)
        self.assertIn("KRW-SOL|60m", self.db.get_state("ranking_request")["markets"])
        self.assertEqual(web.request_ranking(self.path, "KRW-SOL", "7m")[0], 400)
        self.assertEqual(web.request_ranking(self.path, "SOL")[0], 400)

    def test_stats(self):
        self.db.set_state("status", {"mode": "paper"})
        for market, side, profit in (("KRW-BTC", "buy", None), ("KRW-BTC", "sell", 1000.0), ("KRW-ETH", "buy", None),
                                     ("KRW-ETH", "sell", -400.0), ("KRW-BTC", "buy", None), ("KRW-BTC", "sell", 300.0)):
            self.db.add_trade("paper", market, {"side": side, "price": 100, "volume": 1, "krw": 10_000 + (profit or 0),
                                                "fee": 5, "profit": profit})
        st = web.build_stats(self.path)
        self.assertEqual((st["round_trips"], st["wins"]), (3, 2))
        self.assertAlmostEqual(st["realized"], 900)
        self.assertEqual(st["streak"], {"kind": "win", "count": 1})
        self.assertEqual(st["by_market"]["KRW-BTC"], {"round_trips": 2, "wins": 2, "realized": 1300.0})

    def test_coin_chart_picks_candles_by_range(self):
        calls = []

        def fake_candles(market, tf, count, to=None):  # 최신순, to가 있으면 그 전 것만
            calls.append((tf, count, to))
            start = datetime(2026, 10, 22) - timedelta(days=0 if to is None else (datetime(2026, 10, 22) - datetime.fromisoformat(to)).days)
            first = 0 if to is None else 1
            return [candle((start - timedelta(days=i)).strftime("%Y-%m-%d"), 1, 2, 0.5, 1.5) for i in range(first, first + count)]

        web._chart_cache.clear()
        with mock.patch("mypie.upbit.get_candles", side_effect=fake_candles), mock.patch("time.sleep"):
            chart = web.build_coin_chart(self.path, "KRW-BTC", "1y")
            self.assertEqual((chart["tf"], len(chart["candles"])), ("1d", 365))           # 1년 = 일봉 365개
            self.assertEqual([c[1] for c in calls], [200, 165])                         # 200개씩 거슬러 받음
            self.assertLess(chart["candles"][0]["day"], chart["candles"][-1]["day"])   # 오래된 것 → 최신
            self.assertEqual(web.build_coin_chart(self.path, "KRW-BTC", "1h")["tf"], "1m")
            self.assertEqual(web.build_coin_chart(self.path, "KRW-BTC", "5y")["tf"], "1w")
            self.assertIn("message", web.build_coin_chart(self.path, "KRW-BTC", "2y"))
        web._chart_cache.clear()

    def test_power_is_estimated_from_cpu_use(self):
        p = web._power("Raspberry Pi 3 Model B Rev 1.2", 0.5)
        self.assertAlmostEqual(p["power_w"], 1.4 + (3.7 - 1.4) * 0.5)
        self.assertEqual(p["power_w_recommended"], 12.5)
        self.assertAlmostEqual(web._power("Raspberry Pi 3 Model B Plus Rev 1.3", 0.0)["power_w"], 1.9)  # 3B+는 따로
        self.assertEqual(web._power("Some PC", 0.5), {})                 # 모르는 기기는 보여주지 않는다
        four = web._power("Raspberry Pi 4 Model B Rev 1.4", 1.0)
        self.assertEqual((four["power_w"], four["power_w_recommended"], four["power_a_recommended"]), (6.4, 15.0, 3.0))
        self.assertEqual(web._power("Raspberry Pi 400 Rev 1.0", 0.0)["power_w"], 2.9)   # 400은 4B와 따로
        self.assertEqual(web._power("Raspberry Pi 500 Rev 1.0", 0.0)["power_w_recommended"], 27.0)
        self.assertFalse(web._power("Raspberry Pi Zero 2 W Rev 1.0", 0.2)["power_measured"])

    def test_pi5_power_is_read_from_the_power_chip(self):
        pmic = ("  VDD_CORE_A current(7)=2.00000000A\n  VDD_CORE_V volt(15)=0.80000000V\n"
                "  EXT5V_V volt(24)=5.10000000V\n  3V3_SYS_A current(4)=0.50000000A\n  3V3_SYS_V volt(12)=3.30000000V\n")
        self.assertAlmostEqual(web.pmic_power(pmic), 2.0 * 0.8 + 0.5 * 3.3)   # 전압만 있는 줄(EXT5V)은 빼고
        self.assertIsNone(web.pmic_power("not supported"))
        p = web._power("Raspberry Pi 5 Model B Rev 1.0", 0.9, measured=3.25)
        self.assertEqual((p["power_w"], p["power_measured"], p["power_a_recommended"]), (3.25, True, 5.0))

    def test_system_and_candles_endpoints_answer(self):
        self.assertIn("disk_total_gb", web.build_system(self.path))
        self.db.set_state("status", {"mode": "paper"})
        self.db.upsert_candles("KRW-ETH", [candle("2026-10-19", 1, 2, 0.5, 1.5), candle("2026-10-20", 1.5, 3, 1, 2)])
        data = web.build_candles(self.path, "KRW-ETH", 90)
        self.assertEqual([c["day"] for c in data["candles"]], ["2026-10-19", "2026-10-20"])

    def test_cpu_usage_per_core(self):
        before = "cpu  10 0 10 80 0 0 0 0 0 0\ncpu0 5 0 5 40 0 0 0 0 0 0\ncpu1 5 0 5 40 0 0 0 0 0 0\nintr 1 2 3"
        after = "cpu  30 0 10 100 0 0 0 0 0 0\ncpu0 25 0 5 40 0 0 0 0 0 0\ncpu1 5 0 5 60 0 0 0 0 0 0\nintr 1 2 3"
        self.assertEqual(web.core_times(before), [(40, 50), (40, 50)])   # 첫 줄 'cpu'(전체 합)는 빼고 코어마다
        self.assertEqual(web.core_usage(web.core_times(before), web.core_times(after)), [100.0, 0.0])
        sampler = web.CpuSampler(str(Path(self.tmp.name) / "no_stat"))   # /proc/stat이 없는 곳 (윈도 등)
        snap = sampler.snapshot()
        self.assertEqual((snap["usage"], snap["seconds"]), ([], 60))
        self.assertTrue(sampler.thread.daemon)

    def test_simulation_endpoint(self):
        start = datetime(2025, 1, 1)
        prices = [100 + 10 * math.sin(i / 5) for i in range(400)]
        self.db.upsert_candles("KRW-ETH", [candle((start + timedelta(days=i)).strftime("%Y-%m-%d"), p, p * 1.02, p * 0.98, p)
                                           for i, p in enumerate(prices)])
        cfg = {section: dict(values) for section, values in DEFAULTS.items()}
        sim = web.build_simulation(self.path, cfg, "KRW-ETH", "1d", 90, "rsi")
        self.assertTrue(sim["ready"])
        self.assertEqual((sim["days"], sim["detail"]["name"], len(sim["detail"]["close"])), (90, "rsi", 90))
        self.assertEqual(len(sim["results"]), len(STRATEGIES))
        self.assertNotIn("detail", sim["results"][0])
        self.assertEqual([p["ok"] for p in sim["periods"]], [True, True, True, False, True, True, True])  # 1년은 봉이 모자람
        self.assertEqual([p["long"] for p in sim["periods"]], [False, False, False, False, True, True, True])  # 3·5·8년은 따로 계산 (봉은 그때 받는다)
        self.assertTrue(sim["stale"])                                   # 마지막 봉이 오래전
        self.assertEqual(web.build_simulation(self.path, cfg, "KRW-ETH", "1d", 365, "")["days"], 180)  # 되는 기간 중 가장 긴 것
        long = web.build_simulation(self.path, cfg, "KRW-ETH", "1d", 1095, "")
        self.assertEqual((long["ready"], long["long"], long["days"]), (False, True, 1095))
        self.assertGreater(long["estimate_sec"], 0)
        self.assertGreater(long["fetch_bars"], 0)                       # 모자란 봉은 계산 작업이 받는다
        self.assertTrue(web.build_simulation(self.path, cfg, "KRW-SOL", "1d", 90, "")["need_data"])
        self.assertFalse(web.build_simulation(self.path, cfg, "SOL", "1d", 90, "")["ready"])

        # 살 때·팔 때 조합: 맨 위에 '조합' 줄, 순위는 그 전략들 사이에 넣었을 때
        query = {"strategy": ["rsi"], "buy": ["rsi,macd"], "buy_op": ["or"], "sell": ["ma_cross"]}
        rule = web._query_rule(query, STRATEGIES)
        self.assertEqual((rule["buy"], rule["buy_op"], rule["sell"]), (["rsi", "macd"], "or", ["ma_cross"]))
        self.assertIsNone(web._query_rule({"strategy": ["rsi"]}, STRATEGIES))
        self.assertIsNone(web._query_rule({**query, "sell": ["nope"]}, STRATEGIES))
        sim = web.build_simulation(self.path, cfg, "KRW-ETH", "1d", 90, "rsi", rule)
        top = sim["results"][0]
        self.assertTrue(top["combo"])
        self.assertEqual((sim["detail"]["name"], len(sim["results"])), ("combo", len(STRATEGIES) + 1))
        self.assertTrue(1 <= top["rank"] <= len(STRATEGIES) + 1)
        self.assertEqual(sum(not r.get("combo") for r in sim["results"]), len(STRATEGIES))
        simple = web.build_simulation(self.path, cfg, "KRW-ETH", "1d", 90, "rsi", normalize_rule({"strategy": "rsi"}))
        self.assertEqual((simple["detail"]["name"], len(simple["results"])), ("rsi", len(STRATEGIES)))

        # 손절선: 모든 전략에 같은 손절선. 비교선 '그냥 들고 있었다면'은 손절 없이
        self.assertEqual((web._query_stop({"stop": ["10"]}), web._query_stop({"stop": ["0.2"]}), web._query_stop({})), (10, 0, 0))
        cut = web.build_simulation(self.path, cfg, "KRW-ETH", "1d", 90, "rsi", None, 10)
        plain_hold = next(r for r in simple["results"] if r["name"] == "buy_and_hold")["total_return"]
        self.assertEqual(cut["stop_loss"], 10)
        self.assertAlmostEqual(cut["hold"]["total_return"], plain_hold)
        self.assertEqual(simple["hold"]["total_return"], plain_hold)


class LongSimulationTest(TempDbTest):
    """긴 기간 시뮬레이션: 따로 도는 계산 작업(진행률·멈춤)과 저장해 둔 결과."""

    def setUp(self):
        super().setUp()
        self.cfg = {section: dict(values) for section, values in DEFAULTS.items()}
        start = datetime(2022, 6, 1)
        prices = [100 + 10 * math.sin(i / 9) + i * 0.02 for i in range(1300)]
        self.db.upsert_candles("KRW-ETH", [candle((start + timedelta(days=i)).strftime("%Y-%m-%d"), p, p * 1.02, p * 0.98, p)
                                           for i, p in enumerate(prices)])
        self.folder = simulation.folder(self.path)
        self.no_network = mock.patch.multiple(simjob, sync_candles=lambda *a, **k: None)
        self.no_network.start()
        self.addCleanup(self.no_network.stop)

    def spec(self, rule=None, stop=0.0):
        day = datetime.now(KST).date().isoformat()
        base, combo = simulation.keys("coin", "KRW-ETH", "1d", 1095, stop, day, rule)
        return {"id": combo or base, "kind": "coin", "db": self.path, "market": "KRW-ETH", "tf": "1d", "days": 1095,
                "bars": 1095, "rule": rule, "stop_loss": stop, "base_key": base, "combo_key": combo, "label": "ETH 3년",
                "workers": 2}  # 리눅스(파이)에서는 CPU 둘에 나눠서, 윈도에서는 한 프로세스에서

    def test_walk_forward_selects_from_past_only_and_compares_costs(self):
        candles = [candle(f"d{i:04d}", 100, 100, 100, 100) for i in range(180)]
        ctx = simulation.context("coin", self.cfg, "1d", 0)
        candidate = {"label": "검증용 전략", "rule": normalize_rule({"strategy": "buy_and_hold"}), "total_return": 0.1}
        seen = []

        def select(training, bars, *_):
            seen.append((training[-1]["day"], bars))
            return {"results": [candidate]}

        with mock.patch.object(combosearch, "search", side_effect=select):
            result = combosearch.validate(candles, 120, ctx)
        self.assertEqual(seen, [("d0089", 30), ("d0119", 60), ("d0149", 90)])
        self.assertEqual([(f["test_from"], f["test_to"]) for f in result["folds"]],
                         [("d0090", "d0119"), ("d0120", "d0149"), ("d0150", "d0179")])
        self.assertTrue(all(f["train_to"] < f["test_from"] for f in result["folds"]))
        self.assertTrue(result["boundary_liquidation"])
        self.assertEqual([f["stress"]["trades"] for f in result["folds"]], [1, 1, 0])
        fee = ctx["fee"]
        self.assertAlmostEqual(result["baseline_return"], (1 - fee) ** 2 / (1 + fee) ** 3 - 1)
        self.assertAlmostEqual(result["stress_return"], ((1 - 2 * fee) * 0.999) ** 2 / ((1 + 2 * fee) * 1.001) ** 3 - 1)
        self.assertEqual(combosearch.validate(candles, 119, ctx)["folds"], [])

    def test_combo_search_uses_full_history_for_52_week_high(self):
        bars = [candle(f"d{i:04d}", 100 + i, 101 + i, 99 + i, 100 + i) for i in range(320)]
        ctx = simulation.context("stock", self.cfg, "1d", 0)
        found = combosearch.search(bars, 60, ctx)
        result = next(r for r in found["singles"] if r["name"] == "new_high_52w")
        strategy = create_strategy("new_high_52w", registry=STOCK_STRATEGIES)
        expected = backtest.simulate(strategy, bars, ctx["fee"], warmup=260,
                                     sell_cost=ctx["sell_cost"], tick=ctx["tick"])
        self.assertGreater(result["total_return"], 0)
        self.assertAlmostEqual(result["total_return"], expected["total_return"], places=4)

    def test_combo_search_matches_the_simulation_and_keeps_history(self):
        """좋은 조합 찾기: 전략·쪽마다 한 번만 계산해도 진짜 시뮬레이션(make_rule + simulate)과 결과가 같다.
        결과는 최근 것부터 쌓이고, 오래 걸린 건 텔레그램 요약도 만든다."""
        candles = self.db.candle_history("KRW-ETH", 1300, "1d")
        ctx = simulation.context("coin", self.cfg, "1d", 5.0)
        out = combosearch.search(candles, 900, ctx)
        self.assertEqual(out["count"], 36 * 36)                               # 상위 6개를 한쪽에 하나·둘(그리고·또는)로
        same = [(round(r["total_return"], 9), round(r["mdd"], 9), r["trades"]) for r in out["results"]]
        self.assertEqual(len(same), len(set(same)))                           # 결과가 똑같은 조합은 하나만 (나머지는 개수로)
        make = lambda n: create_strategy(n, ctx["params"][n])
        for r in out["results"][:3] + out["results"][-2:] + [{"rule": normalize_rule({"strategy": out["top"][0]}), **out["singles"][0]}]:
            real = backtest.simulate(make_rule(r["rule"], make), candles, ctx["fee"], len(candles) - 900, stop_loss=5.0)
            self.assertAlmostEqual(real["total_return"], r["total_return"], places=4)
            self.assertAlmostEqual(real["mdd"], r["mdd"], places=4)
            self.assertEqual(real["trades"], r["trades"])
        stock = simulation.context("stock", self.cfg, "1d", 0.0, "STOCK")         # 주식: 매매마다 호가 한 칸 불리하게
        found = combosearch.search(candles, 900, stock)
        smake = lambda n: create_strategy(n, stock["params"][n], STOCK_STRATEGIES)
        for r in found["results"][:2]:
            real = backtest.simulate(make_rule(r["rule"], smake), candles, stock["fee"], len(candles) - 900,
                                     sell_cost=stock["sell_cost"], tick=stock["tick"])
            self.assertAlmostEqual(real["total_return"], r["total_return"], places=4)
            self.assertEqual(real["trades"], r["trades"])
        plain = backtest.simulate(make_rule(found["results"][0]["rule"], smake), candles, stock["fee"], len(candles) - 900,
                                  sell_cost=stock["sell_cost"])
        if found["results"][0]["trades"]:
            self.assertLess(found["results"][0]["total_return"], plain["total_return"])  # 한 칸씩 손해 본 만큼 낮다
        self.assertEqual((krx.tick_size(27_315), krx.tick_size(27_315, etf=True)), (50, 5))  # ETF는 호가 단위가 따로
        spec = {"task": "search", "id": "search-coin-KRW-ETH-1d-3-", "kind": "coin", "db": self.path, "market": "KRW-ETH",
                "name": "이더리움", "tf": "1d", "tf_label": "일봉", "years": 3, "bars": 1095, "label": "🔍", "workers": 1}
        with mock.patch.object(simjob, "_fetch"), mock.patch.object(combosearch, "RECENT", 2):
            for n in (1, 2, 3):
                self.assertEqual(simjob.run({**spec, "id": f"{spec['id']}{n}"}, self.folder, self.cfg), "done")
        page = web.build_search(self.path, "/no/such.db", self.cfg, {"kind": ["coin"]})
        self.assertEqual([h["id"] for h in page["history"]], [spec["id"] + "3", spec["id"] + "2"])  # 최근 것부터, 정한 개수까지
        self.assertEqual((page["result"]["id"], page["result"]["bars"]), (spec["id"] + "3", 1095))
        self.assertEqual(len(page["result"]["validation"]["folds"]), 3)
        self.assertIn("좋은 조합 찾기 끝 · 이더리움 일봉 3년", combosearch.telegram_text(page["result"]))
        older = web.build_search(self.path, "/no/such.db", self.cfg, {"kind": ["coin"], "id": [spec["id"] + "2"]})
        self.assertEqual(older["result"]["id"], spec["id"] + "2")
        save = lambda action, n: web.search_request(self.path, "/no/such.db", self.cfg, {"action": action, "kind": "coin", "id": spec["id"] + n})
        self.assertEqual(save("save", "2")[0], 200)                            # ⭐ 저장한 건 최근 몇 개에서 밀려나도 남는다
        with mock.patch.object(simjob, "_fetch"), mock.patch.object(combosearch, "RECENT", 2):
            for n in ("4", "5"):
                simjob.run({**spec, "id": spec["id"] + n}, self.folder, self.cfg)
        page = web.build_search(self.path, "/no/such.db", self.cfg, {"kind": ["coin"]})
        self.assertEqual([(h["id"][-1], bool(h["saved"])) for h in page["history"]], [("5", False), ("4", False), ("2", True)])
        self.assertEqual(save("unsave", "2")[0], 200)
        self.assertEqual(save("save", "nope")[0], 404)
        short = {**spec, "id": spec["id"] + "s", "bars": 5000}                 # 데이터가 모자라면 있는 만큼으로
        with mock.patch.object(simjob, "_fetch"):
            self.assertEqual(simjob.run(short, self.folder, self.cfg), "done")
        r = web.build_search(self.path, "/no/such.db", self.cfg, {"kind": ["coin"]})["result"]
        self.assertTrue(r["short"])
        self.assertEqual(r["bars"], 1300 - backtest.WARMUP)
        ask = lambda **d: web.search_request(self.path, "/no/such.db", self.cfg, {"action": "start", "kind": "coin", **d})[0]
        self.assertEqual(ask(market="KRW-ETH", tf="15m", years=8), 400)       # 15분봉은 2년까지
        self.assertEqual(ask(market="KRW-ETH", tf="1d", years=4), 400)        # 고를 수 있는 기간만
        est = web.build_search(self.path, "/no/such.db", self.cfg,
                               {"kind": ["coin"], "only": ["estimate"], "market": ["KRW-ETH"], "tf": ["1d"], "years": ["3"]})
        self.assertGreater(est["estimate"]["sec"], 0)

    def test_job_computes_once_and_page_reads_the_saved_result(self):
        with mock.patch.object(upbit, "get_candles", return_value=[]):
            self.assertEqual(simjob.run(self.spec(), self.folder, self.cfg), "done")
        state = simjob.read_state(self.folder)
        self.assertEqual((state["state"], state["phase"], state["done"]), ("done", "calc", state["total"]))
        sim = web.build_simulation(self.path, self.cfg, "KRW-ETH", "1d", 1095, "rsi")
        self.assertTrue(sim["ready"] and sim["long"])
        self.assertEqual((sim["detail"]["name"], len(sim["detail"]["close"]), len(sim["detail"]["equity"])), ("rsi", 1095, 1095))
        self.assertEqual(len(sim["results"]), len(STRATEGIES))
        other = web.build_simulation(self.path, self.cfg, "KRW-ETH", "1d", 1095, "macd")  # 다른 전략은 저장한 결과로 바로
        self.assertEqual(other["detail"]["name"], "macd")

        rule = normalize_rule({"strategy": "rsi", "buy": ["rsi", "macd"], "buy_op": "or", "sell": ["ma_cross"]})
        waiting = web.build_simulation(self.path, self.cfg, "KRW-ETH", "1d", 1095, "rsi", rule)
        self.assertFalse(waiting["ready"])                              # 조합은 그 조합만 더 계산한다
        with mock.patch.object(simulation, "WORKERS", 1):          # 코어 하나로 치면: 조합만 = 그 전략들만큼
            self.assertLess(simulation.estimate(simulation.context("coin", self.cfg, "1d", 0), 1095, rule, have_base=True),
                            simulation.estimate(simulation.context("coin", self.cfg, "1d", 10), 1095, None))
        with mock.patch.object(upbit, "get_candles", return_value=[]):
            self.assertEqual(simjob.run(self.spec(rule), self.folder, self.cfg), "done")
        sim = web.build_simulation(self.path, self.cfg, "KRW-ETH", "1d", 1095, "rsi", rule)
        self.assertTrue(sim["results"][0]["combo"])
        self.assertEqual((sim["detail"]["name"], len(sim["results"])), ("combo", len(STRATEGIES) + 1))

        # 나눠서 계산해도 한 번에 굴린 앱의 순위 계산과 똑같다
        candles = self.db.candle_history("KRW-ETH", 1095 + backtest.history_needed(), "1d")
        same = backtest.rank_period(candles, 1095, 0.0005, "return", 365, {n: strategy_params(self.cfg, n) for n in STRATEGIES})
        self.assertEqual([(r["name"], r["total_return"]) for r in same],
                         [(r["name"], r["total_return"]) for r in sim["results"][1:]])

    def test_job_stops_when_asked_and_reports_missing_history(self):
        self.folder.mkdir(parents=True)
        (self.folder / simjob.STOP).touch()
        with mock.patch.object(upbit, "get_candles", return_value=[]):
            self.assertEqual(simjob.run(self.spec(), self.folder, self.cfg), "stopped")
        self.assertFalse((self.folder / simjob.STOP).exists())
        spec = {**self.spec(), "days": 3650, "bars": 3650}               # 상장 이후 봉이 모자라면 있는 만큼으로
        with mock.patch.object(upbit, "get_candles", return_value=[]):
            self.assertEqual(simjob.run(spec, self.folder, self.cfg), "done")
        base = simulation.load(self.folder / f"{spec['base_key']}.json")
        self.assertEqual((base["bars"], base["short"]), (1300 - backtest.WARMUP, True))
        sim = simulation.assemble({}, base, None, "rsi", "return", 0)
        self.assertTrue(sim["short"])
        empty = {**spec, "market": "KRW-XRP", "base_key": "none"}       # 봉이 거의 없으면 못 한다
        with mock.patch.object(upbit, "get_candles", return_value=[]), mock.patch.object(simjob, "sync_candles"):
            self.assertEqual(simjob.run(empty, self.folder, self.cfg), "error")
        self.assertIn("봉이 0개뿐", simjob.read_state(self.folder)["message"])

    def test_requests_are_checked_and_one_job_runs_at_a_time(self):
        req = lambda **d: web.simjob_request(self.path, self.path, self.cfg, d)
        self.assertEqual(req(action="start", kind="coin", query="market=KRW-ETH&tf=1d&days=90")[0], 400)  # 짧은 기간은 바로
        self.assertEqual(req(action="start", kind="coin", query="market=ETH&tf=1d&days=1095")[0], 400)
        self.assertEqual(req(action="nope")[0], 400)
        simulation.save(self.folder / simjob.STATE, {"id": "other", "label": "BTC 15분봉 3년", "state": "running",
                                                     "pid": os.getpid()})
        code, body = req(action="start", kind="coin", query="market=KRW-ETH&tf=1d&days=1095&strategy=rsi")
        self.assertEqual((code, body["busy"]), (409, True))             # 다른 계산이 도는 중
        self.assertEqual(req(action="stop")[1]["job"]["id"], "other")
        self.assertTrue((self.folder / simjob.STOP).exists())

    @unittest.skipUnless(os.name == "nt", "Windows 프로세스 상태 확인")
    def test_windows_releases_stale_job_after_worker_exit(self):
        with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                              stdin=subprocess.PIPE) as worker:
            try:
                simulation.save(self.folder / simjob.STATE,
                                {"id": "old", "state": "running", "pid": worker.pid})
                self.assertEqual(simjob.read_state(self.folder)["state"], "running")
            finally:
                worker.stdin.close()
                worker.wait(timeout=5)
        self.assertEqual(simjob.read_state(self.folder)["state"], "stopped")
        self.assertEqual(simulation.load(self.folder / simjob.STATE)["state"], "stopped")
        with mock.patch.object(simjob, "_procs", {}), \
                mock.patch.object(simjob.subprocess, "Popen", return_value=mock.Mock(pid=12345)) as spawn:
            accepted, state = simjob.start(self.folder, {"id": "new", "label": "새 계산"})
            self.assertTrue(accepted)
            self.assertEqual(state["id"], "new")
            spawn.assert_called_once()

    def test_concurrent_start_requests_launch_only_one_process(self):
        competing_reads = threading.Barrier(2)
        load = simulation.load

        def read(path):
            state = load(path)
            if path.name == simjob.STATE and state is None:
                try:
                    competing_reads.wait(timeout=1)
                except threading.BrokenBarrierError:
                    pass  # 첫 요청이 시작을 마칠 때까지 두 번째 요청은 상태를 읽지 못한다
            return state

        def start_simulation():
            return web.simjob_request(self.path, self.path, self.cfg, {
                "action": "start", "kind": "coin", "query": "market=KRW-ETH&tf=1d&days=1095"})

        def start_search():
            return web.search_request(self.path, self.path, self.cfg, {
                "action": "start", "kind": "coin", "market": "KRW-ETH", "tf": "1d", "years": 1})

        proc = mock.Mock(pid=12345)
        proc.poll.return_value = None
        with mock.patch.object(simjob, "_procs", {}), mock.patch.object(simulation, "load", side_effect=read), \
                mock.patch.object(simjob.subprocess, "Popen", return_value=proc) as spawn:
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(start) for start in (start_simulation, start_search)]
                responses = [future.result(timeout=5) for future in futures]
            spawn.assert_called_once()
            self.assertEqual(sorted(code for code, _ in responses), [200, 409])
            self.assertEqual(responses[0][1]["job"]["id"], responses[1][1]["job"]["id"])
            self.assertEqual(load(self.folder / simjob.SPEC)["id"], responses[0][1]["job"]["id"])

    def test_thin_keeps_holding_state_per_point(self):
        idx = simulation.sample(5000)
        self.assertEqual((idx[0], idx[-1]), (0, 4999))
        self.assertLessEqual(len(idx), simulation.MAX_POINTS + 1)
        fills = [{"i": 10, "side": "buy", "price": 1}, {"i": 11, "side": "sell", "price": 2, "return": 0.1},
                 {"i": 12, "side": "buy", "price": 3}, {"i": 400, "side": "sell", "price": 4, "return": 0.2}]
        out = simulation.thin({"equity": [1.0] * 5000, "fills": fills, "holding": False}, idx)
        self.assertEqual([f["side"] for f in out["fills"]], ["buy", "sell"])  # 한 점 안의 사고팔고사기 = 산 상태
        self.assertEqual(len(out["equity"]), len(idx))

    def test_progress_callback_counts_and_can_stop(self):
        candles = [candle(f"2026-01-{i % 28 + 1:02d}", 100, 101, 99, 100) for i in range(900)]
        seen = []
        backtest.rank_strategies(candles, 0.0005, progress=seen.append)
        self.assertEqual((seen[0], max(seen) < len(STRATEGIES) * (900 - backtest.WARMUP)), (0, True))

        def boom(done):
            if done > 300:
                raise simjob.Stopped
        with self.assertRaises(simjob.Stopped):
            backtest.rank_strategies(candles, 0.0005, progress=boom)


class AuthTest(TempDbTest):
    def test_code_is_single_use_and_limited(self):
        code = auth.issue_code(self.db, 6)
        self.assertEqual(len(code), 6)
        self.assertFalse(auth.check_code(self.db, "x" + code[1:])[0])
        self.assertTrue(auth.check_code(self.db, code)[0])
        self.assertFalse(auth.check_code(self.db, code)[0])             # 한 번 쓰면 끝

    def test_resend_cooldown_and_attempt_limit(self):
        code = auth.issue_code(self.db, 6)
        with self.assertRaises(auth.TooSoon):
            auth.issue_code(self.db, 6)                                  # 30초 안에 또 요청
        for _ in range(auth.MAX_ATTEMPTS):
            auth.check_code(self.db, "000000" if code != "000000" else "111111")
        self.assertFalse(auth.check_code(self.db, code)[0])             # 다 틀려서 코드가 지워짐

    def test_expired_code(self):
        code = auth.issue_code(self.db, 6)
        stored = self.db.get_state(auth.CODE_KEY)
        self.db.set_state(auth.CODE_KEY, {**stored, "expires": 0})
        self.assertFalse(auth.check_code(self.db, code)[0])

    def test_sessions(self):
        token = auth.create_session(self.db, 24, {"ip": "1.2.3.4"})
        self.assertTrue(auth.valid_session(self.db, token, 24))
        self.assertFalse(auth.valid_session(self.db, "nope", 24))
        with mock.patch("time.time", return_value=time.time() + 25 * 3600):
            self.assertFalse(auth.valid_session(self.db, token, 24))      # 24시간이 지나면 다시 묻는다
        with mock.patch("time.time", return_value=time.time() + 2 * 3600):
            self.assertFalse(auth.valid_session(self.db, token, 1))      # 설정을 줄이면 예전 로그인도 거기에 맞춘다
        auth.end_session(self.db, token)
        self.assertFalse(auth.valid_session(self.db, token, 24))
        sessions = self.db.get_state(auth.SESSIONS_KEY) or {}            # 30일짜리였던 예전 로그인 (시작 시각 없음)
        sessions[auth._hash("old")] = {"expires": time.time() + 29 * 86400, "created": "2026-10-21 09:00:00"}
        self.db.set_state(auth.SESSIONS_KEY, sessions)
        self.assertFalse(auth.valid_session(self.db, "old", 24))

    def test_trusted_ips_expire(self):
        auth.trust_ip(self.db, "1.2.3.4", 24)
        self.assertTrue(auth.trusted_ip(self.db, "1.2.3.4"))
        self.assertFalse(auth.trusted_ip(self.db, "1.2.3.5"))            # 다른 IP는 아니다
        with mock.patch("time.time", return_value=time.time() + 25 * 3600):
            self.assertFalse(auth.trusted_ip(self.db, "1.2.3.4"))        # 하루가 지나면 다시 묻는다
        auth.untrust_ip(self.db, "1.2.3.4")
        self.assertFalse(auth.trusted_ip(self.db, "1.2.3.4"))


class EnvTest(unittest.TestCase):
    def test_write_env_keeps_other_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            keys.save_keys("access", "secret", path)
            keys.write_env({"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "1"}, path)
            self.assertEqual(keys.load_keys(path), ("access", "secret"))  # 업비트 키가 지워지면 안 된다
            self.assertEqual(keys.read_env(path)["TELEGRAM_CHAT_ID"], "1")


class TelegramSetupTest(TempDbTest):
    TOKEN = "123456789:" + "A" * 35

    def setUp(self):
        super().setUp()
        self.db.set_state(pin.STATE_KEY, pin.make("2468"))
        web._pin_failures.clear()
        self.env = {}  # 가짜 .env

    def test_link_from_web(self):
        def fake_call(token, method, params=None, timeout=8):
            old = {"update_id": 6, "message": {"chat": {"id": 99, "type": "private"}, "date": time.time() - 7200}}
            new = {"update_id": 7, "message": {"chat": {"id": 42, "type": "private"}, "date": time.time()}}
            return {"getMe": {"username": "my_pie_bot"}, "deleteWebhook": True,
                    "getUpdates": [old] if self.waiting else [old, new]}[method]
        self.waiting = True
        with mock.patch("mypie.telegram.call", side_effect=fake_call), \
             mock.patch("mypie.telegram.send") as send, \
             mock.patch("mypie.web.read_env", side_effect=lambda: dict(self.env)), \
             mock.patch("mypie.web.write_env", side_effect=self.env.update):
            self.assertEqual(web.telegram_start(self.path, {"token": self.TOKEN, "pin": "0000"})[0], 403)
            self.assertEqual(web.telegram_start(self.path, {"token": "bad", "pin": "2468"})[0], 400)
            code, body = web.telegram_start(self.path, {"token": self.TOKEN, "pin": "2468"})
            self.assertEqual((code, body["bot"]), (200, "my_pie_bot"))
            self.assertEqual(web._pending()["bot"], "my_pie_bot")       # 서버가 재시작돼도 .env에 남아 있음
            waiting = web.telegram_link()[1]
            self.assertFalse(waiting["linked"])                           # 2시간 전 메시지는 인정 안 함
            self.assertIn("1개", waiting["message"])                      # 받은 메시지 수는 알려 줌
            self.waiting = False
            code, body = web.telegram_link()
            self.assertTrue(body["linked"])
            self.assertEqual((self.env["TELEGRAM_BOT_TOKEN"], self.env["TELEGRAM_CHAT_ID"]), (self.TOKEN, "42"))
            self.assertIsNone(web._pending())                            # 기다리던 표시는 지움
            send.assert_called()


class ReportTest(TempDbTest):
    def test_reboot_command_needs_confirmation(self):
        from mypie.reports import reboot_step
        self.assertEqual([reboot_step(t) for t in ("/재부팅", "/reboot", "/reboot@my_bot", "재부팅 확인", "/reboot yes", "/상태", "")],
                         ["ask", "ask", "ask", "do", "do", None, None])

    STATUS = {"mode": "paper", "updated_at": "2026-10-21 09:00:05",
              "account": {"equity": 1_012_345, "return_pct": 1.23, "contributions": 1_000_000, "vault": 0},
              "slots": [{"market": "KRW-BTC", "tf_label": "일봉", "book": {"krw": 0}, "holding": True, "price": 110_000_000,
                         "return_pct": 1.2, "state_text": "내일 09시에 매도 예정",
                         "strategy": {"label": "변동성 돌파"}}]}

    def add_trades(self):
        self.db.add_trade("paper", "KRW-BTC", {"side": "buy", "price": 100_000_000, "volume": 0.01, "krw": 1_000_000,
                                               "fee": 500, "profit": None})
        self.db.add_trade("paper", "KRW-BTC", {"side": "sell", "price": 101_000_000, "volume": 0.01, "krw": 1_009_000,
                                               "fee": 505, "profit": 9_000})

    def test_texts(self):
        self.add_trades()
        trades = self.db.trades("paper")
        self.assertIn("🔵 매도 BTC @101,000,000원", reports.trades_text(trades))
        self.assertIn("손익 +9,000원", reports.trades_text(trades))
        status = reports.status_text(self.STATUS)
        self.assertIn("총 자산 1,012,345원 (+1.23%)", status)
        self.assertIn("BTC 일봉 · 변동성 돌파", status)
        daily = reports.daily_text(trades, self.STATUS)
        self.assertIn("매매 2건 · 확정 손익 +9,000원 (1승 0패)", daily)

    def test_commands(self):
        self.add_trades()
        self.db.set_state("status", self.STATUS)
        self.assertIn("최근 매매 기록", reports.command_reply("/기록", self.db))
        self.assertIn("최근 매매 기록", reports.command_reply("/trades@my_pie_bot", self.db))
        self.assertIn("총 자산", reports.command_reply("/status", self.db))
        self.assertIn("명령어", reports.command_reply("안녕", self.db))       # 모르는 말에는 안내
        self.assertIn("주식 봇이 아직", reports.command_reply("/주식", self.db, "/no/such.db"))

    def test_signals_pi_and_view_buttons(self):
        status = {"updated_at": "2026-11-14 13:05:00", "slots": [
            {"name": "비트코인", "market": "KRW-BTC", "tf_label": "4시간", "holding": True, "strategy": {"name": "combo"},
             "rule": {"buy": ["macd", "momentum"], "buy_op": "and", "sell": ["macd", "turtle"], "sell_op": "and"},
             "plan": {"signals": {"macd": True, "momentum": False, "turtle": True}, "note": ""}},
            {"name": "이더리움", "market": "KRW-ETH", "tf_label": "4시간", "holding": False, "strategy": {"name": "ma_cross"},
             "rule": {"buy": ["ma_cross"], "buy_op": "and", "sell": ["ma_cross"], "sell_op": "and"},
             "plan": {"buy_at_open": False, "sell_at_open": False, "note": "5일선 91 / 20일선 100"}}]}
        text = reports.signals_text(status, None)
        self.assertIn("• 비트코인 4시간 · 🟢 보유", text)
        self.assertIn("살 때 🔴MACD 그리고 🔵모멘텀 · 팔 때 🔴MACD 그리고 🔴터틀 트레이딩", text)
        self.assertIn("🔵이동평균 골든크로스", text)                          # 계획이 '그대로'고 안 들고 있으면 팔자
        self.assertEqual([reports.view_of(w) for w in ("/상태", "/stock@my_bot", "/신호", "/pi", "/기록")],
                         ["coin", "stock", "signal", "pi", None])
        self.assertEqual(reports.view_buttons("pi")[1], ("🔄 새로고침", "view:pi"))
        pi = reports.pi_text({"server_time": "2026-11-14 13:05:00", "model": "Raspberry Pi 3 Model B", "temp_c": 52.1,
                              "load": 1.0, "cpus": 4, "mem_used_mb": 300, "mem_total_mb": 906, "uptime_sec": 3 * 86400 + 3700,
                              "power_w": 2.1, "power_measured": False, "power_w_recommended": 12.5, "undervoltage_now": False})
        self.assertIn("🌡 온도 52.1°C", pi)
        self.assertIn("CPU 약 25%", pi)
        self.assertIn("전력 약 2.1W (추정, 권장 어댑터 12.5W)", pi)
        self.assertIn("켜진 지 3일 1시간 1분", pi)
        self.assertIn("전압 정상", pi)

    def test_price_alerts(self):
        self.assertEqual([alerts.parse_won(w) for w in ("1억", "9500만", "1억 2000만", "95,000,000원", "250", "0.5", "abc", "")],
                         [1e8, 9.5e7, 1.2e8, 9.5e7, 250, 0.5, None, None])
        self.assertEqual([alerts.won_text(v) for v in (1e8, 9.5e7, 1.2e8, 3500, 0.25)],
                         ["1억원", "9,500만원", "1억 2,000만원", "3,500원", "0.25원"])
        self.db.set_state("markets", {"list": [{"market": "KRW-BTC", "name": "비트코인"}, {"market": "KRW-DOGE", "name": "도지코인"}]})
        self.assertIn("못 찾았어요", alerts.command("/알림 NOPE 1억", self.db)[0])
        # 시간이 같고 DB 키 정렬이 등록 순서의 역순이어도 등록한 순서대로 표시한다.
        with mock.patch.object(alerts.time, "time", return_value=1000), \
                mock.patch.object(alerts.secrets, "token_hex", side_effect=["ffffff", "000000"]), \
                mock.patch.object(alerts.upbit, "get_prices", return_value={"KRW-BTC": 95_000_000, "KRW-DOGE": 300}):
            self.assertIn("1억원 이상으로 오르면", alerts.command("/알림 BTC 1억", self.db)[0])
            self.assertIn("250원 이하로 내리면", alerts.command("/alert 도지코인 250", self.db)[0])
        reopened = Database(self.path, create=False)
        try:
            text, buttons = alerts.command("/알림", reopened)
        finally:
            reopened.close()
        self.assertIn("가격 알림 2개", text)
        self.assertEqual(buttons[0][0], "🗑 비트코인 1억원 이상")
        self.assertEqual(alerts.due(self.db, {"KRW-BTC": 99_000_000, "KRW-DOGE": 260}), [])   # 아직
        hits = alerts.due(self.db, {"KRW-BTC": 100_100_000, "KRW-DOGE": 260})
        self.assertIn("비트코인 1억원 넘었어요", alerts.hit_text(*hits[0]))
        self.assertEqual(len(alerts.alerts(self.db)), 1)                   # 알린 건 지운다
        self.assertIsNotNone(alerts.delete(self.db, buttons[1][1][len(alerts.DELETE):]))
        self.assertIn("없어요", alerts.command("/알림", self.db)[0])
        self.assertIsNone(alerts.command("/상태", self.db))

    def test_morning_report_once_per_day(self):
        cfg = {section: dict(values) for section, values in DEFAULTS.items()}
        bot = Bot(cfg, self.db, lambda mode: PaperExecutor(0.0005))
        sent = []
        bot.notifier = sent.append
        self.add_trades()
        self.db.set_state("status", self.STATUS)
        with mock.patch("mypie.telegram.load", return_value=("t", "1")):
            bot._daily_report("2026-10-21")                             # 처음 켰을 때는 안 보냄
            self.assertEqual(sent, [])
            bot._daily_report("2026-10-22")                             # 다음 거래일 아침에 보냄
            bot._daily_report("2026-10-22")                             # 같은 날 두 번은 안 보냄
        self.assertEqual(len(sent), 1)
        self.assertIn("아침 리포트", sent[0])


class BackupTest(TempDbTest):
    def test_backups_include_live_sqlite_data_and_only_report_verified_success(self):
        stock_path = Path(self.tmp.name) / "active-stock.db"
        config = Path(self.tmp.name) / "active.toml"
        config.write_text('[general]\nmode = "live"\n', encoding="utf-8")
        cfg = {"general": {"db_path": self.path}, "stock": {"db_path": str(stock_path)}, "_path": str(config)}
        stock = Database(stock_path)
        try:
            self.db.set_state("book:live", {"vault": 100})
            stock.set_state("book:live", {"vault": 200})
            self.assertIsNone(backup.last_success(self.path))
            snapshot = backup.create(cfg)
            backup.verify(snapshot)
            stamp = backup.last_success(self.path)
            self.assertIsNotNone(stamp)
            for name, cash in (("mypie.db", 100), ("stock.db", 200)):
                db = Database(snapshot / name, create=False)
                try:
                    self.assertEqual(db.get_state("book:live"), {"vault": cash})
                finally:
                    db.close()
            self.assertEqual((snapshot / "config.toml").read_bytes(), config.read_bytes())
            config.write_text("invalid =", encoding="utf-8")
            with self.assertRaises(ValueError):
                backup.create(cfg)
            self.assertEqual(backup.last_success(self.path), stamp)
            self.assertEqual(list(backup.folder(self.path).glob("backup-*")), [snapshot])
            (snapshot / "stock.db").write_bytes(b"broken database")
            with self.assertRaises(backup.sqlite3.DatabaseError):
                backup.verify(snapshot)
        finally:
            stock.close()


class BotLockTest(unittest.TestCase):
    def test_both_bot_entrypoints_refuse_a_locked_ledger(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            db = folder / "ledger.db"
            config = folder / "test.toml"
            config.write_text(f'[general]\ndb_path = "{db.as_posix()}"\n[stock]\ndb_path = "{db.as_posix()}"\n',
                              encoding="utf-8")
            env = {**os.environ, "MYPIE_CONFIG": str(config)}
            holder = ("import sys\nfrom mypie.botlock import bot_lock\n"
                      "with bot_lock(sys.argv[1]):\n print('locked', flush=True)\n sys.stdin.read()")
            with subprocess.Popen([sys.executable, "-B", "-c", holder, str(db)],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE) as first:
                try:
                    self.assertEqual(first.stdout.readline().strip(), b"locked")
                    for module in ("mypie.bot", "mypie.stockbot"):
                        with self.subTest(module=module):
                            result = subprocess.run([sys.executable, "-B", "-X", "utf8", "-m", module, "--once"],
                                                    env=env, capture_output=True, encoding="utf-8", timeout=5)
                            self.assertNotEqual(result.returncode, 0)
                            self.assertIn("이미 실행 중", result.stderr)
                    self.assertFalse(db.exists())
                    with bot_lock(str(folder / "other.db")):
                        pass
                finally:
                    first.terminate()
                    first.wait(timeout=5)
            self.assertTrue(db.with_name("ledger.db.bot.lock").exists())
            with bot_lock(str(db)):
                pass


class HealthTest(TempDbTest):
    def test_monitors_each_bot_and_server_outage_independently(self):
        sent = []
        monitor = health.Monitor(600, sent.append)
        monitor.check({"coin": 400, "stock": 1000}, 1000)
        monitor.check({"coin": 400, "stock": 1000}, 1001)
        monitor.check(None, 1002)
        self.assertEqual(len(sent), 1)
        self.assertIn("코인 봇", sent[0])
        monitor.check(None, 1003)
        monitor.check(None, 1004)
        self.assertEqual(len(sent), 2)
        self.assertIn("서버", sent[1])
        monitor.check({"coin": 1005, "stock": None}, 1005)
        self.assertEqual(len(sent), 5)
        self.assertIn("서버", sent[2])
        self.assertIn("코인 봇의 정상 실행", sent[3])
        self.assertIn("주식 봇", sent[4])


class WebLoginTest(TempDbTest):
    """진짜 웹 서버를 띄워서 텔레그램 코드 로그인 흐름을 확인한다."""

    def setUp(self):
        super().setUp()
        web.Handler.db_path = self.path
        web.Handler.login_enabled = True
        web.Handler.code_digits = 6
        self.server = web.ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.sent, self.buttons = [], []
        patches = [mock.patch("mypie.telegram.load", return_value=("t", "1")),
                   mock.patch("mypie.telegram.send", side_effect=lambda text, creds=None, buttons=None:
                              (self.sent.append(text), self.buttons.append(buttons)))]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        super().tearDown()

    def request(self, path, body=None, cookie=None):
        req = urllib.request.Request(self.base + path, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json", **({"Cookie": cookie} if cookie else {})})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, r.read().decode(), r.headers.get("Set-Cookie")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode(), None

    def test_health_reports_both_heartbeats_without_login(self):
        stock_path = str(Path(self.tmp.name) / "stock.db")
        stock_db = Database(stock_path)
        try:
            self.db.set_state(health.HEARTBEAT, 1000)
            stock_db.set_state(health.HEARTBEAT, 900)
            with mock.patch.object(web.Handler, "stock_db_path", stock_path):
                self.assertEqual(health.fetch_status(self.base), {"coin": 1000, "stock": 900})
            self.assertEqual(self.request("/healthz")[0:2], (200, "ok"))
        finally:
            stock_db.close()

    def test_login_flow(self):
        self.assertEqual(self.request("/api/status")[0], 401)
        status, page, _ = self.request("/")
        self.assertEqual(status, 200)
        self.assertIn("로그인 코드", page)                                  # 로그인 화면
        self.assertIn('maxlength="6"', page)                               # 설정한 자릿수가 들어감
        self.assertEqual(self.request("/api/login/send", {})[0], 200)
        code = re.match(r"(\d{6}) \(", self.sent[-1]).group(1)             # "123456 (요청한 IP)" 모양
        self.assertEqual(self.request("/api/login/verify", {"code": "x"})[0], 403)
        status, _, cookie = self.request("/api/login/verify", {"code": code})
        self.assertEqual(status, 200)
        self.assertIn("SameSite=Lax", cookie)                              # 다른 앱의 링크로 열어도 쿠키가 붙게
        self.assertIn("Max-Age=86400", cookie)                             # 쿠키도 최대 24시간
        session = cookie.split(";")[0]
        self.assertEqual(self.request("/api/status", cookie=session)[0], 200)
        self.assertEqual(self.request("/api/status")[0], 401)              # 같은 IP의 다른 브라우저는 로그인 필요
        self.assertEqual(self.request("/api/control", {}, cookie=None)[0], 401)
        self.assertEqual(self.request("/api/status", cookie=session)[0], 200)  # 쿠키는 그대로 30일
        self.request("/api/logout", {}, cookie=session)
        self.assertEqual(self.request("/api/status", cookie=session)[0], 401)

    def test_telegram_button_lets_the_browser_in(self):
        """코드와 같은 메시지의 [✅ 들여보내기]를 누르면, 기다리던 로그인 화면이 저절로 들어간다."""
        ask = json.loads(self.request("/api/login/send", {})[1])["ask"]
        self.assertEqual(self.buttons[-1], [[("✅ 들여보내기", f"login:yes:{ask}"), ("🙅 거절", f"login:no:{ask}")]])  # 집 안이라 IP 막기는 없다
        body, cookie = self.request("/api/login/wait", {"ask": ask})[1:]
        self.assertTrue(json.loads(body)["waiting"])
        self.assertIsNone(cookie)
        self.assertIsNone(auth.answer_ask(self.db, "nope", True))
        self.assertEqual(auth.take_ask(self.db, ask, "10.0.0.9"), "gone")    # 다른 기기(IP)는 못 가져간다
        auth.answer_ask(self.db, ask, True)                                 # 텔레그램에서 [✅ 들여보내기]
        self.assertIsNone(auth.answer_ask(self.db, ask, False))             # 한 번 답하면 끝
        body, cookie = self.request("/api/login/wait", {"ask": ask})[1:]
        self.assertTrue(json.loads(body)["ok"])
        self.assertIn("SameSite=Lax", cookie)
        self.assertEqual(self.request("/api/status", cookie=cookie.split(";")[0])[0], 200)
        self.assertEqual(self.request("/api/status")[0], 401)
        self.assertFalse(json.loads(self.request("/api/login/wait", {"ask": ask})[1])["ok"])  # 한 번만
        self.assertIsNone(self.db.get_state(auth.CODE_KEY))                  # 버튼으로 들어왔으니 코드는 지운다

    def test_telegram_button_can_refuse(self):
        ask = json.loads(self.request("/api/login/send", {})[1])["ask"]
        auth.answer_ask(self.db, ask, False)                                # [🙅 거절]
        self.assertTrue(json.loads(self.request("/api/login/wait", {"ask": ask})[1])["rejected"])
        self.assertIsNone(self.db.get_state(auth.CODE_KEY))                  # 거절하면 코드도 못 쓴다

    def test_previously_trusted_ip_does_not_authenticate(self):
        auth.trust_ip(self.db, "127.0.0.1", 24)
        self.assertEqual(self.request("/api/status")[0], 401)

    def test_no_login_when_telegram_not_connected(self):
        with mock.patch("mypie.telegram.load", return_value=None):
            self.assertEqual(self.request("/api/status")[0], 200)


class CurveTest(TempDbTest):
    """계좌 카드의 작은 그래프: 실제 매매와 봉 종가로 전략 수익률과 그냥 들고 있었다면을 다시 그린다."""

    TRADES = [{"ts": "2026-10-21 10:00:00", "side": "buy", "price": 100, "krw": 1000.5, "fee": 0.5, "volume": 10},
              {"ts": "2026-10-21 13:00:00", "side": "sell", "price": 120, "krw": 1199.4, "fee": 0.6, "volume": 10}]
    BARS = [("2026-10-21 09:00:00", 99), ("2026-10-21 12:00:00", 110), ("2026-10-21 14:00:00", 90)]

    def test_follows_the_trades(self):
        points = curve.build(self.TRADES, self.BARS, price_now=80, now="2026-10-21 15:00:00")["points"]
        self.assertEqual(points[0], ["2026-10-21 10:00:00", 0.0, 0.0])    # 첫 매매부터 (그 전 봉은 버린다)
        self.assertAlmostEqual(points[1][1], (1100 / 1000.5 - 1) * 100)
        self.assertAlmostEqual(points[2][1], (1199.4 / 1000.5 - 1) * 100)
        self.assertAlmostEqual(points[-1][1], points[2][1])
        self.assertEqual([round(p[2], 6) for p in points[1:]], [10.0, -10.0, -20.0])  # 그냥 들고 있었다면: 첫 매매 가격부터
        self.assertEqual(curve.build([], self.BARS)["points"], [])           # 매매가 없으면 그래프도 없다

    def test_starts_with_a_sell_when_it_already_held(self):
        trades = [{"ts": "2026-10-21 10:00:00", "side": "sell", "price": 100, "krw": 1000, "volume": 10}]
        points = curve.build(trades, self.BARS)["points"]
        self.assertEqual([p[1] for p in points], [0.0, 0.0, 0.0])           # 팔고 나서는 움직이지 않는다

    def test_coin_account_from_the_database(self):
        self.db.set_state("status", {"mode": "paper", "slots": [{"id": "s1", "market": "KRW-BTC", "tf": "240m", "price": 120}]})
        for trade in self.TRADES:
            self.db.add_trade("paper", "KRW-BTC", {**trade, "slot": "s1"})
        self.db.upsert_candles("KRW-BTC", [candle("2026-10-21T03:00", 100, 111, 99, 110)], "240m")
        data = web.build_curve(self.path, "/no/such.db", "coin", "s1")
        self.assertGreaterEqual(len(data["points"]), 2)
        self.assertEqual(web.build_curve(self.path, "/no/such.db", "coin", "nope")["points"], [])

    def test_partial_sell_keeps_remaining_units_in_the_curve(self):
        trades = [{**self.TRADES[0], "krw": 1000, "fee": 0},
                  {**self.TRADES[1], "price": 100, "krw": 100, "fee": 0, "volume": 1}]
        for trade in trades:
            self.db.add_trade("paper", "005930", {**trade, "slot": "s1"})
        points = curve.build(curve.slot_trades(self.db, "paper", "s1"), [],
                             price_now=200, now="2026-10-21 14:00:00")["points"]
        self.assertAlmostEqual(points[-1][1], 90)


class SshWatchTest(unittest.TestCase):
    def test_alerts_outside_logins_and_sums_up_failures_twice_a_day(self):
        sent, buttons, now = [], [], [datetime(2026, 10, 22, 9, 0, tzinfo=KST)]
        watch = sshwatch.SshWatch(lambda text, keys=None: (sent.append(text), buttons.append(keys)), now=lambda: now[0])
        watch.handle("Accepted publickey for pi from 192.168.0.20 port 4933 ssh2: ED25519 SHA256:x")
        self.assertEqual(sent, [])                                       # 집 안 PC 로그인은 조용히
        watch.handle("Accepted password for pi from 45.67.89.10 port 5000 ssh2")
        self.assertIn("45.67.89.10", sent[-1])                           # 집 밖 로그인은 바로
        self.assertIn("비밀번호", sent[-1])
        self.assertEqual(buttons[-1], [("🚫 45.67.89.10 막기", "ban:45.67.89.10")])  # 이 IP 막기 버튼
        for port in (40000, 40001, 40002):
            watch.handle(f"Invalid user admin from 91.200.12.34 port {port}")
            watch.handle(f"Failed password for invalid user admin from 91.200.12.34 port {port} ssh2")  # 같은 접속은 한 번
        watch.handle("Failed password for root from 192.168.0.7 port 5001 ssh2")
        self.assertEqual(len(sent), 1)                                   # 실패는 바로 알리지 않는다
        self.assertFalse(watch.summarize())                              # 아직 오전
        now[0] = datetime(2026, 10, 22, 12, 0, 5, tzinfo=KST)
        self.assertTrue(watch.summarize())                               # 낮 12시: 오전치를 한 번에
        self.assertIn("10/22 00:00~12:00 · 총 4번", sent[-1])
        self.assertIn("91.200.12.34 3번 (admin)", sent[-1])
        self.assertIn("192.168.0.7 (집 안) 1번 (root)", sent[-1])
        self.assertEqual(buttons[-1], [("🚫 91.200.12.34 막기", "ban:91.200.12.34")])  # 집 안 IP는 막기 버튼이 없다
        now[0] = datetime(2026, 10, 23, 0, 0, 5, tzinfo=KST)
        watch.summarize()
        self.assertEqual(len(sent), 2)                                   # 실패가 없던 반나절은 안 보낸다
        late = datetime(2026, 10, 22, 23, 50, tzinfo=KST)                # 밤 12시 전 기록을 늦게 읽어도 그 반나절로
        watch.handle("Failed password for pi from 45.67.89.10 port 6000 ssh2", late)
        self.assertTrue(watch.summarize())
        self.assertIn("10/22 12:00~24:00 · 총 1번", sent[-1])

    def test_block_button_and_commands_call_the_firewall_tool(self):
        """'IP 막기' 버튼·/차단목록·/차단해제는 sudo로 막기 도구를 부른다. 허락(firewall-setup.sh) 전이면 방법을 알려 준다."""
        calls = []

        def run(cmd, **kw):
            calls.append(cmd[3:])
            if cmd[3] == "list":
                return mock.Mock(returncode=0, stdout="45.67.89.20\n45.67.89.10\n", stderr="")
            return mock.Mock(returncode=0, stdout=cmd[4], stderr="")

        with mock.patch.object(sshwatch.Path, "exists", return_value=True), mock.patch.object(sshwatch.subprocess, "run", run):
            self.assertIn("45.67.89.20를 막았어요", sshwatch.block_text("45.67.89.20"))
            self.assertIn("집 안 IP", sshwatch.block_text("192.168.0.7"))       # 집 안 IP는 부르지도 않는다
            self.assertIn("막은 IP 2개", sshwatch.firewall_reply("/차단목록"))
            self.assertIn("풀었어요", sshwatch.firewall_reply("/unblock 45.67.89.10"))
            self.assertIn("예:", sshwatch.firewall_reply("/차단해제"))
            self.assertIsNone(sshwatch.firewall_reply("/상태"))
        self.assertEqual(calls, [["block", "45.67.89.20"], ["list"], ["unblock", "45.67.89.10"]])
        denied = mock.Mock(returncode=1, stdout="", stderr="sudo: a password is required")
        with mock.patch.object(sshwatch.Path, "exists", return_value=True), \
                mock.patch.object(sshwatch.subprocess, "run", return_value=denied):
            self.assertIn("firewall-setup.sh", sshwatch.block_text("45.67.89.20"))
        with mock.patch.object(sshwatch.Path, "exists", return_value=False):
            self.assertIn("firewall-setup.sh", sshwatch.firewall_reply("/차단목록"))


if __name__ == "__main__":
    unittest.main()
