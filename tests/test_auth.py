from vhf_history.auth import hash_password, verify_password


def test_password_hash_is_verified_with_the_original_password() -> None:
    encoded = hash_password("correct horse battery staple", iterations=1_000)

    assert verify_password("correct horse battery staple", encoded)
    assert not verify_password("wrong password", encoded)


def test_password_hash_rejects_malformed_values() -> None:
    assert not verify_password("secret", "")
    assert not verify_password("secret", "bcrypt$not-supported")
