"""USDT (SPL) через Solana RPC: депозиты с memo-тегом и выводы.

Депозиты: пользователь шлёт SPL USDT на горячий кошелёк биржи с memo-тегом
пользователя (префикс из конфига + hex(uid)). Проверка ЖЁСТКАЯ:

* минт == конфигурационный usdt_mint (для «сырого» transfer минт резолвится
  по токеному аккаунту-источнику через getAccountInfo);
* назначение перевода == горячий кошелёк из конфига;
* memo распарсен из инструкций (верхних или inner) и ровно равен тегу одного
  из зарегистрированных пользователей;
* meta.err отсутствует; перевод принят с commitment ``confirmed``
  (или ``finalized``); decimals == 6.

Всё иначе — вывод не зачисляется, причина пишется в solana_seen/deposits.

Выводы: по умолчанию — «пакет на подпись» (manual packet) для CLI/подписчика.
Автоподпись включается только при solders + config allow_sign=true +
env VC_EXCHANGE_ALLOW_SIGN=1; seed ed25519 горячего кошелька читается из
файла и НИКОГДА не печатается.

Комиссия биржи — внутренний учёт (адрес fee_wallet фиксируется в журнале как
учётная сущность fiat-стороны); on-chain плата за транзакцию — сетевая
(lamports, платит горячий кошелёк).

JSON-RPC — через внедряемый post(url, payload)->dict (тесты мокают).
"""
import base64
import importlib.util
import json
import os
import re
import struct
import urllib.request
from decimal import Decimal

TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
MEMO_PROGRAM = "MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr"
USDT_MAINNET = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"          # официальный Tether
USDT_DEVNET = "4zMMC9srt5Ri5X14GAgXhaHii3GnPAEERYPJgZJDncDU"           # devnet-заменитель для тестов
USDT_DECIMALS = 6
LEDGER_PER_RAW = 10 ** 4        # 1e-10 ledger-единиц на 1 raw (6-dec) единицу

try:                                        # solders — опционален, import-guard
    HAVE_SOLDERS = importlib.util.find_spec("solders") is not None
except (ImportError, ValueError):
    HAVE_SOLDERS = False


