import json
import re
import sqlite3
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlencode
from unittest.mock import patch

from app import (
    CALCULATED_FIELDS,
    EMAIL_QUESTION_LABELS,
    FIELDS,
    get_priority_and_fault_code,
    make_database,
    send_email,
)
from lambda_function import lambda_handler, submitted_times


def api_event(method="GET", path="/", body=None, headers=None, query=None, source_ip="203.0.113.10"):
    request_headers = dict(headers or {})
    encoded = body if isinstance(body, str) else urlencode(body or {}, doseq=True)
    return {
        "rawPath": path,
        "body": encoded,
        "headers": request_headers,
        "queryStringParameters": query or {},
        "requestContext": {"http": {"method": method, "sourceIp": source_ip}},
    }


class FaultReportTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.database = Path(self.temp_dir.name) / "reports.sqlite3"
        submitted_times.clear()
        self.environment = patch.dict(
            "os.environ",
            {
                "REPORTS_DATABASE": str(self.database),
                "RATE_LIMIT_REQUESTS": "20",
                "RATE_LIMIT_WINDOW_SECONDS": "60",
                "ALLOWED_WEB_ORIGINS": "",
            },
        )
        self.environment.start()

    def tearDown(self):
        self.environment.stop()
        self.temp_dir.cleanup()

    def base_report(self, fault_type="stormwater"):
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
            "fault_details": "",
        }

    def post(self, report, headers=None, source_ip="203.0.113.10"):
        return lambda_handler(
            api_event(
                "POST",
                body=report,
                headers={"content-type": "application/x-www-form-urlencoded", **(headers or {})},
                source_ip=source_ip,
            ),
            None,
        )

    def test_submission_returns_report_id(self):
        response = self.post(
            self.base_report(),
            headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
        )
        self.assertEqual(response["statusCode"], 200)
        result = json.loads(response["body"])
        self.assertTrue(result["success"])
        self.assertTrue(result["report_id"])

    def test_frontend_fields_match_backend_report_schema(self):
        frontend = Path(__file__).with_name("chatbot.html").read_text(encoding="utf-8")
        frontend_fields = set(re.findall(r'\bname=["\']([^"\']+)["\']', frontend)) - {"viewport"}
        self.assertEqual(frontend_fields, set(FIELDS) - set(CALCULATED_FIELDS))

    def test_priority_and_fault_code_rules(self):
        cases = [
            (
                {"fault_type": "water", "water_fault_type": "water-leak",
                 "water_leak_property_damage": "yes", "water_leak_location": "meter-box-house",
                 "water_leak_gate_valve_can_turn_off": "yes", "water_leak_rate": "half-kitchen-tap"},
                ("P1", "FWWL"),
            ),
            (
                {"fault_type": "water", "water_fault_type": "water-leak",
                 "water_leak_property_damage": "no", "water_leak_location": "meter-box-house",
                 "water_leak_gate_valve_can_turn_off": "no", "water_leak_rate": "fire-hydrant"},
                ("P2", "FWWL"),
            ),
            (
                {"fault_type": "water", "water_fault_type": "water-leak",
                 "water_leak_property_damage": "no", "water_leak_location": "meter-box-road",
                 "water_leak_rate": "fire-hydrant"},
                ("P1", "FWWL"),
            ),
            (
                {"fault_type": "water", "water_fault_type": "no-water",
                 "neighbours_affected": "yes"},
                ("P1", "FWNW"),
            ),
            (
                {"fault_type": "water", "water_fault_type": "water-pressure",
                 "pressure_still_usable": "no", "pressure_neighbours_affected": "yes"},
                ("P1", "FWUP"),
            ),
            (
                {"fault_type": "water", "water_fault_type": "water-pressure",
                 "pressure_still_usable": "yes", "pressure_neighbours_affected": "yes"},
                ("P4", "FWUP"),
            ),
            (
                {"fault_type": "water", "water_fault_type": "discoloured-tainted-water",
                 "tainted_neighbours_affected": "no"},
                ("P2", "FWQU"),
            ),
            (
                {"fault_type": "water", "water_fault_type": "non-leak",
                 "non_leak_fault_type": "faulty-water-meter-gate-valve",
                 "non_leak_private_water_leak": "no"},
                ("P5", "FWNL"),
            ),
            (
                {"fault_type": "water", "water_fault_type": "non-leak",
                 "non_leak_fault_type": "illegal-connection"},
                ("", "FWNL"),
            ),
            (
                {"fault_type": "water", "water_fault_type": "non-leak",
                 "non_leak_fault_type": "damaged-missing-meter-hydrant-lid",
                 "non_leak_meter_box_footpath": "yes"},
                ("P2", "FWNL"),
            ),
            (
                {"fault_type": "water", "water_fault_type": "non-leak",
                 "non_leak_fault_type": "faulty-water-meter-gate-valve",
                 "non_leak_private_water_leak": "yes", "water_leak_property_damage": "no",
                 "water_leak_location": "meter-box-house",
                 "water_leak_gate_valve_can_turn_off": "yes", "water_leak_rate": "fire-hydrant"},
                ("P4", "FWWL"),
            ),
            (
                {"fault_type": "wastewater", "wastewater_fault_type": "overflow",
                 "overflow_stormwater": "yes"},
                ("P1", "FDOF"),
            ),
            (
                {"fault_type": "wastewater", "wastewater_fault_type": "odour",
                 "odour_overflow_signs": "no", "odour_frequency": "constant"},
                ("P4", "FDSM"),
            ),
            (
                {"fault_type": "wastewater", "wastewater_fault_type": "odour",
                 "odour_overflow_signs": "yes", "overflow_stormwater": "no"},
                ("P2", "FDOF"),
            ),
            (
                {"fault_type": "wastewater", "wastewater_fault_type": "blockage",
                 "blockage_effect": "overflow", "overflow_stormwater": "yes"},
                ("P1", "FDOF"),
            ),
            (
                {"fault_type": "wastewater", "wastewater_fault_type": "blockage",
                 "blockage_effect": "odour", "odour_overflow_signs": "yes",
                 "overflow_stormwater": "yes"},
                ("P1", "FDOF"),
            ),
            (
                {"fault_type": "wastewater", "wastewater_fault_type": "manhole",
                 "manhole_overflow": "no", "manhole_open": "yes"},
                ("P1", "FDMU"),
            ),
            (
                {"fault_type": "wastewater", "wastewater_fault_type": "manhole",
                 "manhole_overflow": "yes", "overflow_stormwater": "no"},
                ("P2", "FDOF"),
            ),
        ]

        for values, expected in cases:
            with self.subTest(values=values):
                report = {field: "" for field in FIELDS}
                report.update(values)
                self.assertEqual(get_priority_and_fault_code(report), expected)

    def test_priority_and_fault_code_are_saved_and_emailed(self):
        report = self.base_report("water")
        report.update(
            {
                "fault_details": "No water.",
                "water_fault_type": "no-water",
                "all_taps_affected": "yes",
                "neighbours_affected": "yes",
                "water_meter_checked": "no",
            }
        )
        with patch.dict("os.environ", {"SES_ENABLED": "true"}):
            with patch("app.boto3.client") as ses_client:
                response = self.post(report, headers={"Accept": "application/json"})

        self.assertEqual(response["statusCode"], 200)
        report_id = json.loads(response["body"])["report_id"]
        with sqlite3.connect(self.database) as database:
            saved = database.execute(
                "SELECT priority, fault_code FROM fault_reports WHERE id = ?",
                (report_id,),
            ).fetchone()
        self.assertEqual(saved, ("P1", "FWNW"))
        email_body = ses_client.return_value.send_email.call_args.kwargs["Message"]["Body"]["Text"]["Data"]
        self.assertIn("Priority: P1\n", email_body)
        self.assertIn("Code: FWNW\n", email_body)

    def test_water_email_includes_answered_questions_and_leaves_fault_details_empty(self):
        report = {field: "" for field in FIELDS}
        report.update(
            {
                "first_name": "Shane",
                "last_name": "Desouza",
                "phone_number": "0212345678",
                "email_address": "shane@example.com",
                "relationship_to_property": "owner",
                "formatted_address": "12 Example Road, Auckland",
                "fault_type": "water",
                "priority": "P2",
                "fault_code": "FWWL",
                "water_fault_type": "water-leak",
                "water_leak_location": "meter-box-house",
                "water_leak_gate_valve_can_turn_off": "no",
                "water_leak_rate": "garden-hose",
                "water_leak_access_issues": "yes",
                "water_leak_property_damage": "no",
            }
        )

        with patch.dict("os.environ", {"SES_ENABLED": "true"}):
            with patch("app.boto3.client") as ses_client:
                send_email(report, "test-water")

        email_body = ses_client.return_value.send_email.call_args.kwargs["Message"]["Body"]["Text"]["Data"]
        self.assertIn(
            "Customer Details\nFirst name: Shane\nLast name: Desouza\n"
            "Phone number: 0212345678\nEmail address: shane@example.com\n"
            "Relationship to property: Owner\nAddress: 12 Example Road, Auckland\n",
            email_body,
        )
        self.assertIn(
            "\nFault Details\nType: Water\nPriority: P2\nCode: FWWL\n\n"
            "Questions and answers:\n",
            email_body,
        )
        for answer in (
            "What sort of water fault will our crew be dealing with?: Water leak",
            "Where is this leak coming from?: Between the water meter box and the house",
            "Are you able to turn off the water using the gate valve?: No",
            "How much water is currently leaking?: Like a garden hose",
            "Are there any access issues, e.g. locked gates and/or dogs?: Yes",
            "Is this leak causing any property damage?: No",
        ):
            self.assertIn(answer, email_body)
        self.assertIn("\n\nDetails: \n", email_body)
        self.assertLess(email_body.index("Customer Details"), email_body.index("Fault Details"))
        self.assertLess(email_body.index("Fault Details"), email_body.index("Questions and answers:"))
        self.assertLess(email_body.index("Questions and answers:"), email_body.index("Details:"))
        self.assertNotIn("Is there raw sewage overflowing?", email_body)

    def test_wastewater_email_includes_question_answers_and_fault_details(self):
        report = {field: "" for field in FIELDS}
        report.update(
            {
                "first_name": "Shane",
                "last_name": "Desouza",
                "phone_number": "0212345678",
                "email_address": "shane@example.com",
                "relationship_to_property": "owner",
                "formatted_address": "12 Example Road, Auckland",
                "fault_type": "wastewater",
                "priority": "P1",
                "fault_code": "FDOF",
                "fault_details": "Sewage is flowing toward a stormwater drain.",
                "wastewater_fault_type": "overflow",
                "overflow_source": "gully-trap",
                "overflow_raw_sewage": "yes",
                "overflow_stormwater": "yes",
                "overflow_access_issues": "no",
                "overflow_internal_plumbing": "yes",
                "overflow_plumber_contacted": "no",
                "overflow_odour": "constant",
                "overflow_property_damage": "no",
            }
        )

        with patch.dict("os.environ", {"SES_ENABLED": "true"}):
            with patch("app.boto3.client") as ses_client:
                send_email(report, "test-wastewater")

        email_body = ses_client.return_value.send_email.call_args.kwargs["Message"]["Body"]["Text"]["Data"]
        self.assertIn(
            "Type: Wastewater\nPriority: P1\nCode: FDOF\n\n"
            "Questions and answers:\n",
            email_body,
        )
        for answer in (
            "What sort of wastewater fault will our crew be dealing with?: Overflow",
            "Where is the overflow coming from?: Gully trap - the drain next to the house",
            "Is there raw sewage overflowing?: Yes",
            "Is it flowing to any stormwater drains/beaches/streams?: Yes",
            "Are there any access issues, e.g. locked gates and/or dogs?: No",
            "Is your internal plumbing affected?: Yes",
            "Have you contacted a plumber/drainlayer?: No",
            "Is there any odour to this overflow?: Constant",
            "Is this causing any property damage?: No",
        ):
            self.assertIn(answer, email_body)
        self.assertIn(
            "\n\nDetails: Sewage is flowing toward a stormwater drain.\n",
            email_body,
        )
        self.assertLess(email_body.index("Is this causing any property damage?: No"), email_body.index("Details:"))

    def test_email_question_labels_cover_report_fields(self):
        question_fields = {field for field, _ in EMAIL_QUESTION_LABELS}
        non_question_fields = {
            "first_name",
            "last_name",
            "phone_number",
            "email_address",
            "relationship_to_property",
            "formatted_address",
            "fault_type",
            "fault_details",
            "priority",
            "fault_code",
            "address_latitude",
            "address_longitude",
            "house_number",
            "street_name",
            "suburb",
            "postcode",
        }
        self.assertEqual(question_fields, set(FIELDS) - non_question_fields)

    def test_unlisted_non_leak_fault_has_no_priority(self):
        report = self.base_report("water")
        report.update(
            {
                "fault_details": "Illegal connection.",
                "water_fault_type": "non-leak",
                "non_leak_fault_type": "illegal-connection",
                "non_leak_safety_hazards": "no",
            }
        )
        with patch.dict("os.environ", {"SES_ENABLED": "true"}):
            with patch("app.boto3.client") as ses_client:
                response = self.post(report, headers={"Accept": "application/json"})

        self.assertEqual(response["statusCode"], 200)
        report_id = json.loads(response["body"])["report_id"]
        with sqlite3.connect(self.database) as database:
            saved = database.execute(
                "SELECT priority, fault_code FROM fault_reports WHERE id = ?",
                (report_id,),
            ).fetchone()
        self.assertEqual(saved, ("", "FWNL"))
        email_body = ses_client.return_value.send_email.call_args.kwargs["Message"]["Body"]["Text"]["Data"]
        self.assertIn("Priority: Not assigned\n", email_body)

    def test_invalid_email_is_rejected_without_saving(self):
        report = self.base_report()
        report["email_address"] = "not-an-email"
        response = self.post(report, headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"})
        self.assertEqual(response["statusCode"], 400)
        self.assertIn("Enter a valid email address.", response["body"])
        make_database(str(self.database))
        with sqlite3.connect(self.database) as database:
            count = database.execute("SELECT COUNT(*) FROM fault_reports").fetchone()[0]
        self.assertEqual(count, 0)

    def test_missing_conditional_answer_is_rejected(self):
        report = self.base_report("water")
        report.update({"fault_details": "No water", "water_fault_type": "water-pressure"})
        response = self.post(report, headers={"Accept": "application/json"})
        self.assertEqual(response["statusCode"], 400)
        self.assertIn("Please fill in all fields.", response["body"])

    def test_new_conditional_answers_are_required_and_saved(self):
        cases = [
            (
                "water leak gate valve",
                "water_leak_gate_valve_can_turn_off",
                "no",
                {
                    "fault_type": "water",
                    "water_fault_type": "water-leak",
                    "fault_details": "Leak between meter box and house.",
                    "water_leak_location": "meter-box-house",
                    "water_leak_rate": "full-kitchen-tap",
                    "water_leak_access_issues": "no",
                    "water_leak_property_damage": "no",
                },
            ),
            (
                "tainted water neighbours",
                "tainted_neighbours_affected",
                "yes",
                {
                    "fault_type": "water",
                    "water_fault_type": "discoloured-tainted-water",
                    "fault_details": "Water is discoloured.",
                    "tainted_all_taps_affected": "yes",
                    "flush_test_conducted": "no",
                },
            ),
            (
                "private water leak",
                "non_leak_private_water_leak",
                "no",
                {
                    "fault_type": "water",
                    "water_fault_type": "non-leak",
                    "fault_details": "Faulty gate valve.",
                    "non_leak_fault_type": "faulty-water-meter-gate-valve",
                    "non_leak_safety_hazards": "no",
                },
            ),
            (
                "meter box footpath",
                "non_leak_meter_box_footpath",
                "yes",
                {
                    "fault_type": "water",
                    "water_fault_type": "non-leak",
                    "fault_details": "Damaged meter lid.",
                    "non_leak_fault_type": "damaged-missing-meter-hydrant-lid",
                    "non_leak_safety_hazards": "no",
                },
            ),
            (
                "odour overflow signs",
                "odour_overflow_signs",
                "no",
                {
                    "fault_type": "wastewater",
                    "wastewater_fault_type": "odour",
                    "fault_details": "Odour near the property.",
                    "odour_source": "gully-trap",
                    "odour_access_issues": "no",
                    "odour_frequency": "constant",
                },
            ),
            (
                "manhole overflow",
                "manhole_overflow",
                "no",
                {
                    "fault_type": "wastewater",
                    "wastewater_fault_type": "manhole",
                    "fault_details": "Manhole cover appears damaged.",
                    "manhole_open": "no",
                    "manhole_haunching_cracked": "no",
                },
            ),
        ]

        saved_reports = []
        for index, (case_name, field_name, answer, details) in enumerate(cases):
            with self.subTest(case=case_name):
                report = self.base_report(details["fault_type"])
                report.update(details)
                incomplete_report = dict(report)
                incomplete_report[field_name] = ""

                missing_answer = self.post(
                    incomplete_report,
                    headers={"Accept": "application/json"},
                    source_ip=f"203.0.113.{30 + index}",
                )
                self.assertEqual(missing_answer["statusCode"], 400)

                report[field_name] = answer
                saved = self.post(
                    report,
                    headers={"Accept": "application/json"},
                    source_ip=f"203.0.113.{30 + index}",
                )
                self.assertEqual(saved["statusCode"], 200)
                saved_reports.append((saved, field_name, answer))

        with sqlite3.connect(self.database) as database:
            columns = {
                column[1]
                for column in database.execute("PRAGMA table_info(fault_reports)")
            }
            for saved, field_name, answer in saved_reports:
                self.assertIn(field_name, columns)
                report_id = json.loads(saved["body"])["report_id"]
                value = database.execute(
                    f"SELECT {field_name} FROM fault_reports WHERE id = ?",
                    (report_id,),
                ).fetchone()[0]
                self.assertEqual(value, answer)

    def test_gate_valve_answer_is_only_required_for_house_side_leaks(self):
        report = self.base_report("water")
        report.update(
            {
                "fault_details": "Leak between meter box and road.",
                "water_fault_type": "water-leak",
                "water_leak_location": "meter-box-road",
                "water_leak_rate": "full-kitchen-tap",
                "water_leak_access_issues": "no",
                "water_leak_property_damage": "no",
            }
        )

        response = self.post(report, headers={"Accept": "application/json"})

        self.assertEqual(response["statusCode"], 200)

    def test_existing_database_is_migrated_with_new_question_columns(self):
        with sqlite3.connect(self.database) as database:
            database.execute(
                "CREATE TABLE fault_reports ("
                "id INTEGER PRIMARY KEY, created_at TEXT NOT NULL DEFAULT ''"
                ")"
            )

        make_database(str(self.database))

        with sqlite3.connect(self.database) as database:
            columns = {
                column[1]
                for column in database.execute("PRAGMA table_info(fault_reports)")
            }

        self.assertTrue(
            {
                "water_leak_gate_valve_can_turn_off",
                "tainted_neighbours_affected",
                "non_leak_private_water_leak",
                "non_leak_meter_box_footpath",
                "odour_overflow_signs",
                "manhole_overflow",
            }.issubset(columns)
        )

    def test_retired_dashboard_routes_are_not_found(self):
        for path in ("/dashboard", "/dashboard/data"):
            with self.subTest(path=path):
                response = lambda_handler(api_event("GET", path), None)
                self.assertEqual(response["statusCode"], 404)

    def test_submission_rate_limit(self):
        with patch.dict("os.environ", {"RATE_LIMIT_REQUESTS": "2", "RATE_LIMIT_WINDOW_SECONDS": "60"}):
            headers = {"Accept": "application/json"}
            first = self.post(self.base_report(), headers, "203.0.113.20")
            second = self.post(self.base_report(), headers, "203.0.113.20")
            limited = self.post(self.base_report(), headers, "203.0.113.20")
        self.assertEqual(first["statusCode"], 200)
        self.assertEqual(second["statusCode"], 200)
        self.assertEqual(limited["statusCode"], 429)
        self.assertEqual(limited["headers"]["Retry-After"], "60")

    def test_cors_and_options(self):
        with patch.dict("os.environ", {"ALLOWED_WEB_ORIGINS": "https://app.example.com"}):
            response = lambda_handler(
                api_event(
                    "OPTIONS",
                    headers={
                        "Origin": "https://app.example.com",
                        "Access-Control-Request-Headers": "x-requested-with",
                    },
                ),
                None,
            )
        self.assertEqual(response["statusCode"], 204)
        self.assertEqual(response["headers"]["Access-Control-Allow-Origin"], "https://app.example.com")
        self.assertIn("X-Requested-With", response["headers"]["Access-Control-Allow-Headers"])
        self.assertNotIn("X-Dashboard-Token", response["headers"]["Access-Control-Allow-Headers"])


if __name__ == "__main__":
    unittest.main()
