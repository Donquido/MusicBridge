import os

from cryptography.fernet import Fernet, InvalidToken


class CredentialError(ValueError):
    """The configured key is unusable or the stored data cannot be decrypted."""


def _cipher() -> Fernet:
    key = os.environ.get("ENCRYPTION_KEY")
    if not key:
        raise CredentialError("ENCRYPTION_KEY is required to use saved credentials")
    try:
        return Fernet(key)
    except ValueError:
        raise CredentialError("ENCRYPTION_KEY must be a Fernet key") from None


def encrypt_credentials(credentials: bytes) -> bytes:
    return _cipher().encrypt(credentials)


def decrypt_credentials(encrypted_credentials: bytes) -> bytes:
    try:
        return _cipher().decrypt(encrypted_credentials)
    except InvalidToken:
        raise CredentialError(
            "Cannot decrypt saved credentials with the configured ENCRYPTION_KEY"
        ) from None
