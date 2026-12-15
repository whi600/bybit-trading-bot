"""Install verified, local Qwen assets without root access."""

from __future__ import annotations

import fcntl
import hashlib
import os
import platform
import shutil
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.request import Request, urlopen


@dataclass(frozen=True)
class Asset:
    name: str
    url: str
    size: int
    sha256: str


WEIGHTS = Asset(
    "Qwen_Qwen3.5-9B-Q4_K_M.gguf",
    "https://huggingface.co/bartowski/Qwen_Qwen3.5-9B-GGUF/resolve/2dcd842c59ea5eb119267064550a7a4c592b16c3/"
    "Qwen_Qwen3.5-9B-Q4_K_M.gguf",
    6_169_341_984,
    "d784ce9eda1a5a7b51e8f705a9e6310844bf4f173654d115823c775fdea56d43",
)
RUNTIME = Asset(
    "llama-b9840-bin-ubuntu-x64.tar.gz",
    "https://github.com/ggml-org/llama.cpp/releases/download/b9840/llama-b9840-bin-ubuntu-x64.tar.gz",
    15_837_010,
    "7a8a02089076eb6bd86e6a5d23ea99b91ce0d13f8d43b01fa3ad5aa4e02e7e92",
)


def _checksum(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def download(asset: Asset, root: Path, progress=print) -> Path:
    target = root / asset.name
    if target.is_file():
        if target.stat().st_size == asset.size and _checksum(target) == asset.sha256:
            return target
        raise ValueError(f"Файл {target.name} уже существует и не совпадает с выбранной версией.")
    partial = root / f"{asset.name}.part"
    size = partial.stat().st_size if partial.is_file() else 0
    if size > asset.size:
        raise ValueError(f"Незавершённый файл {partial.name} больше допустимого размера.")
    if shutil.disk_usage(root).free < asset.size - size:
        raise OSError(f"Недостаточно места для {asset.name}.")
    if size < asset.size:
        request = Request(asset.url, headers={"Range": f"bytes={size}-"} if size else {})
        with urlopen(request, timeout=30) as response:
            if size and response.status == 200:
                size = 0
            elif size and (response.status != 206 or not response.headers.get("Content-Range", "").startswith(f"bytes {size}-")):
                raise OSError("Сервер не подтвердил возобновление загрузки.")
            if shutil.disk_usage(root).free + (partial.stat().st_size if size == 0 and partial.exists() else 0) < asset.size - size:
                raise OSError(f"Недостаточно места для {asset.name}.")
            last = -1
            with partial.open("ab" if size else "wb") as out:
                while chunk := response.read(1024 * 1024):
                    size += len(chunk)
                    if size > asset.size:
                        raise OSError("Сервер прислал больше данных, чем ожидалось.")
                    out.write(chunk)
                    percent = size * 100 // asset.size
                    if percent != last:
                        progress(f"{asset.name} · {percent}%")
                        last = percent
    if size != asset.size:
        raise OSError("Загрузка прервана. Повторный запуск продолжит её с сохранённого места.")
    progress(f"Проверяем контрольную сумму {asset.name}.")
    if _checksum(partial) != asset.sha256:
        partial.unlink()
        raise ValueError("Контрольная сумма скачанного файла не совпала. Запусти загрузку повторно.")
    partial.replace(target)
    return target


def _bundled_executable(root: Path) -> Path | None:
    candidates = sorted((root / "llama-b9840").rglob("llama-server"))
    return next((candidate for candidate in candidates if candidate.is_file() and os.access(candidate, os.X_OK)), None)


def ready(root: Path) -> bool:
    marker = root / ".qwen35-9b-verified"
    weights = root / WEIGHTS.name
    return marker.is_file() and weights.is_file() and weights.stat().st_size == WEIGHTS.size and _bundled_executable(root) is not None


def local_files(root: Path) -> tuple[Path, Path]:
    executable = _bundled_executable(root)
    if not ready(root) or not executable:
        raise FileNotFoundError("Сначала скачай Qwen в настройках ассистента.")
    return executable, root / WEIGHTS.name


def prepare(root: Path, progress=print) -> None:
    if platform.system() != "Linux" or platform.machine() != "x86_64":
        raise ValueError("Автоустановка модели рассчитана на Linux x86_64.")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (root / ".download.lock").open("a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("Загрузка модели уже идёт в другом окне.") from exc
        if ready(root):
            progress("Qwen3.5‑9B уже установлена.")
            return
        target = root / "llama-b9840"
        if _bundled_executable(root) is None:
            archive = download(RUNTIME, root, progress)
            with tempfile.TemporaryDirectory(dir=root, prefix=".llama-") as temp:
                staged = Path(temp) / "bundle"
                with tarfile.open(archive, "r:gz") as bundle:
                    bundle.extractall(staged, filter="data")
                if target.exists():
                    raise OSError(f"Папка {target} уже существует, но в ней нет рабочего llama-server.")
                staged.rename(target)
            if _bundled_executable(root) is None:
                raise OSError("В архиве llama.cpp не найден исполняемый llama-server.")
        download(WEIGHTS, root, progress)
        (root / ".qwen35-9b-verified").write_text(WEIGHTS.sha256 + "\n", encoding="ascii")
        progress("Qwen3.5‑9B и llama.cpp готовы к тесту.")
