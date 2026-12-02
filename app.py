import logging
import os
import re
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

import boto3


# These are the normal fields found in every report.
COMMON_FIELDS = [
    "first_name",
    "last_name",
    "phone_number",
    "email_address",
    "relationship_to_property",
    "house_number",
    "street_name",
    "suburb",
    "postcode",
    "fault_type",
]

# These fields are only used for certain types of fault.
OTHER_FIELDS = [
    "formatted_address",
    "address_latitude",
    "address_longitude",
    "fault_details",
    "water_fault_type",
    "water_leak_location",
    "water_leak_rate",
    "water_leak_access_issues",
    "water_leak_property_damage",
    "water_leak_gate_valve_can_turn_off",
    "all_taps_affected",
    "neighbours_affected",
    "water_meter_checked",
    "pressure_all_taps_affected",
    "pressure_neighbours_affected",
    "pressure_water_meter_checked",
    "pressure_still_usable",
    "tainted_all_taps_affected",
    "tainted_neighbours_affected",
    "flush_test_conducted",
    "non_leak_fault_type",
    "non_leak_safety_hazards",
    "non_leak_private_water_leak",
    "non_leak_meter_box_footpath",
    "wastewater_fault_type",
    "overflow_source",
    "overflow_raw_sewage",
    "overflow_stormwater",
    "overflow_access_issues",
    "overflow_internal_plumbing",
    "overflow_plumber_contacted",
    "overflow_odour",
    "overflow_property_damage",
    "odour_source",
    "odour_overflow_signs",
    "odour_access_issues",
    "odour_frequency",
    "manhole_open",
    "manhole_overflow",
    "manhole_haunching_cracked",
    "blockage_effect",
    "blockage_plumber_visited",
    "blockage_cctv",
    "blockage_internal_plumbing",
]

CALCULATED_FIELDS = ["priority", "fault_code"]
FIELDS = COMMON_FIELDS + OTHER_FIELDS + CALCULATED_FIELDS
OVERFLOW_REQUIRED_FIELDS = [
    "overflow_source",
    "overflow_raw_sewage",
    "overflow_stormwater",
    "overflow_access_issues",
    "overflow_internal_plumbing",
    "overflow_plumber_contacted",
    "overflow_odour",
    "overflow_property_damage",
]
ODOUR_REQUIRED_FIELDS = [
    "odour_overflow_signs",
    "odour_source",
    "odour_access_issues",
    "odour_frequency",
]
FAULT_TYPES = [
    "water",
    "wastewater",
    "stormwater",
    "reinstatement",
    "reimbursement",
]
RELATIONSHIPS = [
    "owner",
    "tenant",
    "property-manager",
    "passerby",
]


# Make sure the local SQLite database has a table and all report columns.
def make_database(database_file):
    Path(database_file).parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(database_file)
    connection.execute("CREATE TABLE IF NOT EXISTS fault_reports (id INTEGER PRIMARY KEY)")

    old_columns = connection.execute("PRAGMA table_info(fault_reports)").fetchall()
    column_names = [old_column[1] for old_column in old_columns]

    if "created_at" not in column_names:
        connection.execute(
            "ALTER TABLE fault_reports ADD COLUMN created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP"
        )

    for field_name in FIELDS:
        if field_name not in column_names:
            connection.execute(
                "ALTER TABLE fault_reports ADD COLUMN " + field_name + " TEXT NOT NULL DEFAULT ''"
            )

    connection.commit()
    connection.close()


