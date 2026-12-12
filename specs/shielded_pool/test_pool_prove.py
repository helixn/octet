"""Wallet adapter contract for file-output and stdout-output local provers."""
import base64
import subprocess
import sys
from pathlib import Path

import pytest

# test_note_delivery.py (imported earlier by pytest) prepends app/vicecity to
# sys.path for its flat imports; that directory contains app.py, which would
# shadow the `app` package here ("'app' is not a package"). Re-pin the repo
# root in front of the flat-import directory before importing the package.
_ROOT = Path(__file__).resolve().parents[2]
_APP = str(_ROOT / "app" / "vicecity")
while str(_ROOT) in sys.path:
    sys.path.remove(str(_ROOT))
sys.path.insert(0, str(_ROOT))
if _APP in sys.path and sys.path.index(_APP) < sys.path.index(str(_ROOT)):
    sys.path.remove(_APP)
    sys.path.insert(1, _APP)

from app.vicecity import pool_prove  # noqa: E402


@pytest.mark.parametrize("native", [True, False], ids=["vc-payment-proof", "vc-pool-prove"])
def test_invokes_local_prover_and_returns_canonical_receipt(tmp_path, monkeypatch, native):
    exe = tmp_path / ("vc-payment-proof.exe" if native else "vc-pool-prove.exe")
    exe.touch()
    monkeypatch.setenv("VC_POOL_PROVER", str(exe))
    payment = bytes(284)
    witness = b"synthetic input"
    receipt = bytes(range(32))

    def run(args, **options):
        assert args[0] == exe
        assert options["check"] and options["timeout"] > 0
        if native:
            _, command, pay, wit, output = args
            assert command == "prove"
            output.write_bytes(receipt)
            stdout = b"proof generated"
        else:
            _, pay, wit = args
            stdout = base64.b64encode(receipt) + b"\n"
        assert pay.read_bytes() == payment
        assert wit.read_bytes() == witness
        return subprocess.CompletedProcess(args, 0, stdout=stdout)

    monkeypatch.setattr(subprocess, "run", run)
    assert pool_prove.prove(payment, witness) == base64.b64encode(receipt).decode()


def test_unavailable_configured_prover_fails_before_process_creation(tmp_path, monkeypatch):
    monkeypatch.setenv("VC_POOL_PROVER", str(tmp_path / "absent"))
    assert not pool_prove.available()
    with pytest.raises(ValueError) as error:
        pool_prove.prove(bytes(284), b"synthetic input")
    assert str(error.value) == pool_prove.UNAVAILABLE


# ---------------------------------------------------------------- SSH-транспорт

REMOTE_DIR = "/tmp/vc-proof-42"
EXE_PATH = "/home/alex/vc pro/vc-payment-proof"   # пробел в пути проверяет кавычки


def _ssh_runner(receipt: bytes, calls: list):
    """Поддельный subprocess.run для последовательности ssh/scp-вызовов."""

    def run(args, **options):
        args = [str(item) for item in args]
        calls.append((args, options))
        assert "BatchMode=yes" in args and "ConnectTimeout=10" in args
        assert options["capture_output"]
        if args[0] == "ssh":
            assert "-p" in args and args[args.index("-p") + 1] == "2222"
            assert args[-2] == "alex@192.168.8.113"
            command = args[-1]
            if "mktemp" in command:
                assert options["check"]
                assert options["timeout"] == 60
                return subprocess.CompletedProcess(args, 0, stdout=f"{REMOTE_DIR}\n".encode())
            if "trap" in command:
                assert options["timeout"] == 60
                assert f"trap 'rm -rf \"$d\"' EXIT" in command
                assert REMOTE_DIR in command
                return subprocess.CompletedProcess(args, 0, stdout=b"")
            assert options["check"]
            assert options["timeout"] == 3600
            assert f"prove {pool_prove.shlex.quote(REMOTE_DIR + '/payment.bin')}" in command
            assert shlex_quoted_exe in command
            return subprocess.CompletedProcess(args, 0, stdout=b"proof generated")
        assert args[0] == "scp"
        assert "-P" in args and args[args.index("-P") + 1] == "2222"
        assert options["timeout"] == 60
        source, destination = args[-2], args[-1]
        if source.startswith("alex@"):
            # Обратная передача: «сервер» отдаёт receipt в локальный временный каталог.
            assert source == f"alex@192.168.8.113:{REMOTE_DIR}/receipt.bin"
            Path(destination).write_bytes(receipt)
        else:
            # Исходящая передача: проверка содержимого и адреса назначения.
            assert options["check"]
            assert destination == f"alex@192.168.8.113:{REMOTE_DIR}/{Path(source).name}"
            uploaded[Path(source).name] = Path(source).read_bytes()
        return subprocess.CompletedProcess(args, 0, stdout=b"")

    shlex_quoted_exe = pool_prove.shlex.quote(EXE_PATH)
    uploaded: dict[str, bytes] = {}
    run.uploaded = uploaded
    return run


