#!/usr/bin/env python3
"""Fetch the timetable using an existing, authorised portal session.
No browser automation or password storage. The last good ICS survives failed syncs.
Optional DIGIICAMPUS_SESSION secret: token on line 1, cookie on line 2.
The original two secrets remain supported if the combined secret is absent.
"""
import json
import os
import tempfile
import urllib.error
from pathlib import Path
from zoneinfo import ZoneInfo
import urllib.request
import urllib.parse
from datetime import datetime, timedelta, timezone
CLASS_IDS = [2467, 2484, 2495, 2508, 2519, 2530, 2542, 3597, 3979, 4214, 5279, 5280, 5297, 5310, 5335, 5338, 5364, 5370, 5386, 5837, 5912]
BASE_URL = "https://skcet.digiicampus.com/rest/classes/v2/lessons"
WINDOW_DAYS_BACK = 3     # small buffer so "today" doesn't fall off the edge
WINDOW_DAYS_FORWARD = 56  # ~8 weeks forward, plenty of runway between refreshes


def build_request_url():
    now = datetime.now(ZoneInfo("Asia/Kolkata"))
    start = now - timedelta(days=WINDOW_DAYS_BACK)
    end = now + timedelta(days=WINDOW_DAYS_FORWARD)
    params = [("classIds", str(cid)) for cid in CLASS_IDS]
    params.append(("from", start.strftime("%Y-%m-%d 00:00:00")))
    params.append(("to", end.strftime("%Y-%m-%d 23:59:59")))
    return f"{BASE_URL}?{urllib.parse.urlencode(params)}"


class SyncError(Exception):
    def __init__(self, category, message):
        super().__init__(message)
        self.category = category


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # never forward session credentials to another location


