"""RFC 4226 HOTP, compatible with Duo's HOTP 6-digit import."""
import hashlib
import hmac
import struct

MAX_COUNTER = 2**64 - 1


def generate(secret, counter):
    if not isinstance(secret, bytes) or len(secret) < 20:
        raise ValueError("HOTP requires a secret of at least 20 bytes.")
    if type(counter) is not int or not 0 <= counter <= MAX_COUNTER:
        raise ValueError("Invalid HOTP counter.")
    digest = hmac.new(secret, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 15
    number = int.from_bytes(digest[offset:offset + 4], "big") & 0x7fffffff
    return f"{number % 1_000_000:06d}"
