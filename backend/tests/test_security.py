import unittest

from argon2 import extract_parameters

from app.permissions import (
    ADMINISTRATOR,
    AUTHORIZED_REVIEWER,
    PLACEMENT_STAFF,
    ROLE_PERMISSIONS,
)
from app.security import (
    csrf_token_for_session,
    csrf_token_matches,
    hash_password,
    hash_session_token,
    verify_password,
)


class SecurityTests(unittest.TestCase):
    def test_password_hash_verifies_without_storing_plaintext(self):
        password = "strong-test-password-2026"
        password_hash = hash_password(password)

        self.assertNotEqual(password_hash, password)
        self.assertTrue(verify_password(password, password_hash))
        self.assertFalse(verify_password("incorrect-password", password_hash))
        self.assertEqual(extract_parameters(password_hash).type.name, "ID")

    def test_password_length_is_bounded(self):
        with self.assertRaises(ValueError):
            hash_password("short")
        with self.assertRaises(ValueError):
            hash_password("x" * 129)

    def test_session_and_csrf_tokens_are_not_interchangeable(self):
        session_token = "opaque-session-token"
        csrf_token = csrf_token_for_session(session_token)

        self.assertNotEqual(hash_session_token(session_token), session_token)
        self.assertTrue(csrf_token_matches(session_token, csrf_token))
        self.assertFalse(csrf_token_matches(session_token, "invalid"))
        self.assertFalse(csrf_token_matches(session_token, None))

    def test_role_permissions_keep_student_data_out_of_admin_only_access(self):
        self.assertIn("students:read", ROLE_PERMISSIONS[PLACEMENT_STAFF])
        self.assertIn("students:read", ROLE_PERMISSIONS[AUTHORIZED_REVIEWER])
        self.assertNotIn("students:read", ROLE_PERMISSIONS[ADMINISTRATOR])
        self.assertIn("users:manage", ROLE_PERMISSIONS[ADMINISTRATOR])


if __name__ == "__main__":
    unittest.main()
