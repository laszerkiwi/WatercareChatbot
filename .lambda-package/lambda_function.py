import base64
import json
import logging
import os
import time
from html import escape
from pathlib import Path
from urllib.parse import parse_qs

from app import (
    FAULT_TYPES,
    FIELDS,
    dashboard_is_allowed,
    get_allowed_origins,
    get_reports,
    save_report,
    send_email,
    validate_report,
)


submitted_times = {}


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
            "Access-Control-Allow-Headers": "Content-Type, Accept, X-Requested-With, X-Dashboard-Token",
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

    query = event.get("queryStringParameters") or {}
    if path == "/dashboard":
        if not dashboard_is_allowed(query, headers):
            return response(403, headers=cors, body="Unauthorized")
        return response(200, read_page("dashboard.html"), cors)

    if path == "/dashboard/data":
        if not dashboard_is_allowed(query, headers):
            return response(403, headers=cors, json_body={"success": False, "error": "Unauthorized"})
        try:
            return response(200, headers=cors, json_body={
                "success": True,
                "reports": get_reports(),
                "fault_types": FAULT_TYPES,
            })
        except Exception:
            logging.exception("Could not read fault reports")
            return response(503, headers=cors, json_body={"success": False, "error": "Reports could not be read."})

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
        return response(200, headers=cors, json_body={"success": True, "report_id": report_id})
    return response(200, chatbot_page(report_id=report_id), cors)
