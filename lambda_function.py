import base64
import json
import logging
import os
import time
from html import escape
from pathlib import Path
from urllib.parse import parse_qs

from botocore.exceptions import BotoCoreError, ClientError

from bedrock_service import BedrockConfigurationError

from app import (
    ASSISTANT_EXTRACTABLE_FIELDS,
    CALCULATED_FIELDS,
    FAULT_TYPES,
    FIELDS,
    PRIORITY_RESPONSE_TIMEFRAMES,
    chat_assistant,
    extract_assistant_fields,
    get_allowed_origins,
    get_missing_required_fields,
    save_report,
    send_email,
    validate_report,
)


submitted_times = {}
assistant_submitted_times = {}
REPORT_INPUT_FIELDS = set(FIELDS) - set(CALCULATED_FIELDS)


def headers_lower(headers):
    return {str(key).lower(): str(value) for key, value in (headers or {}).items()}


def client_ip(event, headers):
    forwarded = headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return event.get("requestContext", {}).get("http", {}).get("sourceIp", "unknown")


def rate_limit_reached(ip_address):
    limit = int(os.getenv("RATE_LIMIT_REQUESTS", "20"))
    window = int(os.getenv("RATE_LIMIT_WINDOW_SECONDS", "60"))
    now = time.time()
    recent = [submitted for submitted in submitted_times.get(ip_address, []) if now - submitted < window]
    if len(recent) >= limit:
        submitted_times[ip_address] = recent
        return True
    submitted_times[ip_address] = recent + [now]
    return False


def assistant_rate_limit_reached(ip_address):
    limit = int(os.getenv("ASSISTANT_RATE_LIMIT_REQUESTS", "40"))
    window = int(os.getenv("RATE_LIMIT_WINDOW_SECONDS", "60"))
    now = time.time()
    recent = [
        submitted_at
        for submitted_at in assistant_submitted_times.get(ip_address, [])
        if now - submitted_at < window
    ]
    if len(recent) >= limit:
        assistant_submitted_times[ip_address] = recent
        return True
    assistant_submitted_times[ip_address] = recent + [now]
    return False


def normalize_assistant_report(submitted):
    if not isinstance(submitted, dict) or any(
        field not in REPORT_INPUT_FIELDS for field in submitted
    ):
        raise ValueError("Invalid report fields.")

    report = {field: "" for field in FIELDS}
    for field, value in submitted.items():
        if not isinstance(value, str) or len(value) > 1000:
            raise ValueError("Report fields must be strings of 1000 characters or fewer.")
        report[field] = value.strip()
    if report["fault_type"] and report["fault_type"] not in FAULT_TYPES:
        raise ValueError("Choose a valid fault type.")
    return report


def validate_assistant_field_schema(field_schema):
    if (
        not isinstance(field_schema, list)
        or not field_schema
        or len(field_schema) > len(ASSISTANT_EXTRACTABLE_FIELDS)
    ):
        return False

    seen = set()
    for field in field_schema:
        if not isinstance(field, dict):
            return False
        name = field.get("name")
        label = field.get("label")
        field_type = field.get("type")
        options = field.get("options")
        if (
            not isinstance(name, str)
            or name not in ASSISTANT_EXTRACTABLE_FIELDS
            or name in CALCULATED_FIELDS
            or name in seen
            or not isinstance(label, str)
            or not label.strip()
            or len(label) > 300
            or not isinstance(field_type, str)
            or field_type not in {"select", "text", "textarea", "email", "tel", "number"}
            or not isinstance(options, list)
            or len(options) > 30
        ):
            return False
        if field_type == "select":
            if not options or any(
                not isinstance(option, dict)
                or not isinstance(option.get("value"), str)
                or not option["value"]
                or len(option["value"]) > 120
                or not isinstance(option.get("label"), str)
                or not option["label"]
                or len(option["label"]) > 200
                for option in options
            ):
                return False
        elif options:
            return False
        seen.add(name)
    return True


def parse_body(event):
    body = event.get("body", "") or ""
    if event.get("isBase64Encoded"):
        body = base64.b64decode(body).decode("utf-8")
    if event.get("contentType"):
        content_type = event["contentType"]
    else:
        content_type = ""
    headers = headers_lower(event.get("headers"))
    content_type = content_type or headers.get("content-type", "")
    if "application/json" in content_type:
        return json.loads(body or "{}")
    parsed = parse_qs(body, keep_blank_values=True)
    return {key: values[-1] for key, values in parsed.items()}


def cors_headers(event, headers):
    origin = headers.get("origin", "").rstrip("/")
    result = {}
    if origin in get_allowed_origins():
        result.update({
            "Access-Control-Allow-Origin": origin,
            "Vary": "Origin",
            "Access-Control-Allow-Headers": "Content-Type, Accept, X-Requested-With",
            "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
            "Access-Control-Max-Age": "300",
        })
    return result


