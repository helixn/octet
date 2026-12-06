"""Локальная генерация STARK для закрытого пула VC.

VC_POOL_PROVER задаёт путь к исполняемому файлу. В поставке кошелька
построитель также может лежать рядом с ViceCity.exe или в каталоге miners.
Штатный vc-payment-proof принимает команду prove и записывает бинарный
receipt. Обёртки vc-pool-prove принимают два файла и выдают receipt в base64.
"""
from __future__ import annotations

import base64
import os
import subprocess
import sys
import tempfile
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
UNAVAILABLE = ("Локальный построитель STARK не найден. Укажите путь к "
               "vc-payment-proof или vc-pool-prove в VC_POOL_PROVER.")


def _locate() -> Path | None:
    configured = os.environ.get("VC_POOL_PROVER", "").strip()
    if configured:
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
    return _locate() is not None


def prove(payment: bytes, witness: bytes) -> str:
    """Построить receipt локально и вернуть его в каноническом base64."""
    if len(payment) != 284:
        raise ValueError("Журнал платежа должен занимать ровно 284 байта.")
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
