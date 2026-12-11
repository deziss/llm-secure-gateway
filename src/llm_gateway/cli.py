"""Admin CLI: ``python -m llm_gateway.cli [create-superuser] [--email E] [--password P]``.

Missing values are prompted for (the password twice, hidden).
"""
import argparse
import asyncio
import getpass
import logging
import sys
from .database import engine
from .auth.models import User
from .auth.schemas import UserCreate
from .auth.manager import UserManager
from fastapi_users.db import SQLAlchemyUserDatabase
from sqlalchemy.orm import sessionmaker
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

async def create_superuser_async(email: str, password: str) -> None:
    async_session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    
    async with async_session() as session:
        user_db = SQLAlchemyUserDatabase(session, User)
        user_manager = UserManager(user_db)
        
        try:
            user = await user_manager.create(
                UserCreate(
                    email=email,
                    password=password,
                    is_superuser=True,
                    is_active=True,
                    is_verified=True
                )
            )
            logger.info("Superuser created: %s", user.email)
        except Exception as e:
            logger.error("Error creating superuser: %s", e)

def _prompt_password() -> str:
    while True:
        pw = getpass.getpass("Password: ")
        if pw and pw == getpass.getpass("Repeat for confirmation: "):
            return pw
        print("Error: the two entered values do not match.", file=sys.stderr)


def main(argv=None) -> None:
    """Create a new superuser with full admin privileges."""
    parser = argparse.ArgumentParser(prog="llm_gateway.cli", description=main.__doc__)
    parser.add_argument("command", nargs="?", default="create-superuser", choices=["create-superuser"])
    parser.add_argument("--email")
    parser.add_argument("--password")
    args = parser.parse_args(argv)
    email = args.email or input("Email: ").strip()
    password = args.password or _prompt_password()
    asyncio.run(create_superuser_async(email, password))


if __name__ == "__main__":
    main()
