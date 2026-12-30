#!/usr/bin/env python3
"""Reset a user's password and sign out all of that user's sessions.

The gateway uses DEFAULT_ADMIN_PASSWORD only to create the first admin; it never
overwrites a stored password at startup. Run this to apply a new one.

Usage:
    python scripts/reset_admin_password.py                      # DEFAULT_ADMIN_EMAIL / DEFAULT_ADMIN_PASSWORD
    python scripts/reset_admin_password.py --prompt             # type the new password instead
    python scripts/reset_admin_password.py --email a@b.c --prompt
"""

import argparse
import asyncio
import getpass
import os
import sys

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_PROJECT_ROOT, "src"))


async def reset_password(email: str, password: str) -> bool:
    """Store the new password and revoke sessions. Returns False for an unknown email."""
    from sqlalchemy import select

    from llm_gateway.auth.models import User
    from llm_gateway.auth.passwords import password_helper
    from llm_gateway.auth.users import mark_user_sessions_revoked
    from llm_gateway.database import get_session_context

    async with get_session_context() as session:
        user = (await session.execute(select(User).where(User.email == email))).scalars().first()
        if user is None:
            return False
        user.hashed_password = password_helper.hash(password)
        session.add(user)
        await mark_user_sessions_revoked(session, user.id)
        await session.commit()
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description="Reset a gateway user's password")
    parser.add_argument("--email", default=os.getenv("DEFAULT_ADMIN_EMAIL", ""),
                        help="account to reset (default: DEFAULT_ADMIN_EMAIL)")
    parser.add_argument("--prompt", action="store_true",
                        help="ask for the password instead of using DEFAULT_ADMIN_PASSWORD")
    args = parser.parse_args()

    if args.prompt:
        password = getpass.getpass("New password: ")
        if password != getpass.getpass("Repeat password: "):
            print("Passwords do not match.", file=sys.stderr)
            return 1
    else:
        password = os.getenv("DEFAULT_ADMIN_PASSWORD", "")
    if not args.email or not password:
        print("An email and a password are required (see --help).", file=sys.stderr)
        return 1

    if not asyncio.run(reset_password(args.email, password)):
        print(f"No user with email {args.email}.", file=sys.stderr)
        return 1
    print(f"Password reset for {args.email}. Existing sessions end within a minute.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
