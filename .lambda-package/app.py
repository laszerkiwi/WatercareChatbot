# Load the tools used by the website.
import os
import re
import time
import logging
import threading
import boto3

from flask import Flask, jsonify, render_template, request


# Store the form fields that every report must include.
BASE_FIELDS = [
    "first_name", "last_name", "phone_number", "email_address", "relationship_to_property",
    "house_number", "street_name", "suburb", "postcode", "fault_type",
]

# Store the extra fields that appear only for certain fault choices.
CONDITIONAL_FIELDS = [
    "formatted_address", "address_latitude", "address_longitude",
    "fault_details",
    "water_fault_type",
    "water_leak_location", "water_leak_rate", "water_leak_access_issues", "water_leak_property_damage",
    "all_taps_affected", "neighbours_affected", "water_meter_checked",
    "pressure_all_taps_affected", "pressure_neighbours_affected",
    "pressure_water_meter_checked", "pressure_still_usable",
    "tainted_all_taps_affected", "flush_test_conducted",
    "non_leak_fault_type", "non_leak_safety_hazards",
    "wastewater_fault_type",
    "overflow_source", "overflow_raw_sewage", "overflow_stormwater",
    "overflow_access_issues", "overflow_internal_plumbing",
    "overflow_plumber_contacted", "overflow_odour", "overflow_property_damage",
    "odour_source", "odour_access_issues", "odour_frequency",
    "manhole_open", "manhole_haunching_cracked",
    "blockage_effect", "blockage_plumber_visited", "blockage_cctv",
    "blockage_internal_plumbing",
]

# Combine all form fields and list the allowed main fault types.
FIELDS = BASE_FIELDS + CONDITIONAL_FIELDS
FAULT_TYPES = {"water", "wastewater", "stormwater", "reinstatement", "reimbursement"}
RELATIONSHIP_TYPES = {"owner", "tenant", "property-manager", "passerby"}

# Identify the first extra question required for Water and Wastewater reports.
FAULT_FIELDS = {
    "water": ["water_fault_type"],
    "wastewater": ["wastewater_fault_type"],
}


# Work out which extra questions are required for the selected fault.
def required_fields_for(report):
    required = list(BASE_FIELDS)
    if report["fault_type"] == "water":
        required += FAULT_FIELDS["water"] + ["fault_details"]
        water_fields = {
            "water-leak": ["water_leak_location", "water_leak_rate", "water_leak_access_issues", "water_leak_property_damage"],
            "no-water": ["all_taps_affected", "neighbours_affected", "water_meter_checked"],
            "water-pressure": ["pressure_all_taps_affected", "pressure_neighbours_affected", "pressure_water_meter_checked", "pressure_still_usable"],
            "discoloured-tainted-water": ["tainted_all_taps_affected", "flush_test_conducted"],
            "non-leak": ["non_leak_fault_type", "non_leak_safety_hazards"],
        }
        required += water_fields.get(report.get("water_fault_type"), [])
    elif report["fault_type"] == "wastewater":
        required += FAULT_FIELDS["wastewater"] + ["fault_details"]
        wastewater_fields = {
            "overflow": ["overflow_source", "overflow_raw_sewage", "overflow_stormwater", "overflow_access_issues", "overflow_internal_plumbing", "overflow_plumber_contacted", "overflow_odour", "overflow_property_damage"],
            "odour": ["odour_source", "odour_access_issues", "odour_frequency"],
            "manhole": ["manhole_open", "manhole_haunching_cracked"],
            "blockage": ["blockage_effect", "blockage_plumber_visited", "blockage_cctv", "blockage_internal_plumbing"],
        }
        required += wastewater_fields.get(report.get("wastewater_fault_type"), [])
    return required


