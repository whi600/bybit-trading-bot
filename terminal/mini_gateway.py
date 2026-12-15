"""Publish the local private Mini App with localhost.run and refresh its Telegram menu."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
from subprocess import Popen, PIPE
from tempfile import NamedTemporaryFile
from time import sleep

import requests

from .miniapp import MINI_PORT, mini_launch_url
from .runtime import DEFAULT_DATA, PROJECT
from .secret_store import load_api_key
from .telegram_bot import STATE_FILE
from .telegram_transport import API_ORIGIN, BotState, TelegramAPI, TelegramError


def publish(directory, origin):
    gateway = directory / ".mini"
    with NamedTemporaryFile("w", encoding="utf-8", dir=gateway, delete=False) as stream:
        stream.write(origin + "\n")
    os.replace(stream.name, gateway / "origin")
    for _ in range(8):
        try:
            with ThreadPoolExecutor(max_workers=3) as probes:
                options = {"timeout": (4, 6), "allow_redirects": False}
                page_check = probes.submit(requests.get, origin + "/", **options)
                auth_check = probes.submit(requests.get, origin + "/api/status", **options)
                http_check = probes.submit(requests.get, origin.replace("https:", "http:", 1) + "/",
                                           headers={"X-Forwarded-Proto": "https"}, **options)
                page, private, insecure = (probe.result() for probe in (page_check, auth_check, http_check))
            if (page.status_code == 200 and "data-mini" in page.text and private.status_code == 401
                    and insecure.status_code == 403):
                break
        except requests.RequestException:
            pass
        sleep(2)
    else:
        raise RuntimeError("Внешняя проверка HTTPS и защиты терминала не прошла.")

    state = BotState(directory / STATE_FILE)
    try:
        owner = state.owner
    finally:
        state.close()
    if owner is None:
        raise RuntimeError("В Telegram ещё нет привязанного личного чата.")
    api = TelegramAPI(load_api_key(API_ORIGIN))
    button = {"type": "web_app", "text": "Терминал", "web_app": {"url": mini_launch_url(origin, PROJECT / "dist")}}
    target = {"chat_id": owner}
    try:
        api.call("setChatMenuButton", body={**target, "menu_button": button})
        if api.call("getChatMenuButton", body=target) != button:
            raise RuntimeError("Telegram не подтвердил кнопку мини-приложения.")
    finally:
        api.close()
    print("HTTPS проверен, Telegram подтвердил кнопку «Терминал» в личном чате.", flush=True)


def serve(directory, port):
    gateway = directory / ".mini"
    known_hosts = gateway / "known_hosts"
    identity = gateway / "gateway_ed25519"
    destination = ["-i", str(identity), "localhost.run"] if identity.is_file() else ["nokey@localhost.run"]
    ssh = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o",
           f"UserKnownHostsFile={known_hosts}", "-o", "GlobalKnownHostsFile=/dev/null", "-o", "IdentitiesOnly=yes",
           "-o", "IdentityAgent=none", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=20", "-o",
           "ExitOnForwardFailure=yes", "-R", f"80:127.0.0.1:{port}", *destination, "--", "--output",
           "json", "--inject-http-proxy-headers"]
    published = None
    with Popen(ssh, stdout=PIPE, text=True) as tunnel:
        try:
            for line in tunnel.stdout:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if event.get("type") != "run.localhost.tunnel.registered":
                    continue
                host = event.get("data", {}).get("address", "")
                if not re.fullmatch(r"[a-z0-9-]{1,63}\.app\.lhr\.life", host):
                    raise RuntimeError("HTTPS-туннель выдал неожиданный адрес.")
                origin = f"https://{host}"
                launch = mini_launch_url(origin, PROJECT / "dist")
                if launch != published:
                    publish(directory, origin)
                    published = launch
        finally:
            if tunnel.poll() is None:
                tunnel.terminate()
    raise RuntimeError("SSH-туннель закрылся.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=MINI_PORT)
    args = parser.parse_args()
    try:
        serve(DEFAULT_DATA.resolve(), args.port)
    except (RuntimeError, OSError, TelegramError) as exc:
        parser.exit(1, f"Мини-терминал: {exc}\n")


if __name__ == "__main__":
    main()
