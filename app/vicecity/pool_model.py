"""Wallet-side pure crypto for the Tier-3 shielded pool (M2a, no networking).

Builds 284-byte v2 journals and kind-specific witnesses for the local wallet:
payments and witnesses are produced through the executable oracle in
specs/shielded_pool/payment_model.py (the byte-exact mirror of relation::check_v2,
see SPEC-v2.md) and the vcp1 address/delivery scheme of note_delivery.py.
Envelopes themselves are note_delivery's job: this module consumes already
sealed envelope bytes and their hashes.

Nothing here is re-implemented: scope digests, note commitments, the Merkle
domain (leaf/branch/empty), the keyed nullifier and both witness encoders are
imported calls into payment_model / note_delivery. The only local logic is the
SPEC-v2 zero-field policy (wallet-side, user-facing Russian messages) layered
on top of encode_payment_v2, and PoolTreeLocal — the wallet's incremental view
of the public note stream, pinned byte-for-byte against proof_fixture.membership
by tests_pool_model.py.

Runtime wallet dict (wallet_core.py): {"vk": bytes, "sk": bytes,
"delivery_pk_hex": str, "delivery_sk_hex": str}. For golden-vector reuse the
witness builders also accept a proof_fixture.Wallet-shaped credential bundle
(sk/vk/nk/delivery_hash attributes).
"""
from __future__ import annotations

import sys
from pathlib import Path

