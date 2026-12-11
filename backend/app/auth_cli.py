import argparse
import getpass
import re
import sys

from sqlalchemy import Engine, func, select, update
from sqlalchemy.orm import Session

from .database import get_engine
from .models import AuditLog, AuthSession, Role, User
from .permissions import ADMINISTRATOR
from .security import hash_password


_EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _prompt_confirmed_password(prompt_label: str) -> str:
    password = getpass.getpass(f"{prompt_label} (12-128 characters): ")
    confirmation = getpass.getpass("Confirm password: ")
    if password != confirmation:
        raise ValueError("Passwords do not match")
    return hash_password(password)


def create_initial_administrator(email: str, *, engine: Engine | None = None) -> None:
    normalized_email = email.strip().casefold()
    if not _EMAIL_PATTERN.fullmatch(normalized_email):
        raise ValueError("Provide a valid email address")

    password_hash = _prompt_confirmed_password("Administrator password")

    with Session(engine or get_engine()) as db:
        existing_admin = db.scalar(
            select(User.id)
            .join(User.roles)
            .where(User.is_active.is_(True), Role.name == ADMINISTRATOR)
            .limit(1)
        )
        if existing_admin is not None:
            raise ValueError(
                "An active administrator already exists; use authenticated user management or reset-password"
            )
        if db.scalar(select(User.id).where(User.email == normalized_email)) is not None:
            raise ValueError("A user with this email already exists")

        role = db.scalar(select(Role).where(Role.name == ADMINISTRATOR))
        if role is None:
            raise RuntimeError("Built-in roles are missing; apply database migrations first")
        user = User(
            email=normalized_email,
            full_name="System Administrator",
            password_hash=password_hash,
            roles=[role],
        )
        db.add(user)
        db.flush()
        db.add(
            AuditLog(
                action="admin.initial_user_created",
                entity_type="user",
                entity_id=user.id,
                details={"roles": [ADMINISTRATOR]},
            )
        )
        db.commit()


def list_administrators(*, engine: Engine | None = None) -> list[dict[str, str | bool | None]]:
    with Session(engine or get_engine()) as db:
        admins = db.scalars(
            select(User)
            .join(User.roles)
            .where(Role.name == ADMINISTRATOR)
            .order_by(User.created_at.asc())
        ).unique().all()
        return [
            {
                "id": str(user.id),
                "username": user.username,
                "email": user.email,
                "full_name": user.full_name,
                "is_active": user.is_active,
            }
            for user in admins
        ]


def reset_administrator_password(
    identifier: str,
    *,
    engine: Engine | None = None,
) -> dict[str, str | None]:
    normalized = identifier.strip().casefold()
    if not normalized:
        raise ValueError("Provide an administrator email address or username")

    target_engine = engine or get_engine()
    with Session(target_engine) as db:
        user = db.scalar(
            select(User)
            .join(User.roles)
            .where(
                Role.name == ADMINISTRATOR,
                User.is_active.is_(True),
                (func.lower(User.email) == normalized)
                | (func.lower(User.username) == normalized),
            )
        )
        if user is None:
            raise ValueError("No active administrator matched that email or username")

    password_hash = _prompt_confirmed_password("New administrator password")

    with Session(target_engine) as db:
        locked_user = db.scalar(
            select(User)
            .where(User.id == user.id, User.is_active.is_(True))
            .with_for_update()
        )
        if locked_user is None:
            raise ValueError("Administrator account is no longer active")

        locked_user.password_hash = password_hash
        revoked = db.execute(
            update(AuthSession)
            .where(AuthSession.user_id == locked_user.id, AuthSession.revoked_at.is_(None))
            .values(revoked_at=func.now())
        )
        db.add(
            AuditLog(
                actor_user_id=locked_user.id,
                action="admin.password_reset_cli",
                entity_type="user",
                entity_id=locked_user.id,
                details={
                    "method": "local_cli",
                    "revoked_sessions": int(revoked.rowcount or 0),
                },
            )
        )
        db.commit()
        return {"email": locked_user.email, "username": locked_user.username}


def main() -> None:
    parser = argparse.ArgumentParser(description="Local administrator provisioning and recovery CLI")
    subparsers = parser.add_subparsers(dest="command", required=True)

    create_admin = subparsers.add_parser("create-admin", help="Provision the initial administrator")
    create_admin.add_argument("--email", required=True)

    subparsers.add_parser("list-admins", help="List configured administrator identifiers")

    reset_pw = subparsers.add_parser(
        "reset-password",
        help="Securely reset an active administrator password via interactive prompt",
    )
    reset_pw.add_argument(
        "--identifier",
        "--email",
        dest="identifier",
        required=True,
        help="Administrator email address or username",
    )

    args = parser.parse_args()

    try:
        if args.command == "create-admin":
            create_initial_administrator(args.email)
            print("Initial administrator created.")
        elif args.command == "list-admins":
            admins = list_administrators()
            if not admins:
                print("No administrator accounts found.")
            for admin in admins:
                print(
                    f"email={admin['email']} username={admin['username'] or '-'} "
                    f"full_name={admin['full_name']!r} active={admin['is_active']}"
                )
        elif args.command == "reset-password":
            result = reset_administrator_password(args.identifier)
            print(f"Password reset completed for {result['email']}.")
    except (ValueError, RuntimeError) as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1) from error


if __name__ == "__main__":
    main()
