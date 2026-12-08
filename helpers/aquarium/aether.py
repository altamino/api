import logging
from base64 import urlsafe_b64decode, urlsafe_b64encode
from os import urandom

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from helpers.config import Config


class _Aether:
    """
    AES-128 / AES-192 / AES-256 encryption facade singleton.
    """

    def __init__(self, key_bits: int = 256, key: bytes | str | None = None):
        if key_bits not in (128, 192, 256):
            raise ValueError("Invalid AES key length.")

        if key is not None:
            self.key = key if isinstance(key, bytes) else key.encode()
            # AES only takes these lengths; catching it here gives a clear error
            # instead of a Cipher() failure at import time.
            if len(self.key) not in (16, 24, 32):
                raise ValueError(
                    f"AES key must be 16, 24 or 32 bytes, got {len(self.key)}"
                )
        else:
            # No key configured: fall back to an ephemeral one so standalone
            # scripts still work, but make it loud. A random key per process
            # produces different inspectors in every worker, which splits
            # rate-limit counters (Config.validate() refuses to start the API
            # in this state).
            logging.getLogger(__name__).warning(
                "AETHER_KEY is not set; using an ephemeral per-process key"
            )
            self.key = urandom(key_bits // 8)

        self.cipher = Cipher(algorithms.AES(self.key), modes.ECB())

    def _encrypt_raw(self, data: bytes | str) -> bytes:
        if isinstance(data, str):
            data = data.encode()

        padder = padding.PKCS7(128).padder()
        padded_data = padder.update(data) + padder.finalize()

        encryptor = self.cipher.encryptor()
        return encryptor.update(padded_data) + encryptor.finalize()

    def encrypt(self, data: bytes | str) -> bytes:
        return urlsafe_b64encode(self._encrypt_raw(data))

    def encrypt_hex(self, data: bytes | str) -> str:
        """Hex form of the ciphertext, for values used as opaque identifiers.

        Unlike base64 there is never any "=" padding and every character is
        in [0-9a-f], which is what Turnstile accepts for its cdata field.
        """
        return self._encrypt_raw(data).hex()

    # alias for encrypt
    def encode(self, data: bytes | str) -> bytes:
        return self.encrypt(data)

    # alias for encrypt_hex
    def encode_hex(self, data: bytes | str) -> str:
        return self.encrypt_hex(data)

    def decrypt(self, data: bytes) -> bytes:
        decryptor = self.cipher.decryptor()
        decrypted_padded = (
            decryptor.update(urlsafe_b64decode(data)) + decryptor.finalize()
        )

        unpadder = padding.PKCS7(128).unpadder()
        return unpadder.update(decrypted_padded) + unpadder.finalize()

    # alias for decrypt
    def decode(self, data: bytes) -> bytes:
        return self.decrypt(data)


Aether = _Aether(key=Config.AETHER_KEY)
