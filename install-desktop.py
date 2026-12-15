#!/usr/bin/env python3
"""Register the native app in the user's Linux application menu."""

import argparse
import shutil
import subprocess
import sys
from os import environ
from pathlib import Path
from tempfile import NamedTemporaryFile

APP_ID = "local.trading.Assistant"
ROOT = Path(__file__).resolve().parent


def desktop_string(text):
    return str(text).replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")


def exec_quote(text):
    escaped = "".join("\\" + char if char in '\\"`$' else char for char in str(text))
    return desktop_string('"' + escaped.replace("%", "%%") + '"')


def _replace(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, prefix=".trading-", delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(payload)
    try:
        temporary.chmod(0o644)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _check_qt(install_dependencies):
    try:
        from PySide6 import QtWidgets  # noqa: F401
    except ImportError:
        if not install_dependencies or not shutil.which("dnf"):
            return False
        subprocess.run(["sudo", "dnf", "install", "python3-pyside6"], check=True)
        probe = subprocess.run([sys.executable, "-c", "from PySide6 import QtWidgets"], check=False)
        return probe.returncode == 0
    return True


def main():
    parser = argparse.ArgumentParser(description="Установить «Торговый ассистент» в меню KDE.")
    parser.add_argument("--with-dependencies", action="store_true", help="на Fedora предложить установку PySide6 при необходимости")
    args = parser.parse_args()
    try:
        if not _check_qt(args.with_dependencies):
            parser.exit(1, "Нужен PySide6. На Fedora запусти: python3 install-desktop.py --with-dependencies\n")
        if not (ROOT / "terminal" / "desktop.py").is_file():
            parser.exit(1, "Файлы приложения не найдены рядом с установщиком.\n")
        data_home = Path(environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
        if not data_home.is_absolute():
            data_home = Path.home() / ".local" / "share"
        entry = data_home / "applications" / f"{APP_ID}.desktop"
        icon = data_home / "icons" / "hicolor" / "256x256" / "apps" / f"{APP_ID}.png"
        executable = " ".join(exec_quote(x) for x in (sys.executable, "-m", "terminal.desktop"))
        bybit = f"{executable} --mode bybit"
        text = ("[Desktop Entry]\nType=Application\nName=Торговый ассистент\n"
                "Comment=BTC, ETH и виртуальные сделки\n"
                f"Exec={executable}\nPath={desktop_string(ROOT)}\n"
                f"Icon={APP_ID}\nStartupWMClass={APP_ID}\nTerminal=false\nStartupNotify=true\n"
                "Categories=Office;Finance;\nKeywords=BTC;ETH;Bybit;Торговля;\nActions=Bybit;\n\n"
                f"[Desktop Action Bybit]\nName=Открыть Bybit\nExec={bybit}\n")
        _replace(icon, (ROOT / "assets" / "app-icon.png").read_bytes())
        _replace(entry, text.encode("utf-8"))
    except (OSError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"Не удалось установить приложение: {exc}\n")
    print("Установлено. Открой «Торговый ассистент» в меню приложений KDE.")
    print(entry)


if __name__ == "__main__":
    main()
