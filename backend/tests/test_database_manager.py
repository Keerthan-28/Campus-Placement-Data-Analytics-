import unittest
from uuid import UUID

from sqlalchemy import create_engine, event
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.database_manager import (
    DatabaseManager,
    StudentIdentityConflictError,
)
from app.models import Base, Role, Skill, Student, StudentSkill, User


class DatabaseManagerTests(unittest.TestCase):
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
        self.manager = DatabaseManager(self.engine)

    def tearDown(self):
        self.engine.dispose()

    def test_upsert_matches_normalized_email_and_updates_existing_student(self):
        created = self.manager.upsert_student(
            {
                "student_number": " STU-101 ",
                "email": " Student@Example.edu ",
                "full_name": "A Student",
            }
        )
        updated = self.manager.upsert_student(
            {"email": "student@example.edu", "department": "Computer Science"}
        )

        self.assertEqual(created.id, updated.id)
        self.assertEqual(updated.email, "student@example.edu")
        self.assertEqual(updated.department, "Computer Science")
        self.assertIsNotNone(created.created_at)
        self.assertIsNotNone(updated.updated_at)
        self.assertEqual(self.manager.count_students(), 1)

    def test_student_update_can_change_non_identity_fields(self):
        student = self.manager.upsert_student(
            {"student_number": "STU-102", "full_name": "Another Student"}
        )

        updated = self.manager.update_student(student.id, {"program": "Data Science"})

        self.assertEqual(updated.id, student.id)
        self.assertEqual(updated.program, "Data Science")
        self.assertEqual(updated.student_number, "STU-102")
        self.assertIsNotNone(updated.updated_at)

    def test_conflicting_identity_keys_are_rejected(self):
        first = self.manager.upsert_student(
            {"student_number": "STU-201", "email": "one@example.edu", "full_name": "One"}
        )
        second = self.manager.upsert_student(
            {"student_number": "STU-202", "email": "two@example.edu", "full_name": "Two"}
        )

        with self.assertRaises(StudentIdentityConflictError):
            self.manager.upsert_student(
                {
                    "student_number": "STU-201",
                    "email": "two@example.edu",
                    "full_name": "Conflicting",
                }
            )
        with self.assertRaises(StudentIdentityConflictError):
            self.manager.update_student(first.id, {"email": second.email})

        self.assertEqual(self.manager.count_students(), 2)

    def test_batch_upsert_rolls_back_if_identity_keys_conflict(self):
        self.manager.upsert_student(
            {"student_number": "STU-251", "email": "batch-one@example.edu", "full_name": "One"}
        )
        self.manager.upsert_student(
            {"student_number": "STU-252", "email": "batch-two@example.edu", "full_name": "Two"}
        )

        with self.assertRaises(StudentIdentityConflictError):
            self.manager.upsert_students(
                [
                    {
                        "student_number": "STU-253",
                        "email": "batch-new@example.edu",
                        "full_name": "Would roll back",
                    },
                    {
                        "student_number": "STU-251",
                        "email": "batch-two@example.edu",
                        "full_name": "Conflicting",
                    },
                ]
            )

        self.assertEqual(self.manager.count_students(), 2)

    def test_user_roles_and_student_skills_relationships_persist(self):
        with self.manager.transaction() as session:
            role = Role(name="placement_staff")
            user = User(email="staff@example.edu", password_hash="hash", full_name="Staff User")
            user.roles.append(role)

            student = Student(student_number="STU-301", full_name="Student")
            skill = Skill(name="Python", category="Programming")
            student.student_skills.append(StudentSkill(skill=skill))
            session.add_all([user, student])
            session.flush()
            user_id = user.id
            student_id = student.id

        with Session(self.engine) as session:
            persisted_user = session.get(User, user_id)
            persisted_student = session.get(Student, student_id)
            self.assertEqual([role.name for role in persisted_user.roles], ["placement_staff"])
            self.assertEqual([skill.name for skill in persisted_student.skills], ["Python"])
            self.assertIsInstance(persisted_user.id, UUID)

    def test_transaction_rolls_back_on_foreign_key_failure(self):
        with self.assertRaises(IntegrityError):
            with self.manager.transaction() as session:
                session.add(Student(student_number="STU-401", full_name="Will roll back"))
                session.flush()
                session.add(
                    StudentSkill(
                        student_id=UUID("00000000-0000-0000-0000-000000000001"),
                        skill_id=UUID("00000000-0000-0000-0000-000000000002"),
                    )
                )
                session.flush()

        self.assertEqual(self.manager.count_students(), 0)


if __name__ == "__main__":
    unittest.main()