# Work out which fields are required for the selected fault.
def get_required_fields(report):
    required = list(COMMON_FIELDS)

    if report["fault_type"] == "water":
        required.append("water_fault_type")
        required.append("fault_details")

        water_type = report["water_fault_type"]
        if water_type == "water-leak":
            required += [
                "water_leak_location",
                "water_leak_rate",
                "water_leak_access_issues",
                "water_leak_property_damage",
            ]
            if report["water_leak_location"] == "meter-box-house":
                required.append("water_leak_gate_valve_can_turn_off")
        if water_type == "no-water":
            required += [
                "all_taps_affected",
                "neighbours_affected",
                "water_meter_checked",
            ]
        if water_type == "water-pressure":
            required += [
                "pressure_all_taps_affected",
                "pressure_neighbours_affected",
                "pressure_water_meter_checked",
                "pressure_still_usable",
            ]
        if water_type == "discoloured-tainted-water":
            required += [
                "tainted_all_taps_affected",
                "tainted_neighbours_affected",
                "flush_test_conducted",
            ]
        if water_type == "non-leak":
            required += [
                "non_leak_fault_type",
                "non_leak_safety_hazards",
            ]
            if report["non_leak_fault_type"] == "faulty-water-meter-gate-valve":
                required.append("non_leak_private_water_leak")
                if report["non_leak_private_water_leak"] == "yes":
                    required += [
                        "water_leak_location",
                        "water_leak_rate",
                        "water_leak_access_issues",
                        "water_leak_property_damage",
                    ]
                    if report["water_leak_location"] == "meter-box-house":
                        required.append("water_leak_gate_valve_can_turn_off")
            if report["non_leak_fault_type"] == "damaged-missing-meter-hydrant-lid":
                required.append("non_leak_meter_box_footpath")

    if report["fault_type"] == "wastewater":
        required.append("wastewater_fault_type")
        required.append("fault_details")

        wastewater_type = report["wastewater_fault_type"]
        if wastewater_type == "overflow":
            required += [
                "overflow_source",
                "overflow_raw_sewage",
                "overflow_stormwater",
                "overflow_access_issues",
                "overflow_internal_plumbing",
                "overflow_plumber_contacted",
                "overflow_odour",
                "overflow_property_damage",
            ]
        if wastewater_type == "odour":
            required += ODOUR_REQUIRED_FIELDS
            if report["odour_overflow_signs"] == "yes":
                required += OVERFLOW_REQUIRED_FIELDS
        if wastewater_type == "manhole":
            required += [
                "manhole_overflow",
                "manhole_open",
                "manhole_haunching_cracked",
            ]
            if report["manhole_overflow"] == "yes":
                required += OVERFLOW_REQUIRED_FIELDS
        if wastewater_type == "blockage":
            required += [
                "blockage_effect",
                "blockage_plumber_visited",
                "blockage_cctv",
                "blockage_internal_plumbing",
            ]
            if report["blockage_effect"] == "overflow":
                required += OVERFLOW_REQUIRED_FIELDS
            if report["blockage_effect"] == "odour":
                required += ODOUR_REQUIRED_FIELDS
                if report["odour_overflow_signs"] == "yes":
                    required += OVERFLOW_REQUIRED_FIELDS

    return required


def get_effective_subtype(report):
    if report["fault_type"] == "water":
        water_type = report["water_fault_type"]
        if (
            water_type == "non-leak"
            and report["non_leak_fault_type"] == "faulty-water-meter-gate-valve"
            and report["non_leak_private_water_leak"] == "yes"
        ):
            return "water-leak"
        return water_type

    wastewater_type = report["wastewater_fault_type"]
    if wastewater_type == "blockage" and report["blockage_effect"] in ("overflow", "odour"):
        wastewater_type = report["blockage_effect"]
    elif wastewater_type == "manhole" and report["manhole_overflow"] == "yes":
        wastewater_type = "overflow"
    if wastewater_type == "odour" and report["odour_overflow_signs"] == "yes":
        wastewater_type = "overflow"
    return wastewater_type


def get_priority_and_fault_code(report):
    fault_type = report["fault_type"]

    if fault_type not in ("water", "wastewater"):
        return "", ""

    if fault_type == "water":
        water_type = get_effective_subtype(report)
        if water_type == "water-leak":
            fault_code = "FWWL"
            if report["water_leak_property_damage"] == "yes":
                priority = "P1"
            elif (
                report["water_leak_location"] == "meter-box-house"
                and report["water_leak_gate_valve_can_turn_off"] == "no"
            ):
                priority = "P2"
            elif (
                report["water_leak_location"] == "meter-box-house"
                and report["water_leak_gate_valve_can_turn_off"] == "yes"
            ):
                priority = "P4"
            else:
                priority = {
                    "fire-hydrant": "P1",
                    "garden-hose": "P2",
                    "full-kitchen-tap": "P4",
                    "half-kitchen-tap": "P5",
                }[report["water_leak_rate"]]
        elif water_type == "no-water":
            fault_code = "FWNW"
            priority = "P1" if report["neighbours_affected"] == "yes" else "P2"
        elif water_type == "water-pressure":
            fault_code = "FWUP"
            if report["pressure_still_usable"] == "yes":
                priority = "P4"
            else:
                priority = "P1" if report["pressure_neighbours_affected"] == "yes" else "P2"
        elif water_type == "discoloured-tainted-water":
            fault_code = "FWQU"
            priority = "P1" if report["tainted_neighbours_affected"] == "yes" else "P2"
        else:
            fault_code = "FWNL"
            if report["non_leak_fault_type"] == "faulty-water-meter-gate-valve":
                priority = "P5"
            elif report["non_leak_fault_type"] == "damaged-missing-meter-hydrant-lid":
                priority = "P2" if report["non_leak_meter_box_footpath"] == "yes" else "P4"
            else:
                priority = ""
        return priority, fault_code

    wastewater_type = get_effective_subtype(report)

    if wastewater_type == "overflow":
        fault_code = "FDOF"
        priority = "P1" if report["overflow_stormwater"] == "yes" else "P2"
    elif wastewater_type == "odour":
        fault_code = "FDSM"
        priority = "P4" if report["odour_frequency"] == "constant" else "P5"
    elif wastewater_type == "blockage":
        fault_code = "FDIN"
        priority = "P5"
    else:
        fault_code = "FDMU"
        priority = "P1" if report["manhole_open"] == "yes" else "P5"
    return priority, fault_code


