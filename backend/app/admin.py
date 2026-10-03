"""Generate an administrator password hash without placing passwords in argv."""

from __future__ import annotations

import argparse
import getpass
import sys

from argon2 import PasswordHasher


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate PARRO_ADMIN_PASSWORD_HASH for server configuration")
    parser.add_argument("--stdin", action="store_true", help="Read one password line from standard input")
    args = parser.parse_args()
    if args.stdin:
        password = sys.stdin.readline().rstrip("\r\n")
    else:
        password = getpass.getpass("Administrator password: ")
        if password != getpass.getpass("Confirm password: "):
            print("Passwords do not match.", file=sys.stderr)
            return 1
    if len(password) < 12:
        print("Use a password of at least 12 characters.", file=sys.stderr)
        return 1
    # Single quotes prevent Compose from interpreting the Argon2 dollar signs.
    print(f"PARRO_ADMIN_PASSWORD_HASH='{PasswordHasher().hash(password)}'")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
