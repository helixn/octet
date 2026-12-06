# Tier-3 v2 public payment format (VC shielded pool)

Status: M0-a specification. Executed by `relation::check_v2` (Rust, mirrors
`payment_model.check_wallet_witness_v2`). The v1 232-byte journal and its
`payment-intent` vectors stay frozen for historical comparison; v2 is a new,
fixed 284-byte journal selected by the version byte.

## Journal (284 bytes, fixed)

All 32-byte fields are words; all integers are `uint64` little-endian.

| Offset | Size | Field | Notes |
|---:|---:|---|---|
| 0 | 1 | `version` | must be `2` |
| 1 | 1 | `kind` | `0` transfer, `1` exit, `2` deposit |
| 2 | 2 | `reserved` | must be `0, 0` |
| 4 | 32 | `scope` | `digest(b"scope", genesis_id, pool_id)` — unchanged |
| 36 | 32 | `anchor` | pool root (transfer/exit); `0^32` enforced (deposit) |
| 68 | 32 | `nullifier` | keyed spend tag (transfer/exit); `0^32` enforced (deposit) |
| 100 | 32 | `out0` | note commitment `digest(b"note", scope, owner, value, rho)` |
| 132 | 32 | `envhash0` | `digest(b"envelope", envelope_bytes)` — unchanged scheme |
| 164 | 32 | `out1` | second note commitment; `0^32` enforced (exit) |
| 196 | 32 | `envhash1` | second envelope hash; `0^32` enforced (exit) |
| 228 | 32 | `exit_dest` | transparent destination commitment (exit); `0^32` otherwise |
| 260 | 8 | `exit_amount` | exit only; `0` otherwise |
| 268 | 8 | `deposit_total` | deposit only; `0` otherwise |
| 276 | 8 | `fee` | counted exactly once in the journal |

Digest scheme is unchanged: BLAKE2b-256 with domain prefix
`b"VC/pool-research/1\0"` and 4-byte-LE length-prefixed fields.

Signature message tag for every kind:
`payment-intent-v2 = digest(b"payment-intent-v2", public284)`. The ML-DSA-65
signature lives in the witness and is verified against the spending
verification key inside the predicate, exactly as v1 does for
`b"payment-intent"`.

## Predicate rules per kind

Common to all kinds: `version == 2`; `kind <= 2`; `reserved == 0`; the
zero-field enforcement in the table above; duplicate non-zero output
commitments are rejected; `uint64` range comes from the encoding, arithmetic
uses wide integers so no wraparound exists; witness length is checked before
any field is read.

Kind 0 — transfer. The v1 predicate on the new header. Witness layout is
unchanged from v1: `input_note, spending_vk, nullifier_key,
delivery_key_hash, position(u32 LE), siblings[32], output_note0,
output_note1, signature` = 6569 bytes. Checks: owner binding
(`owner_id = digest(b"owner", scope, vk, digest(b"nk", nk),
delivery_key_hash)`); constant-time membership path to `anchor`
(leaf `digest(b"leaf", scope, commitment)`, branch
`digest(b"branch", scope, l, r)`, empty `digest(b"empty", scope)`, depth 32);
keyed nullifier `HMAC-BLAKE2b-256(nk, digest(b"spend-tag", scope, commitment,
u64(position) LE))` equals the journal field; `exit_dest == 0^32`,
`exit_amount == 0`, `deposit_total == 0`; balance
`input.value == out0.value + out1.value + fee`; signature over
`payment-intent-v2` verifies.

Kind 1 — exit. Transfer plus: `exit_dest != 0^32`; `exit_amount > 0` (the
`uint64` range comes from the encoding; a zero-amount transfer is rejected by
the balance equation); `deposit_total == 0`; `out1 == 0^32` and
`envhash1 == 0^32`; and `out0 != 0^32`, `envhash0 != 0^32` — the change note
is `out0` and, even when zero-valued (full-withdrawal case), it must still be
a real note commitment with a real envelope digest. The second output note
slot stays in the witness for a fixed layout but is unconstrained, since no
note opens to `0^32`. Balance `input.value == out0.value + exit_amount + fee`.
Signature covers the whole 284-byte journal.

Kind 2 — deposit. Witness: `note0(72), note1(72), spending_vk(1952),
nullifier_key(32), delivery_key_hash(32), signature(3309)` = 5469 bytes (the
enumerated layout is authoritative; an earlier plan note quoted 6837, which
does not match these components). Checks: `owner_id` equals both
`note0.owner` and `note1.owner`; `out0 == note0.commitment(scope)` and
`out1 == note1.commitment(scope)` (opening checks, same as v1 outputs);
`note0.value + note1.value == deposit_total` EXACTLY — the fee is paid from
transparent inputs outside the pool and must not inflate the notes (the 13→12
VC inflation case must be rejected); `deposit_total > 0`;
`anchor`, `nullifier`, `exit_dest`, `exit_amount` are all zero; signature
over `payment-intent-v2` verifies. The deposit predicate does not constrain
`fee`; the node's transparent balance does (below).

Witness length is kind-specific: dispatch on `public[1]` before reading the
witness; wrong lengths are rejected.

## Economics (node-side, outside the predicate)

- deposit: `Σ transparent_in == change + deposit_total + fee`; the pool is
  credited `+deposit_total` only, so the fee never enters a note.
- exit: exactly one transparent output `(exit_dest, exit_amount)`; the pool
  is debited `-(exit_amount + fee)`.
- transfer: no transparent inputs or outputs.
- Pool delta per journal: `+deposit_total` (deposit), `-fee` (all kinds,
  collected once by the node at execution), `-(exit_amount + fee)` (exit).
  The `fee` field is counted exactly once: it appears in the journal and the
  node's balance rules above reference it once per journal.

## Public preconditions (`check_public_context_v2` / node)

`version/kind/reserved` header validity, per-kind zero-field enforcement,
duplicate non-zero output rejection, `scope` equals the expected pool scope,
`anchor` is a canonical recent root (skipped for deposit, whose anchor must
be zero), and `nullifier` is unspent (skipped for deposit, whose nullifier
must be zero). Consensus additionally requires a verified ZK proof over this
journal. Deposits carry the journal in `pool_payment` and its canonical base64
succinct receipt in `pool_receipt` at transaction level. Both fields are bound
into the signed payload. Transfers and exits carry the same pair in the
existing `proof_spend` input. Transactions outside the pool retain their
existing encoding.
