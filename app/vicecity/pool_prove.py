"""Генерация STARK для закрытого пула VC: локально или по SSH.

VC_POOL_PROVER задаёт путь к исполняемому файлу либо адрес SSH-провайдера
доказательств: `ssh://[user@]host[:port]/абсолютный/путь` или форму
`user@host:/абсолютный/путь`. В поставке кошелька построитель также может
лежать рядом с ViceCity.exe или в каталоге miners.
Штатный vc-payment-proof принимает команду prove и записывает бинарный
receipt. Обёртки vc-pool-prove принимают два файла и выдают receipt в base64.
SSH-транспорт передаёт свидетельство на чужую машину целиком — см.
PROVER_REMOTE_WARNING. Генерация работает только на Linux, поэтому на
Windows SSH — штатный способ достроить доказательство на своей машине сети.
"""
from __future__ import annotations

import base64
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
UNAVAILABLE = ("Локальный построитель STARK не найден. Укажите путь к "
               "vc-payment-proof или vc-pool-prove в VC_POOL_PROVER.")
BAD_SSH = ("Некорректный SSH-адрес провайдера в VC_POOL_PROVER. Формат: "
           "ssh://[user@]host[:port]/абсолютный/путь или user@host:/абсолютный/путь.")
# Явное предупреждение о границе приватности: провайдер видит всё свидетельство.
PROVER_REMOTE_WARNING = (
    "Внимание: доказательства строит удалённый провайдер {host}. Он видит "
    "свидетельство (nk, суммы, раскрытия) и может связать платёж с вами. "
    "Используйте только машины владельца.")
SSH_SETUP_TIMEOUT = 60      # подготовка каталога, передача файлов, проверка доступности
SSH_PROVE_TIMEOUT = 3600    # само построение — как у локального генератора
AVAILABLE_TTL = 300.0       # кеш available(), чтобы GUI не дёргал ssh и диск на каждый кадр

_ssh_warning_shown = False
_available_cache: dict[str, tuple[float, bool]] = {}

# Простая форма `user@host:/путь`: двоеточие раньше первого обратного слэша,
# '@' раньше двоеточия. Диск Windows вида C:\папка\файл не подходит: там
# двоеточие идёт до '@' и до absolute-пути на сервере.
_SSH_PLAIN_RE = re.compile(r"^(?P<dest>[^:/\\@\s]+@[^:/\\@\s]+):(?P<path>/.*)$")


@dataclass(frozen=True)
class _SshProver:
    """Разобранное значение VC_POOL_PROVER для SSH-режима."""
    dest: str            # user@host либо host — как их понимает ssh/scp
    port: str | None     # строка для флагов -p/-P либо None (порт по умолчанию)
    exe: str             # абсолютный путь бинарника на сервере

    @property
    def host(self) -> str:
        return self.dest.rsplit("@", 1)[-1]


def _is_ssh(spec: str) -> bool:
    """Принадлежит ли значение VC_POOL_PROVER SSH-форме."""
    return spec.startswith("ssh://") or bool(_SSH_PLAIN_RE.match(spec))


def _parse_ssh(spec: str) -> _SshProver:
    """Разобрать ssh://[user@]host[:port]/путь или user@host:/путь."""
    if spec.startswith("ssh://"):
        rest = spec[len("ssh://"):]
        slash = rest.find("/")
        if slash < 0:
            raise ValueError(BAD_SSH)
        authority, exe = rest[:slash], rest[slash:]
        user, _, hostport = authority.rpartition("@")
        if ":" in hostport:
            host, _, port = hostport.partition(":")
            if not port.isdigit():
                raise ValueError(BAD_SSH)
        else:
            host, port = hostport, None
        dest = f"{user}@{host}" if user else host
    else:
        match = _SSH_PLAIN_RE.match(spec)
        if not match:
            raise ValueError(BAD_SSH)
        dest, exe, port = match.group("dest"), match.group("path"), None
    if not dest or not exe.startswith("/"):
        raise ValueError(BAD_SSH)
    return _SshProver(dest=dest, port=port, exe=exe)