@pytest.mark.parametrize("spec", [
    f"ssh://alex@192.168.8.113:2222{EXE_PATH}",
])
def test_ssh_prove_uploads_proves_downloads_and_cleans_up(tmp_path, monkeypatch, capsys, spec):
    monkeypatch.setenv("VC_POOL_PROVER", spec)
    monkeypatch.setattr(pool_prove, "_ssh_warning_shown", False)
    payment, witness, receipt = bytes(284), b"synthetic input", bytes(range(48))
    calls: list = []
    runner = _ssh_runner(receipt, calls)
    monkeypatch.setattr(subprocess, "run", runner)

    encoded = pool_prove.prove(payment, witness)

    assert encoded == base64.b64encode(receipt).decode("ascii")
    # Данные ушли на сервер в неизменном виде.
    assert runner.uploaded["payment.bin"] == payment
    assert runner.uploaded["witness.bin"] == witness
    # Предупреждение о доверенном провайдере печатается один раз на процесс.
    assert pool_prove.prove(payment, witness) == encoded
    error = capsys.readouterr().err
    assert error.count("Внимание: доказательства строит удалённый провайдер") == 1
    assert "192.168.8.113" in error
    # Локальный временный каталог удалён вместе с копиями свидетельства.
    for args, _ in calls:
        if args[0] == "scp" and args[-2].endswith(".bin") and not args[-2].startswith("alex@"):
            assert not Path(args[-2]).parent.exists()


def test_ssh_plain_form_parses_host_and_absolute_path():
    prover = pool_prove._parse_ssh("alex@192.168.8.113:/home/alex/vc-payment-proof")
    assert prover.dest == "alex@192.168.8.113"
    assert prover.port is None
    assert prover.exe == "/home/alex/vc-payment-proof"
    assert prover.host == "192.168.8.113"


def test_ssh_url_form_parses_user_port_and_path():
    prover = pool_prove._parse_ssh(
        f"ssh://alex@192.168.8.113:2222{EXE_PATH}")
    assert prover.dest == "alex@192.168.8.113"
    assert prover.port == "2222"
    assert prover.exe == EXE_PATH


@pytest.mark.parametrize("spec", [
    r"C:\tools\vc-payment-proof.exe",           # обычный локальный путь
    r"C:\a@b\vc-payment-proof.exe",             # '@' в имени папки — не SSH
    "/opt/vc/vc-payment-proof",                 # абсолютный локальный путь
])
def test_local_paths_stay_on_file_protocol(spec):
    assert not pool_prove._is_ssh(spec)


@pytest.mark.parametrize("spec", [
    "ssh://alex@192.168.8.113:2222/opt/vc/vc-payment-proof",
    "alex@192.168.8.113:/opt/vc/vc-payment-proof",
])
def test_ssh_forms_are_detected(spec):
    assert pool_prove._is_ssh(spec)


def test_bad_ssh_spec_is_rejected():
    with pytest.raises(ValueError) as error:
        pool_prove._parse_ssh("ssh://alex@192.168.8.113:relative/path")
    assert str(error.value) == pool_prove.BAD_SSH


def test_ssh_available_uses_test_x_and_caches_result(monkeypatch):
    monkeypatch.setenv("VC_POOL_PROVER", "alex@192.168.8.113:/opt/vc/vc-payment-proof")
    pool_prove._available_cache.clear()
    calls: list = []

    def run(args, **options):
        args = [str(item) for item in args]
        calls.append((args, options))
        assert args[0] == "ssh" and args[-2] == "alex@192.168.8.113"
        assert args[-1] == "test -x /opt/vc/vc-payment-proof"
        assert options["timeout"] == 10
        return subprocess.CompletedProcess(args, 0, stdout=b"")

    monkeypatch.setattr(subprocess, "run", run)
    try:
        assert pool_prove.available()
        assert pool_prove.available()          # второй вызов берёт ответ из кеша
        assert len(calls) == 1
    finally:
        pool_prove._available_cache.clear()


def test_ssh_prover_failure_produces_russian_error(tmp_path, monkeypatch):
    monkeypatch.setenv("VC_POOL_PROVER", "ssh://alex@192.168.8.113:2222/opt/vc/vc-payment-proof")
    monkeypatch.setattr(pool_prove, "_ssh_warning_shown", True)

    def run(args, **options):
        args = [str(item) for item in args]
        if "mktemp" in args[-1]:
            raise subprocess.CalledProcessError(255, args)
        return subprocess.CompletedProcess(args, 0, stdout=b"")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(ValueError) as error:
        pool_prove.prove(bytes(284), b"synthetic input")
    assert "рабочий каталог" in str(error.value)