def send_email(report, report_id):
    # Email Water and Wastewater reports only if SES is enabled.
    if report["fault_type"] not in ["water", "wastewater"]:
        return
    if os.getenv("SES_ENABLED") != "true":
        return

    email_text = "Fault report " + report_id + "\n\n"
    email_text += f"First name: {report['first_name']}\n"
    email_text += f"Last name: {report['last_name']}\n"
    email_text += f"Phone number: {report['phone_number']}\n"
    email_text += f"Email address: {report['email_address']}\n"
    email_text += f"Fault type: {report['fault_type']}\n"
    email_text += f"Priority: {report['priority'] or 'Not assigned'}\n"
    email_text += f"Fault Code: {report['fault_code']}\n"
    email_text += f"Fault details: {report['fault_details']}\n"

    recipient = os.getenv("FAULT_EMAIL_RECIPIENT", "shane.desouza@water.co.nz")
    sender = os.getenv("SES_SENDER_EMAIL", recipient)
    ses = boto3.client("ses", region_name=os.getenv("AWS_REGION", "us-east-2"))
    ses.send_email(
        Source=sender,
        Destination={"ToAddresses": [recipient]},
        Message={
            "Subject": {"Data": "Fault report - " + report["fault_type"]},
            "Body": {"Text": {"Data": email_text}},
        },
    )


def get_allowed_origins():
    origins = os.getenv("ALLOWED_WEB_ORIGINS", os.getenv("ALLOWED_WEB_ORIGIN", ""))
    return [
        origin.strip().rstrip("/")
        for origin in origins.split(",")
        if origin.strip()
    ]


def validate_report(report):
    if report["fault_type"] not in FAULT_TYPES:
        return "Choose a valid fault type."
    if report["relationship_to_property"] not in RELATIONSHIPS:
        return "Choose a valid relationship to the property."
    if len(report["fault_details"]) > 1000:
        return "Fault details must be 1000 characters or fewer."
    if any(not report[field] for field in get_required_fields(report)):
        return "Please fill in all fields."
    if not re.fullmatch(r"[0-9]+", report["phone_number"]):
        return "Enter a phone number using numbers only."
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", report["email_address"]):
        return "Enter a valid email address."
    return None


def save_report(report):
    if report["fault_type"] in ("water", "wastewater"):
        subtype_field = (
            "water_fault_type"
            if report["fault_type"] == "water"
            else "wastewater_fault_type"
        )
        report[subtype_field] = get_effective_subtype(report)
    report["priority"], report["fault_code"] = get_priority_and_fault_code(report)
    report_id = "WTR-" + str(time.time_ns())
    if os.getenv("REPORTS_TABLE"):
        report["created_at"] = datetime.now(timezone.utc).isoformat()
        table = boto3.resource("dynamodb").Table(os.environ["REPORTS_TABLE"])
        table.put_item(Item={"report_id": report_id, **report})
        return report_id

    database_file = os.getenv(
        "REPORTS_DATABASE",
        str(Path(__file__).parent / "instance" / "fault_reports.sqlite3"),
    )
    make_database(database_file)
    connection = sqlite3.connect(database_file)
    columns = ", ".join(FIELDS)
    placeholders = ", ".join("?" for _ in FIELDS)
    insert_query = (
        f"INSERT INTO fault_reports ({columns}) "
        f"VALUES ({placeholders})"
    )
    cursor = connection.execute(insert_query, [report[field] for field in FIELDS])
    report_id = str(cursor.lastrowid)
    connection.commit()
    connection.close()
    return report_id
