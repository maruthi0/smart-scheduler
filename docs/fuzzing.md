# Fuzz Testing — Course Scheduler (Sprint 3)

**Participants:** _fill in_ · **Code:** `tests/test_fuzz.py` · **Date of the deep runs:** 8 Dec 2026

## What was fuzzed and why

We chose the components that take **untrusted input** (files and forms from users) or that must
hold a **guarantee for every input** (the scheduler).

| # | Component | Why it was chosen | Property checked for every generated input |
|---|---|---|---|
| 1 | Input validators `_int`, `_text` (`services.py`) | Every form, CSV cell and CLI value passes through them | They return a value in range, or raise `ValidationError`; never any other exception |
| 2 | CSV import of rooms, instructors, courses (`services.import_*`) | Coordinators upload files from outside the app | Either the whole file is imported or it is rejected and **nothing** changes; everything saved fits its database column |
| 3 | CSV upload page (`/coordinator/import`) | Raw bytes from the browser | Any bytes (any encoding, line endings, quotes) give a message, never a server error |
| 4 | Unavailability parser (`save_unavailability`) | Parses `"day-hour"` strings sent by checkboxes | Saved slots are always inside Mon–Fri, 08:00–17:00 |
| 5 | Calendar export (`instructor_calendar`, `_ics_text`) | Course titles and room names are written into an `.ics` file; a line break could inject fake events | Exactly one `VEVENT` per session and exam; no line breaks inside a field |
| 6 | Scheduling algorithm (`scheduler.generate`) | The core guarantee of the product | For any random set of rooms, courses, preferences, unavailable times and no-overlap rules: every session placed once and **no hard constraint broken**, or a clear "impossible" message |
| 7 | All coordinator forms (9 POST routes) | The full HTTP → service → database path | Random form data never causes a 5xx error; everything saved fits its column |
| 8 | Instructor forms (preferences, change requests) | Same | Same |
| 9 | Login | Public page, the first thing an attacker tries | Any username/password never causes a 5xx error |

## Tools and setup

- **Hypothesis 6.170.34**, the standard property-based fuzzer for Python. It generates inputs from strategies (random Unicode text, bytes, integers, structured objects such as whole scheduling problems), mixes in known-dangerous values (`""`, NUL `\x00`, 5,000-digit numbers, `"ß"`, values one past each limit), and **shrinks** every failure to the smallest input that still fails. Failing inputs are saved and replayed on the next run. (Atheris, a libFuzzer-based alternative, does not support Windows, which most of the team uses.)
- The fuzz tests are ordinary pytest tests, so they run in CI on every push with a quick profile (**100 inputs per target**). The deep campaign uses the `fuzz` profile:
  `HYPOTHESIS_PROFILE=fuzz pytest tests/test_fuzz.py --hypothesis-show-statistics` (**5,000 inputs per target, about 60,000 in total, about 4 minutes**).
- **Key idea — fuzz for the production database.** Tests run on SQLite, but production runs on PostgreSQL. SQLite silently stores text that is longer than its column or that contains NUL; PostgreSQL rejects both, which the app would show as a **500 error**. So after every input the fuzzer checks that every saved value would also be accepted by PostgreSQL (`not_storable()` in the test file). Three of the four bugs below were found this way; ordinary tests on SQLite could never see them.
- Web targets use the Flask test client with a logged-in coordinator or instructor, so the whole path (routing, role check, validation, database) is fuzzed.

## Bugs found

| # | Buggy code snippet | What is the bug? | Why it is a bug |
|---|---|---|---|
| 1 | `services._valid_account`:<br>`username = (username or "").strip()`<br>`if len(username) < 3: ...` | Usernames longer than 80 characters were accepted (found with an 81-character username in a CSV import). | `user.username` is `VARCHAR(80)`. PostgreSQL refuses the insert, so the import or registration ends in a 500 error. |
| 2 | `services.create_course` and `import_courses`:<br>`code = _text(code, "Course code", 20).upper()` | The length was checked **before** upper-casing. Some characters grow when upper-cased: `"ß"` becomes `"SS"`, so a 20-character code became 40 characters. | `course.code` is `VARCHAR(20)`: 500 error in production. |
| 3 | `services._text` (used by every text field) | Text containing a NUL character (`\x00`) was accepted, e.g. in a change-request message. | PostgreSQL cannot store NUL in text columns: 500 error. |
| 4 | `coordinator.import_csv`:<br>`csv.DictReader(io.StringIO(text))`<br>with no `except csv.Error` | Uploading a CSV with old-Mac line endings (a bare `\r`; minimal failing input: the 2 bytes `\r\x00`) or a field over 131,072 characters crashed the page (`_csv.Error`). | A user's file caused a 500 error. Python's `csv` module needs `newline=""`, and any malformed file must be reported, not crash. Valid old-Mac files were also rejected. |

**Fixes** (each with a regression test that failed before the fix):

| Bug | Fix | Regression test |
|---|---|---|
| 1 | `_valid_account` now validates the username with `_text(..., 80)` | `test_services.py::test_username_longer_than_its_column_is_rejected` |
| 2 | Upper-case first, then check the length: `_text((code or "").upper(), "Course code", 20)` | `test_services.py::test_course_code_length_is_checked_after_upper_casing` |
| 3 | `_text` rejects NUL ("contains an invalid character"); every text field uses `_text` | `test_services.py::test_text_with_nul_character_is_rejected` |
| 4 | `io.StringIO(text, newline="")` and `except csv.Error` → "This is not a valid CSV file" | `test_routes.py::test_coordinator_imports_csv_with_old_mac_line_endings`, `test_coordinator_import_reports_malformed_csv` |

The minimal failing inputs are also kept as `@example`s in `tests/test_fuzz.py`, so the fuzzer re-checks them on every run.

## Results

| Run | Inputs | Result |
|---|---|---|
| CI profile, before fixes | 100 per target | bugs 1, 2 and 3 found |
| Deep run 1, before fix 4 | 5,000 per target (≈ 60,000) | 11 of 12 targets passed; **bug 4 found** in the CSV upload target |
| Deep run 2, after all fixes | 5,000 per target (60,000 in total, 5 min 14 s) | **all 12 targets passed, no failures** |
| Deep run 3, after stories 12–14 (exams and notifications added to the PostgreSQL check; schedule generation now also places exams) | 5,000 per target (60,000 in total, 8 min 19 s) | **all 12 targets passed, no failures** |

**What held up.** Across all runs, the scheduler never broke a hard constraint and never lost or duplicated a session on any of the random problems; when a problem was impossible it always said why. No input could inject a line into the `.ics` file. Login never failed. Apart from the four bugs above, no form or upload produced a server error.

**Not bugs.** A hand-crafted form with an id that does not exist (e.g. `instructor_id=0`) gets a 404 page. That is deliberate: the real forms only offer existing ids, and 404 is the correct response to a missing resource.