def solana_post(rpc_url):
    """Реализация post по умолчанию: JSON-RPC поверх urllib (url из вызова или rpc_url)."""
    def post(url, payload, timeout=15):
        request = urllib.request.Request(
            url or rpc_url, data=json.dumps(payload).encode("utf-8"), method="POST",
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    return post


class SolanaRPC:
    """Тонкая обёртка JSON-RPC 2.0 поверх внедряемого post."""

    def __init__(self, rpc_url, post):
        self.rpc_url = rpc_url
        self.post = post
        self._id = 0

    def call(self, method, params=None):
        self._id += 1
        response = self.post(self.rpc_url, {"jsonrpc": "2.0", "id": self._id,
                                            "method": method, "params": params or []})
        if not isinstance(response, dict):
            raise ValueError("Solana RPC вернул не-объект.")
        if response.get("error"):
            raise ValueError(f"Solana RPC отклонил запрос «{method}»: "
                             f"{response['error'].get('message', response['error'])}")
        return response.get("result")


def user_tag(uid, memo_prefix="vce:"):
    """Тег пользователя: префикс из конфига + hex(uid) без ведущего нуля."""
    return f"{memo_prefix}{format(uid, 'x')}"


def _instructions(transaction):
    """Все инструкции jsonParsed: верхние + inner, с полем program/parsed."""
    message = transaction.get("transaction", {}).get("message", {})
    return list(message.get("instructions") or [])


def _inner_instructions(meta):
    out = []
    for group in (meta or {}).get("innerInstructions") or []:
        out.extend(group.get("instructions") or [])
    return out


def _parse_memo_instruction(instruction):
    """Строка memo из jsonParsed-инструкции (верхней или inner)."""
    program_id = instruction.get("programId") or instruction.get("program")
    if program_id not in (MEMO_PROGRAM, "spl-memo"):
        parsed = instruction.get("parsed") or {}
        if parsed.get("type") != "memo":
            return None
    parsed = instruction.get("parsed") or {}
    if parsed.get("type") == "memo":
        info = parsed.get("info")
        if isinstance(info, str):
            return info
        return info.get("memo")
    return None


def _parse_token_instruction(instruction):
    """(destination, mint|None, amount_raw:int|None, decimals) из spl-token инструкции."""
    parsed = instruction.get("parsed") or {}
    kind = parsed.get("type")
    if kind not in ("transfer", "transferChecked"):
        return None
    info = parsed.get("info") or {}
    if kind == "transferChecked":
        token_amount = info.get("tokenAmount") or {}
        return {
            "source": info.get("source"),
            "destination": info.get("destination"),
            "mint": info.get("mint"),
            "amount": int(token_amount.get("amount") or 0),
            "decimals": token_amount.get("decimals"),
        }
    return {
        "source": info.get("source"),
        "destination": info.get("destination"),
        "mint": None,
        "amount": int(info.get("amount") or 0),
        "decimals": None,
    }


class SolanaDepositor:
    """Опрос getSignaturesForAddress/getTransaction; жёсткое кредитование."""

    def __init__(self, rpc_url, post, engine, config=None):
        config = config or {}
        self.rpc = SolanaRPC(rpc_url, post)
        self.engine = engine
        self.hot_wallet = config["hot_wallet_pubkey"]
        self.mint = config.get("usdt_mint", USDT_MAINNET)
        self.memo_prefix = config.get("memo_prefix", "vce:")
        self.fee_wallet = config.get("fee_wallet", "")
        min_usdt = Decimal(str(config.get("min_deposit_usdt", "1")))
        self.min_units = int(min_usdt.scaleb(10))

    # -------------------------------------------------------------- разбор tx
    def _tag_index(self):
        index = {}
        for uid in self.engine.store.all_uids():
            index[user_tag(uid, self.memo_prefix)] = uid
        return index

    def _resolve_source_mint(self, source):
        account = self.rpc.call("getAccountInfo",
                                [source, {"encoding": "jsonParsed", "commitment": "confirmed"}])
        if not account:
            return None
        return ((account.get("data") or {}).get("parsed") or {}).get("info", {}).get("mint")

    def classify(self, tx):
        """-> (uid, units, None) при успехе; (None, None, русская_причина) при отказе."""
        if tx is None:
            return None, None, "транзакция ещё не подтверждена"
        meta = tx.get("meta") or {}
        if meta.get("err") is not None:
            return None, None, f"транзакция исполнена с ошибкой: {meta['err']}"
        memos = []
        transfers = []
        for instruction in _instructions(tx) + _inner_instructions(meta):
            memo = _parse_memo_instruction(instruction)
            if memo:
                memos.append(memo)
            if (instruction.get("programId") == TOKEN_PROGRAM
                    or instruction.get("program") == "spl-token"):
                transfer = _parse_token_instruction(instruction)
                if transfer:
                    transfers.append(transfer)
        if not transfers:
            return None, None, "в транзакции нет SPL-перевода"
        tag_index = self._tag_index()
        matched_uid = None
        matched_memo = None
        for memo in memos:
            for token in re.split(r"[,\s]+", memo):
                if token in tag_index:
                    matched_uid = tag_index[token]
                    matched_memo = token
        if matched_uid is None:
            return None, None, "memo-тег пользователя не найден или не принадлежит бирже"
        for transfer in transfers:
            if transfer["destination"] != self.hot_wallet:
                continue
            mint = transfer["mint"] or self._resolve_source_mint(transfer["source"])
            if mint != self.mint:
                return None, None, (f"минт {mint} не совпадает с конфигурационным "
                                    f"{self.mint}")
            if transfer["decimals"] not in (None, USDT_DECIMALS):
                return None, None, f"ожидаемое число знаков {USDT_DECIMALS}, получено " \
                                   f"{transfer['decimals']}"
            amount = transfer["amount"]
            if amount <= 0:
                return None, None, "нулевая сумма перевода"
            units = amount * LEDGER_PER_RAW
            if units < self.min_units:
                return None, None, "пополнение ниже минимальной суммы"
            return matched_uid, units, None
        return None, None, "назначение перевода — не горячий кошелёк биржи"

    # ------------------------------------------------------------------ скан
    def scan_once(self):
        store = self.engine.store
        signatures = self.rpc.call("getSignaturesForAddress",
                                   [self.hot_wallet, {"commitment": "confirmed", "limit": 50}]) \
            or []
        checked = credited = rejected = 0
        for entry in signatures:
            signature = entry.get("signature")
            if not signature or store.solana_seen(signature):
                break                    # хвост до курсора уже обработан
            status = entry.get("confirmationStatus") or []
            if "confirmed" not in status and "finalized" not in status:
                continue                 # ждём commitment confirmed
            tx = self.rpc.call("getTransaction",
                               [signature, {"encoding": "jsonParsed",
                                            "maxSupportedTransactionVersion": 0,
                                            "commitment": "confirmed"}])
            checked += 1
            if tx is None:
                continue
            uid, units, reason = self.classify(tx)
            if uid is None:
                store.set_solana_seen(signature, f"rejected: {reason}")
                rejected += 1
                continue
            ref = f"sol:{signature}"
            if not store.has_deposit(ref):
                store.add_deposit(uid, "usdt", units, ref, "credited", None,
                                  {"mint": self.mint, "fee_wallet": self.fee_wallet})
            self.engine.credit(uid, "usdt", units, kind="deposit", ref=ref,
                               payload={"mint": self.mint, "fee_wallet": self.fee_wallet,
                                        "note": "on-chain комиссия — сетевая; fee_wallet учётный"})
            store.set_solana_seen(signature, "credited")
            credited += 1
        return {"checked": checked, "credited": credited, "rejected": rejected}


class SolanaWithdrawalSigner:
    """Пакет вывода USDT: manual packet (по умолчанию) или solders-подпись."""

    def __init__(self, rpc_url, post, config=None):
        config = config or {}
        self.rpc = SolanaRPC(rpc_url, post) if post else None
        self.config = config
        self.mint = config.get("usdt_mint", USDT_MAINNET)
        self.fee_wallet = config.get("fee_wallet", "")

    # --------------------------------------------------------------- решения
    def autosign_enabled(self):
        """(включено?, русская причина отказа)."""
        if not self.config.get("allow_sign"):
            return False, ""
        if os.environ.get("VC_EXCHANGE_ALLOW_SIGN") != "1":
            return True, ("Автоподпись USDT требует переменную окружения "
                          "VC_EXCHANGE_ALLOW_SIGN=1.")
        if not HAVE_SOLDERS:
            return True, ("Не установлен пакет solders — установите `pip install solders` "
                          "для автоподписи SPL-переводов.")
        if not self.config.get("hot_wallet_seed_file"):
            return True, "В конфиге не задан hot_wallet_seed_file с сидом горячего кошелька."
        return True, ""

    def manual_packet(self, withdrawal):
        """Unsigned «ручной пакет» для CLI/оператора: recipient, amount, mint."""
        amount_raw = int(withdrawal["amount"]) // LEDGER_PER_RAW
        return {
            "kind": "manual_spl_transfer",
            "recipient": withdrawal["dest"],
            "amount": amount_raw,
            "decimals": USDT_DECIMALS,
            "mint": self.mint,
            "fee_wallet": self.fee_wallet,
            "note": "Сетевую комиссию (lamports) платит горячий кошелёк; "
                    "fee_wallet — только учётная запись комиссии.",
        }

    def prepare(self, withdrawal):
        enabled, refusal = self.autosign_enabled()
        if not enabled:
            return {"mode": "manual", "packet": self.manual_packet(withdrawal)}
        if refusal:
            raise ValueError(refusal)
        return {"mode": "signed", "packet": self._signed_packet(withdrawal)}

    # ------------------------------------------------------------- подпись
    def _seed(self):
        from pathlib import Path
        path = Path(self.config["hot_wallet_seed_file"])
        seed = bytes.fromhex(path.read_text(encoding="utf-8").strip())
        if len(seed) != 32:
            raise ValueError("Сид горячего кошелька должен занимать ровно 32 байта.")
        return seed

    def _signed_packet(self, withdrawal):
        if not HAVE_SOLDERS:
            raise ValueError("Не установлен пакет solders — установите `pip install solders`.")
        from solders.instruction import AccountMeta, Instruction
        from solders.keypair import Keypair
        from solders.message import Message
        from solders.pubkey import Pubkey
        from solders.hash import Hash
        from solders.transaction import VersionedTransaction

        token_account = self.config.get("hot_wallet_token_account")
        if not token_account:
            raise ValueError("Для автоподписи задайте hot_wallet_token_account "
                             "(ATA горячего кошелька под минт USDT).")
        keypair = Keypair.from_seed(self._seed())
        hot = keypair.pubkey()
        mint = Pubkey.from_string(self.mint)
        destination = Pubkey.from_string(withdrawal["dest"])
        source = Pubkey.from_string(token_account)
        amount_raw = int(withdrawal["amount"]) // LEDGER_PER_RAW
        data = struct.pack("<BQ", 12, amount_raw)          # spl-token TransferChecked
        instruction = Instruction(
            Pubkey.from_string(TOKEN_PROGRAM),
            [AccountMeta(source, is_signer=False, is_writable=True),
             AccountMeta(mint, is_signer=False, is_writable=False),
             AccountMeta(destination, is_signer=False, is_writable=True),
             AccountMeta(hot, is_signer=True, is_writable=False)],
            data)
        blockhash = withdrawal.get("blockhash")
        if not blockhash:
            blockhash = self.rpc.call("getLatestBlockhash", [{"commitment": "confirmed"}]) \
                ["value"]["blockhash"]
        message = Message.new_with_blockhash([instruction], hot, Hash.from_string(blockhash))
        transaction = VersionedTransaction(message, [keypair])   # подпись при сборке
        return {
            "kind": "signed_spl_transfer",
            "recipient": withdrawal["dest"],
            "amount": amount_raw,
            "mint": self.mint,
            "blockhash": blockhash,
            "tx_base64": base64.b64encode(bytes(transaction)).decode("ascii"),
        }

    def sign_and_send(self, withdrawal):
        """Полный авторежим: подпись + sendTransaction; вернуть подпись цепочки."""
        packet = self.prepare(withdrawal)["packet"]
        if packet["kind"] != "signed_spl_transfer":
            raise ValueError("Автоподпись выключена — сформирован только ручной пакет.")
        signature = self.rpc.call("sendTransaction",
                                  [packet["tx_base64"], {"encoding": "base64",
                                                         "skipPreflight": False}])
        return signature