# Create a readable email containing only the questions answered by the customer.
FIELD_LABELS = {
    "fault_type": "Fault type",
    "relationship_to_property": "Relationship to property",
    "water_fault_type": "Water fault type",
    "wastewater_fault_type": "Wastewater fault type",
    "water_leak_location": "Where is this leak coming from?",
    "water_leak_rate": "How much water is currently leaking?",
    "water_leak_access_issues": "Are there any access issues?",
    "water_leak_property_damage": "Is this leak causing property damage?",
    "all_taps_affected": "Are all taps in the property affected?",
    "neighbours_affected": "Are neighbours also affected?",
    "water_meter_checked": "Has the water meter been checked?",
    "pressure_all_taps_affected": "Are all taps in the property affected?",
    "pressure_neighbours_affected": "Are neighbours also affected?",
    "pressure_water_meter_checked": "Has the water meter been checked?",
    "pressure_still_usable": "Can you still cook/clean/bathe with this pressure?",
    "tainted_all_taps_affected": "Are all taps in the property affected?",
    "flush_test_conducted": "Has a flush test been conducted?",
    "non_leak_fault_type": "Non-leak fault type",
    "non_leak_safety_hazards": "Is this fault causing safety hazards or property damage?",
    "overflow_source": "Where is the overflow coming from?",
    "overflow_raw_sewage": "Is raw sewage overflowing?",
    "overflow_stormwater": "Is it flowing to stormwater drains/beaches/streams?",
    "overflow_access_issues": "Are there any access issues?",
    "overflow_internal_plumbing": "Is internal plumbing affected?",
    "overflow_plumber_contacted": "Has a plumber/drainlayer been contacted?",
    "overflow_odour": "Odour to the overflow",
    "overflow_property_damage": "Is there property damage?",
    "odour_source": "Where is the odour originating from?",
    "odour_access_issues": "Are there any access issues?",
    "odour_frequency": "Is the odour intermittent or constant?",
    "manhole_open": "Is the manhole currently open?",
    "manhole_haunching_cracked": "Is the concrete around the manhole cracked?",
    "blockage_effect": "Overflow or odour caused by the blockage",
    "blockage_plumber_visited": "Has a plumber/drainlayer investigated?",
    "blockage_cctv": "Has the blockage been recorded with CCTV?",
    "blockage_internal_plumbing": "Is internal plumbing affected?",
}

# Convert internal option values into the wording shown in the frontend.
VALUE_LABELS = {
    "water": "Water",
    "wastewater": "Wastewater",
    "water-leak": "Water leak",
    "no-water": "No water",
    "water-pressure": "Water pressure",
    "discoloured-tainted-water": "Discoloured/tainted water",
    "non-leak": "Non-leak",
    "meter-box-road": "Between the water meter box and the road",
    "inside-meter-box": "Inside the water meter box",
    "meter-box-house": "Between the water meter box and the house",
    "half-kitchen-tap": "Like a kitchen tap on half",
    "full-kitchen-tap": "Like a kitchen tap on full",
    "garden-hose": "Like a garden hose",
    "fire-hydrant": "Like a fire hydrant",
    "faulty-water-meter-gate-valve": "Faulty gate valve",
    "damaged-missing-meter-hydrant-lid": "Damaged/missing meter/hydrant lid",
    "missing-buried-asset": "Missing/buried asset",
    "faulty-meter": "Faulty meter",
    "illegal-connection": "Illegal connection",
    "illegal-hydrant-standpipe-use": "Illegal hydrant/standpipe use",
    "graffiti": "Graffiti",
    "tanker-filling-station-issue": "Tanker filling station issue",
    "reinstatement": "Reinstatement",
    "hydrant-marking": "Hydrant marking",
    "overflow": "Overflow",
    "odour": "Odour",
    "manhole": "Manhole",
    "owner": "Owner",
    "tenant": "Tenant",
    "property-manager": "Property manager",
    "passerby": "Passerby",
    "blockage": "Blockage",
    "gully-trap": "Gully trap - the drain next to the house",
    "another-location": "Another location",
    "intermittent": "Intermittent",
    "constant": "Constant",
    "not-applicable": "Not Applicable",
}


def format_fault_email(report, report_id):
    lines = [
        "Customer details",
        f"First name: {report['first_name']}",
        f"Last name: {report['last_name']}",
        f"Phone number: {report['phone_number']}",
        f"Email address: {report['email_address']}",
        f"Fault address: {report.get('formatted_address') or ', '.join(part for part in [report['house_number'], report['street_name'], report['suburb'], report['postcode']] if part)}",
        "",
    ]
    lines.append(f"{FIELD_LABELS['fault_type']}: {report['fault_type'].title()}")

    for field, label in FIELD_LABELS.items():
        if field in {"fault_type", "formatted_address"} or not report.get(field):
            continue
        answer = VALUE_LABELS.get(report[field], report[field])
        answer = str(answer)
        answer = answer[:1].upper() + answer[1:] if answer else answer
        lines.append(f"{label.rstrip('?').strip()}: {answer}")

    if report.get("fault_details"):
        fault_details = report["fault_details"]
        fault_details = fault_details[:1].upper() + fault_details[1:] if fault_details else fault_details
        lines.append("")
        lines.append(f"Fault details: {fault_details}")

    return "\n".join(lines)


