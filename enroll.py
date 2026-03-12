#!/usr/bin/env python3
"""Enroll an EPC to a student: python enroll.py <EPC_HEX> <student_id> [student_name]"""
import sys
from pathlib import Path

import yaml

from storage import Storage


def main():
    if len(sys.argv) < 3:
        print("Usage: python enroll.py <EPC_HEX> <student_id> [student_name]")
        print("Example: python enroll.py E20000123456789012345678 2024-001 Juan Dela Cruz")
        sys.exit(1)
    epc, student_id = sys.argv[1], sys.argv[2]
    name = " ".join(sys.argv[3:]) if len(sys.argv) > 3 else None
    config_path = Path("config.yaml")
    if not config_path.exists():
        print("Copy config.example.yaml to config.yaml first.")
        sys.exit(1)
    with open(config_path, encoding="utf-8") as f:
        config = yaml.safe_load(f) or {}
    db_path = config.get("database_path", "data/studentdetector.db")
    Storage(db_path).enroll(epc, student_id, name)
    print(f"Enrolled EPC={epc.upper()} -> {student_id}" + (f" ({name})" if name else ""))


if __name__ == "__main__":
    main()
