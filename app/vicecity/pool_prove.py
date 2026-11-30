"""Локальный генератор доказательств Tier-3 пула (мост к внешнему prover'у).

Гостевая программа risc0 собирается только под Linux (risc0-zkvm не
компилируется под Windows — см. vice_core::proof), поэтому модуль устроен
как мост: сначала ищем готовый исполняемый генератор, иначе сообщаем, что
он ещё не установлен. Порядок поиска:

1. VC_POOL_PROVER — явный путь к vc-pool-prove.exe;
2. dist/vc-pool-prove.exe (рядом с dist/miners — сборка M0-б);
3. WSL (wsl.exe --cd <репозиторий> bash specs/shielded_pool/run_proof.sh) —
   контракт запуска появится вместе с реальным бэкендом после спайка M0-б,
   сейчас заведомо выключен.

prove(payment, witness) возвращает receipt в каноническом base64 (кодек
zkvm, см. vice_core::proof). Пока AVAILABLE == False функция бросает
ValueError с русским сообщением — GUI показывает его в статусе. Живой
тест M2-б подменяет prove фиктивной выдачей ("AAAA") и запускает ноду с
--dev-pool-no-verify: в этом режиме нода читает только журнал платежа и
полностью игнорирует байты receipt (NodeState::pool_verify).
"""
from __future__ import annotations

import base64
import os
import subprocess
import tempfile
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parents[1]

UNAVAILABLE = "Локальный генератор доказательств ещё не установлен (M0-б)."


def _locate() -> str | None:
    """Путь к собранному vc-pool-prove.exe или None (генератора нет)."""
    env = os.environ.get("VC_POOL_PROVER", "").strip()
    if env and Path(env).is_file():
        return env
    for candidate in (_ROOT / "dist" / "vc-pool-prove.exe",
                      _ROOT / "dist" / "miners" / "vc-pool-prove.exe"):
        if candidate.is_file():
            return str(candidate)
    return None


def _available() -> bool:
    return _locate() is not None


# Для текущей сборки генератора нигде нет: False, пока M0-б не принесёт exe.
AVAILABLE = _available()


def prove(payment: bytes, witness: bytes) -> str:
    """Доказательство для 284-байтного журнала; receipt — base64 (zkvm-кодек).

    Бросает ValueError с русским сообщением, когда генератор не установлен.
    Вызывать из фонового потока GUI (генерация длительная)."""
    if len(payment) != 284:
        raise ValueError("Журнал платежа должен занимать ровно 284 байта.")
    exe = _locate()
    if not AVAILABLE or exe is None:
        raise ValueError(UNAVAILABLE)
    # Контракт M0-б: payment/witness файлами, receipt в stdout. Пока бэкенд
    # не собран, сюда попасть нельзя (AVAILABLE остаётся False).
    with tempfile.TemporaryDirectory(prefix="vc_proof_") as work:
        pay_file, wit_file = Path(work) / "payment.bin", Path(work) / "witness.bin"
        pay_file.write_bytes(bytes(payment))
        wit_file.write_bytes(bytes(witness))
        done = subprocess.run([exe, str(pay_file), str(wit_file)],
                              capture_output=True, text=True, timeout=3600)
    if done.returncode != 0:
        raise ValueError("Генератор доказательств завершился с ошибкой: "
                         + (done.stderr.strip() or done.stdout.strip()
                            or f"код {done.returncode}"))
    receipt = done.stdout.strip()
    base64.b64decode(receipt, validate=True)  # каноничность проверит нода
    return receipt
