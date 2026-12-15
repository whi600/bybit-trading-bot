"""Start the headless Telegram terminal on the hosting provider's assigned port."""

import os

from terminal.miniapp import mini_url
from terminal.runtime import DEFAULT_DATA
from terminal.telegram_bot import serve


def main():
    os.umask(0o077)
    if not os.environ.get("TELEGRAM_BOT_TOKEN", "").strip():
        token_file = DEFAULT_DATA / ".telegram-token"
        token_file.chmod(0o600)
        os.environ["TELEGRAM_BOT_TOKEN"] = token_file.read_text(encoding="ascii").strip()
    if not os.environ.get("TRADING_API_ORIGIN", "").strip():
        os.environ["TRADING_API_ORIGIN"] = mini_url(DEFAULT_DATA)
    port = int(os.environ["SERVER_PORT"])
    return serve(DEFAULT_DATA, "bybit", port, headless=True, mini_bind="0.0.0.0", on_demand_depth=True)


if __name__ == "__main__":
    raise SystemExit(main())