def send_fault_email(report, report_id):
    if report["fault_type"] not in {"water", "wastewater"} or not os.getenv("SES_ENABLED"):
        return

    recipient = os.getenv("FAULT_EMAIL_RECIPIENT", "shane.desouza@water.co.nz")
    sender = os.getenv("SES_SENDER_EMAIL", recipient)
    boto3.client("ses", region_name=os.getenv("AWS_REGION", "us-east-2")).send_email(
        Source=sender,
        Destination={"ToAddresses": [recipient]},
        Message={
            "Subject": {"Data": f"Fault report - {report['fault_type'].title()}"},
            "Body": {"Text": {"Data": format_fault_email(report, report_id)}},
        },
    )


# Add the report table and any missing columns to a local SQLite database.
def ensure_sqlite_schema(db):
    db.execute("CREATE TABLE IF NOT EXISTS fault_reports (id INTEGER PRIMARY KEY)")
    existing = {row[1] for row in db.execute("PRAGMA table_info(fault_reports)")}
    for field in FIELDS:
        if field not in existing:
            db.execute(f"ALTER TABLE fault_reports ADD COLUMN {field} TEXT NOT NULL DEFAULT ''")
    if "created_at" not in existing:
        db.execute("ALTER TABLE fault_reports ADD COLUMN created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP")