def response(status, body="", headers=None, json_body=None):
    result_headers = {"Content-Type": "application/json"} if json_body is not None else {"Content-Type": "text/html; charset=utf-8"}
    if headers:
        result_headers.update(headers)
    if json_body is not None:
        body = json.dumps(json_body, separators=(",", ":"))
    return {"statusCode": status, "headers": result_headers, "body": body}


def read_page(name):
    return (Path(__file__).parent / name).read_text(encoding="utf-8")


def chatbot_page(message="", report_id=None):
    html = read_page("chatbot.html")
    if message:
        html = html.replace(
            "{% if error %}{{ error }}{% elif success %}Report {{ success }} was saved.{% else %}Complete every field so your report can be reviewed quickly.{% endif %}",
            escape(message),
        )
    elif report_id:
        html = html.replace(
            "{% if error %}{{ error }}{% elif success %}Report {{ success }} was saved.{% else %}Complete every field so your report can be reviewed quickly.{% endif %}",
            "Report " + escape(report_id) + " was saved.",
        )
    else:
        html = html.replace(
            "{% if error %}{{ error }}{% elif success %}Report {{ success }} was saved.{% else %}Complete every field so your report can be reviewed quickly.{% endif %}",
            "Complete every field so your report can be reviewed quickly.",
        )
    return html


