# Code Review Kit — Sprint 3

Preparation for the team code-review exercise (report section VI). **Everything below is evidence
gathered beforehand, not the review itself.** In the meeting, the team checks each item, agrees or
disagrees, adds its own findings and records the outcome in the report. The instructions require at
least one hour, one member leading and one taking notes, and a review of the AI prompts used.

## 1. Running the meeting (≥ 60 minutes)

| Role | Who | Job |
|---|---|---|
| Leader | XtahBX | Walks through the code and the checklist, keeps time. Chosen because he knows the code well but is not its main author; Maruthi Pabbathi (main author) answers questions about the code. |
| Note-taker | _name_ | Fills in the "Team finding" column and the bugs table as decisions are made |
| Reviewers | _names_ | Read the code on screen, confirm or challenge each item |

**Ground rules (from the instructions):** review the code, not the people who wrote it; be specific
(file and line); every finding gets an action, even if the action is "keep as is, because …".

| Time | Agenda |
|---|---|
| 0–5 min | Roles, rules, which code is reviewed (below) |
| 5–20 min | Checklist 1: coding standards |
| 20–35 min | Checklist 2: design principles |
| 35–50 min | Checklist 3: code smells and the bugs table |
| 50–60+ min | The AI prompts we used (section 4); agree on actions and owners |

**Code reviewed** (suggested, about 900 lines): `app/backend/services.py` (business logic),
`app/backend/scheduler.py` (`Timetable`, `generate`), and `app/frontend/coordinator.py` (`import_csv`).
Open the class diagrams in `docs/design.md` §2 to see how they fit together.

**Useful commands during the meeting**
```powershell
pytest -q                                      # 200 tests
pytest --cov=app --cov-report=term-missing     # which lines no test runs
HYPOTHESIS_PROFILE=fuzz pytest tests/test_fuzz.py -q   # extra-credit "useful testing" (fuzzing)
```

## 2. Checklist with evidence

Measured with a script over `app/` (8 Dec 2026). Fill in the last column in the meeting.

| Checklist | Item | Evidence found before the meeting | Team finding (fill in) |
|---|---|---|---|
| **Coding standards** | Naming conventions | No violations of PEP 8 naming: all functions `snake_case`, all classes `CapWords`, constants `UPPER_CASE`; private helpers start with `_`. Test files mirror production files (`test_services.py` ↔ `services.py`). Some short names hurt readability: `f = request.form`, `s`, `o`, `p` in `scheduler.py` and `coordinator.py`. | |
| | Ordering of method arguments | Consistent: the acting user first, then ids, then values — `save_preference(instructor, course_id, data)`, `create_change_request(instructor, session_id, message)`, `move_session(schedule_id, session_id, room_id, day, hour)`. | |
| | Meaningful and valid comments | Comments explain *why* (e.g. `# "ß".upper() is "SS"`, `# PostgreSQL cannot store NUL`). But **88 public functions have no docstring**, and **no function documents its pre- and post-conditions**. | |
| | Consistent style of code blocks | Python uses indentation, not braces. Style is uniform (4 spaces, no tabs found). | |
| | Consistent indentation | 0 tab characters in `app/`. 2 lines over 100 characters (`app/__init__.py:51`, `services.py:9`). No linter (e.g. `ruff`) runs in CI to keep it that way. | |
| **Design principles** | Good class abstraction and interface | `Timetable` is a good abstraction (add/remove, two queries, internal indexes hidden). The models are mostly data with a few properties. `services.py` is an **825-line module of functions** with no classes: easy to call, but it mixes accounts, catalog, scheduling, exams, requests, notifications and calendar export. | |
| | Appropriate visibility | Private helpers use `_`. Only the fuzz tests call private functions (`services._int`, `services._text`), which is acceptable for tests. `Timetable._by_slot` and `_by_course` are private. | |
| | Design by contract | Pre-conditions are **checked**, not stated: every public service function validates its inputs and raises `ValidationError`, `NotFoundError` or `PermissionDenied`. But no docstring states the contract, and there are no `assert`s for post-conditions. Example post-condition worth stating: `generate()` returns every session exactly once and breaks no hard constraint (this is now checked by the fuzz tests). | |
| | Design patterns followed | Application Factory (`create_app`), Service Layer (`services.py`), Strategy-ready solver (`generate(problem) → Result`), Data Transfer Objects (frozen dataclasses), Template Method via Jinja template inheritance (`base.html`), exception translation (`errors.py`). | |
| | Inheritance used properly | Only for frameworks: models extend `db.Model`, errors extend `Exception`. No inheritance just to reuse code. | |
| **Code smells** | Magic numbers | Some limits are named (`MAX_LOGIN_FAILURES = 5`, `LOGIN_LOCKOUT`, `PASSWORD_LENGTHS`), others are not: `2000` (capacity and enrollment, 4 times), `120`, `60` (both a room-name length *and* the hour limit), `1000`, `80`, username minimum `3`, assigned-password minimum `6`, midterms `0–5`. **Column lengths are written twice**: once in `models.py` (`String(80)`) and again in `services.py` (`_text(..., 80)`), so they can drift apart; that is how fuzz bug 1 happened. | |
| | Unnecessary global / class variables | Module-level names are constants, the Flask blueprints and the `db`/`csrf` extension objects. No mutable global state. | |
| | Duplicate code | The required CSV columns are listed twice: in `coordinator.import_csv` and in the CLI commands in `app/__init__.py`. Both also parse CSV separately (`read_csv` vs inline `DictReader`). | |
| | Long methods | `create_app` 98 lines (mostly CLI command definitions), `seed_demo` 63 (data), `generate` 56 (with two inner functions), `import_csv` 39. | |
| | Long parameter list | `create_course` 6 parameters; `move_session`, `hard_violations`, `soft_violations` 5. | |
| | Over-complex expression | `Timetable.hard_violations` loops over every session in the slot and checks 4 conditions per session; some templates contain long expressions (e.g. avatar initials in `base.html`). | |
| | If-then-else to replace with polymorphism | `hard_violations` and `soft_violations` are chains of `if`s, one per constraint. Each constraint could be an object with a `check()` method, so a new constraint would not touch existing code (see `design.md` §8). | |
| | Unclear names | `_run`, `_back` in `coordinator.py`; `f`, `s`, `o`, `p` (see above). | |
| | Similar methods in other places | `import_rooms`, `import_courses`, `import_instructors` all follow the same "validate every row, then write" structure and could share a helper. | |
| | Dead code | `CoursePreference.lecture_hours` and `lab_hours` are still stored but never read since coordinators took over course hours (Sprint 2). | |

