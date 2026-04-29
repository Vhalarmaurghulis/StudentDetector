"""
Look up student Contact from SQL Server (StudentManagementDB).
Used when sql_server.enabled so each tap can SMS to the student's number from the DB.
"""
from __future__ import annotations

import os


def get_contact_for_student(config: dict, student_id: str) -> str | None:
    """
    Query SQL Server Students table for Contact by student_id (StudentId).
    Returns normalized phone string or None if not found / no contact / error.
    config: sql_server section from config.yaml (host, port, database, user, password, etc.)
    """
    if not student_id or not (config.get("host") and config.get("database")):
        return None
    password = config.get("password") or os.environ.get("SQL_SERVER_PASSWORD")
    if not password:
        return None
    try:
        import pyodbc
    except ImportError:
        return None

    driver = config.get("driver") or "ODBC Driver 18 for SQL Server"
    port = int(config.get("port") or 1433)
    conn_str = (
        f"DRIVER={{{driver}}};"
        f"SERVER={config['host']},{port};"
        f"DATABASE={config['database']};"
        f"UID={config.get('user', '')};"
        f"PWD={password};"
        "TrustServerCertificate=yes;"
    )
    table = config.get("students_table") or "Students"
    id_col = config.get("student_id_column") or "StudentId"
    contact_col = config.get("contact_column") or "Contact"

    try:
        with pyodbc.connect(conn_str, timeout=10) as conn:
            cursor = conn.cursor()
            sql = f"SELECT [{contact_col}] FROM [{table}] WHERE [{id_col}] = ?"
            cursor.execute(sql, (student_id.strip(),))
            row = cursor.fetchone()
            if not row or row[0] is None:
                return None
            contact = (row[0] or "").strip()
            return contact if contact else None
    except Exception:
        return None


def get_contact_and_grade_for_student(config: dict, student_id: str) -> tuple[str | None, str | None]:
    """Like get_contact_for_student but also returns Grade if column exists. Returns (contact, grade)."""
    if not student_id or not (config.get("host") and config.get("database")):
        return None, None
    password = config.get("password") or os.environ.get("SQL_SERVER_PASSWORD")
    if not password:
        return None, None
    try:
        import pyodbc
    except ImportError:
        return None, None

    driver = config.get("driver") or "ODBC Driver 18 for SQL Server"
    port = int(config.get("port") or 1433)
    conn_str = (
        f"DRIVER={{{driver}}};"
        f"SERVER={config['host']},{port};"
        f"DATABASE={config['database']};"
        f"UID={config.get('user', '')};"
        f"PWD={password};"
        "TrustServerCertificate=yes;"
    )
    table = config.get("students_table") or "Students"
    id_col = config.get("student_id_column") or "StudentId"
    contact_col = config.get("contact_column") or "Contact"
    grade_col = config.get("grade_column")  # optional, e.g. "Grade" or "GradeLevel"

    try:
        with pyodbc.connect(conn_str, timeout=10) as conn:
            cursor = conn.cursor()
            if grade_col:
                sql = f"SELECT [{contact_col}], [{grade_col}] FROM [{table}] WHERE [{id_col}] = ?"
                cursor.execute(sql, (student_id.strip(),))
                row = cursor.fetchone()
                if not row:
                    return None, None
                contact = (row[0] or "").strip() or None
                grade = (row[1] or "").strip() or None
                return contact, grade
            sql = f"SELECT [{contact_col}] FROM [{table}] WHERE [{id_col}] = ?"
            cursor.execute(sql, (student_id.strip(),))
            row = cursor.fetchone()
            if not row or row[0] is None:
                return None, None
            contact = (row[0] or "").strip() or None
            return contact, None
    except Exception:
        return None, None
