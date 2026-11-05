from contextlib import closing
import sqlite3
import tempfile
import unittest
import os
from unittest.mock import patch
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

    def base_report(self, fault_type="water"):
        return {
            "first_name": "Test",
            "last_name": "Customer",
            "email_address": "customer@example.com",
            "phone_number": "0212345678",
            "relationship_to_property": "owner",
            "house_number": "12",
            "street_name": "Example Street",
            "suburb": "Example",
            "postcode": "1010",
            "fault_type": fault_type,
            "fault_details": "Customer-provided fault details.",
        }

    def save_report(self, **fields):
        report = self.base_report(fields.pop("fault_type", "water"))
        report.update(fields)
        return self.client.post("/", data=report)

    def test_submission_rate_limit_returns_429_and_retry_header(self):
        with patch.dict(os.environ, {"RATE_LIMIT_REQUESTS": "2", "RATE_LIMIT_WINDOW_SECONDS": "60"}):
            report = self.base_report("stormwater")
            headers = {"X-Requested-With": "XMLHttpRequest", "X-Forwarded-For": "203.0.113.10"}
            first = self.client.post("/", data=report, headers=headers)
            second = self.client.post("/", data=report, headers=headers)
            limited = self.client.post("/", data=report, headers=headers)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(limited.status_code, 429)
        self.assertEqual(limited.get_json()["success"], False)
        self.assertEqual(limited.headers["Retry-After"], "60")

    def test_all_water_fault_types_are_saved(self):
        cases = {
            "water-leak": {
                "water_leak_location": "meter-box-road",
                "water_leak_rate": "full-kitchen-tap",
                "water_leak_access_issues": "no",
                "water_leak_property_damage": "no",
            },
            "no-water": {
                "all_taps_affected": "yes",
                "neighbours_affected": "yes",
                "water_meter_checked": "yes",
            },
            "water-pressure": {
                "pressure_all_taps_affected": "yes",
                "pressure_neighbours_affected": "no",
                "pressure_water_meter_checked": "yes",
                "pressure_still_usable": "no",
            },
            "discoloured-tainted-water": {
                "tainted_all_taps_affected": "yes",
                "flush_test_conducted": "yes",
            },
            "non-leak": {
                "non_leak_fault_type": "faulty-meter",
                "non_leak_safety_hazards": "no",
            },
        }
        for fault_type, answers in cases.items():
            with self.subTest(fault_type=fault_type):
                response = self.save_report(water_fault_type=fault_type, **answers)
                self.assertEqual(response.status_code, 200, response.data)

    def test_all_wastewater_fault_types_are_saved(self):
        cases = {
            "overflow": {
                "overflow_source": "gully-trap",
                "overflow_raw_sewage": "yes",
                "overflow_stormwater": "no",
                "overflow_access_issues": "no",
                "overflow_internal_plumbing": "yes",
                "overflow_plumber_contacted": "yes",
                "overflow_odour": "constant",
                "overflow_property_damage": "no",
            },
            "odour": {
                "odour_source": "manhole",
                "odour_access_issues": "no",
                "odour_frequency": "constant",
            },
            "manhole": {
                "manhole_open": "yes",
                "manhole_haunching_cracked": "no",
            },
            "blockage": {
                "blockage_effect": "overflow",
                "blockage_plumber_visited": "yes",
                "blockage_cctv": "no",
                "blockage_internal_plumbing": "yes",
            },
        }
        for fault_type, answers in cases.items():
            with self.subTest(fault_type=fault_type):
                response = self.save_report(
                    fault_type="wastewater",
                    wastewater_fault_type=fault_type,
                    **answers,
                )
                self.assertEqual(response.status_code, 200, response.data)

    def test_other_fault_types_are_saved(self):
        for fault_type in ("stormwater", "reinstatement", "reimbursement"):
            with self.subTest(fault_type=fault_type):
                response = self.save_report(fault_type=fault_type, fault_details="")
                self.assertEqual(response.status_code, 200, response.data)

    def test_missing_conditional_answers_are_rejected(self):
        response = self.save_report(
            water_fault_type="water-pressure",
            pressure_all_taps_affected="yes",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn(b"Please fill in all fields.", response.data)

    def test_non_numeric_phone_is_rejected(self):
        report = self.base_report()
        report.update({"phone_number": "021 234 5678", "water_fault_type": "no-water",
                       "all_taps_affected": "yes", "neighbours_affected": "yes",
                       "water_meter_checked": "yes"})
        response = self.client.post("/", data=report)
        self.assertEqual(response.status_code, 400)
        self.assertIn(b"numbers only", response.data)

    def test_fault_details_over_limit_is_rejected(self):
        report = self.base_report()
        report.update({"fault_details": "x" * 1001, "water_fault_type": "no-water",
                       "all_taps_affected": "yes", "neighbours_affected": "yes",
                       "water_meter_checked": "yes"})
        response = self.client.post("/", data=report)
        self.assertEqual(response.status_code, 400)
        self.assertIn(b"1000 characters or fewer", response.data)

    def test_allowed_origin_is_reflected_in_cors_headers(self):
        with patch.dict(
            "os.environ",
            {"ALLOWED_WEB_ORIGINS": "https://app.example.com, https://mobile.example.com"},
        ):
            response = self.client.get(
                "/",
                headers={"Origin": "https://mobile.example.com"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.headers["Access-Control-Allow-Origin"],
            "https://mobile.example.com",
        )

    def test_disallowed_origin_is_rejected(self):
        with patch.dict(
            "os.environ",
            {"ALLOWED_WEB_ORIGINS": "https://app.example.com"},
        ):
            response = self.client.post(
                "/",
                headers={"Origin": "https://unknown.example.com"},
                data=self.base_report(),
            )
        self.assertEqual(response.status_code, 403)

    def test_options_preflight_is_supported(self):
        with patch.dict(
            "os.environ",
            {"ALLOWED_WEB_ORIGINS": "https://mobile.example.com"},
        ):
            response = self.client.options(
                "/",
                headers={"Origin": "https://mobile.example.com"},
            )
        self.assertEqual(response.status_code, 204)
        self.assertEqual(
            response.headers["Access-Control-Allow-Origin"],
            "https://mobile.example.com",
        )

    def test_api_validation_error_returns_json(self):
        response = self.client.post(
            "/",
            headers={"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
            data={
                **self.base_report(),
                "email_address": "not-an-email",
                "water_fault_type": "no-water",
                "all_taps_affected": "yes",
                "neighbours_affected": "yes",
                "water_meter_checked": "yes",
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.content_type, "application/json")
        self.assertEqual(response.get_json(), {
            "error": "Enter a valid email address.",
            "success": False,
        })

    def test_valid_report_is_saved_and_confirmation_is_explicit(self):
        response = self.client.post(
            "/",
            data={
                "first_name": "A",
                "last_name": "Person",
                "email_address": "person@example.com",
                "phone_number": "091234567",
                "relationship_to_property": "owner",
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
                "fault_details": "Water is flowing across the driveway.",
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
                "relationship_to_property": "owner",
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
                "fault_details": "Water is leaking.",
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn(b"Enter a valid email address.", response.data)
        with closing(sqlite3.connect(self.app.config["DATABASE"])) as db:
            count = db.execute("SELECT COUNT(*) FROM fault_reports").fetchone()[0]
        self.assertEqual(count, 0)

    def test_fault_details_are_required(self):
        response = self.client.post(
        "/",
        data={
            "first_name": "A",
            "last_name": "Person",
            "email_address": "person@example.com",
            "phone_number": "091234567",
            "relationship_to_property": "owner",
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
        self.assertIn(b"Please fill in all fields.", response.data)


if __name__ == "__main__":
    unittest.main()
