"""Единственный писатель SQLite для биржи: балансы, заявки, журнал, выводы.

Схема одна, запись строго сериализована: все мутации идут через
``Store.write()`` (``BEGIN IMMEDIATE``) под одним внешним замком движка,
поэтому транзакция «списание+зачисление+заявки+журнал» атомарна целиком.

Ревизии (оптимистическая блокировка):
* глобальная ревизия книги ``book_rev`` — растёт на каждой мутации;
* персональная ревизия пользователя ``balances.rev`` — растёт на каждом
  изменении его баланса.
Клиент может прислать ожидаемые ревизии; устаревшие — отвергаются.

Журнал append-only: (rev, user, kind, vc_delta, usdt_delta, fee_units,
payload-json). Балансы таблиц — кэш, полностью пересчитываемый из журнала
(``audit_balances``).
"""
import json
import sqlite3
import threading

FEE_ACCOUNT = "fee"          # учётный счёт сетевых комиссий вывода (не трогает резерв)
RESERVE_ACCOUNT = "reserve"  # системный security-reserve: >= 10% пользовательских остатков
USER_ACCOUNTS = "users"      # служебный ключ: суммарные пользовательские счета
NON_USER_ACCOUNTS = (FEE_ACCOUNT, RESERVE_ACCOUNT)


class StaleRevision(ValueError):
    """Книга или баланс обновились параллельно — действие надо повторить."""


