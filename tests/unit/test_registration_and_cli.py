import io
from unittest.mock import MagicMock

import pytest

from app import cli
from app.auth import service
from app.core.config import Settings


async def test_registration_is_closed_even_with_an_empty_database() -> None:
    db = MagicMock()
    with pytest.raises(service.RegistrationClosed):
        await service.register(
            db,
            Settings(registration_open=False),
            email="owner@example.com",
            password="long-enough-pw",
            display_name=None,
        )
    assert not db.mock_calls  # refused before touching the database


@pytest.mark.parametrize(
    ("email", "password", "match"),
    [
        ("not-an-email", "long-enough-pw", "email"),
        ("me@example.com", "short", "password"),
        ("me@example.com", "x" * 257, "password"),
    ],
)
def test_new_credentials_are_validated(email: str, password: str, match: str) -> None:
    with pytest.raises(service.InvalidCredentialsInput, match=match):
        service.validate_new_credentials(email, password)


def test_email_is_normalized() -> None:
    assert service.validate_new_credentials(" Me@Example.COM ", "long-enough-pw") == (
        "me@example.com"
    )


class TestReadPassword:
    def test_prompts_twice(self) -> None:
        answers = iter(["long-enough-pw", "long-enough-pw"])
        assert cli.read_password(from_stdin=False, prompt=lambda _: next(answers)) == (
            "long-enough-pw"
        )

    def test_mismatch_is_rejected(self) -> None:
        answers = iter(["long-enough-pw", "different-pw!!"])
        with pytest.raises(cli.CliError, match="do not match"):
            cli.read_password(from_stdin=False, prompt=lambda _: next(answers))

    def test_stdin(self) -> None:
        stdin = io.StringIO("long-enough-pw\n")
        assert cli.read_password(from_stdin=True, stdin=stdin) == "long-enough-pw"

    def test_too_short_is_rejected(self) -> None:
        with pytest.raises(cli.CliError, match="characters"):
            cli.read_password(from_stdin=True, stdin=io.StringIO("short\n"))


def test_password_is_not_accepted_as_an_argument() -> None:
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["create-user", "--email", "a@b.co", "--password", "x"])


def test_main_reports_errors_without_touching_the_database(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO("short\n"))
    assert cli.main(["create-user", "--email", "a@b.co", "--password-stdin"]) == 1
    assert "error:" in capsys.readouterr().err
