#!/usr/bin/env python3
"""Enroll an EPC to a student: python enroll.py <EPC_HEX> <student_id> [student_name] [--contact 09...]"""
import argparse
from pathlib import Path

import yaml

from storage import Storage


def main():
    ap = argparse.ArgumentParser(description="Enroll RFID tag (EPC) to a student")
    ap.add_argument("epc", help="EPC hex from reader")
    ap.add_argument("student_id", help="Student ID (match SQL Server if used)")
    ap.add_argument("student_name", nargs="*", help="Optional name (words joined)")
    ap.add_argument("--contact", "-c", help="Contact number for arrived/left SMS (e.g. 09288334687)")
    ap.add_argument("--grade", "-g", default=None, help="Grade text for display (e.g. 'Grade 10')")
    ap.add_argument(
        "--role",
        "-r",
        choices=("student", "teacher", "staff"),
        default="student",
        help="Person type: student (parent SMS) or teacher/staff (SMS to management numbers in config)",
    )
    args = ap.parse_args()
    name = " ".join(args.student_name).strip() or None
    config_path = Path("config.yaml")
    if not config_path.exists():
        print("Copy config.example.yaml to config.yaml first.")
        raise SystemExit(1)
    with open(config_path, encoding="utf-8") as f:
        config = yaml.safe_load(f) or {}
    db_path = config.get("database_path", "data/studentdetector.db")
    Storage(db_path).enroll(
        args.epc,
        args.student_id,
        name,
        contact=args.contact,
        grade=args.grade,
        person_role=args.role,
    )
    out = f"Enrolled EPC={args.epc.upper()} -> {args.student_id}"
    if name:
        out += f" ({name})"
    if args.contact:
        out += f" contact={args.contact}"
    print(out)


if __name__ == "__main__":
    main()
