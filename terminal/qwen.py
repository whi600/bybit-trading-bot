"""Run a local Qwen model and turn its bounded output into virtual scenarios."""

from __future__ import annotations

import fcntl
import json
import os
import secrets
import socket
import subprocess
import threading
import time
from pathlib import Path
from urllib.error import URLError
from urllib.request import ProxyHandler, Request, build_opener

from .bridge import _NoRedirect
from .model_provider import FORECAST_TASK, GRADING_TASK, MarketModelProvider, structured_output_format
from .qwen_assets import local_files

MODEL_NAME = "Qwen3.5‑9B · Q4_K_M"
MODEL_VERSION = "Qwen3.5-9B/Q4_K_M@2dcd842"
MAX_RESPONSE = 64 * 1024


class LlamaServer:
    def __init__(self, model_dir: Path):
        self.directory = model_dir
        self.executable, self.weights = local_files(model_dir)
        self._process = None
        self._lease = None
        self._base_url = ""
        self._closed = False
        self._lock = threading.Lock()
        self._key = secrets.token_urlsafe(24)
        self._opener = build_opener(ProxyHandler({}), _NoRedirect())

    def _spawn(self):
        with self._lock:
            if self._closed:
                raise RuntimeError("Сервис Qwen остановлен.")
            if self._process is not None and self._process.poll() is None:
                return
            if self._lease is None:
                lease = (self.directory / ".llama-session.lock").open("a+b")
                try:
                    fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as exc:
                    lease.close()
                    raise RuntimeError("Qwen уже загружена в другом окне. Закрой его перед запуском новой модели.") from exc
                self._lease = lease
            try:
                with socket.socket() as listener:
                    listener.bind(("127.0.0.1", 0))
                    port = listener.getsockname()[1]
                env = {**os.environ, "LLAMA_API_KEY": self._key, "LD_LIBRARY_PATH": str(self.executable.parent)}
                cpu_count = min(6, len(os.sched_getaffinity(0)))
                with (self.directory / "llama.log").open("wb") as log:
                    self._process = subprocess.Popen(
                        [str(self.executable), "--model", str(self.weights), "--host", "127.0.0.1", "--port", str(port),
                         "--ctx-size", "4096", "--parallel", "1", "--threads", str(cpu_count), "--gpu-layers", "0",
                         "--reasoning", "off", "--no-webui"],
                        stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, env=env,
                    )
                self._base_url = f"http://127.0.0.1:{port}"
            except OSError:
                self._lease.close()
                self._lease = None
                raise

    def _request(self, path, timeout, payload=None):
        headers = {"Authorization": f"Bearer {self._key}"}
        body = None
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = Request(self._base_url + path, data=body, headers=headers)
        with self._opener.open(request, timeout=timeout) as response:
            data = response.read(MAX_RESPONSE + 1)
        if len(data) > MAX_RESPONSE:
            raise ValueError("Ответ Qwen превышает допустимый размер.")
        return json.loads(data)

    def warm(self, timeout=65.0):
        end = time.monotonic() + timeout
        self._spawn()
        while (remaining := end - time.monotonic()) > 0:
            with self._lock:
                if self._closed or self._process.poll() is not None:
                    raise RuntimeError("llama.cpp остановился. Подробности в data/model/llama.log.")
            try:
                response = self._request("/health", min(remaining, .8))
                if response.get("status") == "ok":
                    return
            except (OSError, URLError):
                time.sleep(min(remaining, .25))
        raise TimeoutError("Qwen не успела загрузиться.")

    def complete(self, messages, schema) -> dict:
        started = time.monotonic()
        self.warm(timeout=45)
        remaining = 95 - (time.monotonic() - started)
        try:
            result = self._request("/v1/chat/completions", remaining, {
                "messages": messages,
                "model": self.weights.name,
                "temperature": 0,
                "max_tokens": 360,
                "chat_template_kwargs": {"enable_thinking": False},
                "response_format": structured_output_format(schema),
            })
            choice = result["choices"][0]
            if choice.get("finish_reason") != "stop":
                raise ValueError("Qwen не завершила ответ в отведённом размере.")
            return json.loads(choice["message"]["content"])
        except (URLError, json.JSONDecodeError, KeyError, TypeError, IndexError) as exc:
            raise ValueError("Qwen не вернула пригодный структурированный ответ.") from exc

    def close(self):
        with self._lock:
            self._closed = True
            try:
                if self._process is not None and self._process.poll() is None:
                    self._process.terminate()
                    try:
                        self._process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        self._process.kill()
                        self._process.wait()
            finally:
                if self._lease is not None:
                    self._lease.close()
                    self._lease = None


class QwenProvider(MarketModelProvider):
    name = MODEL_NAME
    reference_limit = 2
    compact_optional_fields = True
    instructions = f"{GRADING_TASK}\n{FORECAST_TASK}\nПиши reason до 6 слов."

    def __init__(self, runner, *, risk, knowledge):
        super().__init__(runner, risk=risk, knowledge=knowledge, name=MODEL_NAME, model_version=MODEL_VERSION)
