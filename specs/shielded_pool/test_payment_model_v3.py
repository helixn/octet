"""Tier-3 v3 journal tests (SPEC-v3.md): closed 0.1 % fee as a pool note.

The Python oracle check_wallet_witness_v3 mirrors relation::check_v3; both
consume the committed cross-lock file v3_vectors.json, which this module
regenerates byte-exactly on every run.
"""
import json
from pathlib import Path

import pytest
from dilithium_py.ml_dsa import ML_DSA_65

from specs.shielded_pool.payment_model import (
    DEFAULT_FEE_OWNER_DIGEST_V3, FEE_OWNER_DIGEST_V3, KIND_DEPOSIT, KIND_EXIT,
    KIND_TRANSFER, PUBLIC_LEN_V3, V3_DEPOSIT_TOTAL_AT, V3_EXIT_AMOUNT_AT,
    V3_FEE_RESERVED_AT, WITNESS_LEN_V3_DEPOSIT, WITNESS_LEN_V3_EXIT,
    WITNESS_LEN_V3_TRANSFER, authorization_message_v3, check_public_context_v3,
    check_wallet_witness_v3, decode_payment_v3, digest, witness_len_v3,
)
from specs.shielded_pool.proof_fixture import (
    FEE, SCOPE, fixture_wallet, v3_fixtures, v3_reject_vectors, v3_vectors,
    write_v3_vectors,
)

CASES = ("deposit", "deposit-fee0", "transfer", "transfer-fee0", "exit", "exit-full")
KIND_OF = {"deposit": KIND_DEPOSIT, "deposit-fee0": KIND_DEPOSIT,
           "transfer": KIND_TRANSFER, "transfer-fee0": KIND_TRANSFER,
           "exit": KIND_EXIT, "exit-full": KIND_EXIT}
WITNESS_LEN_OF = {KIND_DEPOSIT: WITNESS_LEN_V3_DEPOSIT, KIND_EXIT: WITNESS_LEN_V3_EXIT,
                  KIND_TRANSFER: WITNESS_LEN_V3_TRANSFER}
SIGNATURE_AT = {KIND_DEPOSIT: 2200, KIND_EXIT: 3196, KIND_TRANSFER: 3268}


def patch(blob: bytes, offset: int, value: bytes) -> bytes:
    edited = bytearray(blob)
    edited[offset:offset + len(value)] = value
    return bytes(edited)


def patch_u64(blob: bytes, offset: int, value: int) -> bytes:
    return patch(blob, offset, value.to_bytes(8, "little"))


def resign(public: bytes, witness: bytes, kind: int) -> bytes:
    alice = fixture_wallet(b"Alice")
    offset = SIGNATURE_AT[kind]
    return (witness[:offset] + ML_DSA_65.sign(
        alice.sk, digest(b"payment-intent-v3", public), deterministic=True)
        + witness[offset + 3309:])


def slot_value(witness: bytes, offset: int) -> int:
    return int.from_bytes(witness[offset:offset + 8], "little")


@pytest.fixture(scope="module")
def v3():
    return v3_fixtures()


def test_fee_owner_digest_is_pinned():
    # The CI default must be the proof_fixture "Fee" wallet owner. A wrong or
    # malformed VC_FEE_OWNER_DIGEST injection fails loudly here (and in the
    # Rust fee_owner_digest_default_is_pinned_for_ci test).
    assert FEE.owner == DEFAULT_FEE_OWNER_DIGEST_V3
    assert FEE_OWNER_DIGEST_V3 == DEFAULT_FEE_OWNER_DIGEST_V3
    assert len(FEE_OWNER_DIGEST_V3) == 32


@pytest.mark.parametrize("name", CASES)
def test_journal_roundtrip_and_message_tag(v3, name):
    public, witness = v3[name]
    assert len(public) == PUBLIC_LEN_V3
    tx = decode_payment_v3(public)
    assert tx.kind == KIND_OF[name]
    assert tx.encode() == public
    assert public[0] == 3 and public[1] == KIND_OF[name]
    assert tx.fee_reserved == 0
    assert tx.authorization_message() == authorization_message_v3(public)
    assert authorization_message_v3(public) != digest(b"payment-intent-v2", public)


@pytest.mark.parametrize("name", CASES)
def test_wire_sizes(v3, name):
    public, witness = v3[name]
    assert len(witness) == WITNESS_LEN_OF[KIND_OF[name]]
    assert witness_len_v3(KIND_OF[name]) == len(witness)


@pytest.mark.parametrize("name", CASES)
def test_accept_and_public_context(v3, name):
    public, witness = v3[name]
    check_wallet_witness_v3(public, witness)
    tx = decode_payment_v3(public)
    anchors = set() if tx.kind == KIND_DEPOSIT else {tx.anchor}
    check_public_context_v3(public, SCOPE, anchors, set())


