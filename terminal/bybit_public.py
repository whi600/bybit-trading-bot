"""Read public Bybit market settings without private account access."""

import json
from subprocess import CalledProcessError, run
from urllib.parse import urlencode

from .capital import Lot

MARKET_API = "https://api.bybit.com/v5/market/"


def public(endpoint, **params):
    url = MARKET_API + endpoint + "?" + urlencode(params)
    try:
        response = run(["curl", "-fsS", "--connect-timeout", "4", "--max-time", "8",
                        "--retry", "2", "--retry-all-errors", "--retry-delay", "1", url],
                       check=True, capture_output=True)
    except CalledProcessError as exc:
        raise ConnectionError(f"Bybit {endpoint}: {exc.stderr.decode(errors='replace').strip()[:160]}") from exc
    result = json.loads(response.stdout)
    if result["retCode"]:
        raise ConnectionError(f"Bybit {endpoint}: {result['retCode']} {result['retMsg']}")
    return result


def instrument_lot(category, symbol):
    instruments = public("instruments-info", category=category, symbol=symbol)["result"]["list"]
    instrument = next((row for row in instruments if row["symbol"] == symbol), None)
    if instrument is None:
        raise ValueError(f"Bybit не вернул параметры инструмента {symbol}")
    tiers = ()
    if category == "linear":
        tiers = public("risk-limit", category=category, symbol=symbol)["result"]["list"]
        tiers = [row for row in tiers if row["symbol"] == symbol]
        if not tiers:
            raise ValueError(f"Bybit не вернул маржинальные параметры {symbol}")
    return Lot.from_bybit(category, instrument, tiers)
