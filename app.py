from contextlib import closing
import sqlite3
from pathlib import Path

from flask import Flask, render_template, request


PRIORITIES = {"P1", "P2", "P3", "P4"}
FIELDS = (
    "full_name",
    "email_address",
    "phone_number",
    "fault_address",
    "fault_details",
)


def create_app(test_config=None):
    app = Flask(__name__, template_folder=".")
    app.config["DATABASE"] = str(
        Path(app.instance_path) / "fault_reports.sqlite3"
    )
    if test_config:
        app.config.update(test_config)

    Path(app.config["DATABASE"]).parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(app.config["DATABASE"])) as db:
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS fault_reports (
                id INTEGER PRIMARY KEY,
                full_name TEXT NOT NULL,
                email_address TEXT NOT NULL,
                phone_number TEXT NOT NULL,
                fault_address TEXT NOT NULL,
                fault_details TEXT NOT NULL,
                priority TEXT NOT NULL
            )
            """
        )
        db.commit()

    @app.route("/", methods=["GET", "POST"])
    def index():
        if request.method == "GET":
            return render_template("chatbot.html")

        report = {field: request.form.get(field, "").strip() for field in FIELDS}
        priority = request.form.get("abrasiveness", "").strip()

        if not all(report.values()) or priority not in PRIORITIES:
            return render_template(
                "chatbot.html", error="Please fill in all fields."
            ), 400

        email_parts = report["email_address"].split("@")
        if len(email_parts) != 2 or "." not in email_parts[1]:
            return render_template(
                "chatbot.html", error="Enter a valid email address."
            ), 400

        with closing(sqlite3.connect(app.config["DATABASE"])) as db:
            cursor = db.execute(
                """
                INSERT INTO fault_reports (
                    full_name, email_address, phone_number, fault_address,
                    fault_details, priority
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (*report.values(), priority),
            )
            report_id = cursor.lastrowid
            db.commit()

        return render_template("chatbot.html", success=report_id)

    return app


app = create_app()


if __name__ == "__main__":
    app.run()
