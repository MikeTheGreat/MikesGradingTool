#!/usr/bin/env python3
"""
schedule_canvas_assignments.py

Reverse of extract_canvas_assignments.py: reads a JSON file of assignments
(formatted like the courses/{COURSE}/assignments block in config.json) and
pushes the calculated due dates back to Canvas.

Each assignment entry is matched to a Canvas assignment by its canvas_name.
Due dates are calculated from START_OF_QUARTER offsets defined in the JSON.

Usage
-----
    python schedule_canvas_assignments.py --course 143 --input IGNORE/143_assignments_2026Wi.json
    python schedule_canvas_assignments.py --course 143 --input IGNORE/143_assignments_2026Wi.json --noop
"""

import argparse
import datetime
import json
import re
import sys
from typing import Dict, List, Optional, Tuple

import canvasapi
import canvasapi.current_user
import pytz

from mikesgradingtool.utils.config_json import get_app_config
from mikesgradingtool.Canvas.CanvasHelper import (
    calculateDueDate,
    get_general_due_date_info_defaults,
    set_course_due_date_info_defaults,
    NO_DUE_DATE_MARKER_STRING,
)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(
        description=(
            "Read a JSON assignments file and set the corresponding due dates "
            "in Canvas.  Due dates are calculated from START_OF_QUARTER offsets "
            "defined in the JSON file."
        )
    )
    parser.add_argument(
        "--course", required=True,
        help="Course key in config.json (e.g. 142, 143)",
    )
    parser.add_argument(
        "--input", required=True,
        help="Path to the JSON assignments file",
    )
    parser.add_argument(
        "--noop", action="store_true",
        help="Print calculated due dates without making any changes in Canvas",
    )
    args = parser.parse_args()
    course_name = args.course

    if args.noop:
        print("No-op mode: will NOT make any changes in Canvas")

    # ── Load config ──────────────────────────────────────────────────────────
    print("Loading config…", flush=True)
    config = get_app_config()

    api_url = config.getKey("canvas/api/url")
    api_key = config.getKey("canvas/api/key")

    sz_re_course = config.getKey(f"courses/{course_name}/canvas_api/sz_re_course", "")
    if sz_re_course == "":
        print(
            f"ERROR: Could not find courses/{course_name}/canvas_api/sz_re_course "
            f"in config.  Is '{course_name}' a valid course key?",
            file=sys.stderr,
        )
        sys.exit(1)

    general_dd = get_general_due_date_info_defaults()
    if general_dd is None:
        sys.exit(1)

    tz           = general_dd["time_zone"]
    start_of_qtr = general_dd["date_of_first_day_of_the_quarter"]  # UTC datetime
    if start_of_qtr is None:
        print("ERROR: date_of_first_day_of_the_quarter not found in config", file=sys.stderr)
        sys.exit(1)

    start_date = start_of_qtr.astimezone(tz).date()

    # due_date_info_for_course is needed by calculateDueDate for CLASS_DAY offsets;
    # fall back to a minimal dict if the course doesn't have one configured.
    raw_course_dd = config.getKey(f"courses/{course_name}/due_date_info", "")
    if raw_course_dd != "":
        due_date_info_for_course = set_course_due_date_info_defaults(raw_course_dd)
    else:
        due_date_info_for_course = {
            "days_of_week": [],
            "class_on_noninstructional_days": False,
            "noninstructional_days_that_prevented_classes_dict": set(),
        }

    print(f"  Course          : {course_name}")
    print(f"  Canvas pattern  : {sz_re_course}")
    print(f"  Start of quarter: {start_date}")
    if args.noop:
        print(f"  Mode            : DRY RUN (no changes will be made)")

    # ── Load JSON input file ─────────────────────────────────────────────────
    print(f"\nLoading JSON file: {args.input!r}…", flush=True)
    try:
        with open(args.input, encoding="utf-8") as f:
            json_assignments: Dict[str, dict] = json.load(f)
    except FileNotFoundError:
        print(f"ERROR: File not found: {args.input!r}", file=sys.stderr)
        sys.exit(1)
    except json.JSONDecodeError as e:
        print(f"ERROR: Could not parse JSON: {e}", file=sys.stderr)
        sys.exit(1)

    print(f"  Loaded {len(json_assignments)} entries")

    # Build lookup: normalized canvas_name → json_entry
    # Also track which JSON entries have no Canvas match yet (all of them to start)
    json_by_canvas_name: Dict[str, dict] = {}
    for key, entry in json_assignments.items():
        try:
            raw_cname = entry["canvas_api"]["canvas_name"]
            cname = " ".join(raw_cname.split())
            json_by_canvas_name[cname] = entry
        except (KeyError, TypeError):
            print(f"  WARNING: Skipping entry '{key}' — missing canvas_api/canvas_name", file=sys.stderr)

    unmatched_json: set = set(json_by_canvas_name.keys())

    # ── Connect to Canvas ─────────────────────────────────────────────────────
    print("\nConnecting to Canvas…", flush=True)
    canvas_conn = canvasapi.Canvas(api_url, api_key)
    try:
        curuser = canvasapi.current_user.CurrentUser(canvas_conn._Canvas__requester)
    except Exception as e:
        print(f"ERROR: Could not connect to Canvas: {e}", file=sys.stderr)
        sys.exit(1)

    target_course = None
    for c in curuser.get_courses(
        enrollment_type="teacher",
        state=["unpublished", "available"],
        include=["term"],
    ):
        if hasattr(c, "name") and re.search(sz_re_course, c.name):
            target_course = c
            break

    if target_course is None:
        print(f"ERROR: No Canvas course matched pattern {sz_re_course!r}", file=sys.stderr)
        sys.exit(1)

    print(f"  Found course: {target_course.name!r}")

    # ── Process Canvas assignments ────────────────────────────────────────────
    print("\nFetching Canvas assignments…", flush=True)
    canvas_assignments = list(target_course.get_assignments())
    print(f"  Found {len(canvas_assignments)} Canvas assignments")

    if not args.noop:
        print("\nUpdating due dates in Canvas: " + "=" * 50)
    else:
        print("\nCalculated due dates (no changes made): " + "=" * 38)

    # List of (new_due_dt_utc_or_none, canvas_name_display) for the final summary
    updated_assignments: List[Tuple[Optional[datetime.datetime], str]] = []

    for assign in canvas_assignments:
        # Normalize canvas name
        name_normalized = " ".join(assign.name.split())

        if name_normalized not in json_by_canvas_name:
            continue  # no JSON entry for this Canvas assignment — skip silently

        unmatched_json.discard(name_normalized)
        json_entry = json_by_canvas_name[name_normalized]

        # calculateDueDate mutates the entry to memoize the result,
        # so pass a shallow copy to keep the original JSON data clean.
        entry_copy = dict(json_entry)
        due_date = calculateDueDate(
            entry_copy,
            start_of_qtr,
            due_date_info_for_course,
            general_dd,
            json_assignments,
        )

        if isinstance(due_date, str) and not due_date.endswith(NO_DUE_DATE_MARKER_STRING):
            # Error string from calculateDueDate
            print(f"  ERROR calculating due date for '{name_normalized}': {due_date}", file=sys.stderr)
            continue

        # Handle NO_DUE_DATE
        new_due_dt: Optional[datetime.datetime] = None
        if isinstance(due_date, datetime.datetime):
            new_due_dt = due_date
            due_at_val = due_date
            due_str = due_date.astimezone(tz).strftime("%A, %b %d, %Y at %I:%M %p")
            print(f"  Due on: {due_str.ljust(35)} : {name_normalized}")
        else:
            # NO_DUE_DATE — clear the Canvas due date
            due_at_val = ""
            print(f"  Due on: NO_DUE_DATE{' ' * 27}: {name_normalized}")

        # Shift lock/unlock for quiz assignments
        lock_at   = ""
        unlock_at = ""
        if isinstance(new_due_dt, datetime.datetime) and getattr(assign, "is_quiz_assignment", False):
            if hasattr(assign, "lock_at_date") and assign.lock_at_date is not None:
                try:
                    lock_delta = assign.lock_at_date - assign.due_at_date
                    lock_at    = new_due_dt + lock_delta
                except Exception:
                    pass
            if hasattr(assign, "unlock_at_date") and assign.unlock_at_date is not None:
                try:
                    unlock_delta = assign.unlock_at_date - assign.due_at_date
                    unlock_at    = new_due_dt + unlock_delta
                except Exception:
                    pass

        if not args.noop:
            try:
                assign.edit(
                    assignment={
                        "due_at":    due_at_val,
                        "lock_at":   lock_at,
                        "unlock_at": unlock_at,
                    }
                )
            except Exception as e:
                print(f"  ERROR updating '{name_normalized}': {e}", file=sys.stderr)
                continue

        updated_assignments.append((new_due_dt, name_normalized))

    # ── Final output ─────────────────────────────────────────────────────────

    # JSON entries with no matching Canvas assignment
    print()
    if unmatched_json:
        print(f"JSON entries with no matching Canvas assignment ({len(unmatched_json)}):")
        for cname in sorted(unmatched_json):
            print(f"  - {cname!r}")
    else:
        print("All JSON entries matched a Canvas assignment.")

    # All updated assignments, sorted by new due date
    # None (NO_DUE_DATE) sorts to the end
    updated_assignments.sort(key=lambda t: (
        0 if t[0] is not None else 1,
        t[0] or datetime.datetime.max.replace(tzinfo=datetime.timezone.utc),
        t[1],
    ))

    action = "would be updated" if args.noop else "updated"
    print(f"\nCanvas assignments {action} ({len(updated_assignments)} total), sorted by new due date:")
    for due_dt, cname in updated_assignments:
        if due_dt is not None:
            due_str = due_dt.astimezone(tz).strftime("%a, %b %d, %Y at %I:%M %p")
        else:
            due_str = "NO_DUE_DATE"
        print(f"  {due_str.ljust(35)} : {cname}")


if __name__ == "__main__":
    main()
