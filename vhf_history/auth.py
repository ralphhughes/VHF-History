from __future__ import annotations

import argparse
import hashlib
import hmac
import secrets
from dataclasses import dataclass
from getpass import getpass


@dataclass(frozen=True)
class AuthConfig:
    username: str
    password_hash: str
    session_secret: str

    @classmethod
    def from_environment(cls, environment: dict[str, str]) -> "AuthConfig":
        username = environment.get("VHF_USERNAME", "").strip()
        password_hash = environment.get("VHF_PASSWORD_HASH", "").strip()
        session_secret = environment.get("VHF_SESSION_SECRET", "").strip()
        if not username:
            raise ValueError("VHF_USERNAME is required")
        if not password_hash:
            raise ValueError("VHF_PASSWORD_HASH is required")
        if not session_secret:
            raise ValueError("VHF_SESSION_SECRET is required")
        return cls(username, password_hash, session_secret)


def hash_password(password: str, iterations: int = 210_000) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, iterations
    )
    return f"pbkdf2_sha256${iterations}${salt.hex()}${digest.hex()}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        algorithm, raw_iterations, raw_salt, raw_digest = encoded.split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False
        iterations = int(raw_iterations)
        salt = bytes.fromhex(raw_salt)
        expected = bytes.fromhex(raw_digest)
    except (ValueError, TypeError):
        return False
    if iterations < 1 or not salt or not expected:
        return False
    actual = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, iterations
    )
    return hmac.compare_digest(actual, expected)


def _main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("password", nargs="?")
    arguments = parser.parse_args()
    password = arguments.password or getpass("Password: ")
    if not password:
        parser.error("Password cannot be empty")
    print(hash_password(password))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
