"""Generate an administrator password hash without placing passwords in argv."""

from __future__ import annotations

import argparse
import getpass
import sys

from argon2 import PasswordHasher


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate PARRO_ADMIN_PASSWORD_HASH for server configuration")
    parser.add_argument("--stdin", action="store_true", help="Read one password line from standard input")
    parser.add_argument(
        "--extra-username",
        help="Print a PARRO_EXTRA_ADMINS entry (username:hash) for an additional administrator",
    )
    args = parser.parse_args()
    if args.stdin:
        password = sys.stdin.readline().rstrip("\r\n")
    else:
        password = getpass.getpass("Administrator password: ")
        if password != getpass.getpass("Confirm password: "):
            print("Passwords do not match.", file=sys.stderr)
            return 1
    if len(password) < 10:
        print("Use a password of at least 10 characters.", file=sys.stderr)
        return 1
    password_hash = PasswordHasher().hash(password)
    # Single quotes prevent Compose from interpreting the Argon2 dollar signs.
    if args.extra_username is not None:
        username = args.extra_username
        if not username.strip() or len(username) > 100 or any(char in username for char in ":;'"):
            print("Use a username without ':', ';' or quotes, at most 100 characters.", file=sys.stderr)
            return 1
        # Join several entries with ';' inside the same quotes.
        print(f"PARRO_EXTRA_ADMINS='{username}:{password_hash}'")
    else:
        print(f"PARRO_ADMIN_PASSWORD_HASH='{password_hash}'")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