# Create and configure the Flask website.
def create_app(test_config=None):  # Make and set up the website.
    app = Flask(__name__, template_folder=".")  # Tell Flask where this app and its HTML page are.
    rate_limit_counts = {}
    rate_limit_lock = threading.Lock()

    def client_ip():
        forwarded = request.headers.get("X-Forwarded-For", "")
        return forwarded.split(",", 1)[0].strip() if forwarded else request.remote_addr or "unknown"

    def is_rate_limited():
        limit = int(os.getenv("RATE_LIMIT_REQUESTS", "20"))
        window_seconds = int(os.getenv("RATE_LIMIT_WINDOW_SECONDS", "60"))
        now = time.time()
        ip_address = client_ip()
        with rate_limit_lock:
            timestamps = [
                timestamp for timestamp in rate_limit_counts.get(ip_address, [])
                if now - timestamp < window_seconds
            ]
            if len(timestamps) >= limit:
                rate_limit_counts[ip_address] = timestamps
                return True
            timestamps.append(now)
            rate_limit_counts[ip_address] = timestamps
        return False

    def allowed_origins():
        configured = os.getenv(
            "ALLOWED_WEB_ORIGINS",
            os.getenv("ALLOWED_WEB_ORIGIN", ""),
        )
        return {
            origin.strip().rstrip("/")
            for origin in configured.split(",")
            if origin.strip()
        }

    def is_api_request():
        return (
            request.headers.get("X-Requested-With") == "XMLHttpRequest"
            or "application/json" in request.headers.get("Accept", "").lower()
        )

    def submission_error(message, status_code=400):
        if is_api_request():
            return jsonify(error=message, success=False), status_code
        return render_template("chatbot.html", error=message), status_code

    @app.after_request
    def add_cors_headers(response):
        request_origin = request.headers.get("Origin", "").rstrip("/")
        if request_origin and request_origin in allowed_origins():
            response.headers["Access-Control-Allow-Origin"] = request_origin
            response.headers["Vary"] = "Origin"
            response.headers["Access-Control-Allow-Headers"] = "Content-Type, Accept, X-Requested-With"
            response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
            response.headers["Access-Control-Max-Age"] = "300"
        return response

    # Use SQLite for local tests and DynamoDB for the deployed website.
    if test_config:
        app.config.update(test_config)
        import sqlite3
        from contextlib import closing
        from pathlib import Path
        Path(app.config["DATABASE"]).parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(app.config["DATABASE"])) as db:
            ensure_sqlite_schema(db)
            db.commit()
        reports_table = None
    else:
        reports_table = boto3.resource("dynamodb").Table(os.getenv("REPORTS_TABLE", "WatercareFaultReports"))

    # Handle requests to the website's main page.
    @app.route("/", methods=["GET", "POST", "OPTIONS"])  # Show the form or receive a submitted report.
    def index():  # Handle visits to the main page.
        request_origin = request.headers.get("Origin", "").rstrip("/")
        origins = allowed_origins()
        if request_origin and request_origin not in origins:
            return submission_error("Submission origin is not allowed.", 403)

        if request.method == "OPTIONS":
            return "", 204

        # Show the form when the customer opens the page.
        if request.method == "GET":  # Check whether someone is just opening the page.
            return render_template("chatbot.html")  # Show the empty report form.

        if is_rate_limited():
            logging.warning(
                '{"critical_event":"rate_limit_exceeded","event_type":"submission_abuse","client_ip":"%s"}',
                client_ip(),
            )
            response = submission_error("Too many submissions. Please try again shortly.", 429)
            if isinstance(response, tuple) and is_api_request():
                response[0].headers["Retry-After"] = os.getenv("RATE_LIMIT_WINDOW_SECONDS", "60")
            return response

        # Copy each submitted answer into a report dictionary.
        report = {}  # Make an empty place to keep the report answers.
        for field in FIELDS:  # Look at each report field one at a time.
            report[field] = request.form.get(field, "").strip()  # Read the answer and remove extra spaces.

        if len(report["fault_details"]) > 1000:
            return submission_error("Fault details must be 1000 characters or fewer.")

        # Check that the main fault type is one of the allowed choices.
        if report["fault_type"] not in FAULT_TYPES:
            return submission_error("Choose a valid fault type.")

        if report["relationship_to_property"] not in RELATIONSHIP_TYPES:
            return submission_error("Choose a valid relationship to the property.")

        # Check that all questions needed for this fault have answers.
        required = required_fields_for(report)
        if any(not report[field] for field in required):
            logging.warning(
                '{"critical_event":"missing_report_fields","event_type":"validation_failure","client_ip":"%s","fault_type":"%s"}',
                client_ip(),
                report["fault_type"],
            )
            return submission_error("Please fill in all fields.")

        # Check that the phone number contains only digits.
        if not re.fullmatch(r"[0-9]+", report["phone_number"]):
            return submission_error("Enter a phone number using numbers only.")

        # Check that the email address has a basic valid format.
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", report["email_address"]):
            return submission_error("Enter a valid email address.")

        # Save the report in DynamoDB when the website is deployed.
        if reports_table is not None:
            report_id = f"WTR-{time.time_ns()}"
            try:
                reports_table.put_item(Item={"report_id": report_id, **report})
            except Exception as error:
                logging.exception(
                    '{"critical_event":"report_save_failed","event_type":"missing_report","report_id":"%s","client_ip":"%s"}',
                    report_id,
                    client_ip(),
                )
                return submission_error("The report could not be saved. Please try again.", 503)
        else:
            # Save the report in SQLite when running locally for tests.
            import sqlite3
            from contextlib import closing
            with closing(sqlite3.connect(app.config["DATABASE"])) as db:
                ensure_sqlite_schema(db)
                columns = ", ".join(FIELDS)
                placeholders = ", ".join("?" for _ in FIELDS)
                cursor = db.execute(
                    f"INSERT INTO fault_reports ({columns}) VALUES ({placeholders})",
                    [report[field] for field in FIELDS],
                )
                report_id = cursor.lastrowid
                db.commit()

        try:
            send_fault_email(report, report_id)
        except Exception:
            logging.exception("Unable to send fault report email for report %s", report_id)

        if is_api_request():
            return jsonify(success=True, report_id=report_id)
        return render_template("chatbot.html", success=report_id)  # Show the number for the saved report.

    # Return the finished Flask website.
    return app  # Give the ready website back to the caller.


# Start the app when the file is run directly.
app = create_app()  # Make the website when this file is loaded.


# Run the local Flask development server.
if __name__ == "__main__":  # Check whether someone started this file directly.
    app.run()  # Start the website for local use.