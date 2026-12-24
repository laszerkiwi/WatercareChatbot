import base64
import json
import logging
import os
import re
import time
from html import escape
from pathlib import Path
from uuid import uuid4
from urllib.parse import parse_qs

import boto3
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
MAX_ATTACHMENT_BYTES = 27 * 1024 * 1024
MAX_ATTACHMENT_COUNT = 50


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


def safe_filename(filename):
    filename = filename.replace("\\", "/").split("/")[-1]
    return re.sub(r"[\x00-\x1f\x7f]", "", filename)[:255]


def create_invoice_uploads(files, bucket):
    if not isinstance(files, list) or not files:
        raise ValueError("Choose at least one invoice file.")
    if len(files) > MAX_ATTACHMENT_COUNT:
        raise ValueError(f"Choose no more than {MAX_ATTACHMENT_COUNT} invoice files.")

    upload_token = uuid4().hex
    upload_specs = []
    total_size = 0
    for file_info in files:
        if not isinstance(file_info, dict):
            raise ValueError("Invalid invoice file details.")
        filename = file_info.get("name")
        size = file_info.get("size")
        content_type = file_info.get("content_type") or "application/octet-stream"
        if (
            not isinstance(filename, str)
            or not safe_filename(filename)
            or not isinstance(size, int)
            or isinstance(size, bool)
            or size < 1
            or not isinstance(content_type, str)
            or not re.fullmatch(
                r"[A-Za-z0-9!#$&'*+.^_`|~-]+/[A-Za-z0-9!#$&'*+.^_`|~-]+",
                content_type,
            )
        ):
            raise ValueError("Invalid invoice file details.")
        total_size += size
        if total_size > MAX_ATTACHMENT_BYTES:
            raise ValueError("Invoice files must total no more than 27 MB.")
        upload_specs.append({
            "filename": safe_filename(filename),
            "size": size,
            "content_type": content_type,
        })

    s3 = boto3.client("s3")
    uploads = []
    for spec in upload_specs:
        key = f"reimbursement/{upload_token}/{uuid4().hex}"
        post = s3.generate_presigned_post(
            Bucket=bucket,
            Key=key,
            Fields={"Content-Type": spec["content_type"]},
            Conditions=[
                {"Content-Type": spec["content_type"]},
                ["content-length-range", 1, spec["size"] + 65536],
            ],
            ExpiresIn=900,
        )
        uploads.append({
            "key": key,
            "filename": spec["filename"],
            "url": post["url"],
            "fields": post["fields"],
        })
    return {"upload_token": upload_token, "uploads": uploads}


def load_invoice_attachments(upload_token, uploads, fault_type):
    if not upload_token and not uploads:
        return [], []
    if fault_type != "reimbursement":
        raise ValueError("Invoice files can only be used with reimbursement reports.")
    if (
        not isinstance(upload_token, str)
        or not re.fullmatch(r"[a-f0-9]{32}", upload_token)
        or not isinstance(uploads, list)
        or not uploads
        or len(uploads) > MAX_ATTACHMENT_COUNT
    ):
        raise ValueError("Invalid invoice upload details.")

    bucket = os.getenv("INVOICE_UPLOAD_BUCKET")
    if not bucket:
        raise ValueError("Invoice uploads are not configured.")
    s3 = boto3.client("s3")
    attachment_specs = []
    seen_keys = set()
    total_size = 0
    for upload in uploads:
        if (
            not isinstance(upload, dict)
            or set(upload) != {"key", "filename"}
            or not isinstance(upload["key"], str)
            or not re.fullmatch(
                rf"reimbursement/{upload_token}/[a-f0-9]{{32}}",
                upload["key"],
            )
            or upload["key"] in seen_keys
            or not isinstance(upload["filename"], str)
            or not safe_filename(upload["filename"])
        ):
            raise ValueError("Invalid invoice upload details.")
        seen_keys.add(upload["key"])
        try:
            metadata = s3.head_object(Bucket=bucket, Key=upload["key"])
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") in {
                "404",
                "NoSuchKey",
                "NotFound",
            }:
                raise ValueError(
                    "An invoice upload could not be found. Please select it again."
                ) from error
            raise
        file_size = metadata.get("ContentLength", 0)
        total_size += file_size
        if file_size < 1 or total_size > MAX_ATTACHMENT_BYTES:
            raise ValueError("Invoice files must total no more than 27 MB.")
        attachment_specs.append((upload, metadata))

    attachments = []
    keys = []
    for upload, metadata in attachment_specs:
        result = s3.get_object(Bucket=bucket, Key=upload["key"])
        body = result["Body"]
        try:
            content = body.read(MAX_ATTACHMENT_BYTES + 1)
        finally:
            body.close()
        if len(content) != metadata["ContentLength"]:
            raise ValueError("An invoice upload was incomplete. Please select it again.")
        attachments.append({
            "filename": safe_filename(upload["filename"]),
            "content_type": metadata.get("ContentType", "application/octet-stream"),
            "content": content,
        })
        keys.append(upload["key"])
    return attachments, keys


