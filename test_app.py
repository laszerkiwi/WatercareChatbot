from contextlib import closing
import sqlite3
import tempfile
import unittest
from pathlib import Path

from app import create_app


class FaultReportTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        database = Path(self.temp_dir.name) / "reports.sqlite3"
        self.app = create_app(
            {"TESTING": True, "DATABASE": str(database)}
        )
        self.client = self.app.test_client()

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_valid_report_is_saved_and_confirmation_is_explicit(self):
        response = self.client.post(
            "/",
            data={
                "first_name": "A",
                "last_name": "Person",
                "email_address": "person@example.com",
                "phone_number": "091234567",
                "house_number": "1",
                "street_name": "Example Street",
                "suburb": "Example",
                "postcode": "1010",
                "fault_type": "water",
                "water_fault_type": "water-leak",
                "water_leak_location": "meter-box-road",
                "water_leak_rate": "full-kitchen-tap",
                "water_leak_access_issues": "no",
                "water_leak_property_damage": "no",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Report 1 was saved.", response.data)
        with closing(sqlite3.connect(self.app.config["DATABASE"])) as db:
            row = db.execute(
                "SELECT first_name, last_name, water_fault_type FROM fault_reports WHERE id = 1"
            ).fetchone()
        self.assertEqual(row, ("A", "Person", "water-leak"))

    def test_invalid_email_is_rejected_without_saving(self):
        response = self.client.post(
            "/",
            data={
                "first_name": "A",
                "last_name": "Person",
                "email_address": "not-an-email",
                "phone_number": "091234567",
                "house_number": "1",
                "street_name": "Example Street",
                "suburb": "Example",
                "postcode": "1010",
                "fault_type": "water",
                "water_fault_type": "water-leak",
                "water_leak_location": "meter-box-road",
                "water_leak_rate": "full-kitchen-tap",
                "water_leak_access_issues": "no",
                "water_leak_property_damage": "no",
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn(b"Enter a valid email address.", response.data)
        with closing(sqlite3.connect(self.app.config["DATABASE"])) as db:
            count = db.execute("SELECT COUNT(*) FROM fault_reports").fetchone()[0]
        self.assertEqual(count, 0)


if __name__ == "__main__":
    unittest.main()
