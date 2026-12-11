"""Password hashing: Argon2id with OWASP's recommended parameters.

fastapi-users' default Argon2 settings use 64 MiB per hash, so a burst of 100
simultaneous logins needs ~6.4 GB on one replica. OWASP's Password Storage Cheat
Sheet recommends m=19 MiB, t=2, p=1 as the Argon2id baseline, which keeps the
same order of attacker cost per guess at under a third of the server memory.

bcrypt stays registered only to verify hashes created before Argon2 was the
default. ``verify_and_update`` re-hashes any bcrypt hash, or any Argon2 hash with
other parameters, with these settings at the user's next successful login.
"""

from fastapi_users.password import PasswordHelper
from pwdlib import PasswordHash
from pwdlib.hashers.argon2 import Argon2Hasher
from pwdlib.hashers.bcrypt import BcryptHasher

ARGON2_TIME_COST = 2
ARGON2_MEMORY_COST_KIB = 19 * 1024
ARGON2_PARALLELISM = 1

PASSWORD_HASH = PasswordHash((
    Argon2Hasher(time_cost=ARGON2_TIME_COST, memory_cost=ARGON2_MEMORY_COST_KIB,
                 parallelism=ARGON2_PARALLELISM),
    BcryptHasher(),
))
password_helper = PasswordHelper(PASSWORD_HASH)