@pytest.mark.parametrize("name", CASES)
def test_economics_close_per_kind(v3, name):
    public, witness = v3[name]
    tx = decode_payment_v3(public)
    funding = int.from_bytes(witness[32:40], "little")
    if tx.kind == KIND_DEPOSIT:
        note0 = int.from_bytes(witness[32:40], "little")
        note1 = int.from_bytes(witness[104:112], "little")
        fee = slot_value(witness, 144)
        assert note0 + note1 + fee == tx.deposit_total
        assert fee == tx.deposit_total // 1000
    elif tx.kind == KIND_TRANSFER:
        out0 = int.from_bytes(witness[3148:3156], "little")
        change = slot_value(witness, 3188)
        fee = slot_value(witness, 3228)
        assert funding == out0 + change + fee
        assert fee == (out0 + fee) // 1000  # gross base, recipient nets 99.9 %
    else:
        change = slot_value(witness, 3116)
        fee = slot_value(witness, 3156)
        assert funding == tx.exit_amount + change + fee
        assert fee == tx.exit_amount // 1000  # fee rides on top of the exit


@pytest.mark.parametrize("name", CASES)
def test_signatures_cover_the_whole_348_journal(v3, name):
    public, witness = v3[name]
    kind = KIND_OF[name]
    vk_at = 184 if kind == KIND_DEPOSIT else 72
    vk = witness[vk_at:vk_at + 1952]
    signature = witness[SIGNATURE_AT[kind]:SIGNATURE_AT[kind] + 3309]
    assert ML_DSA_65.verify(vk, digest(b"payment-intent-v3", public), signature)
    # Every journal edit without a fresh signature dies, even a public-field
    # edit the predicate itself would ignore... and fee_reserved never passes.
    edited = patch_u64(public, V3_FEE_RESERVED_AT, 1)
    with pytest.raises(ValueError, match="public fee must stay zero"):
        check_wallet_witness_v3(edited, witness)
    with pytest.raises(ValueError, match="public fee must stay zero"):
        # Even a fresh valid signature over the tampered journal cannot buy
        # back a public fee: the rule rejects before the witness is read.
        check_wallet_witness_v3(edited, resign(edited, witness, kind))
    with pytest.raises(ValueError, match="not authorized"):
        bad = bytearray(signature)
        bad[0] ^= 1
        check_wallet_witness_v3(public, witness[:SIGNATURE_AT[kind]] + bytes(bad))


def test_zero_fill_pairs(v3):
    # fee == 0 kinds: out2/envhash2 pair zeroed; full exit: out1 pair zeroed;
    # exit never carries an external out0.
    for name in ("transfer-fee0", "deposit-fee0"):
        public, _ = v3[name]
        assert public[228:292] == bytes(64)
    exit_public, _ = v3["exit"]
    assert exit_public[100:164] == bytes(64)
    exit_full, _ = v3["exit-full"]
    assert exit_full[164:228] == bytes(64)
    assert decode_payment_v3(exit_full).outputs[1] == bytes(32)


def test_header_enforcement(v3):
    public, witness = v3["transfer"]
    for offset, value, message in (
            (0, bytes([2]), "not a v3 payment"),
            (0, bytes([4]), "not a v3 payment"),
            (1, bytes([3]), "unknown payment kind"),
            (2, bytes([1]), "reserved bytes must be zero"),
            (3, bytes([1]), "reserved bytes must be zero")):
        edited = patch(public, offset, value)
        with pytest.raises(ValueError, match=message):
            check_wallet_witness_v3(edited, witness)
        with pytest.raises(ValueError, match=message):
            check_wallet_witness_v3(edited, resign(edited, witness, KIND_TRANSFER))
    for mutated in (public[:-1], public + b"\0"):
        with pytest.raises(ValueError):
            check_wallet_witness_v3(mutated, witness)


def test_zero_pair_and_duplicate_rules(v3):
    public, witness = v3["transfer"]
    with pytest.raises(ValueError, match="zeroed together"):
        check_wallet_witness_v3(patch(public, 196, bytes(32)), witness)  # envhash1
    with pytest.raises(ValueError, match="zeroed together"):
        check_wallet_witness_v3(patch(public, 164, bytes(32)), witness)  # out1 alone
    with pytest.raises(ValueError, match="duplicate output"):
        check_wallet_witness_v3(patch(public, 164, public[100:132]), witness)
    with pytest.raises(ValueError, match="duplicate output"):
        check_wallet_witness_v3(patch(public, 228, public[164:196]), witness)


def test_transfer_and_exit_kind_rules(v3):
    public, witness = v3["transfer"]
    with pytest.raises(ValueError, match="transparent fields"):
        check_wallet_witness_v3(patch_u64(public, V3_EXIT_AMOUNT_AT, 1), witness)
    with pytest.raises(ValueError, match="transparent fields"):
        check_wallet_witness_v3(patch_u64(public, V3_DEPOSIT_TOTAL_AT, 1), witness)
    # Zero the out0/envhash0 pair together, else the pair rule fires first.
    with pytest.raises(ValueError, match="real recipient note"):
        check_wallet_witness_v3(patch(public, 100, bytes(64)), witness)
    exit_public, exit_witness = v3["exit"]
    with pytest.raises(ValueError, match="no external output"):
        check_wallet_witness_v3(patch(patch(exit_public, 100, bytes([1]) * 32),
                                      132, bytes([2]) * 32), exit_witness)
    with pytest.raises(ValueError, match="amount are required"):
        check_wallet_witness_v3(patch_u64(exit_public, V3_EXIT_AMOUNT_AT, 0),
                                exit_witness)
    with pytest.raises(ValueError, match="deposit amount"):
        check_wallet_witness_v3(patch_u64(exit_public, V3_DEPOSIT_TOTAL_AT, 1),
                                exit_witness)