def lambda_handler(event, context):
    headers = headers_lower(event.get("headers"))
    cors = cors_headers(event, headers)
    method = event.get("requestContext", {}).get("http", {}).get("method")
    method = (method or event.get("httpMethod", "GET")).upper()
    path = event.get("rawPath", event.get("path", "/"))

    origin = headers.get("origin", "").rstrip("/")
    if origin and origin not in get_allowed_origins():
        return response(403, headers=cors, json_body={"success": False, "error": "Submission origin is not allowed."})

    if method == "OPTIONS":
        return response(204, headers=cors)

    if path == "/api/required-fields":
        if method != "POST":
            return response(405, headers=cors, json_body={"success": False, "error": "Method not allowed."})
        try:
            submitted = parse_body(event)
            report = normalize_assistant_report(submitted)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return response(400, headers=cors, json_body={"error": "Invalid request body."})
        except ValueError as error:
            return response(400, headers=cors, json_body={"error": str(error)})

        return response(200, headers=cors, json_body={
            "missing_fields": get_missing_required_fields(report),
        })

    if path == "/api/chat":
        if method != "POST":
            return response(405, headers=cors, json_body={"error": "Method not allowed."})
        if "application/json" not in headers.get("content-type", ""):
            return response(415, headers=cors, json_body={
                "error": "Content-Type must be application/json.",
            })
        try:
            submitted = parse_body(event)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return response(400, headers=cors, json_body={"error": "Invalid request body."})
        required_chat_keys = {"message", "current_fields", "field_schema"}
        allowed_chat_keys = required_chat_keys | {"question_field"}
        if (
            not isinstance(submitted, dict)
            or not required_chat_keys.issubset(submitted)
            or not set(submitted).issubset(allowed_chat_keys)
        ):
            return response(400, headers=cors, json_body={
                "error": "Invalid assistant request.",
            })
        message = submitted["message"]
        current_fields = submitted["current_fields"]
        field_schema = submitted["field_schema"]
        question_field = submitted.get("question_field", "")
        try:
            current_fields = normalize_assistant_report(current_fields)
        except ValueError:
            return response(400, headers=cors, json_body={
                "error": "Invalid assistant fields.",
            })
        schema_is_valid = validate_assistant_field_schema(field_schema)
        schema_names = (
            {field["name"] for field in field_schema}
            if schema_is_valid
            else set()
        )
        if (
            not isinstance(message, str)
            or not message.strip()
            or len(message) > 1000
            or not schema_is_valid
            or not schema_names.issubset(current_fields)
            or not isinstance(question_field, str)
            or len(question_field) > 100
            or (question_field and question_field not in schema_names)
        ):
            return response(400, headers=cors, json_body={
                "error": "Provide a message of 1 to 1000 characters and valid form data.",
            })

        if assistant_rate_limit_reached(client_ip(event, headers)):
            return response(429, headers=cors, json_body={
                "error": "The assistant is receiving too many requests. Please try again shortly.",
            })

        try:
            result = chat_assistant(
                message.strip(),
                current_fields,
                field_schema,
                question_field,
            )
        except BedrockConfigurationError:
            logging.exception("Invalid Bedrock service configuration")
            return response(503, headers=cors, json_body={
                "error": "The AI assistant is not configured. Please use Standard form or try again later.",
            })
        except (BotoCoreError, ClientError):
            logging.exception("Bedrock chat request failed")
            return response(503, headers=cors, json_body={
                "error": "The AI assistant is temporarily unavailable. Please try again later.",
            })
        except ValueError:
            logging.exception("Bedrock returned an invalid chat response")
            return response(502, headers=cors, json_body={
                "error": "The AI assistant could not process that message. Please try again.",
            })
        return response(200, headers=cors, json_body=result)

    if path == "/api/assistant/extract":
        if method != "POST":
            return response(405, headers=cors, json_body={"success": False, "error": "Method not allowed."})
        try:
            submitted = parse_body(event)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return response(400, headers=cors, json_body={"success": False, "error": "Invalid request body."})
        if not isinstance(submitted, dict):
            return response(400, headers=cors, json_body={"success": False, "error": "Invalid assistant request."})

        answer = submitted.get("answer")
        question = submitted.get("question", "")
        current_fields = submitted.get("current_fields")
        field_schema = submitted.get("field_schema")
        try:
            normalize_assistant_report(current_fields)
        except ValueError:
            return response(400, headers=cors, json_body={"success": False, "error": "Invalid assistant fields."})
        if (
            not isinstance(answer, str)
            or not answer.strip()
            or len(answer) > 1000
            or not isinstance(question, str)
            or len(question) > 500
            or not validate_assistant_field_schema(field_schema)
            or not {field["name"] for field in field_schema}.issubset(current_fields)
        ):
            return response(400, headers=cors, json_body={"success": False, "error": "Invalid assistant request."})

        ip_address = client_ip(event, headers)
        if assistant_rate_limit_reached(ip_address):
            return response(429, headers=cors, json_body={
                "success": False,
                "error": "The assistant is receiving too many requests. Please try again shortly.",
            })
        try:
            extracted = extract_assistant_fields(
                answer.strip(),
                question.strip(),
                current_fields,
                field_schema,
            )
        except (BedrockConfigurationError, BotoCoreError, ClientError):
            logging.exception("Could not extract AI assistant report fields")
            return response(503, headers=cors, json_body={
                "success": False,
                "error": "The AI assistant is temporarily unavailable. Please try again or use Standard form.",
            })
        except (ValueError, json.JSONDecodeError):
            logging.exception("The AI assistant returned invalid report fields")
            return response(502, headers=cors, json_body={
                "success": False,
                "error": "The AI assistant could not process that description. Please try again.",
            })

        return response(200, headers=cors, json_body={"success": True, "fields": extracted})

    if path not in ("/", ""):
        return response(404, headers=cors, json_body={"success": False, "error": "Not found."})

    if method == "GET":
        return response(200, chatbot_page(), cors)

    if method != "POST":
        return response(405, headers=cors, json_body={"success": False, "error": "Method not allowed."})

    if rate_limit_reached(client_ip(event, headers)):
        logging.warning("Rate limit reached for IP address %s", client_ip(event, headers))
        rate_headers = dict(cors)
        rate_headers["Retry-After"] = os.getenv("RATE_LIMIT_WINDOW_SECONDS", "60")
        return response(429, headers=rate_headers, json_body={
            "success": False,
            "error": "Too many submissions. Please try again shortly.",
        })

    try:
        submitted = parse_body(event)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return response(400, headers=cors, json_body={"success": False, "error": "Invalid request body."})

    report = {field: str(submitted.get(field, "")).strip() for field in FIELDS}
    error = validate_report(report)
    wants_json = "application/json" in headers.get("accept", "") or headers.get("x-requested-with") == "XMLHttpRequest"
    if error:
        logging.warning("Invalid fault report: %s", error)
        if wants_json:
            return response(400, headers=cors, json_body={"success": False, "error": error})
        return response(400, chatbot_page(error), cors)

    try:
        report_id = save_report(report)
        try:
            send_email(report, report_id)
        except Exception:
            logging.exception("Could not send email for fault report %s", report_id)
    except Exception:
        logging.exception("Could not save fault report")
        if wants_json:
            return response(503, headers=cors, json_body={"success": False, "error": "The report could not be saved. Please try again."})
        return response(503, chatbot_page("The report could not be saved. Please try again."), cors)

    if wants_json:
        result = {"success": True, "report_id": report_id}
        if (
            report["fault_type"] in ("water", "wastewater")
            and report["priority"] in PRIORITY_RESPONSE_TIMEFRAMES
        ):
            result["fault_type"] = report["fault_type"]
            result["response_timeframe"] = PRIORITY_RESPONSE_TIMEFRAMES[report["priority"]]
        return response(200, headers=cors, json_body=result)
    return response(200, chatbot_page(report_id=report_id), cors)
