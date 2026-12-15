"""Store the web model credential in the desktop Secret Service."""

import subprocess
from urllib.parse import urlsplit


def _secret_tool(arguments, endpoint, *, key=""):
    try:
        return subprocess.run(
            ["secret-tool", *arguments, "application", "local.trading.Assistant", "endpoint", endpoint],
            input=key.encode("ascii"), capture_output=True, timeout=20,
        )
    except FileNotFoundError:
        raise OSError("Для хранилища ключей нужен secret-tool из пакета libsecret.") from None
    except (OSError, subprocess.TimeoutExpired):
        raise OSError("Системное хранилище ключей недоступно. Проверь, что оно разблокировано.") from None


def load_api_key(endpoint):
    result = _secret_tool(["lookup"], endpoint)
    if result.returncode == 0:
        return result.stdout.decode("ascii", errors="replace")
    if result.returncode == 1 and not result.stderr:
        return ""
    raise OSError("Не удалось прочитать ключ из системного хранилища.")


def save_api_key(endpoint, key):
    label = f"Торговый ассистент · {urlsplit(endpoint).hostname}"
    result = _secret_tool(["store", f"--label={label}"], endpoint, key=key)
    if result.returncode != 0:
        raise OSError("Не удалось сохранить API-ключ в системном хранилище.")