def get_credentials():
    combined = os.environ.get("DIGIICAMPUS_SESSION", "").strip()
    if combined:
        parts = combined.splitlines()
        if len(parts) != 2 or not all(part.strip() for part in parts):
            raise SyncError("Configuration", "DIGIICAMPUS_SESSION must contain exactly two nonempty lines: token, then cookie.")
        token, cookie = (part.strip() for part in parts)
    else:
        token = os.environ.get("DIGIICAMPUS_AUTH_TOKEN", "").strip()
        cookie = os.environ.get("DIGIICAMPUS_COOKIE", "").strip()
    if not token or not cookie:
        raise SyncError("Configuration", "Missing session credentials. Set the combined secret or both original secrets.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in token + cookie):
        raise SyncError("Configuration", "Session credentials contain invalid control characters.")
    try:
        (token + cookie).encode("latin-1")
    except UnicodeEncodeError:
        raise SyncError("Configuration", "Session credentials contain invalid header characters.") from None
    return token, cookie


def fetch_lessons(auth_token, cookie):
    req = urllib.request.Request(build_request_url())
    req.add_header("Accept", "application/json, text/plain, */*")
    req.add_header("Auth-Token", auth_token)
    req.add_header("Cookie", cookie)
    req.add_header("User-Agent", "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/26.5 Safari/605.1.15")
    req.add_header("Referer", "https://skcet.digiicampus.com/calendar")
    try:
        with urllib.request.build_opener(NoRedirect()).open(req, timeout=30) as resp:
            status = resp.status
            body = resp.read()
    except urllib.error.HTTPError as e:
        code = e.code
        e.close()
        if code == 401:
            raise SyncError("Session rejected", "HTTP 401: log in normally and refresh the session secret.") from None
        if code == 403:
            raise SyncError("Access denied", "HTTP 403: session may be expired or access may be blocked. Check normal portal access before refreshing credentials.") from None
        if 300 <= code < 400:
            raise SyncError("Unexpected redirect", "Portal redirected the API request. Session may have expired; check normal portal access.") from None
        raise SyncError("Portal error", f"HTTP {code}: retry later or check portal status.") from None
    except (OSError, ValueError):
        raise SyncError("Connection error", "Could not complete the API request. Check portal availability and retry.") from None
    if status != 200:
        raise SyncError("Portal error", f"Unexpected HTTP {status}.")
    try:
        data = json.loads(body)
    except (ValueError, UnicodeError):
        raise SyncError("Unexpected response", "API did not return JSON. Session may be expired or the portal may be unavailable.") from None
    if not isinstance(data, list):
        raise SyncError("Unexpected response", "API did not return a list of lessons. Check portal access and session validity.")
    if not data:
        raise SyncError("Empty timetable", "API returned zero lessons. Refusing to erase the existing calendar; check the portal or class IDs.")
    ids = set()
    for lesson in data:
        if not isinstance(lesson, dict) or lesson.get("id") is None or not lesson.get("start") or not lesson.get("end"):
            raise SyncError("Invalid timetable", "A lesson is missing its identifier or dates. Existing calendar retained.")
        uid = str(lesson["id"])
        if uid in ids:
            raise SyncError("Invalid timetable", "Duplicate lesson identifiers returned. Existing calendar retained.")
        ids.add(uid)
    return data


def fold_line(line, limit=73):
    if len(line) <= limit:
        return line
    parts = [line[:limit]]
    rest = line[limit:]
    while rest:
        parts.append(" " + rest[: limit - 1])
        rest = rest[limit - 1 :]
    return "\r\n".join(parts)


def escape_text(text):
    if not text:
        return ""
    return (
        text.replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\n", "\\n")
    )


def parse_dt(s):
    return datetime.strptime(s, "%Y-%m-%d %H:%M:%S")


def build_ics(lessons, calendar_name="SKCET Timetable"):
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//mish//digiicampus-sync//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:{escape_text(calendar_name)}",
        "X-WR-TIMEZONE:Asia/Kolkata",
        "REFRESH-INTERVAL;VALUE=DURATION:PT12H",
        "X-PUBLISHED-TTL:PT12H",
    ]

    now_utc = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    skipped = 0

    for lesson in lessons:
        class_info = (lesson.get("classList") or [{}])[0]
        faculty_info_list = lesson.get("facultyList") or []
        faculty_names = ", ".join(
            f.get("facultyName", "").strip() for f in faculty_info_list if f.get("facultyName")
        )

        course_name = class_info.get("courseName") or "Untitled Lesson"
        course_code = class_info.get("courseCode") or ""
        batch = class_info.get("batch") or ""
        dept = class_info.get("departmentName") or ""

        start_raw = lesson.get("start")
        end_raw = lesson.get("end")
        if not start_raw or not end_raw:
            skipped += 1
            continue

        dtstart = parse_dt(start_raw)
        dtend = parse_dt(end_raw)

        summary = course_name
        if course_code:
            summary = f"{course_name} ({course_code})"

        is_cancelled = bool(lesson.get("isCancelled"))
        status = "CANCELLED" if is_cancelled else "CONFIRMED"
        if is_cancelled:
            summary = f"CANCELLED: {summary}"

        desc_parts = []
        if faculty_names:
            desc_parts.append(f"Faculty: {faculty_names}")
        if batch:
            desc_parts.append(f"Batch: {batch}")
        if dept:
            desc_parts.append(f"Dept: {dept}")
        description = escape_text("\n".join(desc_parts))

        lesson_id = lesson.get("id")
        uid = f"digiicampus-lesson-{lesson_id}@mish-timetable"

        lines.append("BEGIN:VEVENT")
        lines.append(fold_line(f"UID:{uid}"))
        lines.append(f"DTSTAMP:{now_utc}")
        lines.append(f"DTSTART;TZID=Asia/Kolkata:{dtstart.strftime('%Y%m%dT%H%M%S')}")
        lines.append(f"DTEND;TZID=Asia/Kolkata:{dtend.strftime('%Y%m%dT%H%M%S')}")
        lines.append(fold_line(f"SUMMARY:{escape_text(summary)}"))
        if description:
            lines.append(fold_line(f"DESCRIPTION:{description}"))
        lines.append(f"STATUS:{status}")
        lines.append("END:VEVENT")

    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n", skipped


def report(category, message, failed=False):
    print(f"{category}: {message}", flush=True)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(f"## Timetable sync: {category}\n\n{message}\n\n")
    if failed and os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::error title=Timetable sync - {category}::{message}")


def main():
    tmp_path = None
    try:
        token, cookie = get_credentials()
        lessons = fetch_lessons(token, cookie)
        try:
            ics_content, skipped = build_ics(lessons)
        except (TypeError, ValueError, AttributeError, KeyError, IndexError):
            raise SyncError("Invalid timetable", "Lesson data could not be converted. Existing calendar retained.") from None
        if skipped or not ics_content.count("BEGIN:VEVENT\r\n"):
            raise SyncError("Invalid timetable", "Missing or incomplete events. Existing calendar retained.")
        output_path = Path("docs/timetable.ics")
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="", dir=output_path.parent, delete=False) as f:
            tmp_path = Path(f.name)
            f.write(ics_content)
        os.replace(tmp_path, output_path)
        report("Success", f"Fetched {len(lessons)} lessons and wrote {len(lessons)} events.")
    except SyncError as exc:
        report(exc.category, str(exc), failed=True)
        raise SystemExit(1) from None
    except OSError:
        report("File error", "Could not write the calendar or workflow summary.", failed=True)
        raise SystemExit(1) from None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
