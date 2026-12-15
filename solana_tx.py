"""Unsigned Solana Legacy transaction serialization for Blinks attestations.

Builds a valid unsigned transaction invoking the SPL Memo program
(MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr) with a UTF-8 proof memo.
One empty 64-byte signature slot; the user's wallet signs exclusively —
this server never holds keys. Pure stdlib; unit-tested byte layout.
"""

from __future__ import annotations

import base64

from diligence import b58decode

MEMO_PROGRAM_ID = "MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr"


def _shortvec(n):
    out = bytearray()
    while True:
        byte = n & 0x7F
        n >>= 7
        if n:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def build_unsigned_memo_tx(fee_payer_b58, blockhash_b58, memo_text):
    """Serialize [1 empty sig][header 1,0,1][feePayer, MemoProg][blockhash][memo ix]."""
    fee_payer = b58decode(fee_payer_b58)
    blockhash = b58decode(blockhash_b58)
    memo_program = b58decode(MEMO_PROGRAM_ID)
    if len(fee_payer) != 32 or len(blockhash) != 32 or len(memo_program) != 32:
        raise ValueError("fee payer, blockhash and memo program must be 32-byte base58 keys")
    data = memo_text.encode("utf-8")
    if len(data) > 1000:
        raise ValueError("memo too large for a Solana transaction (max 1000 bytes)")
    message = (
        bytes([1, 0, 1])                       # header: 1 sig, 0 readonly-signed, 1 readonly-unsigned
        + _shortvec(2)                         # account keys
        + fee_payer
        + memo_program
        + blockhash                            # recent blockhash
        + _shortvec(1)                         # one instruction
        + bytes([1])                           # programId index = memo program
        + _shortvec(0)                         # accounts: canonical Memo carries none
        + _shortvec(len(data)) + data          # memo bytes
    )
    tx = _shortvec(1) + b"\x00" * 64 + message
    return base64.b64encode(tx).decode("ascii")
