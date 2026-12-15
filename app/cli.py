"""Operator commands, run on the server (never exposed over HTTP).

    python -m app.cli create-user --email me@example.com [--display-name Me]
    python -m app.cli reset-password --email me@example.com

In Docker:  docker compose run --rm api python -m app.cli create-user --email ...

Passwords are never taken as arguments (they would end up in shell history and the
process list): they are prompted for twice, or read from stdin with --password-stdin.
"""

import argparse
import asyncio
import getpass
import sys
from collections.abc import Callable
from typing import TextIO

from app.auth import service
from app.auth.sessions import AuthSessions
from app.core.config import get_settings
from app.core.db import create_engine, create_sessionmaker


class CliError(Exception):
    pass


def read_password(
    *,
    from_stdin: bool,
    stdin: TextIO | None = None,
    prompt: Callable[[str], str] = getpass.getpass,
) -> str:
    if from_stdin:
        password = (stdin or sys.stdin).readline().rstrip("\r\n")
    else:
        password = prompt("Password: ")
        if prompt("Repeat password: ") != password:
            raise CliError("passwords do not match")
    if not service.MIN_PASSWORD_LENGTH <= len(password) <= service.MAX_PASSWORD_LENGTH:
        raise CliError(
            f"password must be {service.MIN_PASSWORD_LENGTH}-"
            f"{service.MAX_PASSWORD_LENGTH} characters"
        )
    return password


async def _create_user(email: str, password: str, display_name: str | None) -> str:
    engine = create_engine(get_settings())
    try:
        async with create_sessionmaker(engine)() as db:
            user = await service.create_user(
                db, email=email, password=password, display_name=display_name
            )
            return f"created user {user.email} ({user.id})"
    except service.EmailTaken as exc:
        raise CliError(f"a user with email {email!r} already exists") from exc
    except service.InvalidCredentialsInput as exc:
        raise CliError(str(exc)) from exc
    finally:
        await engine.dispose()


async def _reset_password(email: str, password: str) -> str:
    settings = get_settings()
    engine = create_engine(settings)
    try:
        async with create_sessionmaker(engine)() as db:
            user = await service.set_password(db, email=email, password=password)
            if user is None:
                raise CliError(f"no user with email {email!r}")
            # A new password must lock out anyone holding a session from the old one.
            await AuthSessions(db, settings).revoke_all(user.id, "password_reset")
            return f"password reset for {user.email}; all sessions signed out"
    except service.InvalidCredentialsInput as exc:
        raise CliError(str(exc)) from exc
    finally:
        await engine.dispose()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.cli", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)

    create = sub.add_parser("create-user", help="create an account (e.g. the owner)")
    create.add_argument("--email", required=True)
    create.add_argument("--display-name")
    create.add_argument("--password-stdin", action="store_true", help="read password from stdin")

    reset = sub.add_parser("reset-password", help="set a new password and sign out everywhere")
    reset.add_argument("--email", required=True)
    reset.add_argument("--password-stdin", action="store_true", help="read password from stdin")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        password = read_password(from_stdin=args.password_stdin)
        if args.command == "create-user":
            message = asyncio.run(_create_user(args.email, password, args.display_name))
        else:
            message = asyncio.run(_reset_password(args.email, password))
    except CliError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(message)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