## 3. Bugs table (candidates to verify)

| Buggy code snippet | What is the bug? | Why it is a bug | Status |
|---|---|---|---|
| `app/__init__.py`, `read_csv`:<br>`with open(path, newline="", encoding="utf-8-sig") as f:`<br>`reader = csv.DictReader(f)` … no `except` | `flask import-rooms file.csv` crashes with a Python traceback on a malformed CSV (`_csv.Error: field larger than field limit`) or a non-UTF-8 file (`UnicodeDecodeError`, e.g. an Excel export in Latin-1). **Reproduced on 8 Dec 2026.** | The web upload reports these files as an error since the fuzzing fixes; the command line should do the same with a `click.ClickException`. | **Fixed** — `read_csv` now turns both errors into a `click.ClickException`, and `load-accounts` uses `read_csv` too. Regression test: `test_services.py::test_import_command_reports_unreadable_csv` |
| `services._valid_account`: `len(password or "") < 6` vs `PASSWORD_LENGTHS = (10, 128)` for chosen passwords | Assigned passwords (accounts file, CSV import) need 6+ characters, passwords people choose need 10–128, and assigned passwords have no maximum. | Two password policies in one app; may confuse users and graders. Assigned passwords must be changed at first login, which may justify it — the team should decide and document. | Discuss |
| `models.CoursePreference.lecture_hours`, `lab_hours` | Columns written with defaults but never read. | Dead data: a reader may think instructors still set hours (they do not, since Sprint 2). | Discuss: remove or keep for history |
| `services._int`: `int(value)` | Accepts `"1_000"` and non-ASCII digits (`"٣"` = 3). | Harmless but surprising; most forms send ASCII digits. | Probably keep |

Bugs already found and fixed this sprint by **fuzzing** are listed in `docs/fuzzing.md` (4 bugs) and
need not be repeated here, but the team may mention them as evidence that testing found what review
missed.

## 4. Analysing the AI prompts we used

The instructions ask the review to look at the prompts used to produce the code. Collect your own
prompts and screenshots (Appendix A of the report). Questions to discuss for each one:

1. Was the prompt **specific** (what to change, where, how to check it), or vague?
2. Did we **verify** the output (tests, running the app) before accepting it?
3. What did the AI get **wrong**, and how did we notice?

Examples from this sprint's Claude Code sessions, to start the discussion (verify against your own records):

| Prompt (paraphrased) | What happened | Lesson |
|---|---|---|
| "Pull his branch and check if it is working fine" | The AI tested the teammate's branch in a separate folder and all tests passed. Reading the new code and adding one edge-case test (a blank hour limit) then found 3 bugs in the CSV import that the tests had missed. | "Tests pass" is not the same as "it works": read the code and add edge-case tests. |
| "Just do whatever makes it greater good" | Very open prompt; the AI chose to fix the import bugs, but stopped to ask before pushing. | Vague prompts hand the decisions to the AI; say what you want and what needs approval. |
| "Spreading classes across the week fixes it" | The AI wrote a failing test first, then changed one sort key, then measured the result (Mon–Fri evenly instead of Mon–Wed mornings). | Specific goal + test first + measurement = a change you can trust. |
| "Go ahead" (fuzz testing) | The AI fuzzed with properties that matched the **production** database, which found 4 bugs SQLite hid. Some of the AI's own test code was wrong at first (a non-unique room name, too-strict status codes) and was corrected. | AI-written tests also need review: check that a failure is a real bug, not a test mistake. |
| Code generation in general | Several AI-written statements were wrong until checked against the code (e.g. a description of `_back`, a mangled `\n` in a diagram). | Read the diff; never accept a description of code without looking at the code. |

## 5. Actions (fill in at the end of the meeting)

| # | Action | Owner | Done when |
|---|---|---|---|
| 1 | Fix the CLI CSV crash (`read_csv`) and add a test | done before the meeting | `test_import_command_reports_unreadable_csv` passes |
| 2 | Decide the password policy and document it | | README updated |
| 3 | | | |
