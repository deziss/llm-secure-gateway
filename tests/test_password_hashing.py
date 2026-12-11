"""Argon2id with OWASP parameters; legacy hashes verify and are upgraded on login."""
import bcrypt
from argon2 import PasswordHasher

from llm_gateway.auth.passwords import password_helper


def test_new_hashes_use_owasp_argon2id_params():
    h = password_helper.hash("correct horse battery staple")
    assert h.startswith("$argon2id$v=19$m=19456,t=2,p=1$")
    ok, updated = password_helper.verify_and_update("correct horse battery staple", h)
    assert ok and updated is None
    assert password_helper.verify_and_update("wrong", h) == (False, None)


def test_legacy_bcrypt_hash_verifies_and_is_upgraded():
    legacy = bcrypt.hashpw(b"s3cret-pass", bcrypt.gensalt(rounds=4)).decode()
    ok, updated = password_helper.verify_and_update("s3cret-pass", legacy)
    assert ok and updated and updated.startswith("$argon2id$v=19$m=19456,t=2,p=1$")


def test_old_default_argon2_params_are_upgraded():
    old = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=4).hash("s3cret-pass")
    ok, updated = password_helper.verify_and_update("s3cret-pass", old)
    assert ok and updated and "m=19456,t=2,p=1" in updated


def test_user_manager_uses_shared_helper():
    from llm_gateway.auth.manager import UserManager
    assert UserManager(user_db=None).password_helper is password_helper