def delete_invoice_uploads(keys):
    if not keys:
        return
    bucket = os.getenv("INVOICE_UPLOAD_BUCKET")
    if not bucket:
        raise ValueError("Invoice uploads are not configured.")
    result = boto3.client("s3").delete_objects(
        Bucket=bucket,
        Delete={"Objects": [{"Key": key} for key in keys], "Quiet": True},
    )
    if result.get("Errors"):
        raise RuntimeError("One or more invoice uploads could not be deleted.")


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
    default_notice = "Complete every field so your report can be reviewed quickly."
    if message:
        html = html.replace(default_notice, escape(message))
    elif report_id:
        html = html.replace(default_notice, "Report " + escape(report_id) + " was saved.")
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

    if path == "/api/invoices/presign":
        if method != "POST":
            return response(405, headers=cors, json_body={
                "success": False,
                "error": "Method not allowed.",
            })
        if "application/json" not in headers.get("content-type", ""):
            return response(415, headers=cors, json_body={
                "success": False,
                "error": "Content-Type must be application/json.",
            })
        if rate_limit_reached(client_ip(event, headers)):
            return response(429, headers=cors, json_body={
                "success": False,
                "error": "Too many uploads. Please try again shortly.",
            })
        try:
            submitted = parse_body(event)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return response(400, headers=cors, json_body={
                "success": False,
                "error": "Invalid upload request.",
            })
        if not isinstance(submitted, dict) or set(submitted) != {"files"}:
            return response(400, headers=cors, json_body={
                "success": False,
                "error": "Invalid upload request.",
            })
        bucket = os.getenv("INVOICE_UPLOAD_BUCKET")
        if not bucket:
            return response(503, headers=cors, json_body={
                "success": False,
                "error": "Invoice uploads are not configured.",
            })
        try:
            uploads = create_invoice_uploads(submitted["files"], bucket)
        except ValueError as error:
            return response(400, headers=cors, json_body={
                "success": False,
                "error": str(error),
            })
        except (BotoCoreError, ClientError):
            logging.exception("Could not create invoice upload URLs")
            return response(503, headers=cors, json_body={
                "success": False,
                "error": "Invoice uploads are temporarily unavailable.",
            })
        return response(200, headers=cors, json_body={
            "success": True,
            **uploads,
        })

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
    if not isinstance(submitted, dict):
        return response(400, headers=cors, json_body={
            "success": False,
            "error": "Invalid request body.",
        })

    upload_token = submitted.pop("invoice_upload_token", "")
    try:
        invoice_uploads = json.loads(submitted.pop("invoice_uploads", "[]"))
    except (json.JSONDecodeError, TypeError):
        return response(400, headers=cors, json_body={
            "success": False,
            "error": "Invalid invoice upload details.",
        })
    report = {field: str(submitted.get(field, "")).strip() for field in FIELDS}
    error = validate_report(report)
    wants_json = "application/json" in headers.get("accept", "") or headers.get("x-requested-with") == "XMLHttpRequest"
    if error:
        logging.warning("Invalid fault report: %s", error)
        if wants_json:
            return response(400, headers=cors, json_body={"success": False, "error": error})
        return response(400, chatbot_page(error), cors)

    try:
        attachments, uploaded_keys = load_invoice_attachments(
            upload_token,
            invoice_uploads,
            report["fault_type"],
        )
    except ValueError as error:
        return response(400, headers=cors, json_body={
            "success": False,
            "error": str(error),
        })
    except (BotoCoreError, ClientError):
        logging.exception("Could not retrieve reimbursement invoice uploads")
        return response(503, headers=cors, json_body={
            "success": False,
            "error": "Invoice uploads are temporarily unavailable. Please try again.",
        })

    try:
        report_id = save_report(report)
        try:
            email_sent = send_email(report, report_id, attachments)
        except Exception:
            logging.exception("Could not send email for fault report %s", report_id)
        else:
            if email_sent and uploaded_keys:
                try:
                    delete_invoice_uploads(uploaded_keys)
                except Exception:
                    logging.exception("Could not delete reimbursement invoice uploads")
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
