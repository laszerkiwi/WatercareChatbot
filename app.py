from contextlib import closing  # Let each database connection close when we finish using it.
import sqlite3  # Use SQLite to save reports in a small local database.
from pathlib import Path  # Build the database file path safely.

from flask import Flask, render_template, request  # Build the website and read submitted form data.


PRIORITIES = ["P1", "P2", "P3", "P4"]  # Keep the priority choices that the form is allowed to send.
FIELDS = ["full_name", "email_address", "phone_number", "fault_address", "fault_details"]  # List the report fields we need to save.


def create_app(test_config=None):  # Make and set up the website.
    app = Flask(__name__, template_folder=".")  # Tell Flask where this app and its HTML page are.
    app.config["DATABASE"] = str(Path(app.instance_path) / "fault_reports.sqlite3")  # Choose the normal place to save reports.
    if test_config:  # Check whether a test gave us different settings.
        app.config.update(test_config)  # Use the test settings when they were provided.

    Path(app.config["DATABASE"]).parent.mkdir(parents=True, exist_ok=True)  # Make the database folder if it is missing.
    with closing(sqlite3.connect(app.config["DATABASE"])) as db:  # Open the database and close it when done.
        db.execute(  # Ask SQLite to make the reports table if it does not exist yet.
            "CREATE TABLE IF NOT EXISTS fault_reports ("  # Start the table-creation command.
            "id INTEGER PRIMARY KEY, "  # Give every saved report its own number.
            "full_name TEXT NOT NULL, "  # Save the person's name.
            "email_address TEXT NOT NULL, "  # Save the person's email address.
            "phone_number TEXT NOT NULL, "  # Save the person's phone number.
            "fault_address TEXT NOT NULL, "  # Save where the leak is.
            "fault_details TEXT NOT NULL, "  # Save what the person says happened.
            "priority TEXT NOT NULL)"  # Save how severe the leak is and finish the command.
        )  # Run the table-creation command.
        db.commit()  # Save the table change.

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

        with closing(sqlite3.connect(app.config["DATABASE"])) as db:  # Open the database and close it when done.
            cursor = db.execute(  # Add the report answers to the database.
                "INSERT INTO fault_reports "  # Choose the reports table.
                "(full_name, email_address, phone_number, fault_address, fault_details, priority) "  # Choose the columns to fill.
                "VALUES (?, ?, ?, ?, ?, ?)",  # Use safe placeholders for the answers.
                (report["full_name"], report["email_address"], report["phone_number"], report["fault_address"], report["fault_details"], priority),  # Put each answer in its matching place.
            )  # Run the insert command and keep its result.
            report_id = cursor.lastrowid  # Get the number SQLite gave to the new report.
            db.commit()  # Save the new report.

        return render_template("chatbot.html", success=report_id)  # Show the number for the saved report.

    return app  # Give the ready website back to the caller.


app = create_app()  # Make the website when this file is loaded.


if __name__ == "__main__":  # Check whether someone started this file directly.
    app.run()  # Start the website for local use.
