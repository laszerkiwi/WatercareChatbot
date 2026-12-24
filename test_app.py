import io
import json
import re
import sqlite3
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlencode
from unittest.mock import Mock, patch

from app import (
    CALCULATED_FIELDS,
    EMAIL_QUESTION_LABELS,
    FIELDS,
    PRIORITY_RESPONSE_TIMEFRAMES,
    chat_assistant,
    get_required_fields,
    get_priority_and_fault_code,
    make_database,
    send_email,
)
from bedrock_service import BedrockConfigurationError, BedrockService
from lambda_function import (
    assistant_submitted_times,
    chatbot_page,
    lambda_handler,
    submitted_times,
)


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
        assistant_submitted_times.clear()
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

    def assistant_chat_payload(self, message):
        current_fields = {
            field: ""
            for field in FIELDS
            if field not in CALCULATED_FIELDS
        }
        current_fields.update(self.base_report("water"))
        return {
            "message": message,
            "question_field": "",
            "current_fields": current_fields,
            "field_schema": [{
                "name": "fault_details",
                "label": "Tell us what happened",
                "type": "textarea",
                "options": [],
            }],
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

    def test_chatbot_page_renders_notice_without_template_markup(self):
        page = chatbot_page()

        self.assertIn("Complete every field so your report can be reviewed quickly.", page)
        self.assertNotIn("{%", page)
        self.assertNotIn("{{", page)
        self.assertIn("&lt;invalid&gt;", chatbot_page("<invalid>"))
        self.assertIn("Report WTR-123 was saved.", chatbot_page(report_id="WTR-123"))

    def test_reimbursement_requires_valid_account_details(self):
        report = self.base_report("reimbursement")
        report.update({
            "watercare_account_number": "1234567-89",
            "bank_account_number": "12-1234-1234567-123",
            "bank_account_name": "Test Customer",
            "service_request_details": "Service Request 12345",
        })
        report["bank_account_number"] = "1234"

        response = self.post(report, headers={"Accept": "application/json"})

        self.assertEqual(response["statusCode"], 400)
        self.assertIn("bank account number in the format", response["body"])

    def test_reimbursement_service_request_details_are_limited_to_1000_characters(self):
        report = self.base_report("reimbursement")
        report.update({
            "watercare_account_number": "1234567-89",
            "bank_account_number": "12-1234-1234567-123",
            "bank_account_name": "Test Customer",
            "service_request_details": "x" * 1001,
        })

        response = self.post(report, headers={"Accept": "application/json"})

        self.assertEqual(response["statusCode"], 400)
        self.assertIn("1000 characters or fewer", response["body"])

    def test_reimbursement_email_includes_uploaded_invoice(self):
        report = self.base_report("reimbursement")
        upload_token = "a" * 32
        upload_key = f"reimbursement/{upload_token}/{'b' * 32}"
        report.update({
            "watercare_account_number": "1234567-89",
            "bank_account_number": "12-1234-1234567-123",
            "bank_account_name": "Test Customer",
            "service_request_details": "Service Request 12345",
            "invoice_upload_token": upload_token,
            "invoice_uploads": json.dumps([{
                "key": upload_key,
                "filename": "paid-invoice.pdf",
            }]),
        })
        s3_client = Mock()
        s3_client.head_object.return_value = {
            "ContentLength": len(b"invoice-pdf"),
            "ContentType": "application/pdf",
        }
        s3_client.get_object.return_value = {"Body": io.BytesIO(b"invoice-pdf")}
        s3_client.delete_objects.return_value = {"Errors": []}
        sesv2_client = Mock()

        def client_for_service(service_name, **kwargs):
            return s3_client if service_name == "s3" else sesv2_client

        with patch.dict("os.environ", {"SES_ENABLED": "true"}):
            with patch.dict("os.environ", {"INVOICE_UPLOAD_BUCKET": "invoice-bucket"}):
                with patch("lambda_function.boto3.client", side_effect=client_for_service):
                    response = self.post(report, headers={"Accept": "application/json"})

        self.assertEqual(response["statusCode"], 200)
        email = sesv2_client.send_email.call_args.kwargs
        self.assertEqual(email["Content"]["Simple"]["Attachments"][0], {
            "RawContent": b"invoice-pdf",
            "FileName": "paid-invoice.pdf",
            "ContentType": "application/pdf",
            "ContentDisposition": "ATTACHMENT",
            "ContentTransferEncoding": "BASE64",
        })
        self.assertIn(
            "Watercare account number: 1234567-89",
            email["Content"]["Simple"]["Body"]["Text"]["Data"],
        )
        self.assertIn(upload_key, [item["Key"] for item in s3_client.delete_objects.call_args.kwargs["Delete"]["Objects"]])

    def test_invoice_upload_presigning_enforces_total_size_limit(self):
        body = json.dumps({
            "files": [{
                "name": "invoice.pdf",
                "size": 27 * 1024 * 1024 + 1,
                "content_type": "application/pdf",
            }],
        })
        event = api_event(
            "POST",
            "/api/invoices/presign",
            body,
            {"content-type": "application/json"},
        )
        with patch.dict("os.environ", {"INVOICE_UPLOAD_BUCKET": "invoice-bucket"}):
            with patch("lambda_function.boto3.client") as s3_client:
                response = lambda_handler(event, None)

        self.assertEqual(response["statusCode"], 400)
        self.assertIn("27 MB", response["body"])
        s3_client.assert_not_called()

    def test_invoice_upload_presigning_returns_private_s3_post(self):
        body = json.dumps({
            "files": [{
                "name": "paid-invoice.pdf",
                "size": 1024,
                "content_type": "application/pdf",
            }],
        })
        event = api_event(
            "POST",
            "/api/invoices/presign",
            body,
            {"content-type": "application/json"},
        )
        with patch.dict("os.environ", {"INVOICE_UPLOAD_BUCKET": "invoice-bucket"}):
            with patch("lambda_function.boto3.client") as s3_client:
                s3_client.return_value.generate_presigned_post.return_value = {
                    "url": "https://s3.example.test",
                    "fields": {"key": "reimbursement/test"},
                }
                response = lambda_handler(event, None)

        self.assertEqual(response["statusCode"], 200)
        result = json.loads(response["body"])
        self.assertEqual(result["uploads"][0]["filename"], "paid-invoice.pdf")
        self.assertEqual(
            s3_client.return_value.generate_presigned_post.call_args.kwargs["Conditions"][-1],
            ["content-length-range", 1, 1024 + 65536],
        )

    def test_conversation_extraction_rejects_calculated_fields_in_input(self):
        event = api_event(
            "POST",
            "/api/assistant/extract",
            json.dumps({
                "answer": "A leak",
                "current_fields": {**self.base_report("water"), "priority": "P1"},
                "field_schema": [{
                    "name": "fault_details",
                    "label": "Fault details",
                    "type": "textarea",
                    "options": [],
                }],
            }),
            {"content-type": "application/json"},
        )
        with patch("app.boto3.client") as bedrock_client:
            result = lambda_handler(event, None)

        self.assertEqual(result["statusCode"], 400)
        bedrock_client.assert_not_called()

    def test_conversation_extraction_rejects_invalid_bedrock_configuration(self):
        request = {
            "answer": "There is a water leak.",
            "question": "",
            "current_fields": {
                **self.base_report("water"),
                "water_fault_type": "",
            },
            "field_schema": [{
                "name": "water_fault_type",
                "label": "Water fault type",
                "type": "select",
                "options": [{"value": "water-leak", "label": "Water leak"}],
            }],
        }
        event = api_event(
            "POST",
            "/api/assistant/extract",
            json.dumps(request),
            {"content-type": "application/json"},
        )
        with patch.dict(
            "os.environ",
            {"BEDROCK_MODEL_ID": "test-model", "AI_MAX_TOKENS": "invalid"},
            clear=True,
        ):
            result = lambda_handler(event, None)

        self.assertEqual(result["statusCode"], 503)

    def test_bedrock_service_uses_configured_model_and_parses_json(self):
        client = Mock()
        output_schema = {
            "type": "object",
            "properties": {
                "fault_type": {"type": "string"},
                "water_fault_type": {"type": "string"},
                "wastewater_fault_type": {"type": "string"},
                "answers": {
                    "type": "object",
                    "properties": {},
                    "required": [],
                    "additionalProperties": False,
                },
            },
            "required": [
                "fault_type",
                "water_fault_type",
                "wastewater_fault_type",
                "answers",
            ],
            "additionalProperties": False,
        }
        response_body = {
            "fault_type": "water",
            "water_fault_type": "water-leak",
            "wastewater_fault_type": "",
            "answers": {},
        }
        client.converse.return_value = {
            "output": {
                "message": {
                    "content": [{"text": json.dumps(response_body)}]
                }
            }
        }
        with patch.dict(
            "os.environ",
            {
                "BEDROCK_MODEL_ID": "anthropic.test-model",
                "AI_MAX_TOKENS": "256",
                "AI_TEMPERATURE": "0.2",
            },
            clear=True,
        ):
            service = BedrockService(client=client)
            result = service.generate_json(
                "system prompt",
                {"message": "A leak"},
                output_schema,
            )

        self.assertEqual(result, response_body)
        client.converse.assert_called_once_with(
            modelId="anthropic.test-model",
            system=[{"text": "system prompt"}],
            messages=[{
                "role": "user",
                "content": [{"text": '{"message": "A leak"}'}],
            }],
            inferenceConfig={"temperature": 0.2, "maxTokens": 256},
            outputConfig={
                "textFormat": {
                    "type": "json_schema",
                    "structure": {
                        "jsonSchema": {
                            "name": "watercare_assistant_response",
                            "description": (
                                "Extract explicit report values into the "
                                "Watercare assistant response structure."
                            ),
                            "schema": json.dumps(output_schema),
                        },
                    },
                },
            },
        )

    def test_bedrock_service_requires_valid_configuration(self):
        with patch.dict(
            "os.environ",
            {"BEDROCK_MODEL_ID": "test-model", "AI_MAX_TOKENS": "0"},
            clear=True,
        ):
            with self.assertRaises(BedrockConfigurationError):
                BedrockService(client=Mock())

    def test_bedrock_service_requires_configured_model_id(self):
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaises(BedrockConfigurationError):
                BedrockService(client=Mock())

    def test_bedrock_service_creates_runtime_client_in_configured_region(self):
        with patch.dict(
            "os.environ",
            {
                "AI_REGION": "us-east-1",
                "BEDROCK_MODEL_ID": "us.anthropic.claude-sonnet-5-5",
            },
            clear=True,
        ):
            with patch("bedrock_service.boto3.client") as client_factory:
                service = BedrockService()

        self.assertEqual(
            service.model_id,
            "us.anthropic.claude-sonnet-5-5",
        )
        client_factory.assert_called_once()
        args, kwargs = client_factory.call_args
        self.assertEqual(args, ("bedrock-runtime",))
        self.assertEqual(kwargs["region_name"], "us-east-1")
        self.assertEqual(kwargs["config"].read_timeout, 120)

    def test_chat_api_returns_reply_and_extracted_data(self):
        event = api_event(
            "POST",
            "/api/chat",
            json.dumps(self.assistant_chat_payload(
                "Water pouring out beside meter box"
            )),
            {"content-type": "application/json"},
        )
        with patch("lambda_function.chat_assistant") as assistant:
            assistant.return_value = {
                "reply": "Where is the leak located?",
                "extracted_data": {
                    "fault_type": "water",
                    "water_fault_type": "water-leak",
                },
                "next_missing_field": "water_leak_location",
            }
            result = lambda_handler(event, None)

        self.assertEqual(result["statusCode"], 200)
        self.assertEqual(
            json.loads(result["body"]),
            {
                "reply": "Where is the leak located?",
                "extracted_data": {
                    "fault_type": "water",
                    "water_fault_type": "water-leak",
                },
                "next_missing_field": "water_leak_location",
            },
        )

    def test_chat_api_rejects_calculated_fields_from_model(self):
        event = api_event(
            "POST",
            "/api/chat",
            json.dumps(self.assistant_chat_payload("A water leak")),
            {"content-type": "application/json"},
        )
        with patch.dict("os.environ", {"BEDROCK_MODEL_ID": "test-model"}):
            with patch("app.BedrockService") as bedrock_service:
                bedrock_service.return_value.generate_json.return_value = {
                    "fault_type": "water",
                    "water_fault_type": "",
                    "wastewater_fault_type": "",
                    "answers": {"priority": "P1"},
                }
                result = lambda_handler(event, None)

        self.assertEqual(result["statusCode"], 502)
        self.assertNotIn("priority", json.loads(result["body"]))
        bedrock_service.return_value.generate_json.assert_called_once()

    def test_chat_api_requires_json_and_only_accepts_message(self):
        non_json_event = api_event(
            "POST",
            "/api/chat",
            "message=water+leak",
            {"content-type": "application/x-www-form-urlencoded"},
        )
        invalid_json_event = api_event(
            "POST",
            "/api/chat",
            json.dumps({"message": "A leak", "priority": "P1"}),
            {"content-type": "application/json"},
        )

        non_json_result = lambda_handler(non_json_event, None)
        invalid_json_result = lambda_handler(invalid_json_event, None)

        self.assertEqual(non_json_result["statusCode"], 415)
        self.assertEqual(invalid_json_result["statusCode"], 400)

    def test_required_fields_api_uses_conditional_python_rules(self):
        report = self.base_report("water")
        report.update({
            "water_fault_type": "water-leak",
            "fault_details": "Water is leaking by the meter.",
            "water_leak_access_issues": "no",
            "water_leak_property_damage": "no",
        })
        event = api_event(
            "POST",
            "/api/required-fields",
            json.dumps(report),
            {"content-type": "application/json"},
        )

        result = lambda_handler(event, None)

        self.assertEqual(result["statusCode"], 200)
        self.assertEqual(
            json.loads(result["body"])["missing_fields"],
            ["water_leak_location", "water_leak_rate"],
        )

    def test_chat_assistant_uses_rules_for_next_field_then_asks_claude_to_phrase_it(self):
        report = {field: "" for field in FIELDS}
        report.update(self.base_report("water"))
        report.update({
            "water_fault_type": "",
            "fault_details": "Water pouring out beside the meter box.",
            "water_leak_access_issues": "no",
            "water_leak_property_damage": "no",
        })
        field_schema = [
            {
                "name": "water_fault_type",
                "label": "What sort of water fault?",
                "type": "select",
                "options": [
                    {"value": "water-leak", "label": "Water leak"},
                ],
            },
            {
                "name": "fault_details",
                "label": "Tell us what happened",
                "type": "textarea",
                "options": [],
            },
            {
                "name": "water_leak_location",
                "label": "Where is the leak located?",
                "type": "select",
                "options": [
                    {"value": "meter-box-road", "label": "Between the meter and road"},
                    {"value": "inside-meter-box", "label": "Inside the meter box"},
                ],
            },
        ]

        with patch("app.BedrockService") as bedrock_service:
            bedrock_service.return_value.generate_json.return_value = {
                "fault_type": "water",
                "water_fault_type": "water-leak",
                "wastewater_fault_type": "",
                "answers": {
                    "fault_details": "",
                    "water_leak_location": "",
                },
            }
            with patch(
                "app.get_required_fields",
                wraps=get_required_fields,
            ) as required_fields:
                result = chat_assistant(
                    "Water pouring out beside the meter box.",
                    report,
                    field_schema,
                )

        self.assertEqual(result["next_missing_field"], "water_leak_location")
        self.assertEqual(result["reply"], "Where is the leak located?")
        self.assertEqual(
            result["extracted_data"],
            {"water_fault_type": "water-leak"},
        )
        required_fields.assert_called_once()
        self.assertEqual(
            bedrock_service.return_value.generate_json.call_args.kwargs["user_payload"]["customer_message"],
            "Water pouring out beside the meter box.",
        )
        self.assertEqual(
            bedrock_service.return_value.generate_json.call_count,
            1,
        )
        self.assertEqual(
            bedrock_service.return_value.generate_json.call_args.kwargs["output_schema"][
                "required"
            ],
            [
                "fault_type",
                "water_fault_type",
                "wastewater_fault_type",
                "answers",
            ],
        )
        output_schema = bedrock_service.return_value.generate_json.call_args.kwargs[
            "output_schema"
        ]
        self.assertEqual(
            set(output_schema["properties"]),
            {
                "fault_type",
                "water_fault_type",
                "wastewater_fault_type",
                "answers",
            },
        )
        self.assertEqual(
            set(output_schema["properties"]["answers"]["properties"]),
            {"fault_details", "water_leak_location"},
        )
        self.assertFalse(output_schema["additionalProperties"])
        answers_schema = output_schema["properties"]["answers"]
        self.assertFalse(answers_schema["additionalProperties"])

    def test_conversation_extraction_returns_only_report_fields(self):
        request = {
            "answer": "There is a water leak by the meter box.",
            "question": "",
            "current_fields": {
                **self.base_report("water"),
                "water_fault_type": "",
            },
            "field_schema": [
                {
                    "name": "water_fault_type",
                    "label": "What sort of water fault?",
                    "type": "select",
                    "options": [
                        {"value": "water-leak", "label": "Water leak"},
                        {"value": "no-water", "label": "No water"},
                    ],
                },
                {
                    "name": "fault_details",
                    "label": "Fault details",
                    "type": "textarea",
                    "options": [],
                },
            ],
        }
        event = api_event(
            "POST",
            "/api/assistant/extract",
            json.dumps(request),
            {"content-type": "application/json"},
        )
        with patch.dict("os.environ", {"BEDROCK_MODEL_ID": "test-model"}):
            with patch("app.boto3.client") as bedrock_client:
                bedrock_client.return_value.converse.return_value = {
                    "output": {
                        "message": {
                            "content": [{
                                "text": json.dumps({
                                    "fault_type": "water",
                                    "water_fault_type": "water-leak",
                                    "wastewater_fault_type": "",
                                    "answers": {
                                        "fault_details": "Leak by the meter box.",
                                    },
                                })
                            }]
                        }
                    }
                }
                result = lambda_handler(event, None)

        self.assertEqual(result["statusCode"], 200)
        self.assertEqual(
            json.loads(result["body"])["fields"],
            {
                "water_fault_type": "water-leak",
                "fault_details": "Leak by the meter box.",
            },
        )

    def test_conversation_extraction_cannot_assign_business_decisions(self):
        request = {
            "answer": "There is a water leak.",
            "current_fields": self.base_report("water"),
            "field_schema": [{
                "name": "fault_details",
                "label": "Fault details",
                "type": "textarea",
                "options": [],
            }],
        }
        event = api_event(
            "POST",
            "/api/assistant/extract",
            json.dumps(request),
            {"content-type": "application/json"},
        )
        with patch.dict("os.environ", {"BEDROCK_MODEL_ID": "test-model"}):
            with patch("app.boto3.client") as bedrock_client:
                bedrock_client.return_value.converse.return_value = {
                    "output": {
                        "message": {
                            "content": [{
                                "text": (
                                    '{"fault_type":"water","water_fault_type":"",'
                                    '"wastewater_fault_type":"",'
                                    '"answers":{"fault_details":"","priority":"P1",'
                                    '"fault_code":"FWWL","urgency":"urgent"}}'
                                )
                            }]
                        }
                    }
                }
                result = lambda_handler(event, None)

        self.assertEqual(result["statusCode"], 502)

    def test_frontend_fields_match_backend_report_schema(self):
        frontend = Path(__file__).with_name("chatbot.html").read_text(encoding="utf-8")
        frontend_fields = (
            set(re.findall(r'\bname=["\']([^"\']+)["\']', frontend))
            - {"viewport", "paid_invoice_files"}
        )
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

    def test_water_and_wastewater_submissions_return_priority_response_timeframes(self):
        report = self.base_report("water")
        report.update(
            {
                "fault_details": "A leak is coming from the garden tap.",
                "water_fault_type": "water-leak",
                "water_leak_location": "meter-box-road",
                "water_leak_rate": "garden-hose",
                "water_leak_access_issues": "no",
                "water_leak_property_damage": "no",
            }
        )
        response = self.post(report, headers={"Accept": "application/json"})

        self.assertEqual(response["statusCode"], 200)
        self.assertEqual(
            json.loads(response["body"])["response_timeframe"],
            PRIORITY_RESPONSE_TIMEFRAMES["P2"],
        )

        wastewater_report = self.base_report("wastewater")
        wastewater_report.update(
            {
                "fault_details": "There is a persistent wastewater odour.",
                "wastewater_fault_type": "odour",
                "odour_overflow_signs": "no",
                "odour_source": "gully-trap",
                "odour_access_issues": "no",
                "odour_frequency": "intermittent",
            }
        )
        wastewater_response = self.post(
            wastewater_report,
            headers={"Accept": "application/json"},
            source_ip="203.0.113.11",
        )
        wastewater_result = json.loads(wastewater_response["body"])
        self.assertEqual(wastewater_response["statusCode"], 200)
        self.assertEqual(wastewater_result["fault_type"], "wastewater")
        self.assertEqual(
            wastewater_result["response_timeframe"],
            PRIORITY_RESPONSE_TIMEFRAMES["P5"],
        )
        self.assertEqual(
            PRIORITY_RESPONSE_TIMEFRAMES,
            {
                "P5": "3 working days",
                "P4": "24 hours",
                "P2": "4 hours",
                "P1": "1 hour",
            },
        )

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
            "watercare_account_number",
            "bank_account_number",
            "bank_account_name",
            "service_request_details",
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
