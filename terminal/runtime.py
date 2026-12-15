"""Shared lifetime for the terminal engine and its SQLite databases."""

from contextlib import contextmanager
from pathlib import Path
import fcntl

from .capital import CapitalSettings
from .ema_chart import EmaChartStrategy
from .engine import Engine
from .level_hold import PROFILE as LEVEL_HOLD_PROFILE, LevelHoldStrategy
from .market import MarketFeed
from .price_action import PriceActionStrategy, risk_settings
from .protection import load_profiles
from .sercrypto import PROFILE as SERCRYPTO_PROFILE, RELATIVE_PROFILE, SerCryptoStrategy
from .strategy import PythonStrategy

PROJECT = Path(__file__).resolve().parent.parent
DEFAULT_DATA = PROJECT / "data"


class RuntimeInUse(RuntimeError):
    pass


@contextmanager
def running_terminal(data_dir=DEFAULT_DATA, *, mode="replay", provider=None, risk=None, record_quotes=True,
                     socket_factory=None, on_demand_depth=False, trade_horizon_seconds=None, trade_limit=None, avoid_funding=False,
                     trail_profit_third=False, entry_until_ms=None, strict_trade_deadline=False,
                     signal_grader=None, use_adaptive_protection=False):
    data_dir = Path(data_dir)
    data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    database = data_dir / f"{mode}-journal.sqlite3"
    market_database = data_dir / "bybit-market.sqlite3" if mode == "bybit" else None
    with (data_dir / f".{mode}.lock").open("a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeInUse("Торговый ассистент уже открыт или запущен из Konsole.") from exc
        if isinstance(provider, PriceActionStrategy):
            risk = risk or risk_settings()
        strategies = None
        if provider is None:
            strategies = {SERCRYPTO_PROFILE: lambda: SerCryptoStrategy(source=mode),
                          RELATIVE_PROFILE: lambda: SerCryptoStrategy(source=mode, ranking="relative")}
            if mode == "bybit":
                strategies[LEVEL_HOLD_PROFILE] = LevelHoldStrategy
                provider = LevelHoldStrategy()
            else:
                provider = PriceActionStrategy()
        market = MarketFeed(mode=mode, archive_path=market_database, archive_quotes=record_quotes,
                            socket_factory=socket_factory, history_sizes=getattr(provider, "timeframes", None),
                            on_demand_depth=on_demand_depth)
        if isinstance(provider, (PriceActionStrategy, EmaChartStrategy)):
            if trade_horizon_seconds is None:
                trade_horizon_seconds = provider.holding_seconds
                strict_trade_deadline = True
                avoid_funding = mode == "bybit"
        profiles = load_profiles() if use_adaptive_protection and not trail_profit_third else None
        engine = Engine(market, database, provider=provider, risk=risk, capital=CapitalSettings(),
                        continuous=isinstance(provider, (PythonStrategy, PriceActionStrategy, EmaChartStrategy)),
                        trade_horizon_seconds=trade_horizon_seconds, trade_limit=trade_limit,
                        avoid_funding=avoid_funding, trail_profit_third=trail_profit_third,
                        entry_until_ms=entry_until_ms, strict_trade_deadline=strict_trade_deadline,
                        signal_grader=signal_grader, protection_profiles=profiles, strategy_factories=strategies)
        try:
            market.start()
            engine.start()
            yield market, engine
        finally:
            engine.close()
            market.stop()
