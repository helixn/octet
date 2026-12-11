"""CLI оператора биржи: ключи, выводы, резерв, аудит журнала.

Приватные ключи никогда не печатаются: gen-deposit-key показывает vk и адрес,
gen-hot-wallet пишет seed-файл (0600) и печатает только публичный ключ.

Запуск из корня репозитория:  python exchange/admin.py <команда>
или:                          python -m exchange.admin <команда>
"""
import argparse
import json
import os
import sqlite3
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

SEED_WARNING = ("ВНИМАНИЕ: сид hot-кошелька — единственный способ тратить USDT.\n"
                "Держите файл только на машине вывода, в бэкапе офлайн, никогда "
                "не копируйте в чаты/логи.")


def _read_seed(path):
    seed = bytes.fromhex(Path(path).read_text(encoding="utf-8").strip())
    if len(seed) != 32:
        raise SystemExit("Серд-файл биржи должен содержать 32 байта (64 hex-символа).")
    return seed


def _api(url, method, path, body=None, token_env="VC_EXCHANGE_ADMIN_TOKEN"):
    token = os.environ.get(token_env, "")
    if not token:
        raise SystemExit(f"Переменная {token_env} не задана — административный токен "
                         "в конфиг не кладём.")
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(
        url.rstrip("/") + path, data=data, method=method,
        headers={"Content-Type": "application/json", "X-Auth-Token": token})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            print(json.dumps(json.loads(response.read().decode("utf-8")),
                             ensure_ascii=False, indent=2))
    except urllib.error.HTTPError as error:
        raise SystemExit(f"Сервер ответил {error.code}: "
                         f"{error.read().decode('utf-8', 'replace')}")


def cmd_gen_deposit_key(args):
    from exchange.chains.vc_chain import commit_of_vk, derive_deposit_key, vc_address
    seed = _read_seed(args.seed_file)
    vk, _sk = derive_deposit_key(seed, args.uid)
    print("vk       :", vk.hex())
    print("адрес    :", vc_address(vk))
    print("коммит   :", commit_of_vk(vk))


def cmd_gen_hot_wallet(args):
    try:
        from solders.keypair import Keypair
    except ImportError:
        raise SystemExit("Не установлен пакет solders. Установите `pip install solders` "
                         "— и повторите команду.")
    import secrets
    out = Path(args.out)
    if out.exists():
        raise SystemExit("Файл уже существует — не перезаписываем сид.")
    seed = secrets.token_bytes(32)
    public = Keypair.from_seed(seed).pubkey()
    descriptor = os.open(str(out), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as sink:
        sink.write(seed.hex().encode("ascii"))
    print("публичный ключ:", str(public))
    print("seed-файл     :", out, "(0600)")
    print(SEED_WARNING)


def cmd_withdrawals(args):
    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT * FROM withdrawals ORDER BY id").fetchall()
    for row in rows:
        if args.state and row["state"] != args.state:
            continue
        print(json.dumps(dict(row), ensure_ascii=False))


def cmd_journal_dump(args):
    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    for row in conn.execute("SELECT * FROM journal WHERE rev > ? ORDER BY rev",
                            (args.after_rev,)):
        print(json.dumps(dict(row), ensure_ascii=False))


def main(argv=None):
    parser = argparse.ArgumentParser(description="Администрирование биржи VC/USDT")
    commands = parser.add_subparsers(dest="command", required=True)

    p = commands.add_parser("gen-deposit-key", help="депозитный адрес пользователя "
                            "(vk+адрес, sk не печатается)")
    p.add_argument("--seed-file", required=True)
    p.add_argument("--uid", type=int, required=True)
    p.set_defaults(func=cmd_gen_deposit_key)

    p = commands.add_parser("gen-hot-wallet", help="seed ed25519 hot-кошелька "
                            "(печать только публичного ключа)")
    p.add_argument("--out", required=True, help="файл для seed (0600)")
    p.set_defaults(func=cmd_gen_hot_wallet)

    p = commands.add_parser("withdrawals", help="список выводов из sqlite")
    p.add_argument("--db", required=True)
    p.add_argument("--state")
    p.set_defaults(func=cmd_withdrawals)

    p = commands.add_parser("mark-sent", help="отметить вывод отправленным (HTTP)")
    p.add_argument("--url", required=True)
    p.add_argument("--id", type=int, required=True)
    p.add_argument("--tx", required=True)
    p.add_argument("--token-env", default="VC_EXCHANGE_ADMIN_TOKEN")
    p.set_defaults(func=lambda a: _api(a.url, "POST",
                                       f"/admin/withdrawal/{a.id}/mark-sent",
                                       {"tx": a.tx}, a.token_env))

    p = commands.add_parser("reserve-add", help="пополнить накопитель комиссий (admin)")
    p.add_argument("--url", required=True)
    p.add_argument("--asset", required=True, choices=("vc", "usdt"))
    p.add_argument("--amount", required=True)
    p.add_argument("--note", default="")
    p.set_defaults(func=lambda a: _api(a.url, "POST", "/admin/reserve/add",
                                       {"asset": a.asset, "amount": a.amount,
                                        "note": a.note}))

    p = commands.add_parser("journal-dump", help="дамп append-only журнала (аудит)")
    p.add_argument("--db", required=True)
    p.add_argument("--after-rev", type=int, default=0)
    p.set_defaults(func=cmd_journal_dump)

    args = parser.parse_args(argv)
    args.func(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
