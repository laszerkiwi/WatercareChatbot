import os
import re
import time
import boto3

from flask import Flask, render_template, request


BASE_FIELDS = [
    "first_name", "last_name", "phone_number", "email_address",
    "house_number", "street_name", "suburb", "postcode", "fault_type",
]

CONDITIONAL_FIELDS = [
    "water_fault_type",
    "water_leak_location", "water_leak_rate", "water_leak_access_issues", "water_leak_property_damage",
    "all_taps_affected", "neighbours_affected", "water_meter_checked",
    "pressure_all_taps_affected", "pressure_neighbours_affected",
    "pressure_water_meter_checked", "pressure_still_usable",
    "tainted_all_taps_affected", "flush_test_conducted",
    "non_leak_fault_type", "non_leak_safety_hazard",
    "wastewater_fault_type",
    "overflow_source", "overflow_raw_sewage", "overflow_stormwater",
    "overflow_access_issues", "overflow_internal_plumbing",
    "overflow_plumber_contacted", "overflow_odour", "overflow_property_damage",
    "odour_source", "odour_access_issues", "odour_frequency",
    "manhole_open", "manhole_haunching_cracked",
    "blockage_effect", "blockage_plumber_visited", "blockage_cctv",
    "blockage_internal_plumbing",
]
FIELDS = BASE_FIELDS + CONDITIONAL_FIELDS
FAULT_TYPES = {"water", "wastewater", "stormwater", "reinstatement", "reimbursement"}

FAULT_FIELDS = {
    "water": ["water_fault_type"],
    "wastewater": ["wastewater_fault_type"],
}


def required_fields_for(report):
    required = list(BASE_FIELDS)
    if report["fault_type"] == "water":
        required += FAULT_FIELDS["water"]
        water_fields = {
            "water-leak": ["water_leak_location", "water_leak_rate", "water_leak_access_issues", "water_leak_property_damage"],
            "no-water": ["all_taps_affected", "neighbours_affected", "water_meter_checked"],
            "water-pressure": ["pressure_all_taps_affected", "pressure_neighbours_affected", "pressure_water_meter_checked", "pressure_still_usable"],
            "discoloured-tainted-water": ["tainted_all_taps_affected", "flush_test_conducted"],
            "non-leak": ["non_leak_fault_type", "non_leak_safety_hazard"],
        }
        required += water_fields.get(report.get("water_fault_type"), [])
    elif report["fault_type"] == "wastewater":
        required += FAULT_FIELDS["wastewater"]
        wastewater_fields = {
            "overflow": ["overflow_source", "overflow_raw_sewage", "overflow_stormwater", "overflow_access_issues", "overflow_internal_plumbing", "overflow_plumber_contacted", "overflow_odour", "overflow_property_damage"],
            "odour": ["odour_source", "odour_access_issues", "odour_frequency"],
            "manhole": ["manhole_open", "manhole_haunching_cracked"],
            "blockage": ["blockage_effect", "blockage_plumber_visited", "blockage_cctv", "blockage_internal_plumbing"],
        }
        required += wastewater_fields.get(report.get("wastewater_fault_type"), [])
    return required


def ensure_sqlite_schema(db):
    db.execute("CREATE TABLE IF NOT EXISTS fault_reports (id INTEGER PRIMARY KEY)")
    existing = {row[1] for row in db.execute("PRAGMA table_info(fault_reports)")}
    for field in FIELDS:
        if field not in existing:
            db.execute(f"ALTER TABLE fault_reports ADD COLUMN {field} TEXT NOT NULL DEFAULT ''")
    if "created_at" not in existing:
        db.execute("ALTER TABLE fault_reports ADD COLUMN created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP")


def create_app(test_config=None):  # Make and set up the website.
    app = Flask(__name__, template_folder=".")  # Tell Flask where this app and its HTML page are.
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

    @app.route("/", methods=["GET", "POST"])  # Show the form or receive a submitted report.
    def index():  # Handle visits to the main page.
        if request.method == "GET":  # Check whether someone is just opening the page.
            return render_template("chatbot.html")  # Show the empty report form.

        report = {}  # Make an empty place to keep the report answers.
        for field in FIELDS:  # Look at each report field one at a time.
            report[field] = request.form.get(field, "").strip()  # Read the answer and remove extra spaces.

        if report["fault_type"] not in FAULT_TYPES:
            return render_template("chatbot.html", error="Choose a valid fault type."), 400

        required = required_fields_for(report)
        if any(not report[field] for field in required):
            return render_template("chatbot.html", error="Please fill in all fields."), 400  # Show an error and keep the report.

        if not re.fullmatch(r"[0-9]+", report["phone_number"]):
            return render_template("chatbot.html", error="Enter a phone number using numbers only."), 400

        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", report["email_address"]):
            return render_template("chatbot.html", error="Enter a valid email address."), 400  # Show an email error and keep the report.

        if reports_table is not None:
            report_id = f"WTR-{time.time_ns()}"
            reports_table.put_item(Item={"report_id": report_id, **report})
        else:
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

        return render_template("chatbot.html", success=report_id)  # Show the number for the saved report.

    return app  # Give the ready website back to the caller.


app = create_app()  # Make the website when this file is loaded.


if __name__ == "__main__":  # Check whether someone started this file directly.
    app.run()  # Start the website for local use.
