"""백테스트: 과거 봉(일봉·분봉)으로 "이 전략을 썼다면?"을 계산해서 순위를 매긴다.

실행 규칙은 strategies/base.py 설명과 같고, 실제 봇(bot.py)과도 같다.
일봉만 보기 때문에 장중 체결가는 이렇게 가정한다:
  - buy_stop 돌파 매수: 시가가 이미 위면 시가, 아니면 buy_stop 가격
  - sell_stop 이탈 매도: 시가가 이미 아래면 시가, 아니면 sell_stop 가격
"""

from . import stoploss
from .strategies import STRATEGIES, Strategy

WINDOW = 150         # plan()에 넘기는 과거 일봉 수 (봇과 같음)
WARMUP = 60          # 앞부분은 지표 계산용으로만 쓰고, 모든 전략이 같은 날부터 시작한다
CURVE_POINTS = 80    # 화면에 그릴 자산 곡선 점 개수


# 전략 시뮬레이션에서 고를 수 있는 기간 (일, 이름). 긴 기간은 웹 서버가 따로 계산 작업을 띄운다 (simjob.py)
# 15분봉은 8년이면 봉이 28만 개라 파이 3B에선 너무 무거워서 3년까지
SIM_PERIODS = {
    "1d":   [(30, "1달"), (90, "3달"), (180, "6달"), (365, "1년"), (1095, "3년"), (1825, "5년"), (2920, "8년")],
    "240m": [(7, "1주"), (30, "1달"), (90, "3달"), (180, "6달"), (365, "1년"), (730, "2년"), (1095, "3년"), (1825, "5년"),
             (2920, "8년")],
    "60m":  [(7, "1주"), (14, "2주"), (30, "1달"), (60, "2달"), (180, "6달"), (365, "1년"), (1095, "3년"), (1825, "5년"),
             (2920, "8년")],
    "15m":  [(1, "1일"), (3, "3일"), (7, "1주"), (14, "2주"), (30, "1달"), (90, "3달"), (365, "1년"), (1095, "3년")],
}
PROGRESS_EVERY = 256  # 이만큼의 봉마다 진행률을 알린다 (오래 걸리는 계산의 진행 표시·멈춤 확인)


