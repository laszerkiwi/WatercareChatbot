import os
import time
import boto3

from flask import Flask, render_template, request


PRIORITIES = ["P1", "P2", "P3", "P4"]  # Keep the priority choices that the form is allowed to send.
FIELDS = ["full_name", "email_address", "phone_number", "fault_address", "fault_details"]  # List the report fields we need to save.


def create_app(test_config=None):  # Make and set up the website.
    app = Flask(__name__, template_folder=".")  # Tell Flask where this app and its HTML page are.
    if test_config:
        app.config.update(test_config)
        import sqlite3
        from contextlib import closing
        from pathlib import Path
        Path(app.config["DATABASE"]).parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(app.config["DATABASE"])) as db:
            db.execute("CREATE TABLE IF NOT EXISTS fault_reports (id INTEGER PRIMARY KEY, full_name TEXT NOT NULL, email_address TEXT NOT NULL, phone_number TEXT NOT NULL, fault_address TEXT NOT NULL, fault_details TEXT NOT NULL, priority TEXT NOT NULL)")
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
        priority = request.form.get("abrasiveness", "").strip()  # Read the chosen leak priority.

        if not all(report.values()) or priority not in PRIORITIES:  # Check that every answer and priority is allowed.
            return render_template("chatbot.html", error="Please fill in all fields."), 400  # Show an error and keep the report.

        email_parts = report["email_address"].split("@")  # Split the email where the @ sign should be.
        if len(email_parts) != 2 or "." not in email_parts[1]:  # Check that it has a name, @ sign, and dotted ending.
            return render_template("chatbot.html", error="Enter a valid email address."), 400  # Show an email error and keep the report.

        if reports_table is not None:
            report_id = f"WTR-{time.time_ns()}"
            reports_table.put_item(Item={"report_id": report_id, **report, "priority": priority})
        else:
            import sqlite3
            from contextlib import closing
            with closing(sqlite3.connect(app.config["DATABASE"])) as db:
                cursor = db.execute("INSERT INTO fault_reports (full_name, email_address, phone_number, fault_address, fault_details, priority) VALUES (?, ?, ?, ?, ?, ?)", (report["full_name"], report["email_address"], report["phone_number"], report["fault_address"], report["fault_details"], priority))
                report_id = cursor.lastrowid
                db.commit()

        return render_template("chatbot.html", success=report_id)  # Show the number for the saved report.

    return app  # Give the ready website back to the caller.


app = create_app()  # Make the website when this file is loaded.


if __name__ == "__main__":  # Check whether someone started this file directly.
    app.run()  # Start the website for local use.
