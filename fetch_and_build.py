#!/usr/bin/env python3
"""Fetch timetable using normal browser login or existing session secrets."""
import json
import os
import sys
import urllib.request
import urllib.parse
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

CLASS_IDS = [2467, 2484, 2495, 2508, 2519, 2530, 3597, 3979]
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


def fetch_lessons(auth_token, cookie):
    url = build_request_url()
    req = urllib.request.Request(url)
    req.add_header("Accept", "application/json, text/plain, */*")
    req.add_header("Auth-Token", auth_token)
    req.add_header("Cookie", cookie)
    req.add_header(
        "User-Agent",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) Version/26.5 Safari/605.1.15",
    )
    req.add_header("Referer", "https://skcet.digiicampus.com/calendar")

    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            status = resp.status
            body = resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        raise SystemExit(
            f"api call failed with HTTP {e.code}. "
            f"most likely cause: your Auth-Token/Cookie secrets are stale or wrong. "
            "go refresh them."
        )
    except Exception as e:
        raise SystemExit(f"api call failed outright: {e}")

    if status != 200:
        raise SystemExit(f"unexpected status {status}, aborting rather than writing garbage")

    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        raise SystemExit(
            "response wasn't valid json — this usually means the token expired "
            "and digicampus handed back a login page instead of data. refresh the token."
        )

    if not isinstance(data, list):
        raise SystemExit(f"expected a json array of lessons, got: {type(data)}")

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


def browser_lessons(email, password):
    from playwright.sync_api import sync_playwright, Error, TimeoutError
    stage = "launch browser"
    origin = "https://skcet.digiicampus.com"
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            context = browser.new_context()
            page = context.new_page()
            stage = 'open login page'
            print(f"browser: {stage}", flush=True)
            page.goto(origin + "/V2/", wait_until="domcontentloaded", timeout=60000)
            stage = 'locate and fill email field'
            print(f"browser: {stage}", flush=True)
            page.get_by_placeholder("Registration id/email/phone no.").fill(email)
            stage = 'locate and fill password field'
            print(f"browser: {stage}", flush=True)
            page.get_by_placeholder("Password", exact=True).fill(password)
            # Use the ordinary login UI. Never solve or bypass a challenge.
            # Wait for the site's normal Turnstile success signal.
            stage = 'locate verification response field'
            print(f"browser: {stage}", flush=True)
            page.locator('input[name="cf-turnstile-response"]').wait_for(state="attached", timeout=30000)
            stage = 'wait for normal verification'
            print(f"browser: {stage}", flush=True)
            page.wait_for_function("""() => !!document.querySelector('input[name=cf-turnstile-response]')?.value""", timeout=30000)
            stage = 'submit login and await response'
            print(f"browser: {stage}", flush=True)
            with page.expect_response(lambda r: r.url == origin + "/rest/service/authenticate" and r.request.method == "POST", timeout=30000) as pending:
                page.get_by_role("button", name="Sign in", exact=True).click()
            response = pending.value
            if not response.ok:
                raise SystemExit("browser login rejected; use manual session mode")
            stage = 'parse authentication response'
            print(f"browser: {stage}", flush=True)
            token = response.json().get("res", {}).get("token")
            if not isinstance(token, str) or not token:
                raise SystemExit("login did not return expected token")
            stage = 'fetch calendar API'
            print(f"browser: {stage}", flush=True)
            result = context.request.get(build_request_url(), headers={"Auth-Token": token, "Accept": "application/json", "Referer": origin + "/calendar"}, timeout=30000)
            if not result.ok:
                raise SystemExit(f"calendar API returned HTTP {result.status}")
            stage = 'parse calendar response'
            print(f"browser: {stage}", flush=True)
            lessons = result.json()
            if not isinstance(lessons, list):
                raise SystemExit("calendar response was not a list")
            return lessons
    except TimeoutError:
        raise SystemExit(f"browser timeout at stage: {stage}; use manual mode if verification requires interaction") from None
    except (Error, ValueError, TypeError, AttributeError) as exc:
        raise SystemExit(f"browser failure at stage: {stage} ({type(exc).__name__})") from None


def main():
    mode = os.environ.get("DIGIICAMPUS_MODE", "manual")
    if mode == "browser":
        email = os.environ.get("DIGIICAMPUS_EMAIL")
        password = os.environ.get("DIGIICAMPUS_PASSWORD")
        if not email or not password:
            raise SystemExit("missing browser login secrets")
        lessons = browser_lessons(email, password)
    elif mode == "manual":
        auth_token = os.environ.get("DIGIICAMPUS_AUTH_TOKEN")
        cookie = os.environ.get("DIGIICAMPUS_COOKIE")
        if not auth_token or not cookie:
            raise SystemExit("missing manual session secrets")
        lessons = fetch_lessons(auth_token, cookie)
    else:
        raise SystemExit("unknown authentication mode")
    ics_content, skipped = build_ics(lessons)

    output_path = "docs/timetable.ics"
    os.makedirs("docs", exist_ok=True)
    with open(output_path, "w", newline="") as f:
        f.write(ics_content)

    print(f"fetched {len(lessons)} lessons, wrote {len(lessons) - skipped} events, {skipped} skipped")


if __name__ == "__main__":
    main()