def test_deposit_kind_rules(v3):
    public, witness = v3["deposit"]
    with pytest.raises(ValueError, match="spend fields"):
        check_wallet_witness_v3(patch(public, 36, bytes([1]) * 32), witness)  # anchor
    with pytest.raises(ValueError, match="spend fields"):
        check_wallet_witness_v3(patch(public, 68, bytes([1]) * 32), witness)  # nullifier
    with pytest.raises(ValueError, match="empty deposit"):
        check_wallet_witness_v3(patch_u64(public, V3_DEPOSIT_TOTAL_AT, 0), witness)
    with pytest.raises(ValueError, match="two real user notes"):
        check_wallet_witness_v3(patch(public, 164, bytes(64)), witness)  # out1+env1


@pytest.mark.parametrize("name", CASES)
def test_witness_length_dispatch(v3, name):
    public, witness = v3[name]
    for mutated in (witness[:-1], witness + b"\0"):
        with pytest.raises(ValueError, match="wrong witness length"):
            check_wallet_witness_v3(public, mutated)


def test_role_and_balance_attacks_rejected(v3):
    public, witness = v3["transfer"]
    # Value hidden behind the zeroed fee slot (as in exit-full shape): swap in
    # the transfer-fee0 journal (zeroed out2) over a witness carrying fee 1.
    fee0_public, fee0_witness = v3["transfer-fee0"]
    hidden = patch(fee0_witness, 3228, (1).to_bytes(8, "little"))
    with pytest.raises(ValueError, match="zeroed fee slot"):
        check_wallet_witness_v3(fee0_public, hidden)
    assert public[228:292] != bytes(64)  # honest transfer carries a real fee note
    # Change slot value bumped without re-committing: opening fails.
    with pytest.raises(ValueError, match="change opening"):
        check_wallet_witness_v3(public, patch(witness, 3188, (501).to_bytes(8, "little")))
    # Balance drift: funding note value edited -> openings of the input die.
    with pytest.raises(ValueError):
        check_wallet_witness_v3(public, patch(witness, 32, (2001).to_bytes(8, "little")))
    # Fee owner is fixed: pointing out2 at the change commitment is a role or
    # duplicate rejection, never an acceptance.
    with pytest.raises(ValueError):
        check_wallet_witness_v3(patch(public, 228, public[164:196]), witness)


def test_public_context_rules(v3):
    public, _ = v3["transfer"]
    tx = decode_payment_v3(public)
    check_public_context_v3(public, SCOPE, {tx.anchor}, set())
    with pytest.raises(ValueError, match="wrong pool"):
        check_public_context_v3(public, bytes(32), {tx.anchor}, set())
    with pytest.raises(ValueError, match="unrecognized root"):
        check_public_context_v3(public, SCOPE, set(), set())
    with pytest.raises(ValueError, match="consumed note"):
        check_public_context_v3(public, SCOPE, {tx.anchor}, {tx.nullifier})
    deposit, _ = v3["deposit"]
    check_public_context_v3(deposit, SCOPE, set(), set())  # zero fields enforced
    with pytest.raises(ValueError, match="not a v3 payment"):
        check_public_context_v3(patch(deposit, 0, bytes([2])), SCOPE, set(), set())
    with pytest.raises(ValueError, match="public fee must stay zero"):
        check_public_context_v3(patch(deposit, V3_FEE_RESERVED_AT, b"\1" + bytes(7)),
                                SCOPE, set(), set())


@pytest.mark.parametrize("vector", v3_reject_vectors(),
                         ids=lambda vector: vector["name"])
def test_hostile_vectors_reject(vector):
    public, witness = bytes.fromhex(vector["public"]), bytes.fromhex(vector["witness"])
    with pytest.raises(ValueError):
        check_wallet_witness_v3(public, witness)


def test_vectors_file_is_byte_exact(tmp_path):
    # The committed cross-lock is exactly what the generator produces; the
    # Rust test golden_vectors_match_check_v3 consumes this same file.
    committed = (Path(__file__).parent / "v3_vectors.json").read_bytes()
    regenerated = write_v3_vectors(tmp_path / "v3_vectors.json").read_bytes()
    assert regenerated == committed
    document = json.loads(committed)
    assert document["generator"].endswith("v3_vectors")
    vectors = document["vectors"]
    assert len(vectors) == 29
    assert sum(1 for vector in vectors if vector["expect"]) == 6
    assert all(vector["expect"] or vector["why"] for vector in vectors)
    for vector in vectors:
        assert len(bytes.fromhex(vector["public"])) == PUBLIC_LEN_V3
        if vector["expect"]:
            assert len(bytes.fromhex(vector["witness"])) == WITNESS_LEN_OF[vector["kind"]]
            assert vector["name"] in CASES
