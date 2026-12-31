"""Callback data and EIP-2612 permits for the migration zaps."""

from eth_abi import encode
from eth_account import Account
from eth_utils import keccak

NO_PERMIT = (0, 0, bytes(32), bytes(32))
PERMIT_TYPEHASH = keccak(
    text="Permit(address owner,address spender,uint256 value,uint256 nonce,uint256 deadline)"
)


def encode_migration(from_id, to_id, min_price=0, permit=NO_PERMIT) -> bytes:
    return encode(
        ["uint256", "uint256", "uint256", "(uint256,uint8,bytes32,bytes32)"],
        [from_id, to_id, min_price, permit],
    )


def sign_permit(token, key, spender, value, deadline=2**256 - 1) -> tuple:
    """`token` exposes nonces() and DOMAIN_SEPARATOR(); `key` is the owner's private key."""
    owner = Account.from_key(key).address
    struct = keccak(
        encode(
            ["bytes32", "address", "address", "uint256", "uint256", "uint256"],
            [PERMIT_TYPEHASH, owner, spender, value, token.nonces(owner), deadline],
        )
    )
    signed = Account.unsafe_sign_hash(
        keccak(b"\x19\x01" + token.DOMAIN_SEPARATOR() + struct), key
    )
    return (
        deadline,
        signed.v,
        signed.r.to_bytes(32, "big"),
        signed.s.to_bytes(32, "big"),
    )