def _connect(path):
    conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS users (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    vk_hex     TEXT NOT NULL UNIQUE,
    address    TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS balances (
    user TEXT PRIMARY KEY,
    vc   INTEGER NOT NULL DEFAULT 0 CHECK (vc >= 0),
    usdt INTEGER NOT NULL DEFAULT 0 CHECK (usdt >= 0),
    rev  INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS orders (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    owner       INTEGER NOT NULL,
    side        TEXT NOT NULL CHECK (side IN ('buy', 'sell')),
    price_micro INTEGER NOT NULL CHECK (price_micro >= 1000000),
    size        INTEGER NOT NULL CHECK (size >= 1)
);
CREATE TABLE IF NOT EXISTS journal (
    rev        INTEGER PRIMARY KEY,
    user       TEXT NOT NULL,
    kind       TEXT NOT NULL,
    vc_delta   INTEGER NOT NULL DEFAULT 0,
    usdt_delta INTEGER NOT NULL DEFAULT 0,
    fee_units  INTEGER NOT NULL DEFAULT 0,
    payload    TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS deposits (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    uid       INTEGER NOT NULL,
    asset     TEXT NOT NULL CHECK (asset IN ('vc', 'usdt')),
    amount    INTEGER NOT NULL,
    ref       TEXT NOT NULL UNIQUE,
    state     TEXT NOT NULL,
    first_seen_height INTEGER,
    payload   TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS withdrawals (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    uid         INTEGER NOT NULL,
    asset       TEXT NOT NULL CHECK (asset IN ('vc', 'usdt')),
    amount      INTEGER NOT NULL,
    fee_reserve INTEGER NOT NULL DEFAULT 0,
    dest        TEXT NOT NULL,
    state       TEXT NOT NULL CHECK (state IN ('requested', 'queued', 'blocked', 'sent', 'confirmed', 'error')),
    tx          TEXT NOT NULL DEFAULT '',
    error       TEXT NOT NULL DEFAULT '',
    created_at  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS solana_seen (
    signature TEXT PRIMARY KEY,
    state     TEXT NOT NULL
);
"""


class Store:
    """Один sqlite-коннекшен, один писатель, атомарные write-блокировки."""

    def __init__(self, path, lock=None):
        self.path = str(path)
        self.lock = lock if lock is not None else threading.RLock()
        self._tx_depth = 0
        self.conn = _connect(self.path)
        # executescript сам коммитит открытую транзакцию — поэтому вне write-блока.
        self.conn.executescript(SCHEMA)
        with self.write():
            if self.conn.execute("SELECT 1 FROM meta WHERE key='book_rev'").fetchone() is None:
                self.conn.execute("INSERT INTO meta VALUES ('book_rev', 0)")
            for account in NON_USER_ACCOUNTS:
                self.conn.execute("INSERT OR IGNORE INTO balances VALUES (?, 0, 0, 0)", (account,))

    # ------------------------------------------------------------ примитивы
    def write(self, expect_book_rev=None):
        """Контекст-менеджер записи: BEGIN IMMEDIATE … COMMIT/ROLLBACK.

        ``expect_book_rev`` — оптимистическая блокировка по глобальной
        ревизии книги; при расхождении — StaleRevision, откат без изменений.
        """
        return _Write(self, expect_book_rev)

    def book_rev(self):
        with self.lock:
            row = self.conn.execute("SELECT value FROM meta WHERE key='book_rev'").fetchone()
            return int(row["value"])

    def user_rev(self, user):
        with self.lock:
            row = self.conn.execute("SELECT rev FROM balances WHERE user=?",
                                    (str(user),)).fetchone()
            return int(row["rev"]) if row else 0

    # ------------------------------------------------------- пользователи
    def register_user(self, vk_hex, address, now):
        """Идемпотентно по vk: вернет (uid, создали_ли_впервые)."""
        with self.write():
            row = self.conn.execute("SELECT id FROM users WHERE vk_hex=?", (vk_hex,)).fetchone()
            if row:
                return row["id"], False
            cur = self.conn.execute("INSERT INTO users (vk_hex, address, created_at) VALUES (?,?,?)",
                                    (vk_hex, address, now))
            uid = cur.lastrowid
            self.conn.execute("INSERT INTO balances VALUES (?, 0, 0, 0)", (str(uid),))
            return uid, True

    def user_by_vk(self, vk_hex):
        with self.lock:
            row = self.conn.execute("SELECT id FROM users WHERE vk_hex=?", (vk_hex,)).fetchone()
            return row["id"] if row else None

    def all_uids(self):
        with self.lock:
            return [r["id"] for r in self.conn.execute("SELECT id FROM users ORDER BY id")]

    def balances(self, uid):
        with self.lock:
            row = self.conn.execute("SELECT vc, usdt, rev FROM balances WHERE user=?",
                                    (str(uid),)).fetchone()
            if row is None:
                raise ValueError("Пользователь не найден.")
            return {"vc": row["vc"], "usdt": row["usdt"], "rev": row["rev"]}

    # ------------------------------------------------------------- журнал
    def journal_rows(self, after_rev=0, limit=None):
        with self.lock:
            sql = ("SELECT rev, user, kind, vc_delta, usdt_delta, fee_units, payload "
                   "FROM journal WHERE rev > ? ORDER BY rev")
            rows = self.conn.execute(sql, (after_rev,)).fetchall()
        return rows if limit is None else rows[:limit]

    def audit_balances(self):
        """Балансы из журнала должны в точности равняться таблице balances."""
        with self.lock:
            computed = {}
            for row in self.conn.execute(
                    "SELECT user, SUM(vc_delta) vc, SUM(usdt_delta) usdt, SUM(fee_units) fee "
                    "FROM journal GROUP BY user"):
                computed[row["user"]] = (row["vc"] or 0, row["usdt"] or 0, row["fee"] or 0)
            for row in self.conn.execute("SELECT user, vc, usdt FROM balances"):
                got = computed.get(row["user"], (0, 0, 0))
                if (row["vc"], row["usdt"]) != (got[0], got[1]):
                    raise ValueError(
                        f"Аудит не сошёлся: счёт {row['user']} в таблице "
                        f"({row['vc']}, {row['usdt']}), из журнала {got[:2]}.")
            return computed

    # ---------------------------------------------------- депозиты/выводы
    def add_deposit(self, uid, asset, amount, ref, state, first_seen_height, payload):
        with self.write():
            self.conn.execute(
                "INSERT INTO deposits (uid, asset, amount, ref, state, first_seen_height, payload) "
                "VALUES (?,?,?,?,?,?,?)",
                (uid, asset, amount, ref, state, first_seen_height, json.dumps(payload, ensure_ascii=False)))

    def has_deposit(self, ref):
        with self.lock:
            return self.conn.execute("SELECT 1 FROM deposits WHERE ref=?", (ref,)).fetchone() is not None

    def deposits_of(self, uid):
        with self.lock:
            return [dict(r) for r in self.conn.execute(
                "SELECT id, uid, asset, amount, ref, state, first_seen_height, payload "
                "FROM deposits WHERE uid=? ORDER BY id", (uid,))]

    def uncredited_deposits(self, asset):
        with self.lock:
            return [dict(r) for r in self.conn.execute(
                "SELECT id, uid, asset, amount, ref, state, first_seen_height, payload "
                "FROM deposits WHERE asset=? AND state='watching' ORDER BY id", (asset,))]

    def set_deposit_state(self, ref, state):
        with self.write():
            self.conn.execute("UPDATE deposits SET state=? WHERE ref=?", (state, ref))

    def requeue_deposit(self, ref, height):
        """Перестройка истории: депозит снова «watching» с новой высоты."""
        with self.write():
            self.conn.execute(
                "UPDATE deposits SET state='watching', first_seen_height=? WHERE ref=?",
                (height, ref))

    def add_withdrawal(self, uid, asset, amount, fee_reserve, dest, state, now):
        with self.write():
            cur = self.conn.execute(
                "INSERT INTO withdrawals (uid, asset, amount, fee_reserve, dest, state, created_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (uid, asset, amount, fee_reserve, dest, state, now))
            return cur.lastrowid

    def withdrawals_of(self, uid):
        with self.lock:
            return [dict(r) for r in self.conn.execute(
                "SELECT id, uid, asset, amount, fee_reserve, dest, state, tx, error, created_at "
                "FROM withdrawals WHERE uid=? ORDER BY id", (uid,))]

    def withdrawal(self, wid):
        with self.lock:
            row = self.conn.execute(
                "SELECT id, uid, asset, amount, fee_reserve, dest, state, tx, error, created_at "
                "FROM withdrawals WHERE id=?", (wid,)).fetchone()
            return dict(row) if row else None

    def withdrawals_by_state(self, asset, state):
        with self.lock:
            return [dict(r) for r in self.conn.execute(
                "SELECT id, uid, asset, amount, fee_reserve, dest, state, tx, error, created_at "
                "FROM withdrawals WHERE asset=? AND state=? ORDER BY id", (asset, state))]

    def all_withdrawals(self, state=None):
        with self.lock:
            if state is None:
                rows = self.conn.execute(
                    "SELECT id, uid, asset, amount, fee_reserve, dest, state, tx, error, created_at "
                    "FROM withdrawals ORDER BY id")
            else:
                rows = self.conn.execute(
                    "SELECT id, uid, asset, amount, fee_reserve, dest, state, tx, error, created_at "
                    "FROM withdrawals WHERE state=? ORDER BY id", (state,))
            return [dict(r) for r in rows]

    def set_withdrawal_state(self, wid, state, tx=None, error=None):
        with self.write():
            if tx is not None:
                self.conn.execute("UPDATE withdrawals SET state=?, tx=? WHERE id=?", (state, tx, wid))
            elif error is not None:
                self.conn.execute("UPDATE withdrawals SET state=?, error=? WHERE id=?", (state, error, wid))
            else:
                self.conn.execute("UPDATE withdrawals SET state=? WHERE id=?", (state, wid))

    # ------------------------------------------------ solana-наблюдатель
    def solana_seen(self, signature):
        with self.lock:
            row = self.conn.execute("SELECT state FROM solana_seen WHERE signature=?",
                                    (signature,)).fetchone()
            return row["state"] if row else None

    def set_solana_seen(self, signature, state):
        with self.write():
            self.conn.execute("INSERT OR REPLACE INTO solana_seen VALUES (?,?)", (signature, state))


class _Write:
    """Транзакция с учётом вложенности: BEGIN IMMEDIATE на первом входе,
    COMMIT/ROLLBACK на последнем выходе (RLock уже сериализует писателя)."""

    def __init__(self, store, expect_book_rev):
        self.store = store
        self.expect_book_rev = expect_book_rev

    def __enter__(self):
        self.store.lock.acquire()
        try:
            if self.store._tx_depth == 0:
                self.store.conn.execute("BEGIN IMMEDIATE")
                if self.expect_book_rev is not None:
                    current = self.store.book_rev()
                    if current != self.expect_book_rev:
                        raise StaleRevision(
                            "Книга обновилась параллельной заявкой. Повторите действие со свежим состоянием.")
            self.store._tx_depth += 1
            return self.store.conn
        except BaseException:
            if self.store._tx_depth == 0:
                try:
                    self.store.conn.execute("ROLLBACK")
                finally:
                    self.store.lock.release()
            raise

    def __exit__(self, exc_type, exc, tb):
        try:
            self.store._tx_depth -= 1
            if self.store._tx_depth == 0:
                if exc_type is None:
                    self.store.conn.execute("COMMIT")
                else:
                    self.store.conn.execute("ROLLBACK")
        except sqlite3.Error as error:
            raise ValueError("Не удалось сохранить состояние биржи.") from error
        finally:
            self.store.lock.release()
        return False
