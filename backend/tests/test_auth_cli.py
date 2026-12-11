from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.auth_cli import list_administrators, reset_administrator_password
from app.models import AuditLog, AuthSession, Base, Role, Student, User
from app.permissions import ADMINISTRATOR, PLACEMENT_STAFF
from app.security import hash_password, hash_session_token, verify_password


class AuthCliTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite+pysqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )

        @event.listens_for(self.engine, "connect")
        def enable_foreign_keys(connection, _):
            cursor = connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        Base.metadata.create_all(self.engine)
        with Session(self.engine) as db:
            admin_role = Role(name=ADMINISTRATOR, description="Admin")
            staff_role = Role(name=PLACEMENT_STAFF, description="Staff")
            db.add_all([admin_role, staff_role])
            db.flush()

            self.admin_user = User(
                email="admin@example.edu",
                username="sysadmin",
                full_name="System Administrator",
                password_hash=hash_password("OldAdminPass123!"),
                is_active=True,
                roles=[admin_role],
            )
            self.staff_user = User(
                email="staff@example.edu",
                username="staff1",
                full_name="Placement Officer",
                password_hash=hash_password("StaffPass123456!"),
                is_active=True,
                roles=[staff_role],
            )
            student = Student(student_number="S-999", department="CSE")
            db.add_all([self.admin_user, self.staff_user, student])
            db.flush()
            db.add(
                AuthSession(
                    user_id=self.admin_user.id,
                    token_hash=hash_session_token("existing-session-token"),
                    expires_at=datetime.now(timezone.utc) + timedelta(hours=6),
                )
            )
            db.commit()

    def test_list_and_reset_administrator_password_by_email_or_username(self):
        admins = list_administrators(engine=self.engine)
        self.assertEqual(len(admins), 1)
        self.assertEqual(admins[0]["email"], "admin@example.edu")
        self.assertEqual(admins[0]["username"], "sysadmin")

        with patch(
            "app.auth_cli.getpass.getpass",
            side_effect=["NewAdminPass123!", "NewAdminPass123!"],
        ):
            result = reset_administrator_password("SYSADMIN", engine=self.engine)

        self.assertEqual(result["email"], "admin@example.edu")
        with Session(self.engine) as db:
            refreshed = db.scalar(select(User).where(User.email == "admin@example.edu"))
            self.assertTrue(verify_password("NewAdminPass123!", refreshed.password_hash))
            self.assertFalse(verify_password("OldAdminPass123!", refreshed.password_hash))

            # Active session for that admin is revoked; other users and student data stay intact.
            admin_session = db.scalar(
                select(AuthSession).where(AuthSession.user_id == refreshed.id)
            )
            self.assertIsNotNone(admin_session.revoked_at)

            staff = db.scalar(select(User).where(User.email == "staff@example.edu"))
            self.assertTrue(verify_password("StaffPass123456!", staff.password_hash))
            self.assertEqual(
                db.scalar(select(Student.student_number)),
                "S-999",
            )
            audit = db.scalar(
                select(AuditLog).where(AuditLog.action == "admin.password_reset_cli")
            )
            self.assertIsNotNone(audit)
            self.assertEqual(audit.details["revoked_sessions"], 1)

    def test_reset_rejects_mismatched_passwords_and_non_admin_accounts(self):
        with self.assertRaises(ValueError):
            reset_administrator_password("staff@example.edu", engine=self.engine)

        with patch(
            "app.auth_cli.getpass.getpass",
            side_effect=["FirstPass12345!", "DifferentPass123!"],
        ):
            with self.assertRaises(ValueError):
                reset_administrator_password("admin@example.edu", engine=self.engine)

        with Session(self.engine) as db:
            admin = db.scalar(select(User).where(User.email == "admin@example.edu"))
            self.assertTrue(verify_password("OldAdminPass123!", admin.password_hash))


if __name__ == "__main__":
    unittest.main()