# test_note_delivery.py bootstrap pattern: repo root first (package imports of
# specs.shielded_pool), then this directory (flat app-module imports).
_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parents[1]
for _path in (str(_ROOT), str(_HERE)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from dilithium_py.ml_dsa import ML_DSA_65  # noqa: E402

import note_delivery as nd  # noqa: E402
from specs.shielded_pool import payment_model as pm  # noqa: E402

KIND_TRANSFER = pm.KIND_TRANSFER
KIND_EXIT = pm.KIND_EXIT
KIND_DEPOSIT = pm.KIND_DEPOSIT
PUBLIC_LEN_V2 = pm.PUBLIC_LEN_V2       # 284
WITNESS_LEN_SPEND_V2 = 6569
WITNESS_LEN_DEPOSIT_V2 = pm.WITNESS_LEN_V2_DEPOSIT  # 5469

# The pool id frozen by note_delivery.EXPERIMENTAL_SCOPE and
# proof_fixture.SCOPE: a 32-byte word of 0x01. pool_scope() zero-pads shorter
# ids little-endian so future pools can pass an int or a short word.
POOL_ID = bytes([1]) * 32


def _word32(pool_id) -> bytes:
    if isinstance(pool_id, int):
        if type(pool_id) is not int or pool_id < 0:
            raise ValueError("идентификатор пула должен быть целым числом")
        pool_id = pool_id.to_bytes((pool_id.bit_length() + 7) // 8 or 1, "little")
    pool_id = bytes(pool_id)
    if len(pool_id) > 32:
        raise ValueError("идентификатор пула длиннее 32 байт")
    return pool_id.ljust(32, b"\0")


def pool_scope(genesis_id: bytes, pool_id=POOL_ID) -> bytes:
    """digest(b"scope", genesis_id, pool_id) — byte-identical to the scope the
    payment_model-based fixtures commit to (proof_fixture.SCOPE)."""
    return nd.digest(b"scope", pm.word(genesis_id), _word32(pool_id))


# The one pool this wallet build targets; identical to EXPERIMENTAL_SCOPE.
DEFAULT_SCOPE = pool_scope(bytes(32))


def owner_from_wallet(wallet: dict, scope: bytes = DEFAULT_SCOPE) -> bytes:
    """vcp1 owner of a runtime wallet: owner_id(vk, nk, ek) per note_delivery
    (digest(b"owner", scope, vk, digest(b"nk", nk), digest(b"dk", ek)))."""
    return nd.DeliveryWallet.from_runtime(wallet).owner(scope)


# ------------------------------------------------------------ note & tree domain
# Thin wrappers over the payment_model digest scheme — no local hashing logic.

def note_commit(owner: bytes, value: int, rho: bytes,
                scope: bytes = DEFAULT_SCOPE) -> bytes:
    """Note commitment digest(b"note", scope, owner, value(u64 LE), rho)."""
    return pm.Note(pm.word(owner), value, pm.word(rho)).commitment(scope)


def leaf(scope: bytes, commitment: bytes) -> bytes:
    return pm.digest(b"leaf", pm.word(scope), pm.word(commitment))


def branch(scope: bytes, left: bytes, right: bytes) -> bytes:
    return pm.digest(b"branch", pm.word(scope), pm.word(left), pm.word(right))


def empty_branch(scope: bytes, level: int = 0) -> bytes:
    """digest(b"empty", scope) folded `level` times through branch(·,·)."""
    if type(level) is not int or level < 0:
        raise ValueError("уровень дерева не может быть отрицательным")
    node = pm.digest(b"empty", pm.word(scope))
    for _ in range(level):
        node = branch(scope, node, node)
    return node


def root(scope: bytes, commitment: bytes, position: int,
         siblings: tuple[bytes, ...]) -> bytes:
    """Constant-time-style Merkle root — the payment_model membership builder."""
    return pm.path_root(scope, commitment, position, tuple(siblings))


def keyed_nullifier(nk: bytes, scope: bytes, commitment: bytes, position: int) -> bytes:
    """Keyed BLAKE2b ("HMAC-BLAKE2b" of relation::check_nullifier) over
    digest(b"spend-tag", scope, commitment, u64 LE position) with key nk.
    Delegates to payment_model.spend_tag — one implementation, no drift."""
    return pm.spend_tag(scope, nk, commitment, position)


# ------------------------------------------------------------ payments (284)

def build_payment_v2(kind: int, *, scope: bytes, anchor: bytes | None = None,
                     nullifier: bytes | None = None, out0: bytes | None = None,
                     envhash0: bytes | None = None, out1: bytes | None = None,
                     envhash1: bytes | None = None, exit_dest: bytes | None = None,
                     exit_amount: int = 0, deposit_total: int = 0,
                     fee: int = 0) -> bytes:
    """284-byte v2 journal via payment_model.encode_payment_v2, with the
    SPEC-v2 zero-field policy enforced wallet-side before encoding."""
    if type(kind) is not int or kind not in (KIND_TRANSFER, KIND_EXIT, KIND_DEPOSIT):
        raise ValueError("Неизвестный вид платежа закрытого пула.")
    anchor = bytes(32) if anchor is None else anchor
    nullifier = bytes(32) if nullifier is None else nullifier
    out0 = bytes(32) if out0 is None else out0
    envhash0 = bytes(32) if envhash0 is None else envhash0
    out1 = bytes(32) if out1 is None else out1
    envhash1 = bytes(32) if envhash1 is None else envhash1
    exit_dest = bytes(32) if exit_dest is None else exit_dest
    zero = bytes(32)
    if out0 == out1 and out0 != zero:
        raise ValueError("Хеши выходных нот не должны повторяться.")
    if kind == KIND_TRANSFER:
        if anchor == zero or nullifier == zero:
            raise ValueError("Переводу обязательны корень пула и аннулятор.")
        if not all((out0, envhash0, out1, envhash1)):
            raise ValueError("Переводу обязательны обе ноты и обе оболочки.")
        if exit_dest != zero or exit_amount != 0 or deposit_total != 0:
            raise ValueError("Перевод не может содержать прозрачные поля (выход/депозит).")
    elif kind == KIND_EXIT:
        if anchor == zero or nullifier == zero:
            raise ValueError("Выходу обязательны корень пула и аннулятор.")
        if exit_dest == zero or exit_amount == 0:
            raise ValueError("Для выхода обязательны адрес и сумма вывода.")
        if out0 == zero or envhash0 == zero:
            raise ValueError("Сдача выхода обязана быть реальной нотой с оболочкой.")
        if out1 != zero or envhash1 != zero:
            raise ValueError("Выход не содержит вторую ноту.")
        if deposit_total != 0:
            raise ValueError("Выход не может содержать сумму депозита.")
    else:
        if anchor != zero or nullifier != zero or exit_dest != zero or exit_amount != 0:
            raise ValueError("Депозит не может содержать поля расхода.")
        if not all((out0, envhash0, out1, envhash1)):
            raise ValueError("Депозиту обязательны обе ноты и обе оболочки.")
        if deposit_total == 0:
            raise ValueError("Пустой депозит.")
    public = pm.encode_payment_v2(kind, pm.word(scope), pm.word(anchor),
                                  pm.word(nullifier), pm.word(out0),
                                  pm.word(envhash0), pm.word(out1),
                                  pm.word(envhash1), pm.word(exit_dest),
                                  exit_amount, deposit_total, fee)
    if len(public) != PUBLIC_LEN_V2:
        raise AssertionError("журнал платежа должен занимать ровно 284 байта")
    return public


# ------------------------------------------------------------ witnesses

def _credentials(wallet):
    """(sk, vk, nk, delivery_hash) from a runtime wallet dict or from a
    proof_fixture.Wallet-shaped credential bundle (golden vectors)."""
    if isinstance(wallet, dict):
        delivery = nd.DeliveryWallet.from_runtime(wallet)
        return (wallet["sk"], delivery.vk, delivery.nullifier_key,
                nd.delivery_key_hash(delivery.delivery_pk))
    return wallet.sk, wallet.vk, wallet.nk, wallet.delivery_hash


def _note(value):
    return value if isinstance(value, pm.Note) else pm.Note(*value)


def _sign(wallet_sk: bytes, payment284: bytes) -> bytes:
    """ML-DSA-65 over payment-intent-v2 = digest(b"payment-intent-v2", journal),
    deterministic like the fixtures and the node predicate expect."""
    return ML_DSA_65.sign(wallet_sk, pm.authorization_message_v2(payment284),
                          deterministic=True)


def build_witness_spend(input_note, wallet, position: int,
                        siblings32: tuple[bytes, ...], out_note0, out_note1,
                        payment284: bytes) -> bytes:
    """6569-byte transfer/exit witness via payment_model.build_witness_v2_spend.
    Notes are (owner, value, rho) tuples or payment_model.Note. For an exit the
    second slot carries no note: pass None and the layout slot is zero-padded
    (the predicate leaves it unconstrained)."""
    sk, vk, nk, delivery_hash = _credentials(wallet)
    siblings = tuple(siblings32)
    if len(siblings) != pm.DEPTH or any(len(s) != 32 for s in siblings):
        raise ValueError("Путь Меркла должен содержать ровно 32 узла по 32 байта.")
    if out_note1 is None:
        out_note1 = pm.Note(bytes(32), 0, bytes(32))
    witness = pm.build_witness_v2_spend(_note(input_note), vk, nk, delivery_hash,
                                        position, siblings,
                                        (_note(out_note0), _note(out_note1)),
                                        _sign(sk, payment284))
    if len(witness) != WITNESS_LEN_SPEND_V2:
        raise AssertionError("длина расходного свидетельства не 6569 байт")
    return witness


def build_witness_deposit(note0, note1, wallet, payment284: bytes) -> bytes:
    """5469-byte deposit witness via payment_model.build_witness_v2_deposit."""
    sk, vk, nk, delivery_hash = _credentials(wallet)
    witness = pm.build_witness_v2_deposit(_note(note0), _note(note1), vk, nk,
                                          delivery_hash, _sign(sk, payment284))
    if len(witness) != WITNESS_LEN_DEPOSIT_V2:
        raise AssertionError("длина свидетельства депозита не 5469 байт")
    return witness


# ------------------------------------------------------------ envelope openings

def note_record_from_envelope(envelope_plain, owner: bytes,
                              scope: bytes = DEFAULT_SCOPE) -> pm.Note:
    """Pool note record straight out of an envelope opening.

    Accepts the 40-byte opaque envelope plaintext (value u64 LE || rho 32,
    exactly what note_delivery._decrypt_envelope/open_opaque decrypts), the
    parsed (value, rho) tuple returned by open_opaque, or a note_delivery
    Opening/OpaqueOpening — all decode to the same payment_model.Note.
    """
    if isinstance(envelope_plain, bytes):
        if len(envelope_plain) != 40:
            raise ValueError("открытая оболочка обязана занимать 40 байт")
        value = int.from_bytes(envelope_plain[:8], "little")
        rho = envelope_plain[8:]
    elif len(envelope_plain) == 2:  # (value, rho) straight from open_opaque
        value, rho = envelope_plain
    else:  # note_delivery Opening / OpaqueOpening
        value, rho = envelope_plain.value, envelope_plain.randomness
    return pm.Note(pm.word(owner), value, pm.word(rho))


# ------------------------------------------------------------ local tree

class PoolTreeLocal:
    """The wallet's incremental depth-32 append-only note tree, rebuilt from
    the public stream. Identical domain and padding to proof_fixture.membership
    and payment_model.path_root: leaf digest(b"leaf", scope, commit), branch
    digest(b"branch", scope, l, r), empty digest(b"empty", scope) folded per
    level. push(commitment) -> position; root(); path_of(position) -> 32
    siblings ordered bottom-up for path_root/build_witness_v2_spend."""

    def __init__(self, scope: bytes = DEFAULT_SCOPE):
        self.scope = pm.word(scope)
        self.count = 0
        self._nodes = [dict() for _ in range(pm.DEPTH)]
        self._empty = [pm.digest(b"empty", self.scope)]
        for _ in range(pm.DEPTH):  # one extra fold: the empty root
            self._empty.append(branch(self.scope, self._empty[-1], self._empty[-1]))
        self._root = self._empty[pm.DEPTH]

    def push(self, commitment: bytes) -> int:
        """Append one note commitment; returns its position."""
        node = leaf(self.scope, pm.word(commitment))
        position = pos = self.count
        for level in range(pm.DEPTH):
            self._nodes[level][pos] = node
            if pos & 1:
                node = branch(self.scope, self._nodes[level][pos ^ 1], node)
            else:
                node = branch(self.scope, node, self._empty[level])
            pos >>= 1
        self._root = node
        self.count += 1
        return position

    def root(self) -> bytes:
        return self._root

    def path_of(self, position: int) -> tuple[bytes, ...]:
        """The 32 Merkle siblings of one leaf; missing branches are the level
        empties, exactly like the fixture's prefix padding."""
        if type(position) is not int or not 0 <= position < self.count:
            raise ValueError("ноты с таким номером ещё нет в дереве")
        siblings, pos = [], position
        for level in range(pm.DEPTH):
            siblings.append(self._nodes[level].get(pos ^ 1, self._empty[level]))
            pos >>= 1
        return tuple(siblings)
