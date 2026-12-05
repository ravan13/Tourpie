"""Focused unit tests for the Step 1 agency status foundation.

Covers:
  * models.AgencyStatus enum values
  * deps._normalize_agency_status (strings, enums, None/blank)
  * deps._role_value (enum and string roles)

These helpers are pure vocabulary utilities; no database or network access is
required.

Run with:
    backend/.venv/Scripts/python.exe tests/test_agency_status_foundation.py
    (or: python -m unittest discover -s tests -t tests)
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import deps, models  # noqa: E402


class TestAgencyStatusEnum(unittest.TestCase):
    def test_enum_values(self):
        self.assertEqual(models.AgencyStatus.PENDING.value, "pending")
        self.assertEqual(models.AgencyStatus.ACTIVE.value, "active")
        self.assertEqual(models.AgencyStatus.REJECTED.value, "rejected")
        self.assertEqual(models.AgencyStatus.SUSPENDED.value, "suspended")
        self.assertEqual(models.AgencyStatus.DELETED.value, "deleted")

    def test_enum_is_distinct_from_application_status(self):
        # AgencyStatus is a separate vocabulary from AgencyApplicationStatus.
        self.assertNotEqual(models.AgencyStatus.REJECTED, models.AgencyApplicationStatus.REJECTED)
        self.assertEqual(models.AgencyStatus.REJECTED.value, models.AgencyApplicationStatus.REJECTED.value)


class TestNormalizeAgencyStatus(unittest.TestCase):
    def test_lowercase_strings(self):
        for value in ("pending", "active", "rejected", "suspended", "deleted"):
            self.assertEqual(deps._normalize_agency_status(value), value)

    def test_uppercase_and_mixed_case_strings(self):
        self.assertEqual(deps._normalize_agency_status("ACTIVE"), "active")
        self.assertEqual(deps._normalize_agency_status("Active"), "active")
        self.assertEqual(deps._normalize_agency_status("ReJeCtEd"), "rejected")

    def test_whitespace_is_stripped(self):
        self.assertEqual(deps._normalize_agency_status("  pending  "), "pending")

    def test_enum_instances(self):
        self.assertEqual(deps._normalize_agency_status(models.AgencyStatus.PENDING), "pending")
        self.assertEqual(deps._normalize_agency_status(models.AgencyStatus.ACTIVE), "active")
        self.assertEqual(deps._normalize_agency_status(models.AgencyStatus.REJECTED), "rejected")
        self.assertEqual(deps._normalize_agency_status(models.AgencyStatus.SUSPENDED), "suspended")
        self.assertEqual(deps._normalize_agency_status(models.AgencyStatus.DELETED), "deleted")

    def test_str_subclass_enum_instance(self):
        # A (str, enum.Enum) member normalizes through its .value as well.
        self.assertEqual(deps._normalize_agency_status(models.AgencySubscriptionStatus.ACTIVE), "active")

    def test_none_and_empty(self):
        self.assertEqual(deps._normalize_agency_status(None), "")
        self.assertEqual(deps._normalize_agency_status(""), "")
        self.assertEqual(deps._normalize_agency_status("   "), "")


class _RoleHolder:
    """Minimal stand-in that exposes only a ``role`` attribute."""

    def __init__(self, role):
        self.role = role


class TestRoleValue(unittest.TestCase):
    def test_enum_roles(self):
        self.assertEqual(deps._role_value(_RoleHolder(models.UserRole.USER)), "user")
        self.assertEqual(deps._role_value(_RoleHolder(models.UserRole.ADMIN)), "admin")
        self.assertEqual(deps._role_value(_RoleHolder(models.UserRole.AGENCY)), "agency")

    def test_user_model_enum_role(self):
        self.assertEqual(deps._role_value(models.User(role=models.UserRole.AGENCY)), "agency")

    def test_string_roles(self):
        self.assertEqual(deps._role_value(_RoleHolder("agency")), "agency")
        self.assertEqual(deps._role_value(_RoleHolder("ADMIN")), "admin")
        self.assertEqual(deps._role_value(_RoleHolder("  User  ")), "user")

    def test_missing_or_none_role(self):
        self.assertEqual(deps._role_value(_RoleHolder(None)), "")
        self.assertEqual(deps._role_value(object()), "")


if __name__ == "__main__":
    unittest.main()
