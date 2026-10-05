import io

from argon2 import PasswordHasher

from app.admin import main


def test_password_hash_is_compose_safe(monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["parro-admin", "--stdin"])
    monkeypatch.setattr("sys.stdin", io.StringIO("strong-test-password-123\n"))
    assert main() == 0
    line = capsys.readouterr().out.strip()
    assert line.startswith("PARRO_ADMIN_PASSWORD_HASH='")
    encoded = line.split("=", 1)[1][1:-1]
    assert PasswordHasher().verify(encoded, "strong-test-password-123")
    assert "strong-test-password" not in line


def test_short_password_does_not_emit_credentials(monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["parro-admin", "--stdin"])
    monkeypatch.setattr("sys.stdin", io.StringIO("short\n"))
    assert main() == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert "10 characters" in output.err


def test_ten_character_password_is_accepted_and_nine_is_rejected(monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["parro-admin", "--stdin"])
    monkeypatch.setattr("sys.stdin", io.StringIO("123456789\n"))
    assert main() == 1
    assert capsys.readouterr().out == ""
    monkeypatch.setattr("sys.stdin", io.StringIO("1234567890\n"))
    assert main() == 0
    encoded = capsys.readouterr().out.strip().split("=", 1)[1][1:-1]
    assert PasswordHasher().verify(encoded, "1234567890")
