"""Create an initial account interactively without logging its password."""

from argparse import ArgumentParser
from getpass import getpass

from backend import create_app, db
from backend.auth import hash_password, valid_password
from backend.db_models import User


def main():
    parser = ArgumentParser()
    parser.add_argument("username")
    parser.add_argument("--org", default="BUT")
    parser.add_argument("--admin", action="store_true")
    args = parser.parse_args()
    if (
        not 1 <= len(args.username.strip()) <= 255
        or not 1 <= len(args.org.strip()) <= 10
    ):
        parser.error("Invalid username or organization")
    password = getpass()
    if not valid_password(password) or password != getpass("Confirm password: "):
        parser.error(
            "Passwords must match and contain at least 12 characters and at most 72 bytes"
        )
    with create_app().app_context():
        user = User(
            username=args.username.strip(),
            org=args.org.strip(),
            is_admin=args.admin,
            password=hash_password(password),
        )
        db.session.add(user)
        db.session.commit()
        print(f"Created user ID {user.id}")


if __name__ == "__main__":
    main()