def _ssh_args(prover: _SshProver, command: str) -> list[str]:
    # Список аргументов без оболочки: сам текст команды уходит на сервер как есть.
    args = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
    if prover.port:
        args += ["-p", prover.port]
    return args + [prover.dest, command]


def _scp_args(prover: _SshProver, source: str, destination: str) -> list[str]:
    args = ["scp", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
    if prover.port:
        args += ["-P", prover.port]
    return args + [source, destination]


def _run(args: list[str], timeout: int, slow: str, failure: str) -> subprocess.CompletedProcess:
    """Вызвать ssh/scp и превратить любой сбой в русскую ValueError."""
    try:
        return subprocess.run(args, check=True, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise ValueError(slow) from None
    except (subprocess.CalledProcessError, OSError):
        raise ValueError(failure) from None


def _locate() -> Path | None:
    configured = os.environ.get("VC_POOL_PROVER", "").strip()
    if configured:
        if _is_ssh(configured):
            return None
        path = Path(configured)
        return path.resolve() if path.is_file() else None
    directory = (Path(sys.executable).parent if getattr(sys, "frozen", False)
                 else _ROOT / "dist")
    suffix = ".exe" if os.name == "nt" else ""
    for folder in (directory, directory / "miners"):
        for name in ("vc-payment-proof", "vc-pool-prove"):
            path = folder / (name + suffix)
            if path.is_file():
                return path
    return None


def available() -> bool:
    # Кеш с TTL: GUI дёргает available() часто, а проверять бинарник или
    # ходить по ssh на каждый кадр незачем.
    spec = os.environ.get("VC_POOL_PROVER", "").strip()
    now = time.monotonic()
    cached = _available_cache.get(spec)
    if cached and now - cached[0] < AVAILABLE_TTL:
        return cached[1]
    result = _probe(spec)
    _available_cache[spec] = (now, result)
    return result


def _probe(spec: str) -> bool:
    if _is_ssh(spec):
        try:
            prover = _parse_ssh(spec)
        except ValueError:
            return False
        command = f"test -x {shlex.quote(prover.exe)}"
        try:
            return subprocess.run(_ssh_args(prover, command),
                                  capture_output=True, timeout=10).returncode == 0
        except (subprocess.TimeoutExpired, OSError):
            return False
    if spec:
        return Path(spec).is_file()
    return _locate() is not None


def _prove_ssh(prover: _SshProver, payment: bytes, witness: bytes) -> str:
    """Построить receipt на сервере: scp в рабочий каталог, prove, scp обратно."""
    global _ssh_warning_shown
    if not _ssh_warning_shown:
        _ssh_warning_shown = True
        print(PROVER_REMOTE_WARNING.format(host=prover.host), file=sys.stderr, flush=True)
    with tempfile.TemporaryDirectory(prefix="vc_proof_ssh_") as work:
        directory = Path(work)
        pay_file = directory / "payment.bin"
        wit_file = directory / "witness.bin"
        receipt_file = directory / "receipt.bin"
        pay_file.write_bytes(payment)
        wit_file.write_bytes(witness)
        # Рабочий каталог создаёт сам сервер — mktemp -d выбирает уникальное имя.
        setup = _run(_ssh_args(prover, "mktemp -d"), SSH_SETUP_TIMEOUT,
                     "Сервер доказательств не ответил за отведённое время.",
                     "Не удалось создать рабочий каталог на сервере доказательств.")
        remote_dir = setup.stdout.decode("utf-8", "replace").strip()
        if not remote_dir.startswith("/"):
            raise ValueError("Сервер доказательств вернул некорректный путь рабочего каталога.")
        remote_pay = f"{remote_dir}/payment.bin"
        remote_wit = f"{remote_dir}/witness.bin"
        remote_receipt = f"{remote_dir}/receipt.bin"
        try:
            _run(_scp_args(prover, str(pay_file), f"{prover.dest}:{remote_pay}"), SSH_SETUP_TIMEOUT,
                 "Передача данных на сервер доказательств заняла слишком долго.",
                 "Не удалось передать платёж и свидетельство на сервер доказательств.")
            _run(_scp_args(prover, str(wit_file), f"{prover.dest}:{remote_wit}"), SSH_SETUP_TIMEOUT,
                 "Передача данных на сервер доказательств заняла слишком долго.",
                 "Не удалось передать платёж и свидетельство на сервер доказательств.")
            command = (f"set -e; {shlex.quote(prover.exe)} prove "
                       f"{shlex.quote(remote_pay)} {shlex.quote(remote_wit)} "
                       f"{shlex.quote(remote_receipt)}")
            _run(_ssh_args(prover, command), SSH_PROVE_TIMEOUT,
                 "Построение доказательства заняло больше часа.",
                 "Построитель на сервере доказательств завершился с ошибкой.")
            _run(_scp_args(prover, f"{prover.dest}:{remote_receipt}", str(receipt_file)), SSH_SETUP_TIMEOUT,
                 "Скачивание доказательства заняло слишком долго.",
                 "Сервер доказательств не вернул файл доказательства.")
        finally:
            # Каталог на сервере удаляется всегда: trap срабатывает при выходе
            # оболочки, а сама команда чистки вызывается в finally даже при отказе.
            cleanup = f"set -e; d={shlex.quote(remote_dir)}; trap 'rm -rf \"$d\"' EXIT; :"
            try:
                subprocess.run(_ssh_args(prover, cleanup),
                               capture_output=True, timeout=SSH_SETUP_TIMEOUT)
            except (subprocess.TimeoutExpired, OSError):
                pass  # хуже от неудачной чужой чистки не станет; каталог в /tmp
        if not receipt_file.is_file():
            raise ValueError("Построитель не создал файл доказательства.")
        receipt = receipt_file.read_bytes()
        if not receipt:
            raise ValueError("Построитель вернул пустое доказательство.")
        return base64.b64encode(receipt).decode("ascii")


def prove(payment: bytes, witness: bytes) -> str:
    """Построить receipt локально или на SSH-провайдере и вернуть в каноническом base64."""
    if len(payment) != 284:
        raise ValueError("Журнал платежа должен занимать ровно 284 байта.")
    spec = os.environ.get("VC_POOL_PROVER", "").strip()
    if _is_ssh(spec):
        return _prove_ssh(_parse_ssh(spec), payment, witness)
    exe = _locate()
    if exe is None:
        raise ValueError(UNAVAILABLE)
    with tempfile.TemporaryDirectory(prefix="vc_proof_") as work:
        directory = Path(work)
        pay_file = directory / "payment.bin"
        wit_file = directory / "witness.bin"
        receipt_file = directory / "receipt.bin"
        pay_file.write_bytes(payment)
        wit_file.write_bytes(witness)
        file_output = exe.stem.lower() == "vc-payment-proof"
        args = ([exe, "prove", pay_file, wit_file, receipt_file] if file_output
                else [exe, pay_file, wit_file])
        try:
            result = subprocess.run(args, check=True, capture_output=True, timeout=3600)
        except subprocess.TimeoutExpired:
            raise ValueError("Построение доказательства заняло больше часа.") from None
        except (subprocess.CalledProcessError, OSError):
            raise ValueError("Локальный построитель STARK завершился с ошибкой.") from None
        if file_output:
            if not receipt_file.is_file():
                raise ValueError("Построитель не создал файл доказательства.")
            receipt = receipt_file.read_bytes()
        else:
            try:
                receipt = base64.b64decode(result.stdout.strip(), validate=True)
            except ValueError:
                raise ValueError("Построитель вернул повреждённое доказательство.") from None
        if not receipt:
            raise ValueError("Построитель вернул пустое доказательство.")
        return base64.b64encode(receipt).decode("ascii")