def simulate(strategy: Strategy, candles: list[dict], fee_rate: float, warmup: int = WARMUP,
             bars_per_year: float = 365, detail: bool = False, sell_cost: float = 0.0, stop_loss: float = 0.0,
             progress=None, tick=None, *, slippage: float = 0.0, liquidate_end: bool = False) -> dict:
    """candles: 완성된 봉 (오래된 것 → 최신). 시작 자금 1로 계산한다. bars_per_year: 1년에 봉이 몇 개인지 (일봉 365).
    detail이면 줄이지 않은 자산 곡선과 매매 지점(fills: 몇 번째 봉에서 사고팔았나)도 돌려준다.
    stop_loss: 손절선 % (stoploss.py 규칙. 시작가에 산 봉에서도 지킨다).
    progress(done): 계산한 봉 수를 가끔 알린다. 예외를 올리면 계산을 멈춘다.
    tick(price): 호가 한 칸 (주식). 있으면 살 때는 한 칸 비싸게, 팔 때는 한 칸 싸게 체결됐다고 친다 (실제 주문처럼:
    바로 체결되려면 반대편 호가에 사고팔아야 한다).
    liquidate_end: 마지막 봉의 종가를 기준으로 남은 보유분을 매도한다."""
    cash, coin, cost = 1.0, 0.0, 0.0
    cut = False  # 손절 뒤 매수 신호가 한 번 꺼질 때까지 시작가 매수를 쉰다
    trade_returns: list[float] = []
    curve: list[float] = []
    fills: list[dict] = []
    peak, mdd, days_holding = 1.0, 0.0, 0

    def buy(price: float) -> None:
        nonlocal cash, coin, cost
        if tick:
            price += tick(price)
        price *= 1 + slippage
        coin, cost, cash = cash / ((1 + fee_rate) * price), cash, 0.0
        fills.append({"i": len(curve), "side": "buy", "price": price})

    def sell(price: float, loss: bool = False) -> None:
        nonlocal cash, coin, cost
        if tick:
            price = max(price - tick(price), tick(price))
        price *= 1 - slippage
        cash = coin * price * (1 - fee_rate - sell_cost)  # sell_cost: 주식의 증권거래세처럼 팔 때만 붙는 비용
        trade_returns.append(cash / cost - 1)
        fills.append({"i": len(curve), "side": "sell", "price": price, "return": cash / cost - 1,
                      **({"stop_loss": True} if loss else {})})
        coin, cost = 0.0, 0.0

    for i in range(warmup, len(candles)):
        if progress and (i - warmup) % PROGRESS_EVERY == 0:
            progress(i - warmup)
        day = candles[i]
        plan = strategy.plan(candles[max(0, i - strategy.window):i], day["open"])
        bought = stopped = False
        if cut and not plan.buy_at_open:
            cut = False

        if coin and plan.sell_at_open:
            sell(day["open"])
        elif not coin and plan.buy_at_open and not cut:
            buy(day["open"])
            bought = True

        # 장중 이탈: 손절선(시작가에 산 봉이면 그 뒤의 저가라 같은 봉에서도)과 전략의 이탈 가격 중 높은 쪽에 먼저 닿는다
        loss_line = stoploss.line(cost, coin, stop_loss)
        strategy_stop = plan.sell_stop if coin and not bought else None
        if loss_line is not None and day["low"] <= loss_line and (strategy_stop is None or loss_line >= strategy_stop):
            sell(min(day["open"], loss_line), loss=True)
            stopped = cut = True
        elif strategy_stop is not None and day["low"] <= strategy_stop:
            sell(min(day["open"], strategy_stop))
            stopped = True
        if not coin and not bought and not stopped and plan.buy_stop is not None and day["high"] >= plan.buy_stop:
            buy(max(day["open"], plan.buy_stop))
            exit_price = stoploss.breakout_exit(stoploss.line(cost, coin, stop_loss), plan.buy_stop,
                                                day["open"], day["low"], day["close"])
            if exit_price is not None:
                sell(exit_price, loss=True)
                cut = True

        days_holding += 1 if coin else 0
        if liquidate_end and coin and i == len(candles) - 1:
            sell(day["close"])
        equity = cash + coin * day["close"]
        peak = max(peak, equity)
        mdd = min(mdd, equity / peak - 1)
        curve.append(equity)

    days = len(curve)
    final = curve[-1] if curve else 1.0
    years = days / bars_per_year
    step = max(1, days // CURVE_POINTS)
    result = {
        "total_return": final - 1,
        # 반년도 안 되는 기간(짧은 분봉)을 1년으로 늘려 계산하면 숫자가 터무니없어져서 비워 둔다
        "cagr": final ** (1 / years) - 1 if years >= 0.5 and final > 0 else None,
        "mdd": mdd,
        "trades": len(trade_returns),
        "win_rate": sum(r > 0 for r in trade_returns) / len(trade_returns) if trade_returns else None,
        "exposure": days_holding / days if days else 0.0,
        "curve": [round(v, 4) for v in curve[::step]] + ([round(final, 4)] if (days - 1) % step else []),
    }
    if detail:
        result["detail"] = {"equity": [round(v, 5) for v in curve], "fills": fills, "holding": bool(coin)}
    return result


def score(result: dict, rank_by: str) -> float:
    if rank_by == "calmar" and result["cagr"] is not None:  # 최대 낙폭 대비 연평균 수익
        return result["cagr"] / max(abs(result["mdd"]), 0.01)
    return result["total_return"]


def rank_strategies(candles: list[dict], fee_rate: float, rank_by: str = "return", bars_per_year: float = 365,
                    params: dict | None = None, warmup: int = WARMUP, detail: bool = False,
                    sell_cost: float = 0.0, strategies: dict | None = None, stop_loss: float = 0.0,
                    progress=None, tick=None) -> list[dict]:
    """모든 전략을 백테스트해서 순위대로 돌려준다. params: {전략이름: 파라미터}.
    strategies: 전략 목록 (기본은 코인·주식 공통 STRATEGIES, 주식은 STOCK_STRATEGIES). stop_loss: 모두에 같은 손절선 %.
    progress(done): 모든 전략을 통틀어 계산한 봉 수 (전략 수 × 봉 수까지)."""
    results = []
    bars = max(0, len(candles) - warmup)
    for k, (name, cls) in enumerate((strategies or STRATEGIES).items()):
        strategy = cls((params or {}).get(name))
        step = (lambda done, base=k * bars: progress(base + done)) if progress else None
        results.append({"name": name, "label": cls.label, "description": cls.description, "guide": cls.guide,
                        **simulate(strategy, candles, fee_rate, warmup, bars_per_year, detail, sell_cost, stop_loss,
                                   step, tick)})
    results.sort(key=lambda r: score(r, rank_by), reverse=True)
    for rank, r in enumerate(results, 1):
        r["rank"] = rank
    return results


def history_needed(strategies: dict | None = None) -> int:
    """전략들이 계획을 세우는 데 필요한 과거 봉 개수 중 가장 큰 것."""
    return max(cls.window for cls in (strategies or STRATEGIES).values())


def period_bars(tf_minutes: int, days: int) -> int:
    return days * 1440 // tf_minutes


def rank_period(candles: list[dict], bars: int, fee_rate: float, rank_by: str = "return",
                bars_per_year: float = 365, params: dict | None = None, sell_cost: float = 0.0,
                strategies: dict | None = None, stop_loss: float = 0.0, progress=None, tick=None) -> list[dict]:
    """최근 bars개 봉 동안만 굴려 본 순위 (전략 시뮬레이션). 그 앞의 봉은 지표 계산에만 쓴다."""
    history = min(history_needed(strategies), len(candles) - bars)
    if history < WARMUP:
        raise ValueError("이 기간을 시험하기엔 모아 둔 봉이 모자라요")
    return rank_strategies(candles[-(bars + history):], fee_rate, rank_by, bars_per_year, params,
                           warmup=history, detail=True, sell_cost=sell_cost, strategies=strategies, stop_loss=stop_loss,
                           progress=progress, tick=tick)
