import sqlite3
import os
import re
import uuid
import json
import time
import threading
import urllib.error
import urllib.parse
import urllib.request
import text_ids
from flask import Flask, render_template, jsonify, request, g, send_from_directory
from datetime import datetime, timedelta, date as date_type

app = Flask(__name__)
app.config['DATABASE'] = os.environ.get('COCKPIT_DB') or os.path.join(app.instance_path, 'cockpit.db')
app.config['MAX_CONTENT_LENGTH'] = 10 * 1024 * 1024  # scrapbook image uploads

from werkzeug.routing import BaseConverter

class TextIdConverter(BaseConverter):
    """Text ids like proj_6 / sem_1 (see text_ids.py)."""
    regex = r'[a-z0-9]+_[a-z0-9_]+'

app.url_map.converters['tid'] = TextIdConverter

def inserted_id(db, table, cur):
    """The (possibly auto-numbered) id of the row a plain INSERT just created."""
    return db.execute(f'SELECT id FROM {table} WHERE rowid = ?', (cur.lastrowid,)).fetchone()['id']

def requested_id(db, table, data):
    """Optional user-chosen id from a create payload: (id or None, error response or None)."""
    new_id, err, status = text_ids.validate_user_id(db, table, (data or {}).get('id'))
    if err:
        return None, (jsonify({"status": "error", "message": err}), status)
    return new_id, None

def get_db():
    if 'db' not in g:
        g.db = sqlite3.connect(
            app.config['DATABASE'],
            detect_types=sqlite3.PARSE_DECLTYPES
        )
        g.db.row_factory = sqlite3.Row
    return g.db

@app.teardown_appcontext
def close_db(e=None):
    db = g.pop('db', None)
    if db is not None:
        db.close()

@app.route('/')
def index():
    now = datetime.now()
    day_name = now.strftime("%A")
    db = get_db()
    
    # --- 1. Today's Timetable ---
    # Use resolve_day_schedule so we get attendance status per slot for SSR color-coding
    date_str_today = now.strftime("%Y-%m-%d")
    week_key_today = get_iso_week_key(now, day_name)
    is_holiday_today = is_date_holiday(db, date_str_today)
    attendance_closed = is_attendance_closed(db)
    classes_today, _, _ = resolve_day_schedule(db, day_name, date_str_today, week_key_today)
    # Compact tile: filter None slots (no class held) — matches JS tile behaviour
    today_timetable = [
        {
            "time": c['time'],
            "subject": c['short_name'] or c['subject'],
            "status": c['status'],    # attended/missed/unmarked/none
            "is_none": c.get('is_none', False),
        }
        for c in classes_today
        if not c.get('is_none', False)
    ]
    
    # --- 2. Attendance Snapshot ---
    # Uses _get_attendance_counts() which re-resolves each date via
    # resolve_day_schedule() so holidays and overrides match the calendar.
    subjects_rows = db.execute('SELECT id, name FROM subjects').fetchall()
    attendance_snapshot = []
    for sub in subjects_rows:
        counts   = _get_attendance_counts(db, sub['id'])
        attended = counts['attended']
        missed   = counts['missed']
        total    = attended + missed
        percentage = round((attended / total) * 100, 1) if total > 0 else 0
        attendance_snapshot.append({"subject": sub['name'], "percentage": percentage})

    # --- 3. Grades Snapshot ---
    semesters_rows = db.execute('SELECT number, sgpa FROM semesters ORDER BY number DESC').fetchall()
    cgpa = _cgpa(semesters_rows)
    grades_data = {
        "cgpa": cgpa,
        "history": [{"number": r['number'], "sgpa": r['sgpa']} for r in semesters_rows]
    }

    # --- 4. Finance Summary ---
    # Net balance across all accounts
    # Balance = (Income transactions) - (Expense transactions)
    # Transactions table schema: account_id, date, type, amount, category, note
    # type: 'income', 'expense'
    income = db.execute("SELECT SUM(amount) FROM transactions WHERE type = 'income'").fetchone()[0] or 0
    expense = db.execute("SELECT SUM(amount) FROM transactions WHERE type = 'expense'").fetchone()[0] or 0
    finance_summary = {
        "balance": income - expense,
        "income": income,
        "expense": expense
    }

    # --- 5. Weekly Goals ---
    # PRD says "Max 4-5 goal items displayed as checkboxes."
    # Filter by current week if possible, otherwise just latest goals
    goals_rows = db.execute(
        'SELECT id, text, is_completed, is_backlog FROM weekly_goals ORDER BY is_backlog, rowid DESC LIMIT 12'
    ).fetchall()
    weekly_goals = [{"id": r['id'], "text": r['text'], "completed": bool(r['is_completed']),
                     "backlog": bool(r['is_backlog'])} for r in goals_rows]

    # --- 6. Projects ---
    # PRD says "Only projects with status in_progress."
    projects_rows = db.execute(
        "SELECT name, status FROM projects WHERE status = 'in_progress' LIMIT 4"
    ).fetchall()
    projects_in_progress = [{"name": r['name'], "status": r['status']} for r in projects_rows]
    
    # --- 7. Calendar ---
    # Simplified: Get days in current month and mark days with events
    import calendar as pycalendar
    today = now.day
    year = now.year
    month = now.month
    
    # Get range of month
    _, last_day = pycalendar.monthrange(year, month)
    
    # Calculate leading empty days (Mon=0)
    first_day_of_month = datetime(year, month, 1)
    leading_empty_days = first_day_of_month.weekday() 
    
    # Find event days this month with labels
    month_str = now.strftime("%Y-%m")
    event_rows = db.execute(
        "SELECT date, label FROM events WHERE date LIKE ?", (month_str + '%',)
    ).fetchall()
    
    # Map label to colors — must stay in sync with window.LABEL_COLORS in static/js/main.js
    label_colors = {
        'Personal': '#bb86fc',
        'Exam': '#cf6679',
        'Project': '#ffb74d',
        'Gym': '#03dac6',
        'Study': '#50fb07',
        'Clg': '#81d4fa',
        'Assignment': '#6366f1'
    }

    events_by_day = {}
    for r in event_rows:
        day = int(r['date'].split('-')[2])
        if day not in events_by_day:
            events_by_day[day] = []
        events_by_day[day].append(label_colors.get(r['label'], 'var(--accent-teal)'))
    for r in db.execute("SELECT due_date FROM assignments WHERE due_date LIKE ?", (month_str + '%',)):
        events_by_day.setdefault(int(r['due_date'].split('-')[2]), []).append(label_colors['Assignment'])
    
    calendar_data = {
        "today": today,
        "month": month,
        "year": year,
        "days": range(1, last_day + 1),
        "leading_empty_days": range(leading_empty_days),
        "events_by_day": events_by_day
    }
    
    return render_template('index.html',
                           active_view='overview',
                           date=now.strftime("%B %d, %Y"),
                           day=day_name,
                           is_holiday_today=is_holiday_today,
                           is_attendance_closed=attendance_closed,
                           timetable=today_timetable,
                           attendance=attendance_snapshot,
                           grades=grades_data,
                           finance=finance_summary,
                           goals=weekly_goals,
                           projects=projects_in_progress,
                           calendar=calendar_data)

@app.route('/assignments')
def assignments():
    return render_template('assignments.html', active_view='assignments')

@app.route('/academics')
def academics():
    return render_template('academics.html', active_view='academics')

@app.route('/gym')
def gym():
    return render_template('gym.html', active_view='gym')

@app.route('/scrapbook')
def scrapbook():
    return render_template('scrapbook.html', active_view='scrapbook')

@app.route('/focus')
def focus():
    return render_template('focus.html', active_view='focus')

@app.route('/torn')
def torn():
    return render_template('torn.html', active_view='torn')

@app.route('/resolutions')
def resolutions():
    return render_template('resolutions.html', active_view='resolutions')

# --- API Routes ---

@app.route('/api/next-id/<table>', methods=['GET'])
def get_next_id(table):
    """Suggested id for a create form (the user may overwrite it)."""
    if table not in text_ids.USER_ID_TABLES:
        return jsonify({"status": "error", "message": "unknown table"}), 404
    return jsonify({"status": "success", "id": text_ids.next_id(get_db(), table)})

@app.route('/api/subjects', methods=['GET'])
def get_subjects():
    db = get_db()
    rows = db.execute('SELECT id, name, short_name FROM subjects').fetchall()
    return jsonify({"status": "success", "data": [dict(r) for r in rows]})

@app.route('/api/subjects/update', methods=['POST'])
def update_subject():
    data = request.json
    db = get_db()
    # Only touch the fields the caller actually sent, so renaming from the
    # attendance modal (name only) doesn't wipe short_name (and vice versa).
    fields, params = [], []
    for col in ('name', 'short_name'):
        if col in data:
            fields.append(f'{col} = ?')
            params.append(data[col])
    if fields:
        db.execute(f'UPDATE subjects SET {", ".join(fields)} WHERE id = ?',
                   (*params, data.get('id')))
        db.commit()
    return jsonify({"status": "success"})

# ── ISO week key helpers ──────────────────────────────────────────
def get_iso_week_key(dt, day_name):
    """Return a stable key like '2026-W25-Monday' for a given date and day name."""
    iso_year, iso_week, _ = dt.isocalendar()
    return f"{iso_year}-W{iso_week:02d}-{day_name}"

# ── Unified attendance aggregation helper ─────────────────────────
def _get_attendance_counts(db, subject_id, start_date=None, end_date=None):
    """
    Aggregate attended/missed counts for a subject by re-resolving each
    candidate date through resolve_day_schedule() — the same live
    timetable/weekly_overrides/holidays resolution the Calendar View uses.

    This guarantees the count can never drift from what the calendar shows:
    holidays are excluded, an override week fully replaces the base schedule
    for that date (so stale/orphaned override_attendance rows left behind by
    an edited or reverted override are ignored, just as the calendar ignores
    them), and a slot always counts toward whichever subject currently owns
    it in the schedule.

    Args:
        subject_id  : integer subject pk
        start_date  : optional 'YYYY-MM-DD' lower bound (inclusive)
        end_date    : optional 'YYYY-MM-DD' upper bound (inclusive)

    Returns: dict {"attended": int, "missed": int}
    """
    date_filter_base     = ""
    date_filter_override = ""
    params_base          = [subject_id]
    params_override      = [subject_id]

    if start_date:
        date_filter_base     += " AND a.date >= ?"
        date_filter_override += " AND oa.date >= ?"
        params_base.append(start_date)
        params_override.append(start_date)
    if end_date:
        date_filter_base     += " AND a.date <= ?"
        date_filter_override += " AND oa.date <= ?"
        params_base.append(end_date)
        params_override.append(end_date)

    # Candidate dates: any date with a recorded mark for this subject in
    # either table. resolve_day_schedule() below decides what actually counts.
    base_dates = db.execute(
        'SELECT DISTINCT a.date FROM attendance a '
        'JOIN timetable t ON a.timetable_id = t.id '
        'WHERE t.subject_id = ? ' + date_filter_base,
        params_base
    ).fetchall()
    ov_dates = db.execute(
        'SELECT DISTINCT oa.date FROM override_attendance oa '
        'WHERE oa.subject_id = ? ' + date_filter_override,
        params_override
    ).fetchall()
    candidate_dates = sorted({r['date'] for r in base_dates} | {r['date'] for r in ov_dates})

    attended = 0
    missed   = 0
    for date_str in candidate_dates:
        if is_date_holiday(db, date_str):
            continue
        dt = datetime.strptime(date_str, '%Y-%m-%d')
        day_name = dt.strftime('%A')
        week_key = get_iso_week_key(dt, day_name)
        classes, _, _ = resolve_day_schedule(db, day_name, date_str, week_key)
        for c in classes:
            if c['subject_id'] == subject_id and c['counts_for_attendance']:
                if c['status'] == 'attended':
                    attended += 1
                elif c['status'] == 'missed':
                    missed += 1

    return {"attended": attended, "missed": missed}

def is_date_holiday(db, date_str):
    """Return True if date_str (YYYY-MM-DD) is recorded in the holidays table."""
    return db.execute('SELECT 1 FROM holidays WHERE date = ?', (date_str,)).fetchone() is not None

def is_attendance_closed(db):
    """Return True once the semester's attendance has been closed (app_settings flag)."""
    row = db.execute("SELECT value FROM app_settings WHERE key = 'attendance_closed'").fetchone()
    return row is not None and row['value'] == '1'

def cleanup_old_overrides(db):
    """Delete weekly_override rows whose week is more than 4 ISO weeks in the past."""
    cutoff = datetime.now() - timedelta(weeks=4)
    cutoff_year, cutoff_week, _ = cutoff.isocalendar()
    # Collect all distinct week_keys and delete outdated ones
    # Include keys that only survive in override_attendance (orphans left by an
    # earlier revert) so their marks are purged along with expired overrides.
    rows = db.execute(
        'SELECT week_key FROM weekly_overrides '
        'UNION SELECT week_key FROM override_attendance'
    ).fetchall()
    for row in rows:
        key = row['week_key']  # e.g. "2026-W25-Monday"
        parts = key.split('-W')
        if len(parts) != 2:
            continue
        try:
            key_year = int(parts[0])
            key_week = int(parts[1].split('-')[0])
        except ValueError:
            continue
        # Compare by year then week number
        if (key_year, key_week) < (cutoff_year, cutoff_week):
            db.execute('DELETE FROM weekly_overrides WHERE week_key = ?', (key,))
            db.execute('DELETE FROM override_attendance WHERE week_key = ?', (key,))
    db.commit()

def resolve_day_schedule(db, day_name, date_str, week_key):
    """
    Return a tuple (classes, is_override, is_weekend) for a given day.

    - Saturday/Sunday with no override → classes=[], is_weekend=True
    - Any day with an override → override rows, is_override=True
    - Any weekday with no override → base timetable rows, is_override=False

    Each class dict contains 'is_none': True when subject_id is NULL (no class held).
    None slots have counts_for_attendance=False and status='none'.
    """
    is_weekend = day_name in ('Saturday', 'Sunday')
    is_sunday = day_name == 'Sunday'

    # Sunday is always a holiday — no overrides allowed
    if is_sunday:
        return [], False, True

    # Check for a weekly override (LEFT JOIN so None slots are included)
    override_rows = db.execute(
        'SELECT wo.rowid as id, wo.start_time, wo.end_time, wo.subject_id, '
        's.name as subject, s.short_name '
        'FROM weekly_overrides wo '
        'LEFT JOIN subjects s ON wo.subject_id = s.id '
        'WHERE wo.week_key = ? '
        'ORDER BY wo.start_time', (week_key,)
    ).fetchall()

    if override_rows:
        classes = []
        for r in override_rows:
            is_none = r['subject_id'] is None
            classes.append({
                'id': r['id'],
                'time': r['start_time'],
                'end_time': r['end_time'],
                'subject_id': r['subject_id'],
                'subject': r['subject'] if not is_none else 'None',
                'short_name': r['short_name'] if not is_none else 'NONE',
                'is_none': is_none,
                'counts_for_attendance': not is_none,
                'status': 'none' if is_none else 'unmarked',
            })
        # Attach real attendance status for each eligible override slot
        for c in classes:
            if c['is_none']:
                continue  # Never look up / write attendance for None slots
            att = db.execute(
                'SELECT status FROM override_attendance '
                'WHERE week_key = ? AND subject_id = ? AND start_time = ? AND date = ?',
                (week_key, c['subject_id'], c['time'], date_str)
            ).fetchone()
            if att:
                c['status'] = att['status']
        return classes, True, is_weekend

    # Saturday with no override → holiday
    if is_weekend:
        return [], False, True

    # Regular weekday — return base timetable rows (LEFT JOIN so None slots survive)
    base_rows = db.execute(
        'SELECT t.id, t.start_time, t.end_time, t.subject_id, '
        's.name as subject, s.short_name, a.status '
        'FROM timetable t '
        'LEFT JOIN subjects s ON t.subject_id = s.id '
        'LEFT JOIN attendance a ON t.id = a.timetable_id AND a.date = ? '
        'WHERE t.day_of_week = ? '
        'ORDER BY t.start_time', (date_str, day_name)
    ).fetchall()
    classes = []
    for r in base_rows:
        is_none = r['subject_id'] is None
        classes.append({
            'id': r['id'],
            'time': r['start_time'],
            'end_time': r['end_time'],
            'subject_id': r['subject_id'],
            'subject': r['subject'] if not is_none else 'None',
            'short_name': r['short_name'] if not is_none else 'NONE',
            'is_none': is_none,
            'counts_for_attendance': not is_none,
            'status': 'none' if is_none else (r['status'] or 'unmarked'),
        })
    return classes, False, False

@app.route('/api/timetable/today', methods=['GET'])
def get_today_timetable():
    now = datetime.now()
    day_name = now.strftime("%A")
    date_str = now.strftime("%Y-%m-%d")
    week_key = get_iso_week_key(now, day_name)
    db = get_db()

    # Holiday check must come before resolve_day_schedule so a holiday day
    # always returns an empty class list regardless of overrides.
    if is_attendance_closed(db):
        return jsonify({"status": "success", "is_holiday": False, "is_closed": True, "date": date_str, "data": []})

    if is_date_holiday(db, date_str):
        return jsonify({"status": "success", "is_holiday": True, "date": date_str, "data": []})

    classes, is_override, is_weekend = resolve_day_schedule(db, day_name, date_str, week_key)

    # Return all slots including is_none; the compact dashboard tile filters None out client-side.
    # status field included so the tile can colour-code attendance state.
    data = [{
        "time": c['time'],
        "subject": c['short_name'] or c['subject'],
        "is_none": c.get('is_none', False),
        "status": c['status'],   # attended / missed / unmarked / none
    } for c in classes]
    return jsonify({"status": "success", "is_holiday": False, "date": date_str, "data": data})

@app.route('/api/timetable/week', methods=['GET'])
def get_timetable():
    db = get_db()
    days = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
    data = {}

    # Auto-clean overrides older than 4 weeks
    cleanup_old_overrides(db)
    closed = is_attendance_closed(db)

    # Calculate dates for the current week (Monday to Sunday)
    now = datetime.now()
    start_of_week = now - timedelta(days=now.weekday())

    # Also fetch base timetable for use in override pre-population
    base_by_day = {}
    base_rows_all = db.execute(
        'SELECT t.id, t.start_time, t.end_time, t.subject_id, t.day_of_week, '
        's.name as subject, s.short_name '
        'FROM timetable t LEFT JOIN subjects s ON t.subject_id = s.id '
        'ORDER BY t.day_of_week, t.start_time'
    ).fetchall()
    for r in base_rows_all:
        d = r['day_of_week']
        if d not in base_by_day:
            base_by_day[d] = []
        is_none_base = r['subject_id'] is None
        base_by_day[d].append({
            'id': r['id'],
            'time': r['start_time'],
            'end_time': r['end_time'],
            'subject_id': r['subject_id'],
            'subject': r['subject'] if not is_none_base else 'None',
            'short_name': r['short_name'] if not is_none_base else 'NONE',
            'is_none': is_none_base,
        })

    for i, day in enumerate(days):
        current_date = start_of_week + timedelta(days=i)
        date_str = current_date.strftime("%Y-%m-%d")
        week_key = get_iso_week_key(current_date, day)

        # Check if this date is a manual holiday
        is_holiday = is_date_holiday(db, date_str)

        classes, is_override, is_weekend = resolve_day_schedule(db, day, date_str, week_key)
        if closed:
            classes = []

        data[day] = {
            "date": date_str,
            "is_closed": closed,
            "is_holiday": is_holiday,
            "is_override": is_override,
            "is_weekend": is_weekend,
            "override_key": week_key,
            "base_classes": base_by_day.get(day, []),  # always available for pre-population
            "classes": classes
        }

    return jsonify({"status": "success", "data": data})

@app.route('/api/timetable/update', methods=['POST'])
def update_timetable_entry():
    data = request.json
    db = get_db()
    db.execute(
        'UPDATE timetable SET subject_id = ?, start_time = ?, end_time = ? WHERE id = ?',
        (data.get('subject_id'), data.get('start_time'), data.get('end_time'), data.get('id'))
    )
    db.commit()
    return jsonify({"status": "success"})

@app.route('/api/timetable/base/save', methods=['POST'])
def save_timetable_base():
    """Apply edits to existing slots and append new permanent slots to a weekday's base timetable (repeats every week)."""
    payload = request.json or {}
    day = payload.get('day_of_week', '')
    classes = payload.get('classes', [])
    updates = payload.get('updates', [])

    if day not in ('Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday'):
        return jsonify({"status": "error", "message": "Base schedule is only for Monday to Friday"}), 400

    db = get_db()
    for u in updates:
        slot_id    = str(u.get('id') or '').strip()
        subject_id = str(u.get('subject_id') or '').strip()
        start_time = (u.get('start_time') or '').strip()
        end_time   = (u.get('end_time') or '').strip()
        if not slot_id or not subject_id or not start_time:
            continue
        db.execute(
            'UPDATE timetable SET subject_id = ?, start_time = ?, end_time = ? WHERE id = ? AND day_of_week = ?',
            (subject_id, start_time, end_time or start_time, slot_id, day)
        )
    for c in classes:
        subject_id = str(c.get('subject_id') or '').strip()
        start_time = (c.get('start_time') or '').strip()
        end_time   = (c.get('end_time') or '').strip()
        if not subject_id or not start_time:  # a base slot needs a subject and a start time
            continue
        # id left NULL so the tt_<n> trigger auto-numbers it
        db.execute(
            'INSERT INTO timetable (id, day_of_week, subject_id, start_time, end_time) VALUES (NULL, ?, ?, ?, ?)',
            (day, subject_id, start_time, end_time or start_time)
        )
    db.commit()
    return jsonify({"status": "success"})

# ── Weekly Override Routes ────────────────────────────────────────

@app.route('/api/timetable/override/save', methods=['POST'])
def save_timetable_override():
    """Save (replace) all class slots for a given week_key override."""
    payload = request.json
    week_key = payload.get('week_key', '')
    classes = payload.get('classes', [])

    if not week_key:
        return jsonify({"status": "error", "message": "week_key is required"}), 400

    # Sunday overrides are forbidden
    if week_key.endswith('-Sunday'):
        return jsonify({"status": "error", "message": "Sunday cannot be overridden"}), 400

    db = get_db()
    # Replace all existing rows for this key
    db.execute('DELETE FROM weekly_overrides WHERE week_key = ?', (week_key,))
    for c in classes:
        # subject_id may be None (meaning "no class this slot") — that is valid.
        raw_subject_id = c.get('subject_id')
        subject_id = str(raw_subject_id) if raw_subject_id not in (None, '', 'null') else None
        start_time = c.get('start_time', '').strip()
        end_time   = c.get('end_time', '').strip() or None
        if not start_time:  # only skip rows with no time
            continue
        db.execute(
            'INSERT INTO weekly_overrides (week_key, subject_id, start_time, end_time) VALUES (?, ?, ?, ?)',
            (week_key, subject_id, start_time, end_time)
        )
    db.commit()
    return jsonify({"status": "success"})

@app.route('/api/timetable/override/<path:week_key>', methods=['GET'])
def get_timetable_override(week_key):
    """Fetch override slots for a given week_key."""
    db = get_db()
    rows = db.execute(
        'SELECT wo.start_time, wo.end_time, wo.subject_id, '
        "CASE WHEN wo.subject_id IS NULL THEN 'None' ELSE s.name END as subject, "
        "CASE WHEN wo.subject_id IS NULL THEN 'NONE' ELSE s.short_name END as short_name "
        'FROM weekly_overrides wo '
        'LEFT JOIN subjects s ON wo.subject_id = s.id '
        'WHERE wo.week_key = ? ORDER BY wo.start_time', (week_key,)
    ).fetchall()
    return jsonify({"status": "success", "data": [
        dict(r) | {'is_none': r['subject_id'] is None}
        for r in rows
    ]})

@app.route('/api/timetable/override/<path:week_key>', methods=['DELETE'])
def delete_timetable_override(week_key):
    """Remove all override rows for a given week_key (revert to base)."""
    db = get_db()
    db.execute('DELETE FROM weekly_overrides WHERE week_key = ?', (week_key,))
    # Marks for a reverted override are already ignored by the counts; drop them
    # so they can't resurface if the same slot is overridden again later.
    db.execute('DELETE FROM override_attendance WHERE week_key = ?', (week_key,))
    db.commit()
    return jsonify({"status": "success"})

# ── Override Attendance Mark Route ────────────────────────────────

@app.route('/api/attendance/override/mark', methods=['POST'])
def mark_override_attendance():
    """Mark attendance for an override class slot (identified by week_key + subject_id + start_time)."""
    data = request.json
    week_key   = data.get('week_key')
    subject_id = data.get('subject_id')
    start_time = data.get('start_time')
    status     = data.get('status')
    # Accept explicit date from frontend; fall back to today
    date_str   = data.get('date') or datetime.now().strftime("%Y-%m-%d")

    if not all([week_key, start_time, status]):
        return jsonify({"status": "error", "message": "Missing fields"}), 400

    # Reject attendance writes for None slots (no subject_id = no class held)
    if subject_id is None:
        return jsonify({"status": "error", "message": "Cannot mark attendance for a None slot"}), 400

    db = get_db()
    if is_attendance_closed(db):
        return jsonify({"status": "error", "message": "Attendance is closed"}), 400
    try:
        db.execute(
            'INSERT INTO override_attendance (week_key, subject_id, start_time, date, status) '
            'VALUES (?, ?, ?, ?, ?) '
            'ON CONFLICT(week_key, subject_id, start_time, date) DO UPDATE SET status=excluded.status',
            (week_key, subject_id, start_time, date_str, status)
        )
        db.commit()
        return jsonify({"status": "success"})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route('/api/attendance/snapshot', methods=['GET'])
def get_attendance_snapshot():
    """Return per-subject attendance %. Unions base + override_attendance tables."""
    db = get_db()
    subjects_rows = db.execute('SELECT id, name FROM subjects').fetchall()
    data = []
    for sub in subjects_rows:
        counts   = _get_attendance_counts(db, sub['id'])
        attended = counts['attended']
        missed   = counts['missed']
        total    = attended + missed
        percentage = round((attended / total) * 100, 1) if total > 0 else 0
        data.append({"subject": sub['name'], "percentage": percentage})
    return jsonify({"status": "success", "data": data})

@app.route('/api/attendance/mark', methods=['POST'])
def mark_attendance():
    data = request.json
    timetable_id = data.get('timetable_id')
    status = data.get('status') # 'attended' or 'missed'
    # Accept an explicit date from the frontend (for marking past/future days in the week);
    # fall back to today only if none is provided.
    date = data.get('date') or datetime.now().strftime("%Y-%m-%d")

    if not timetable_id or not status:
        return jsonify({"status": "error", "message": "Missing fields"}), 400

    db = get_db()
    if is_attendance_closed(db):
        return jsonify({"status": "error", "message": "Attendance is closed"}), 400

    # Reject attendance writes for None slots (timetable rows with no subject)
    slot = db.execute('SELECT subject_id FROM timetable WHERE id = ?', (timetable_id,)).fetchone()
    if slot is None:
        return jsonify({"status": "error", "message": "Timetable slot not found"}), 404
    if slot['subject_id'] is None:
        return jsonify({"status": "error", "message": "Cannot mark attendance for a None slot"}), 400

    try:
        db.execute(
            'INSERT INTO attendance (date, timetable_id, status) VALUES (?, ?, ?) '
            'ON CONFLICT(date, timetable_id) DO UPDATE SET status=excluded.status',
            (date, timetable_id, status)
        )
        db.commit()
        return jsonify({"status": "success"})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route('/api/attendance/holiday', methods=['POST'])
def mark_holiday():
    data = request.json
    date = data.get('date') # YYYY-MM-DD
    db = get_db()
    try:
        db.execute('INSERT INTO holidays (date) VALUES (?)', (date,))
        db.commit()
        return jsonify({"status": "success"})
    except sqlite3.IntegrityError:
        return jsonify({"status": "success"}) # Ignore if already exists

@app.route('/api/attendance/holiday', methods=['DELETE'])
def remove_holiday():
    data = request.json
    date = data.get('date')
    db = get_db()
    db.execute('DELETE FROM holidays WHERE date = ?', (date,))
    db.commit()
    return jsonify({"status": "success"})

# ── Semester close / migrate ──────────────────────────────────────

def _set_attendance_closed(db, closed):
    db.execute(
        "INSERT INTO app_settings (key, value) VALUES ('attendance_closed', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        ('1' if closed else '0',)
    )

@app.route('/api/attendance/status', methods=['GET'])
def attendance_status():
    return jsonify({"status": "success", "closed": is_attendance_closed(get_db())})

@app.route('/api/attendance/close', methods=['POST'])
def close_attendance():
    db = get_db()
    _set_attendance_closed(db, True)
    db.commit()
    return jsonify({"status": "success"})

@app.route('/api/attendance/reopen', methods=['POST'])
def reopen_attendance():
    db = get_db()
    _set_attendance_closed(db, False)
    db.commit()
    return jsonify({"status": "success"})

def _migrate_subjects(data):
    """Validate the next-sem subject list. Returns (subjects, error)."""
    rows = (data or {}).get('subjects')
    if not isinstance(rows, list) or not rows:
        return None, "Add at least one subject"
    clean, seen, seen_ids = [], set(), set()
    for r in rows:
        name = str((r or {}).get('name') or '').strip()
        short = str((r or {}).get('short_name') or '').strip()
        if not name:
            return None, "Every subject needs a name"
        if name.lower() in seen:
            return None, f"Duplicate subject: {name}"
        seen.add(name.lower())
        subject_id = str((r or {}).get('id') or '').strip().lower() or None
        if subject_id:
            if not text_ids.check_id('subjects', subject_id) or len(subject_id) <= len('subj_'):
                return None, f"Subject id '{subject_id}' must look like subj_<name> (lowercase letters, digits, _)"
            if subject_id in seen_ids:
                return None, f"Duplicate subject id: {subject_id}"
            seen_ids.add(subject_id)
        clean.append((subject_id, name, short or None))
    return clean, None

@app.route('/api/semester/migrate', methods=['POST'])
def migrate_semester():
    """Wipe the finished semester's attendance/timetable/subjects and seed the next sem's subjects."""
    subjects, error = _migrate_subjects(request.json)
    if error:
        return jsonify({"status": "error", "message": error}), 400
    db = get_db()
    try:
        for table in ('attendance', 'override_attendance', 'weekly_overrides', 'holidays', 'timetable'):
            db.execute(f'DELETE FROM {table}')
        db.execute('UPDATE assignments SET subject_id = NULL')
        db.execute('DELETE FROM subjects')
        db.executemany('INSERT INTO subjects (id, name, short_name) VALUES (?, ?, ?)', subjects)
        _set_attendance_closed(db, False)
        db.commit()
        return jsonify({"status": "success"})
    except Exception as e:
        db.rollback()
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route('/api/attendance/window', methods=['GET'])
def get_attendance_window():
    """Return per-subject attendance % for a date range. Unions base + override tables."""
    start_str = request.args.get('start')
    end_str   = request.args.get('end')
    if not start_str or not end_str:
        return jsonify({"error": "Start and end dates required"}), 400

    db = get_db()
    subjects = db.execute('SELECT id, name FROM subjects').fetchall()
    data = []
    for sub in subjects:
        counts = _get_attendance_counts(db, sub['id'],
                                        start_date=start_str, end_date=end_str)
        attended = counts['attended']
        missed   = counts['missed']
        total    = attended + missed
        percentage = round((attended / total) * 100, 1) if total > 0 else 0

        if total > 0:
            data.append({
                "id": sub['id'],
                "subject": sub['name'],
                "percentage": percentage,
                "attended": attended,
                "missed": missed,
                "total": total
            })
    return jsonify({"status": "success", "data": data})

@app.route('/api/attendance/heatmap', methods=['GET'])
def get_attendance_heatmap():
    """
    GET /api/attendance/heatmap?from=YYYY-MM-DD&to=YYYY-MM-DD
    Returns per-day attendance health for the given date range.
    Uses resolve_day_schedule so weekly overrides and weekend rules are respected.
    """
    from_str = request.args.get('from')
    to_str   = request.args.get('to')

    today = date_type.today()

    # Parse dates, fallback to last 18 weeks → today
    try:
        from_date = date_type.fromisoformat(from_str) if from_str else today - timedelta(weeks=18)
        to_date   = date_type.fromisoformat(to_str)   if to_str   else today
    except (ValueError, TypeError):
        return jsonify({"status": "error", "message": "Invalid date format"}), 400

    # Cap to_date at today — no future heatmap data
    if to_date > today:
        to_date = today

    db = get_db()

    # Build a set of manual holidays for fast lookup
    holiday_rows = db.execute('SELECT date FROM holidays').fetchall()
    manual_holidays = {r['date'] for r in holiday_rows}

    day_names = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']
    result = []

    current = from_date
    while current <= to_date:
        date_str = current.isoformat()
        day_name = day_names[current.weekday()]  # 0=Monday … 6=Sunday
        week_key = get_iso_week_key(
            datetime.combine(current, datetime.min.time()), day_name
        )

        # Check manual holiday first
        if date_str in manual_holidays:
            result.append({
                "date": date_str,
                "status": "holiday",
                "attended": 0,
                "total": 0,
                "percentage": None,
                "subjects": [],
                "note": "Holiday"
            })
            current += timedelta(days=1)
            continue

        # Use resolve_day_schedule to get classes (handles overrides + weekend)
        classes, is_override, is_weekend = resolve_day_schedule(db, day_name, date_str, week_key)

        # Exclude None slots — they never count for attendance
        eligible = [c for c in classes if not c.get('is_none', False)]

        total    = len(eligible)
        attended = sum(1 for c in eligible if c['status'] == 'attended')
        missed   = sum(1 for c in eligible if c['status'] == 'missed')
        marked   = attended + missed  # only count explicitly-marked classes

        # Build subject detail list (eligible only — no None slots in heatmap)
        subjects = [
            {"name": c.get('short_name') or c['subject'], "status": c['status']}
            for c in eligible
        ]

        is_future = current > date_type.today()

        # Deterministic status resolution
        if is_weekend or total == 0:
            # Weekend, all-None day, or truly no classes → holiday
            # Future with no eligible classes → no_data (can't know yet if it's truly holiday)
            if is_future and total == 0 and not is_weekend:
                day_status = "no_data"
            else:
                day_status = "holiday"
            percentage = None
        elif marked == 0:
            # Eligible classes exist but none marked yet
            # Future date: no_data. Past date with nothing marked: no_data (could be unmotivated)
            day_status = "no_data"
            percentage = None
        elif attended == 0:
            day_status = "absent"
            percentage = 0.0
        else:
            pct = (attended / marked) * 100
            percentage = round(pct, 1)
            if pct == 100:
                day_status = "full"
            elif pct >= 75:
                day_status = "good"
            elif pct >= 50:
                day_status = "partial"
            else:
                day_status = "low"

        result.append({
            "date": date_str,
            "status": day_status,
            "attended": attended,
            "total": marked,
            "percentage": percentage,
            "subjects": subjects
        })

        current += timedelta(days=1)

    return jsonify({"status": "success", "data": result})


@app.route('/api/attendance/details', methods=['GET'])
def get_attendance():
    """Return per-subject attendance details. Unions base + override_attendance tables."""
    db = get_db()
    subjects_rows = db.execute('SELECT id, name FROM subjects').fetchall()
    data = []
    for sub in subjects_rows:
        counts   = _get_attendance_counts(db, sub['id'])
        attended = counts['attended']
        missed   = counts['missed']
        total    = attended + missed
        percentage = round((attended / total) * 100, 1) if total > 0 else 0
        data.append({
            "id": sub['id'],
            "subject": sub['name'],
            "percentage": percentage,
            "missed": missed,
            "total": total,
            "remaining": 0  # Not calculated in current schema
        })
    return jsonify({"status": "success", "data": data})

@app.route('/api/finance/transactions', methods=['GET'])
def get_transactions():
    db = get_db()
    rows = db.execute(
        'SELECT t.id, t.date, t.type, t.amount, t.category, t.note, a.name as account_name '
        'FROM transactions t JOIN accounts a ON t.account_id = a.id '
        'ORDER BY t.date DESC, t.rowid DESC'
    ).fetchall()
    data = [dict(r) for r in rows]
    return jsonify({"status": "success", "data": data})

@app.route('/api/finance/transaction', methods=['POST'])
def add_transaction():
    data = request.json
    db = get_db()
    # Find or create account
    acc_name = data.get('account', 'Cash')
    acc = db.execute('SELECT id FROM accounts WHERE name = ?', (acc_name,)).fetchone()
    if acc:
        account_id = acc['id']
    else:
        cur = db.execute('INSERT INTO accounts (name, type) VALUES (?, ?)', (acc_name, 'other'))
        account_id = inserted_id(db, 'accounts', cur)
    
    db.execute(
        'INSERT INTO transactions (account_id, date, type, amount, category, note) VALUES (?, ?, ?, ?, ?, ?)',
        (account_id, data.get('date'), data.get('type'), data.get('amount'), data.get('category'), data.get('note'))
    )
    db.commit()
    return jsonify({"status": "success"})

@app.route('/api/finance/transaction/<tid:id>', methods=['DELETE'])
def delete_transaction(id):
    db = get_db()
    db.execute('DELETE FROM transactions WHERE id = ?', (id,))
    db.commit()
    return jsonify({"status": "success"})

@app.route('/api/finance/summary', methods=['GET'])
def get_finance_summary():
    db = get_db()
    income = db.execute("SELECT SUM(amount) FROM transactions WHERE type = 'income'").fetchone()[0] or 0
    expense = db.execute("SELECT SUM(amount) FROM transactions WHERE type = 'expense'").fetchone()[0] or 0
    
    accounts_rows = db.execute('SELECT name FROM accounts').fetchall()
    accounts_data = {}
    for acc in accounts_rows:
        # Simplified: balance per account
        acc_income = db.execute(
            "SELECT SUM(amount) FROM transactions JOIN accounts ON transactions.account_id = accounts.id "
            "WHERE accounts.name = ? AND transactions.type = 'income'", (acc['name'],)
        ).fetchone()[0] or 0
        acc_expense = db.execute(
            "SELECT SUM(amount) FROM transactions JOIN accounts ON transactions.account_id = accounts.id "
            "WHERE accounts.name = ? AND transactions.type = 'expense'", (acc['name'],)
        ).fetchone()[0] or 0
        accounts_data[acc['name']] = acc_income - acc_expense
        
    return jsonify({
        "status": "success",
        "data": {
            "balance": income - expense,
            "income": income,
            "expense": expense,
            "accounts": accounts_data
        }
    })

@app.route('/api/goals', methods=['POST'])
def add_goal():
    data = request.json
    db = get_db()
    
    # Calculate current week start date (Monday)
    now = datetime.now()
    week_start = now - timedelta(days=now.weekday())
    week_start_str = week_start.strftime("%Y-%m-%d")
    
    goal_id, err = requested_id(db, 'weekly_goals', data)
    if err:
        return err
    cur = db.execute(
        'INSERT INTO weekly_goals (id, text, is_completed, week_start_date) VALUES (?, ?, ?, ?)',
        (goal_id, data.get('text'), 0, week_start_str)
    )
    new_id = inserted_id(db, 'weekly_goals', cur)
    db.commit()
    return jsonify({"status": "success", "id": new_id})

@app.route('/api/goals/<tid:id>', methods=['PATCH'])
def toggle_goal(id):
    data = request.json
    db = get_db()
    db.execute('UPDATE weekly_goals SET is_completed = ? WHERE id = ?', (data.get('completed'), id))
    db.commit()
    return jsonify({"status": "success"})

@app.route('/api/goals/<tid:id>', methods=['DELETE'])
def delete_goal(id):
    db = get_db()
    db.execute('DELETE FROM weekly_goals WHERE id = ?', (id,))
    db.commit()
    return jsonify({"status": "success"})

@app.route('/api/goals/all', methods=['GET'])
def get_goals():
    db = get_db()
    rows = db.execute('SELECT id, text, is_completed, is_backlog FROM weekly_goals ORDER BY is_backlog, rowid DESC').fetchall()
    data = [{"id": r['id'], "text": r['text'], "completed": bool(r['is_completed']),
             "backlog": bool(r['is_backlog'])} for r in rows]
    return jsonify({"status": "success", "data": data})

@app.route('/api/goals/clear-finished', methods=['POST'])
def clear_finished_goals():
    """Delete completed goals; whatever is still unfinished moves to the backlog."""
    db = get_db()
    db.execute('DELETE FROM weekly_goals WHERE is_completed = 1')
    db.execute('UPDATE weekly_goals SET is_backlog = 1')
    db.commit()
    return jsonify({"status": "success"})

@app.route('/api/projects/add', methods=['POST'])
def add_project():
    data = request.json
    db = get_db()
    now_str = datetime.now().isoformat()
    project_id, err = requested_id(db, 'projects', data)
    if err:
        return err
    cur = db.execute('INSERT INTO projects (id, name, status, last_updated) VALUES (?, ?, ?, ?)',
                     (project_id, data.get('name'), data.get('status', 'planned'), now_str))
    new_id = inserted_id(db, 'projects', cur)
    db.commit()
    return jsonify({"status": "success", "id": new_id})

@app.route('/api/projects/<tid:id>/status', methods=['PATCH'])
def update_project_status(id):
    data = request.json
    db = get_db()
    now_str = datetime.now().isoformat()
    db.execute('UPDATE projects SET status = ?, last_updated = ? WHERE id = ?', 
               (data.get('status'), now_str, id))
    db.commit()
    return jsonify({"status": "success"})

@app.route('/api/projects/<tid:id>', methods=['DELETE'])
def delete_project(id):
    db = get_db()
    db.execute('DELETE FROM project_logs WHERE project_id = ?', (id,))
    db.execute('DELETE FROM projects WHERE id = ?', (id,))
    db.execute('UPDATE board_nodes SET project_id = NULL WHERE project_id = ?', (id,))
    db.commit()
    return jsonify({"status": "success"})

@app.route('/api/projects/<tid:id>/logs', methods=['GET'])
def get_project_logs(id):
    db = get_db()
    logs = db.execute('SELECT * FROM project_logs WHERE project_id = ? ORDER BY date DESC', (id,)).fetchall()
    return jsonify({"status": "success", "data": [dict(l) for l in logs]})

@app.route('/api/projects/<tid:id>/logs', methods=['POST'])
def add_project_log(id):
    data = request.json
    db = get_db()
    now_str = datetime.now().isoformat()
    db.execute('INSERT INTO project_logs (project_id, date, note, state) VALUES (?, ?, ?, ?)',
               (id, now_str, data.get('note'), data.get('state', '')))
    
    # Update project last_updated
    db.execute('UPDATE projects SET last_updated = ? WHERE id = ?', (now_str, id))
    db.commit()
    return jsonify({"status": "success"})

@app.route('/api/projects-data', methods=['GET'])
def get_projects_data():
    try:
        status_filter = request.args.get('status')
        db = get_db()
        query = 'SELECT * FROM projects'
        params = []
        if status_filter:
            query += ' WHERE status = ?'
            params.append(status_filter)
        
        query += ' ORDER BY last_updated DESC'
        
        rows = db.execute(query, params).fetchall()
        data = [dict(r) for r in rows]
        return jsonify({"status": "success", "data": data})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route('/api/projects/tile-data', methods=['GET'])
def get_projects_tile_data():
    """
    Returns all projects with their latest log pre-joined for the dashboard tile.
    Uses a single correlated sub-query (no N+1).  The client receives:
      id, name, status, last_updated,
      latest_log_preview  – server-truncated to 100 chars (or null),
      latest_log_at       – ISO timestamp of the latest log (or null)
    """
    try:
        db = get_db()
        rows = db.execute('''
            SELECT
                p.id,
                p.name,
                p.status,
                p.last_updated,
                pl.note       AS latest_log_note,
                pl.date       AS latest_log_at
            FROM projects p
            LEFT JOIN project_logs pl
              ON pl.id = (
                  SELECT id FROM project_logs
                  WHERE project_id = p.id
                  ORDER BY date DESC
                  LIMIT 1
              )
            ORDER BY p.last_updated DESC
        ''').fetchall()

        data = []
        for r in rows:
            row = dict(r)
            note = row.pop('latest_log_note', None)
            # Shape a clean preview string server-side (max 100 chars)
            if note:
                preview = ' '.join(note.split())  # collapse whitespace
                row['latest_log_preview'] = preview[:100] + ('…' if len(preview) > 100 else '')
            else:
                row['latest_log_preview'] = None
            data.append(row)

        return jsonify({"status": "success", "data": data})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500

# --- Assignments ---
ASSIGNMENT_STATUSES = ('not_started', 'in_progress', 'submitted')

def _assignment_fields(data, partial):
    """Validates an assignment payload; returns (fields, error). With partial=True
    only the keys present in data are checked and returned."""
    fields = {}
    if not partial or 'title' in data:
        title = ' '.join(str(data.get('title') or '').split())[:200]
        if not title:
            return None, "title is required"
        fields['title'] = title
    if not partial or 'due_date' in data:
        try:
            fields['due_date'] = datetime.strptime(str(data.get('due_date') or ''), '%Y-%m-%d').strftime('%Y-%m-%d')
        except ValueError:
            return None, "due date must be YYYY-MM-DD"
    if not partial or 'status' in data:
        status = data.get('status') or 'not_started'
        if status not in ASSIGNMENT_STATUSES:
            return None, "status must be not_started, in_progress or submitted"
        fields['status'] = status
    if not partial or 'subject_id' in data:
        sid = data.get('subject_id')
        if sid in (None, ''):
            fields['subject_id'] = None
        else:
            fields['subject_id'] = str(sid)
            if not get_db().execute('SELECT 1 FROM subjects WHERE id = ?', (fields['subject_id'],)).fetchone():
                return None, "subject not found"
    if not partial or 'notes' in data:
        fields['notes'] = str(data.get('notes') or '').strip()[:2000]
    return fields, None

@app.route('/api/assignments', methods=['GET'])
def list_assignments():
    db = get_db()
    rows = db.execute('''
        SELECT a.id, a.title, a.subject_id, s.name AS subject_name, s.short_name AS subject_short,
               a.due_date, a.status, a.notes
        FROM assignments a LEFT JOIN subjects s ON a.subject_id = s.id
        ORDER BY a.due_date ASC, a.rowid ASC
    ''').fetchall()
    return jsonify({"status": "success", "data": [dict(r) for r in rows]})

@app.route('/api/assignments', methods=['POST'])
def create_assignment():
    fields, err = _assignment_fields(request.json or {}, partial=False)
    if err:
        return jsonify({"status": "error", "message": err}), 400
    db = get_db()
    assignment_id, err = requested_id(db, 'assignments', request.json)
    if err:
        return err
    cur = db.execute('''
        INSERT INTO assignments (id, title, subject_id, due_date, status, notes, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    ''', (assignment_id, fields['title'], fields['subject_id'], fields['due_date'], fields['status'], fields['notes'],
          datetime.now().isoformat(timespec='seconds')))
    new_id = inserted_id(db, 'assignments', cur)
    db.commit()
    return jsonify({"status": "success", "id": new_id})

@app.route('/api/assignments/<tid:assignment_id>', methods=['PATCH'])
def update_assignment(assignment_id):
    db = get_db()
    if not db.execute('SELECT 1 FROM assignments WHERE id = ?', (assignment_id,)).fetchone():
        return jsonify({"status": "error", "message": "assignment not found"}), 404
    fields, err = _assignment_fields(request.json or {}, partial=True)
    if err:
        return jsonify({"status": "error", "message": err}), 400
    if fields:
        db.execute(f'UPDATE assignments SET {", ".join(k + " = ?" for k in fields)} WHERE id = ?',
                   (*fields.values(), assignment_id))
        db.commit()
    return jsonify({"status": "success"})

@app.route('/api/assignments/<tid:assignment_id>', methods=['DELETE'])
def delete_assignment(assignment_id):
    db = get_db()
    db.execute('DELETE FROM assignments WHERE id = ?', (assignment_id,))
    db.commit()
    return jsonify({"status": "success"})

@app.route('/api/calendar/event/<tid:id>/update', methods=['POST'])
def update_calendar_event(id):
    data = request.json
    db = get_db()
    
    # Dynamically build update query based on provided fields
    fields = []
    values = []
    for k, v in data.items():
        if k in ['title', 'description', 'date', 'start_time', 'end_time', 'label', 'status']:
            fields.append(f"{k} = ?")
            values.append(v)
    
    if not fields:
        return jsonify({"status": "error", "message": "No valid fields provided"}), 400
        
    values.append(id)
    query = f"UPDATE events SET {', '.join(fields)} WHERE id = ?"
    db.execute(query, values)
    db.commit()
    return jsonify({"status": "success"})

@app.route('/api/calendar/event', methods=['POST'])
def add_calendar_event():
    data = request.json
    db = get_db()
    event_id, err = requested_id(db, 'events', data)
    if err:
        return err
    cur = db.execute(
        'INSERT INTO events (id, date, title, label, status) VALUES (?, ?, ?, ?, ?)',
        (event_id, data.get('date'), data.get('title'), data.get('label', 'Personal'), data.get('status', 'planned'))
    )
    new_id = inserted_id(db, 'events', cur)
    db.commit()
    return jsonify({"status": "success", "id": new_id})

@app.route('/api/calendar/event/<tid:id>', methods=['DELETE'])
def delete_calendar_event(id):
    db = get_db()
    db.execute('DELETE FROM events WHERE id = ?', (id,))
    db.commit()
    return jsonify({"status": "success"})

@app.route('/api/calendar/events', methods=['GET'])
def get_calendar_events():
    db = get_db()
    query = 'SELECT id, date, title, label, status FROM events'
    conditions = []
    params = []
    for arg, op in (('from', '>='), ('to', '<=')):
        value = request.args.get(arg)
        if value:
            try:
                datetime.strptime(value, '%Y-%m-%d')
            except ValueError:
                return jsonify({"status": "error", "message": f"'{arg}' must be YYYY-MM-DD"}), 400
            conditions.append(f'date {op} ?')
            params.append(value)
    if conditions:
        query += ' WHERE ' + ' AND '.join(conditions)
    rows = db.execute(query + ' ORDER BY date ASC', params).fetchall()
    data = [dict(r) for r in rows]
    return jsonify({"status": "success", "data": data})

# --- Clear Data Routes ---

@app.route('/api/attendance/clear', methods=['DELETE'])
def clear_attendance():
    db = get_db()
    db.execute('DELETE FROM attendance')
    db.execute('DELETE FROM override_attendance')
    db.execute('DELETE FROM holidays')
    db.commit()
    return jsonify({"status": "success"})

@app.route('/api/finance/clear', methods=['DELETE'])
def clear_finance():
    db = get_db()
    db.execute('DELETE FROM transactions')
    db.commit()
    return jsonify({"status": "success"})

@app.route('/api/goals/clear', methods=['DELETE'])
def clear_goals():
    db = get_db()
    db.execute('DELETE FROM weekly_goals')
    db.commit()
    return jsonify({"status": "success"})

@app.route('/api/grades/history', methods=['GET'])
def get_grades_history():
    db = get_db()
    semesters_rows = db.execute('SELECT number, sgpa FROM semesters ORDER BY number DESC').fetchall()
    cgpa = _cgpa(semesters_rows)
    return jsonify({
        "status": "success",
        "data": {
            "cgpa": cgpa,
            "history": [{"number": r['number'], "sgpa": r['sgpa']} for r in semesters_rows]
        }
    })

# --- Academics Routes ---

MARK_COMPONENTS = ('internal', 'sessional', 'end_sem')
DEFAULT_MAX_MARK = {'internal': 50, 'sessional': 50, 'end_sem': 100}

def _cgpa(rows):
    scored = [r['sgpa'] for r in rows if r['sgpa'] is not None]
    return round(sum(scored) / len(scored), 2) if scored else 0

@app.route('/api/academics/semesters', methods=['GET'])
def academics_get_semesters():
    db = get_db()
    rows = db.execute('SELECT id, number, sgpa FROM semesters ORDER BY number ASC').fetchall()
    return jsonify({"status": "success", "data": {
        "cgpa": _cgpa(rows),
        "semesters": [dict(r) for r in rows]
    }})

@app.route('/api/academics/semesters', methods=['POST'])
def academics_upsert_semester():
    data = request.json or {}
    try:
        number = int(data.get('number'))
        sgpa = None if data.get('sgpa') in (None, '') else float(data['sgpa'])
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "number must be an integer and sgpa a number"}), 400
    if number < 1 or (sgpa is not None and not (0 <= sgpa <= 10)):
        return jsonify({"status": "error", "message": "number must be >= 1 and sgpa between 0 and 10"}), 400
    db = get_db()
    semester_id, err = requested_id(db, 'semesters', data)
    if err:
        return err
    # A missing sgpa creates the semester without one and never wipes an existing value.
    db.execute('''
        INSERT INTO semesters (id, number, sgpa) VALUES (?, ?, ?)
        ON CONFLICT(number) DO UPDATE SET sgpa = COALESCE(excluded.sgpa, semesters.sgpa)
    ''', (semester_id, number, sgpa))
    db.commit()
    row = db.execute('SELECT id FROM semesters WHERE number = ?', (number,)).fetchone()
    return jsonify({"status": "success", "id": row['id']})

@app.route('/api/academics/semesters/<tid:semester_id>', methods=['DELETE'])
def academics_delete_semester(semester_id):
    db = get_db()
    db.execute('DELETE FROM semester_marks WHERE semester_id = ?', (semester_id,))
    db.execute('DELETE FROM semesters WHERE id = ?', (semester_id,))
    db.commit()
    return jsonify({"status": "success"})

@app.route('/api/academics/marks', methods=['GET'])
def academics_get_marks():
    semester_id = request.args.get('semester_id')
    if semester_id is None:
        return jsonify({"status": "error", "message": "semester_id is required"}), 400
    db = get_db()
    rows = db.execute('''
        SELECT subject_name, component, mark, max_mark, grade FROM semester_marks
        WHERE semester_id = ? ORDER BY rowid ASC
    ''', (semester_id,)).fetchall()
    subjects = {}
    for r in rows:
        entry = subjects.setdefault(r['subject_name'], {"name": r['subject_name']})
        entry[r['component']] = {"mark": r['mark'], "max": r['max_mark'], "grade": r['grade']}
    return jsonify({"status": "success", "data": list(subjects.values())})

@app.route('/api/academics/marks', methods=['PUT'])
def academics_put_mark():
    data = request.json or {}
    component = data.get('component')
    name = (data.get('subject_name') or '').strip()
    if component not in MARK_COMPONENTS or not name or data.get('semester_id') is None:
        return jsonify({"status": "error", "message": "semester_id, subject_name and a valid component are required"}), 400
    if component == 'end_sem':
        grade = (data.get('grade') or '').strip().upper()[:3] or None
        db = get_db()
        db.execute('''
            INSERT INTO semester_marks (semester_id, subject_name, component, mark, max_mark, grade)
            VALUES (?, ?, ?, NULL, ?, ?)
            ON CONFLICT(semester_id, subject_name, component)
            DO UPDATE SET grade = excluded.grade
        ''', (data['semester_id'], name, component, DEFAULT_MAX_MARK[component], grade))
        db.commit()
        return jsonify({"status": "success"})
    try:
        mark = None if data.get('mark') in (None, '') else float(data['mark'])
        max_mark = float(data['max_mark']) if data.get('max_mark') not in (None, '') else DEFAULT_MAX_MARK[component]
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "mark and max_mark must be numbers"}), 400
    if max_mark <= 0 or (mark is not None and (mark < 0 or mark > max_mark)):
        return jsonify({"status": "error", "message": "mark must be between 0 and max_mark"}), 400
    db = get_db()
    db.execute('''
        INSERT INTO semester_marks (semester_id, subject_name, component, mark, max_mark)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(semester_id, subject_name, component)
        DO UPDATE SET mark = excluded.mark, max_mark = excluded.max_mark
    ''', (data['semester_id'], name, component, mark, max_mark))
    db.commit()
    return jsonify({"status": "success"})

@app.route('/api/academics/marks', methods=['DELETE'])
def academics_delete_subject():
    data = request.json or {}
    db = get_db()
    db.execute('DELETE FROM semester_marks WHERE semester_id = ? AND subject_name = ?',
               (data.get('semester_id'), data.get('subject_name')))
    db.commit()
    return jsonify({"status": "success"})

@app.route('/api/academics/subjects', methods=['POST'])
def academics_add_subject():
    data = request.json or {}
    name = (data.get('name') or '').strip()
    if not name or data.get('semester_id') is None:
        return jsonify({"status": "error", "message": "semester_id and name are required"}), 400
    db = get_db()
    for component in MARK_COMPONENTS:
        db.execute('''
            INSERT OR IGNORE INTO semester_marks (semester_id, subject_name, component, mark, max_mark)
            VALUES (?, ?, ?, NULL, ?)
        ''', (data['semester_id'], name, component, DEFAULT_MAX_MARK[component]))
    db.commit()
    return jsonify({"status": "success"})

@app.route('/api/academics/subjects', methods=['PATCH'])
def academics_rename_subject():
    data = request.json or {}
    new_name = (data.get('new_name') or '').strip()
    if not new_name or data.get('semester_id') is None or not data.get('old_name'):
        return jsonify({"status": "error", "message": "semester_id, old_name and new_name are required"}), 400
    db = get_db()
    clash = db.execute('SELECT 1 FROM semester_marks WHERE semester_id = ? AND subject_name = ?',
                       (data['semester_id'], new_name)).fetchone()
    if clash and new_name != data['old_name']:
        return jsonify({"status": "error", "message": "A subject with that name already exists"}), 409
    db.execute('UPDATE semester_marks SET subject_name = ? WHERE semester_id = ? AND subject_name = ?',
               (new_name, data['semester_id'], data['old_name']))
    db.commit()
    return jsonify({"status": "success"})

# --- Gym Routes ---

def _gym_date(value):
    try:
        return datetime.strptime(value, '%Y-%m-%d').date()
    except (TypeError, ValueError):
        return None

def _gym_name(value, limit=60):
    return ' '.join(str(value or '').split())[:limit]

def _gym_number(value, cast, lo, hi):
    """Optional number: returns (ok, value). Blank means None."""
    if value in (None, ''):
        return True, None
    try:
        n = cast(value)
    except (TypeError, ValueError):
        return False, None
    return (True, n) if lo <= n <= hi else (False, None)

GYM_SET_SLOTS = 3

def _gym_set_reps(value, sets, reps):
    """Per-set reps as a fixed-length list (None = blank); older rows only stored sets x reps."""
    if value:
        parts = [int(p) if p else None for p in value.split(',')]
    else:
        parts = [reps] * min(sets or 1, GYM_SET_SLOTS) if reps else []
    return (parts + [None] * GYM_SET_SLOTS)[:GYM_SET_SLOTS]

def _gym_set_weights(value, weight_kg, set_reps):
    """Per-set weights as a fixed-length list; older rows had one weight for every set."""
    if value:
        parts = [float(p) if p else None for p in value.split(',')]
    else:
        parts = [weight_kg if n else None for n in set_reps]
    return (parts + [None] * GYM_SET_SLOTS)[:GYM_SET_SLOTS]

def _gym_parse_exercises(raw):
    if not isinstance(raw, list) or len(raw) > 60:
        return None, "exercises must be a list of at most 60 rows"
    parsed = []
    for row in raw:
        if not isinstance(row, dict):
            return None, "each exercise must be an object"
        name = _gym_name(row.get('exercise'))
        if not name:
            return None, "every exercise needs a name"
        raw_sets = row.get('set_reps') or []
        if not isinstance(raw_sets, list) or len(raw_sets) > GYM_SET_SLOTS:
            return None, f"set_reps must be a list of at most {GYM_SET_SLOTS} values"
        set_reps = []
        for v in raw_sets:
            ok, n = _gym_number(v, int, 1, 999)
            if not ok:
                return None, "reps must be valid numbers"
            set_reps.append(n)
        raw_weights = row.get('set_weights') or []
        if not isinstance(raw_weights, list) or len(raw_weights) > GYM_SET_SLOTS:
            return None, f"set_weights must be a list of at most {GYM_SET_SLOTS} values"
        set_weights = []
        for v in raw_weights:
            ok, w = _gym_number(v, float, 0, 1000)
            if not ok:
                return None, "weight must be a valid number"
            set_weights.append(w)
        # weight_kg stays the heaviest set so PRs and the "best" hint keep working
        weights = [w for w in set_weights if w is not None]
        weight = max(weights) if weights else None
        done = [n for n in set_reps if n]
        parsed.append({"exercise": name, "set_reps": set_reps, "set_weights": set_weights,
                       "sets": len(done) or None, "reps": max(done) if done else None,
                       "weight_kg": weight})
    return parsed, None

def _gym_pr_indexes(db, date_str, rows):
    """Indexes of rows that beat the best weight for that exercise on earlier dates.

    The first-ever weighted entry is a baseline, not a PR. Within one day only the
    heaviest row per exercise can be a PR.
    """
    day_best = {}
    for i, r in enumerate(rows):
        if r['weight_kg'] is None:
            continue
        key = r['exercise'].lower()
        if key not in day_best or r['weight_kg'] > day_best[key][0]:
            day_best[key] = (r['weight_kg'], i)
    flags = set()
    for key, (weight, idx) in day_best.items():
        prior = db.execute('''
            SELECT MAX(e.weight_kg) AS best, COUNT(*) AS n
            FROM gym_exercise_log e JOIN gym_log l ON l.id = e.log_id
            WHERE LOWER(e.exercise) = ? AND l.date < ? AND e.weight_kg IS NOT NULL
        ''', (key, date_str)).fetchone()
        if prior['n'] and weight > prior['best']:
            flags.add(idx)
    return flags

def _gym_day(db, date_str):
    log = db.execute('SELECT * FROM gym_log WHERE date = ?', (date_str,)).fetchone()
    if not log:
        return {"date": date_str, "exists": False, "preset_name": None, "notes": "",
                "cardio": False, "steps_10k": False, "exercises": []}
    rows = [dict(r) for r in db.execute('''
        SELECT exercise, sets, reps, set_reps, set_weights, weight_kg FROM gym_exercise_log
        WHERE log_id = ? ORDER BY position ASC, rowid ASC
    ''', (log['id'],)).fetchall()]
    prs = _gym_pr_indexes(db, date_str, rows)
    for i, r in enumerate(rows):
        r['is_pr'] = i in prs
        r['set_reps'] = _gym_set_reps(r['set_reps'], r['sets'], r['reps'])
        r['set_weights'] = _gym_set_weights(r['set_weights'], r['weight_kg'], r['set_reps'])
    return {"date": date_str, "exists": True, "preset_name": log['preset_name'], "notes": log['notes'],
            "cardio": bool(log['cardio']), "steps_10k": bool(log['steps_10k']), "exercises": rows}

@app.route('/api/gym/heatmap', methods=['GET'])
def gym_heatmap():
    start, end = _gym_date(request.args.get('from')), _gym_date(request.args.get('to'))
    if not start or not end or end < start or (end - start).days > 800:
        return jsonify({"status": "error", "message": "from and to must be valid dates (YYYY-MM-DD), at most ~2 years apart"}), 400
    db = get_db()
    rows = db.execute('''
        SELECT l.date, l.preset_name, l.cardio, l.steps_10k,
               (SELECT COUNT(*) FROM gym_exercise_log e WHERE e.log_id = l.id) AS exercise_count
        FROM gym_log l WHERE l.date BETWEEN ? AND ? ORDER BY l.date ASC
    ''', (start.isoformat(), end.isoformat())).fetchall()
    data = [{"date": r['date'], "level": 1 + (1 if r['cardio'] else 0) + (1 if r['steps_10k'] else 0),
             "preset_name": r['preset_name'], "cardio": bool(r['cardio']),
             "steps_10k": bool(r['steps_10k']), "exercise_count": r['exercise_count']} for r in rows]
    return jsonify({"status": "success", "data": data})

@app.route('/api/gym/log/<date_str>', methods=['GET'])
def gym_get_log(date_str):
    if not _gym_date(date_str):
        return jsonify({"status": "error", "message": "invalid date"}), 400
    return jsonify({"status": "success", "data": _gym_day(get_db(), date_str)})

@app.route('/api/gym/log/<date_str>', methods=['PUT'])
def gym_put_log(date_str):
    day = _gym_date(date_str)
    if not day:
        return jsonify({"status": "error", "message": "invalid date"}), 400
    if day > date_type.today():
        return jsonify({"status": "error", "message": "cannot log a future date"}), 400
    data = request.json or {}
    exercises, err = _gym_parse_exercises(data.get('exercises', []))
    if err:
        return jsonify({"status": "error", "message": err}), 400
    notes = str(data.get('notes') or '')[:2000]
    preset_name = _gym_name(data.get('preset_name')) or None
    db = get_db()
    db.execute('''
        INSERT INTO gym_log (date, preset_name, notes, cardio, steps_10k) VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(date) DO UPDATE SET preset_name = excluded.preset_name, notes = excluded.notes,
            cardio = excluded.cardio, steps_10k = excluded.steps_10k
    ''', (date_str, preset_name, notes, 1 if data.get('cardio') else 0, 1 if data.get('steps_10k') else 0))
    log_id = db.execute('SELECT id FROM gym_log WHERE date = ?', (date_str,)).fetchone()['id']
    db.execute('DELETE FROM gym_exercise_log WHERE log_id = ?', (log_id,))
    for pos, ex in enumerate(exercises):
        db.execute('''
            INSERT INTO gym_exercise_log (log_id, exercise, position, sets, reps, set_reps, set_weights, weight_kg)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ''', (log_id, ex['exercise'], pos, ex['sets'], ex['reps'],
              ','.join('' if n is None else str(n) for n in ex['set_reps']),
              ','.join('' if w is None else str(w) for w in ex['set_weights']), ex['weight_kg']))
    db.commit()
    prs = _gym_pr_indexes(db, date_str, exercises)
    return jsonify({"status": "success", "new_prs": [
        {"exercise": exercises[i]['exercise'], "weight_kg": exercises[i]['weight_kg']} for i in sorted(prs)
    ]})

@app.route('/api/gym/log/<date_str>', methods=['DELETE'])
def gym_delete_log(date_str):
    if not _gym_date(date_str):
        return jsonify({"status": "error", "message": "invalid date"}), 400
    db = get_db()
    row = db.execute('SELECT id FROM gym_log WHERE date = ?', (date_str,)).fetchone()
    if row:
        db.execute('DELETE FROM gym_exercise_log WHERE log_id = ?', (row['id'],))
        db.execute('DELETE FROM gym_log WHERE id = ?', (row['id'],))
        db.commit()
    return jsonify({"status": "success"})

def _gym_read_preset_body(db, preset_id=None):
    data = request.json or {}
    name = _gym_name(data.get('name'), 40)
    if not name:
        return None, "preset name is required"
    ok, weekday = _gym_number(data.get('weekday'), int, 0, 6)
    if not ok:
        return None, "weekday must be 0 (Mon) to 6 (Sun) or empty"
    raw = data.get('exercises', [])
    if not isinstance(raw, list) or len(raw) > 40:
        return None, "exercises must be a list of at most 40 names"
    names = [_gym_name(x) for x in raw]
    if not all(names):
        return None, "exercise names cannot be empty"
    clash = db.execute('SELECT id FROM gym_preset WHERE LOWER(name) = ? AND id != ?',
                       (name.lower(), preset_id or '')).fetchone()
    if clash:
        return None, "a preset with that name already exists"
    return {"name": name, "weekday": weekday, "exercises": names}, None

def _gym_write_exercises(db, preset_id, names):
    db.execute('DELETE FROM gym_preset_exercise WHERE preset_id = ?', (preset_id,))
    for pos, n in enumerate(names):
        db.execute('INSERT INTO gym_preset_exercise (preset_id, name, position) VALUES (?, ?, ?)', (preset_id, n, pos))

@app.route('/api/gym/presets', methods=['GET'])
def gym_get_presets():
    db = get_db()
    presets = [dict(r) for r in db.execute('SELECT id, name, weekday FROM gym_preset ORDER BY position ASC, rowid ASC').fetchall()]
    for p in presets:
        p['exercises'] = [r['name'] for r in db.execute(
            'SELECT name FROM gym_preset_exercise WHERE preset_id = ? ORDER BY position ASC, rowid ASC', (p['id'],)).fetchall()]
    return jsonify({"status": "success", "data": presets})

@app.route('/api/gym/presets', methods=['POST'])
def gym_create_preset():
    db = get_db()
    body, err = _gym_read_preset_body(db)
    if err:
        return jsonify({"status": "error", "message": err}), 409 if 'exists' in err else 400
    preset_id, id_err = requested_id(db, 'gym_preset', request.json)
    if id_err:
        return id_err
    pos = db.execute('SELECT COALESCE(MAX(position), -1) + 1 AS p FROM gym_preset').fetchone()['p']
    cur = db.execute('INSERT INTO gym_preset (id, name, weekday, position) VALUES (?, ?, ?, ?)',
                     (preset_id, body['name'], body['weekday'], pos))
    new_id = inserted_id(db, 'gym_preset', cur)
    _gym_write_exercises(db, new_id, body['exercises'])
    db.commit()
    return jsonify({"status": "success", "id": new_id})

@app.route('/api/gym/presets/<tid:preset_id>', methods=['PUT'])
def gym_update_preset(preset_id):
    db = get_db()
    if not db.execute('SELECT 1 FROM gym_preset WHERE id = ?', (preset_id,)).fetchone():
        return jsonify({"status": "error", "message": "preset not found"}), 404
    body, err = _gym_read_preset_body(db, preset_id)
    if err:
        return jsonify({"status": "error", "message": err}), 409 if 'exists' in err else 400
    db.execute('UPDATE gym_preset SET name = ?, weekday = ? WHERE id = ?', (body['name'], body['weekday'], preset_id))
    _gym_write_exercises(db, preset_id, body['exercises'])
    db.commit()
    return jsonify({"status": "success"})

@app.route('/api/gym/presets/<tid:preset_id>', methods=['DELETE'])
def gym_delete_preset(preset_id):
    db = get_db()
    db.execute('DELETE FROM gym_preset_exercise WHERE preset_id = ?', (preset_id,))
    db.execute('DELETE FROM gym_preset WHERE id = ?', (preset_id,))
    db.commit()
    return jsonify({"status": "success"})

@app.route('/api/gym/prs', methods=['GET'])
def gym_get_prs():
    db = get_db()
    rows = db.execute('''
        SELECT e.exercise, e.weight_kg, e.reps, l.date
        FROM gym_exercise_log e JOIN gym_log l ON l.id = e.log_id
        WHERE e.weight_kg IS NOT NULL ORDER BY l.date ASC, e.rowid ASC
    ''').fetchall()
    best = {}
    for r in rows:  # ascending dates, strict '>' keeps the earliest date that hit the best weight
        key = r['exercise'].lower()
        if key not in best or r['weight_kg'] > best[key]['weight_kg']:
            best[key] = {"exercise": r['exercise'], "weight_kg": r['weight_kg'], "reps": r['reps'], "date": r['date']}
    data = sorted(best.values(), key=lambda x: x['date'], reverse=True)
    return jsonify({"status": "success", "data": data})

@app.route('/api/gym/exercises', methods=['GET'])
def gym_get_exercises():
    db = get_db()
    names = {}
    for table in ('gym_preset_exercise', 'gym_exercise_log'):
        col = 'name' if table == 'gym_preset_exercise' else 'exercise'
        for r in db.execute(f'SELECT DISTINCT {col} AS n FROM {table}').fetchall():
            names.setdefault(r['n'].lower(), r['n'])
    return jsonify({"status": "success", "data": sorted(names.values(), key=str.lower)})

# --- ESE Calculator Routes ---

@app.route('/api/grades/ese-subjects', methods=['GET'])
def get_ese_subjects():
    db = get_db()
    rows = db.execute('SELECT * FROM ese_calculator_subjects ORDER BY rowid ASC').fetchall()
    return jsonify({"status": "success", "data": [dict(r) for r in rows]})

@app.route('/api/grades/ese-subjects', methods=['POST'])
def add_ese_subject():
    data = request.json
    db = get_db()
    now_str = datetime.now().isoformat()
    db.execute('''
        INSERT INTO ese_calculator_subjects (subject_name, current_marks, max_sessional, max_ese, created_at)
        VALUES (?, ?, ?, ?, ?)
    ''', (data.get('name'), data.get('current'), data.get('maxSess'), data.get('maxESE'), now_str))
    db.commit()
    return jsonify({"status": "success"})

@app.route('/api/grades/ese-subjects/<tid:id>', methods=['DELETE'])
def delete_ese_subject(id):
    db = get_db()
    db.execute('DELETE FROM ese_calculator_subjects WHERE id = ?', (id,))
    db.commit()
    return jsonify({"status": "success"})

@app.route('/api/grades/ese-subjects/<tid:id>', methods=['PATCH'])
def update_ese_subject(id):
    data = request.json
    db = get_db()
    db.execute('''
        UPDATE ese_calculator_subjects 
        SET subject_name = ?, current_marks = ?, max_sessional = ?, max_ese = ?
        WHERE id = ?
    ''', (data.get('name'), data.get('current'), data.get('maxSess'), data.get('maxESE'), id))
    db.commit()
    return jsonify({"status": "success"})

# --- Scrapbook Routes ---

SCRAP_IMAGE_TYPES = {'png', 'jpg', 'jpeg', 'gif', 'webp'}
SCRAP_ITEM_TYPES = ('note', 'image', 'pin')
SCRAP_NOTE_COLOURS = ('yellow', 'pink', 'blue', 'green', 'orange', 'red', 'purple',
                      'teal', 'lavender', 'peach', 'mint', 'grey')
SCRAP_PRESET_CATEGORIES = [
    ('Ideas', '#f59e0b'), ('Research', '#60a5fa'), ('Design', '#14b8a6'),
    ('Tasks', '#06d6a0'), ('Resources', '#f472b6'), ('Inspiration', '#fb923c'),
]
SCRAP_CATEGORY_PALETTE = ['#22d3ee', '#84cc16', '#e879f9', '#f87171', '#facc15', '#2dd4bf']
SCRAP_MAX_COORD = 100000

def _scrap_upload_dir():
    path = os.path.join(app.instance_path, 'uploads')
    os.makedirs(path, exist_ok=True)
    return path

def _scrap_err(message, code=400):
    return jsonify({"status": "error", "message": message}), code

def _scrap_float(value, default=0.0, lo=-SCRAP_MAX_COORD, hi=SCRAP_MAX_COORD):
    try:
        n = float(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n)) if n == n else default

def _scrap_image_ref(value):
    """Only accept a bare filename that exists in the uploads folder."""
    name = os.path.basename(str(value or ''))
    if name and name == value and os.path.isfile(os.path.join(_scrap_upload_dir(), name)):
        return name
    return None

def _scrap_remove_images(db, names):
    """Delete uploaded files that no item references any more."""
    for name in {n for n in names if n}:
        if not db.execute('SELECT 1 FROM board_items WHERE image_path = ? LIMIT 1', (name,)).fetchone():
            try:
                os.remove(os.path.join(_scrap_upload_dir(), name))
            except OSError:
                pass

def _scrap_node_ids(db, node_id):
    """node_id plus all of its descendants."""
    ids, frontier = [node_id], [node_id]
    while frontier:
        marks = ','.join('?' * len(frontier))
        frontier = [r['id'] for r in db.execute(
            f'SELECT id FROM board_nodes WHERE parent_id IN ({marks})', frontier)]
        ids.extend(frontier)
    return ids

def _scrap_delete_nodes(db, node_ids):
    marks = ','.join('?' * len(node_ids))
    images = [r['image_path'] for r in db.execute(
        f'SELECT image_path FROM board_items WHERE node_id IN ({marks})', node_ids)]
    db.execute(f'DELETE FROM board_links WHERE node_id IN ({marks})', node_ids)
    db.execute(f'DELETE FROM board_items WHERE node_id IN ({marks})', node_ids)
    db.execute(f'DELETE FROM board_nodes WHERE id IN ({marks})', node_ids)
    _scrap_remove_images(db, images)

def _scrap_project(db, project_id, node_id=None):
    """Validate a node's project link; a project can be linked to one node across all boards.
    Returns (project_id or None, error response or None)."""
    if project_id in (None, ''):
        return None, None
    row = db.execute('SELECT id FROM projects WHERE id = ?', (project_id,)).fetchone()
    if not row:
        return None, _scrap_err('project not found')
    clash = db.execute('''SELECT n.title, b.name AS board FROM board_nodes n JOIN boards b ON b.id = n.board_id
                         WHERE n.project_id = ? AND n.id IS NOT ?''', (row['id'], node_id)).fetchone()
    if clash:
        return None, _scrap_err(f'that project is already linked to "{clash["title"]}" on the board "{clash["board"]}"', 409)
    return row['id'], None

@app.route('/scrapbook-files/<path:filename>')
def scrapbook_file(filename):
    return send_from_directory(_scrap_upload_dir(), filename)

@app.route('/api/scrapbook/upload', methods=['POST'])
def scrapbook_upload():
    f = request.files.get('file')
    if not f or not f.filename:
        return _scrap_err('no file')
    ext = f.filename.rsplit('.', 1)[-1].lower() if '.' in f.filename else ''
    if ext not in SCRAP_IMAGE_TYPES:
        return _scrap_err('unsupported image type (png, jpg, gif or webp)')
    name = f'{uuid.uuid4().hex}.{ext}'
    f.save(os.path.join(_scrap_upload_dir(), name))
    return jsonify({"status": "success", "image_path": name})

@app.errorhandler(413)
def scrapbook_too_large(e):
    return _scrap_err('file too large (10 MB max)', 413)

@app.route('/api/scrapbook/boards', methods=['GET'])
def scrapbook_boards():
    rows = get_db().execute('''
        SELECT b.id, b.name, r.id AS root_id, p.name AS project_name
        FROM boards b
        LEFT JOIN board_nodes r ON r.board_id = b.id AND r.parent_id IS NULL
        LEFT JOIN projects p ON p.id = r.project_id
        ORDER BY b.rowid ASC
    ''').fetchall()
    return jsonify({"status": "success", "data": [dict(r) for r in rows]})

@app.route('/api/scrapbook/boards', methods=['POST'])
def scrapbook_add_board():
    db = get_db()
    data = request.json or {}
    name = _gym_name(data.get('name'), 60)
    if not name:
        return _scrap_err('board name required')
    board_id, err = requested_id(db, 'boards', data)
    if err:
        return err
    cur = db.execute('INSERT INTO boards (id, name) VALUES (?, ?)', (board_id, name))
    new_id = inserted_id(db, 'boards', cur)
    db.execute('''INSERT INTO board_nodes (board_id, parent_id, category, title, x, y)
                  VALUES (?, NULL, 'root', ?, 0, 0)''', (new_id, name))
    db.commit()
    return jsonify({"status": "success", "id": new_id})

@app.route('/api/scrapbook/boards/<tid:board_id>', methods=['PATCH'])
def scrapbook_edit_board(board_id):
    db = get_db()
    board = db.execute('SELECT * FROM boards WHERE id = ?', (board_id,)).fetchone()
    if not board:
        return _scrap_err('board not found', 404)
    name = _gym_name((request.json or {}).get('name'), 60)
    if not name:
        return _scrap_err('board name required')
    db.execute('UPDATE boards SET name = ? WHERE id = ?', (name, board_id))
    db.execute('UPDATE board_nodes SET title = ? WHERE board_id = ? AND parent_id IS NULL', (name[:40], board_id))
    db.commit()
    return jsonify({"status": "success"})

@app.route('/api/scrapbook/boards/<tid:board_id>', methods=['DELETE'])
def scrapbook_delete_board(board_id):
    db = get_db()
    ids = [r['id'] for r in db.execute('SELECT id FROM board_nodes WHERE board_id = ?', (board_id,))]
    if ids:
        _scrap_delete_nodes(db, ids)
    db.execute('DELETE FROM boards WHERE id = ?', (board_id,))
    db.commit()
    return jsonify({"status": "success"})

def _scrap_category_name(value):
    """Sanitised category name, or None if empty or reserved."""
    name = _gym_name(value, 24)
    return name if name and name.lower() != 'root' else None

def _scrap_custom_category(db, cat_id):
    """A custom category row. Returns (row or None, error response or None)."""
    row = db.execute('SELECT * FROM board_categories WHERE id = ?', (cat_id,)).fetchone()
    if not row:
        return None, _scrap_err('category not found', 404)
    if row['is_preset']:
        return None, _scrap_err('built-in categories cannot be changed', 403)
    return row, None

@app.route('/api/scrapbook/project-links', methods=['GET'])
def scrapbook_project_links():
    rows = get_db().execute('''
        SELECT n.project_id, n.id AS node_id, n.title, b.name AS board
        FROM board_nodes n JOIN boards b ON b.id = n.board_id
        WHERE n.project_id IS NOT NULL
    ''').fetchall()
    return jsonify({"status": "success", "data": [dict(r) for r in rows]})

@app.route('/api/scrapbook/categories', methods=['GET'])
def scrapbook_categories():
    rows = get_db().execute('''
        SELECT c.id, c.name, c.colour, c.is_preset,
               (SELECT COUNT(*) FROM board_nodes n WHERE n.category = c.name) AS node_count
        FROM board_categories c ORDER BY c.rowid
    ''').fetchall()
    return jsonify({"status": "success", "data": [dict(r) for r in rows]})

@app.route('/api/scrapbook/categories', methods=['POST'])
def scrapbook_add_category():
    db = get_db()
    name = _scrap_category_name((request.json or {}).get('name'))
    if not name:
        return _scrap_err('category name required')
    existing = db.execute('SELECT name, colour FROM board_categories WHERE name = ?', (name,)).fetchone()
    if existing:
        return jsonify({"status": "success", "name": existing['name'], "colour": existing['colour']})
    count = db.execute('SELECT COUNT(*) AS c FROM board_categories WHERE is_preset = 0').fetchone()['c']
    colour = SCRAP_CATEGORY_PALETTE[count % len(SCRAP_CATEGORY_PALETTE)]
    db.execute('INSERT INTO board_categories (name, colour, is_preset) VALUES (?, ?, 0)', (name, colour))
    db.commit()
    return jsonify({"status": "success", "name": name, "colour": colour})

@app.route('/api/scrapbook/categories/<tid:cat_id>', methods=['PATCH'])
def scrapbook_rename_category(cat_id):
    """Rename a custom category; nodes store the name, so they are renamed with it."""
    db = get_db()
    row, err = _scrap_custom_category(db, cat_id)
    if err:
        return err
    name = _scrap_category_name((request.json or {}).get('name'))
    if not name:
        return _scrap_err('category name required')
    clash = db.execute('SELECT 1 FROM board_categories WHERE name = ? AND id != ?', (name, cat_id)).fetchone()
    if clash:
        return _scrap_err('a category with that name already exists', 409)
    db.execute('UPDATE board_categories SET name = ? WHERE id = ?', (name, cat_id))
    db.execute('UPDATE board_nodes SET category = ? WHERE category = ?', (name, row['name']))
    db.commit()
    return jsonify({"status": "success", "name": name})

@app.route('/api/scrapbook/categories/<tid:cat_id>', methods=['DELETE'])
def scrapbook_delete_category(cat_id):
    """Delete a custom category. Nodes using it move to `move_to` (required if any exist)."""
    db = get_db()
    row, err = _scrap_custom_category(db, cat_id)
    if err:
        return err
    used = db.execute('SELECT COUNT(*) AS c FROM board_nodes WHERE category = ?', (row['name'],)).fetchone()['c']
    if used:
        target = db.execute('SELECT name FROM board_categories WHERE name = ? AND id != ?',
                            ((request.get_json(silent=True) or {}).get('move_to'), cat_id)).fetchone()
        if not target:
            return _scrap_err(f'pick a category to move its {used} node(s) to')
        db.execute('UPDATE board_nodes SET category = ? WHERE category = ?', (target['name'], row['name']))
    db.execute('DELETE FROM board_categories WHERE id = ?', (cat_id,))
    db.commit()
    return jsonify({"status": "success", "moved": used})

@app.route('/api/scrapbook/boards/<tid:board_id>/nodes', methods=['GET'])
def scrapbook_nodes(board_id):
    rows = get_db().execute('''
        SELECT n.id, n.parent_id, n.category, n.title, n.x, n.y,
               p.id AS project_id, p.name AS project_name, p.status AS project_status,
               (SELECT COUNT(*) FROM board_items i WHERE i.node_id = n.id) AS item_count
        FROM board_nodes n LEFT JOIN projects p ON p.id = n.project_id
        WHERE n.board_id = ? ORDER BY n.rowid
    ''', (board_id,)).fetchall()
    return jsonify({"status": "success", "data": [dict(r) for r in rows]})

@app.route('/api/scrapbook/boards/<tid:board_id>/nodes', methods=['POST'])
def scrapbook_add_node(board_id):
    db = get_db()
    data = request.json or {}
    title = _gym_name(data.get('title'), 40)
    if not title:
        return _scrap_err('node title required')
    parent = db.execute('SELECT id FROM board_nodes WHERE id = ? AND board_id = ?',
                        (data.get('parent_id'), board_id)).fetchone()
    if not parent:
        return _scrap_err('parent node not found')
    category = db.execute('SELECT name FROM board_categories WHERE name = ?', (data.get('category'),)).fetchone()
    if not category:
        return _scrap_err('unknown category')
    project_id, err = _scrap_project(db, data.get('project_id'))
    if err:
        return err
    cur = db.execute('''INSERT INTO board_nodes (board_id, parent_id, category, title, x, y, project_id)
                        VALUES (?, ?, ?, ?, ?, ?, ?)''',
                     (board_id, parent['id'], category['name'], title,
                      _scrap_float(data.get('x')), _scrap_float(data.get('y')), project_id))
    new_id = inserted_id(db, 'board_nodes', cur)
    db.commit()
    return jsonify({"status": "success", "id": new_id})

@app.route('/api/scrapbook/nodes/<tid:node_id>', methods=['PATCH'])
def scrapbook_edit_node(node_id):
    db = get_db()
    node = db.execute('SELECT * FROM board_nodes WHERE id = ?', (node_id,)).fetchone()
    if not node:
        return _scrap_err('node not found', 404)
    data = request.json or {}
    title, category = node['title'], node['category']
    if 'title' in data:
        title = _gym_name(data.get('title'), 40)
        if not title:
            return _scrap_err('node title required')
    if 'category' in data and node['parent_id'] is not None:
        row = db.execute('SELECT name FROM board_categories WHERE name = ?', (data.get('category'),)).fetchone()
        if not row:
            return _scrap_err('unknown category')
        category = row['name']
    project_id = node['project_id']
    if 'project_id' in data:
        project_id, err = _scrap_project(db, data.get('project_id'), node_id)
        if err:
            return err
    x = _scrap_float(data['x']) if 'x' in data else node['x']
    y = _scrap_float(data['y']) if 'y' in data else node['y']
    db.execute('UPDATE board_nodes SET title = ?, category = ?, x = ?, y = ?, project_id = ? WHERE id = ?',
               (title, category, x, y, project_id, node_id))
    if node['parent_id'] is None and 'title' in data:
        db.execute('UPDATE boards SET name = ? WHERE id = ?', (title, node['board_id']))
    db.commit()
    return jsonify({"status": "success"})

@app.route('/api/scrapbook/nodes/<tid:node_id>', methods=['DELETE'])
def scrapbook_delete_node(node_id):
    db = get_db()
    node = db.execute('SELECT parent_id FROM board_nodes WHERE id = ?', (node_id,)).fetchone()
    if not node:
        return _scrap_err('node not found', 404)
    if node['parent_id'] is None:
        return _scrap_err('the main node cannot be deleted; delete the board instead')
    _scrap_delete_nodes(db, _scrap_node_ids(db, node_id))
    db.commit()
    return jsonify({"status": "success"})

@app.route('/api/scrapbook/nodes/<tid:node_id>/canvas', methods=['GET'])
def scrapbook_canvas(node_id):
    db = get_db()
    node = db.execute('SELECT id, title, category FROM board_nodes WHERE id = ?', (node_id,)).fetchone()
    if not node:
        return _scrap_err('node not found', 404)
    items = db.execute('SELECT * FROM board_items WHERE node_id = ? ORDER BY z, rowid', (node_id,)).fetchall()
    links = db.execute('SELECT * FROM board_links WHERE node_id = ? ORDER BY rowid', (node_id,)).fetchall()
    return jsonify({"status": "success", "node": dict(node),
                    "items": [dict(r) for r in items], "links": [dict(r) for r in links]})

def _scrap_item_fields(data, cur):
    """Validated column values for an item payload, merged over `cur` (current row as dict)."""
    out = {
        'x': _scrap_float(data['x']) if 'x' in data else cur.get('x', 0),
        'y': _scrap_float(data['y']) if 'y' in data else cur.get('y', 0),
        'w': _scrap_float(data['w'], 200, 40, 1600) if 'w' in data else cur.get('w', 200),
        'h': _scrap_float(data['h'], 0, 0, 1600) if 'h' in data else cur.get('h', 0),
        'z': int(_scrap_float(data['z'], 0, 0, 10**9)) if 'z' in data else cur.get('z', 0),
        'content': cur.get('content', ''),
        'colour': cur.get('colour') or 'yellow',
    }
    if cur.get('type') == 'pin':
        out['w'], out['h'] = 28, 28
    if 'content' in data:
        out['content'] = str(data.get('content') or '')[:4000]
    if data.get('colour') in SCRAP_NOTE_COLOURS:
        out['colour'] = data['colour']
    return out

@app.route('/api/scrapbook/nodes/<tid:node_id>/items', methods=['POST'])
def scrapbook_add_item(node_id):
    db = get_db()
    if not db.execute('SELECT 1 FROM board_nodes WHERE id = ?', (node_id,)).fetchone():
        return _scrap_err('node not found', 404)
    data = request.json or {}
    item_type = data.get('type')
    if item_type not in SCRAP_ITEM_TYPES:
        return _scrap_err('invalid item type')
    image_path = None
    if item_type == 'image':
        image_path = _scrap_image_ref(data.get('image_path'))
        if not image_path:
            return _scrap_err('image not found')
    f = _scrap_item_fields(data, {'type': item_type})
    z = db.execute('SELECT COALESCE(MAX(z), 0) + 1 AS z FROM board_items WHERE node_id = ?', (node_id,)).fetchone()['z']
    cur = db.execute('''INSERT INTO board_items (node_id, type, x, y, w, h, z, content, colour, image_path)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                     (node_id, item_type, f['x'], f['y'], f['w'], f['h'], z, f['content'], f['colour'], image_path))
    db.commit()
    row = db.execute('SELECT * FROM board_items WHERE rowid = ?', (cur.lastrowid,)).fetchone()
    return jsonify({"status": "success", "item": dict(row)})

@app.route('/api/scrapbook/items/<tid:item_id>', methods=['PATCH'])
def scrapbook_edit_item(item_id):
    db = get_db()
    row = db.execute('SELECT * FROM board_items WHERE id = ?', (item_id,)).fetchone()
    if not row:
        return _scrap_err('item not found', 404)
    f = _scrap_item_fields(request.json or {}, dict(row))
    db.execute('UPDATE board_items SET x = ?, y = ?, w = ?, h = ?, z = ?, content = ?, colour = ? WHERE id = ?',
               (f['x'], f['y'], f['w'], f['h'], f['z'], f['content'], f['colour'], item_id))
    db.commit()
    return jsonify({"status": "success"})

@app.route('/api/scrapbook/items/<tid:item_id>', methods=['DELETE'])
def scrapbook_delete_item(item_id):
    db = get_db()
    row = db.execute('SELECT image_path FROM board_items WHERE id = ?', (item_id,)).fetchone()
    db.execute('DELETE FROM board_links WHERE from_item = ? OR to_item = ?', (item_id, item_id))
    db.execute('DELETE FROM board_items WHERE id = ?', (item_id,))
    if row:
        _scrap_remove_images(db, [row['image_path']])
    db.commit()
    return jsonify({"status": "success"})

@app.route('/api/scrapbook/nodes/<tid:node_id>/links', methods=['POST'])
def scrapbook_add_link(node_id):
    db = get_db()
    data = request.json or {}
    a, b = data.get('from_item'), data.get('to_item')
    if a == b:
        return _scrap_err('pick two different items')
    found = db.execute('SELECT id FROM board_items WHERE node_id = ? AND id IN (?, ?)', (node_id, a, b)).fetchall()
    if len(found) != 2:
        return _scrap_err('items not found on this canvas')
    dup = db.execute('''SELECT id FROM board_links WHERE node_id = ?
                        AND ((from_item = ? AND to_item = ?) OR (from_item = ? AND to_item = ?))''',
                     (node_id, a, b, b, a)).fetchone()
    if dup:
        return _scrap_err('already connected', 409)
    colour = str(data.get('colour') or '')
    if not re.fullmatch(r'#[0-9a-fA-F]{6}', colour):
        colour = '#ef4444'
    cur = db.execute('INSERT INTO board_links (node_id, from_item, to_item, colour) VALUES (?, ?, ?, ?)',
                     (node_id, a, b, colour))
    link_id = inserted_id(db, 'board_links', cur)
    db.commit()
    return jsonify({"status": "success", "link": {"id": link_id, "node_id": node_id,
                                                  "from_item": a, "to_item": b, "colour": colour}})

@app.route('/api/scrapbook/links/<tid:link_id>', methods=['DELETE'])
def scrapbook_delete_link(link_id):
    db = get_db()
    db.execute('DELETE FROM board_links WHERE id = ?', (link_id,))
    db.commit()
    return jsonify({"status": "success"})


# --- Focus (Pomodoro) Routes ---

FOCUS_SETTINGS = {  # column: (default, min, max)
    'focus_min': (25, 1, 180),
    'short_break_min': (5, 1, 60),
    'long_break_min': (25, 1, 120),
    'sessions_before_long': (4, 1, 12),
}
FOCUS_PHASES = ('idle', 'focus', 'short_break', 'long_break', 'awaiting')
FOCUS_STATUSES = ('pending', 'completed', 'skipped')

def _focus_text(value, limit):
    return ' '.join(str(value or '').split())[:limit]

def _focus_description(value):
    return str(value or '').strip()[:1000] or None

def _focus_settings(raw, base=None):
    """Validated timer settings, falling back to base (or the defaults) for missing keys."""
    raw = raw if isinstance(raw, dict) else {}
    out = {}
    for key, (default, lo, hi) in FOCUS_SETTINGS.items():
        value = raw.get(key, (base or {}).get(key, default))
        ok, n = _gym_number(value, int, lo, hi)
        if not ok or n is None:
            return None, f"{key.replace('_', ' ')} must be a whole number from {lo} to {hi}"
        out[key] = n
    return out, None

def _focus_now():
    return datetime.now().isoformat(timespec='seconds')

def _focus_plan_summary(db, plan):
    counts = {s: 0 for s in FOCUS_STATUSES}
    for r in db.execute('SELECT status, COUNT(*) AS n FROM focus_sessions WHERE plan_id = ? GROUP BY status', (plan['id'],)):
        counts[r['status']] = r['n']
    return {**dict(plan), "total": sum(counts.values()), "completed": counts['completed'],
            "skipped": counts['skipped'], "pending": counts['pending'],
            "remaining_focus_min": counts['pending'] * plan['focus_min']}

def _focus_timer(db, plan_id):
    row = db.execute('SELECT * FROM focus_timer WHERE plan_id = ?', (plan_id,)).fetchone()
    if not row:
        return {"plan_id": plan_id, "current_session_id": None, "phase": "idle", "next_phase": None,
                "ends_at": None, "remaining_sec": None, "is_paused": False, "focus_count_since_long": 0}
    timer = dict(row)
    timer['is_paused'] = bool(timer['is_paused'])
    return timer

@app.route('/api/focus/plans', methods=['GET'])
def focus_list_plans():
    db = get_db()
    plans = db.execute('SELECT * FROM focus_plans ORDER BY updated_at DESC, rowid DESC').fetchall()
    return jsonify({"status": "success", "data": [_focus_plan_summary(db, p) for p in plans]})

@app.route('/api/focus/plans', methods=['POST'])
def focus_create_plan():
    data = request.json or {}
    name = _focus_text(data.get('name'), 80) or 'Untitled plan'
    raw = data.get('sessions')
    if not isinstance(raw, list) or not raw or len(raw) > 200:
        return jsonify({"status": "error", "message": "a plan needs between 1 and 200 sessions"}), 400
    sessions = []
    for s in raw:
        if not isinstance(s, dict) or not _focus_text(s.get('title'), 200):
            return jsonify({"status": "error", "message": "every session needs a title"}), 400
        sessions.append((_focus_text(s.get('title'), 200), _focus_description(s.get('description'))))
    settings, err = _focus_settings(data.get('settings'))
    if err:
        return jsonify({"status": "error", "message": err}), 400
    db = get_db()
    now = _focus_now()
    requested, err = requested_id(db, 'focus_plans', data)
    if err:
        return err
    cur = db.execute('''
        INSERT INTO focus_plans (id, name, created_at, updated_at, focus_min, short_break_min, long_break_min, sessions_before_long)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    ''', (requested, name, now, now, settings['focus_min'], settings['short_break_min'],
          settings['long_break_min'], settings['sessions_before_long']))
    plan_id = inserted_id(db, 'focus_plans', cur)
    db.executemany('INSERT INTO focus_sessions (plan_id, position, title, description) VALUES (?, ?, ?, ?)',
                   [(plan_id, i, title, desc) for i, (title, desc) in enumerate(sessions)])
    db.commit()
    return jsonify({"status": "success", "id": plan_id})

@app.route('/api/focus/plans/<tid:plan_id>', methods=['GET'])
def focus_get_plan(plan_id):
    db = get_db()
    plan = db.execute('SELECT * FROM focus_plans WHERE id = ?', (plan_id,)).fetchone()
    if not plan:
        return jsonify({"status": "error", "message": "plan not found"}), 404
    sessions = [dict(r) for r in db.execute(
        'SELECT * FROM focus_sessions WHERE plan_id = ? ORDER BY position ASC, rowid ASC', (plan_id,))]
    return jsonify({"status": "success", "data": {
        "plan": _focus_plan_summary(db, plan), "sessions": sessions, "timer": _focus_timer(db, plan_id)}})

@app.route('/api/focus/plans/<tid:plan_id>', methods=['PATCH'])
def focus_update_plan(plan_id):
    db = get_db()
    plan = db.execute('SELECT * FROM focus_plans WHERE id = ?', (plan_id,)).fetchone()
    if not plan:
        return jsonify({"status": "error", "message": "plan not found"}), 404
    data = request.json or {}
    name = _focus_text(data.get('name'), 80) if 'name' in data else plan['name']
    if not name:
        return jsonify({"status": "error", "message": "plan name is required"}), 400
    settings, err = _focus_settings(data.get('settings'), dict(plan))
    if err:
        return jsonify({"status": "error", "message": err}), 400
    db.execute('''
        UPDATE focus_plans SET name = ?, focus_min = ?, short_break_min = ?, long_break_min = ?,
            sessions_before_long = ?, updated_at = ? WHERE id = ?
    ''', (name, settings['focus_min'], settings['short_break_min'], settings['long_break_min'],
          settings['sessions_before_long'], _focus_now(), plan_id))
    db.commit()
    return jsonify({"status": "success"})

@app.route('/api/focus/plans/<tid:plan_id>', methods=['DELETE'])
def focus_delete_plan(plan_id):
    db = get_db()
    db.execute('DELETE FROM focus_sessions WHERE plan_id = ?', (plan_id,))
    db.execute('DELETE FROM focus_timer WHERE plan_id = ?', (plan_id,))
    db.execute('DELETE FROM focus_plans WHERE id = ?', (plan_id,))
    db.commit()
    return jsonify({"status": "success"})

@app.route('/api/focus/sessions/<tid:session_id>', methods=['PATCH'])
def focus_update_session(session_id):
    db = get_db()
    row = db.execute('SELECT * FROM focus_sessions WHERE id = ?', (session_id,)).fetchone()
    if not row:
        return jsonify({"status": "error", "message": "session not found"}), 404
    data = request.json or {}
    title = _focus_text(data.get('title'), 200) if 'title' in data else row['title']
    if not title:
        return jsonify({"status": "error", "message": "session title is required"}), 400
    description = _focus_description(data.get('description')) if 'description' in data else row['description']
    status = data.get('status', row['status'])
    if status not in FOCUS_STATUSES:
        return jsonify({"status": "error", "message": "status must be pending, completed or skipped"}), 400
    completed_at = row['completed_at']
    if status != row['status']:
        completed_at = _focus_now() if status == 'completed' else None
    db.execute('UPDATE focus_sessions SET title = ?, description = ?, status = ?, completed_at = ? WHERE id = ?',
               (title, description, status, completed_at, session_id))
    db.execute('UPDATE focus_plans SET updated_at = ? WHERE id = ?', (_focus_now(), row['plan_id']))
    db.commit()
    return jsonify({"status": "success"})

FOCUS_PART_RE = re.compile(r'\s*\(\d+/\d+\)$')

@app.route('/api/focus/sessions/<tid:session_id>/extend', methods=['POST'])
def focus_extend_session(session_id):
    """Adds one more Pomodoro for a topic: a pending copy right after this session, with the
    topic's parts renumbered "Title (1/n)" .. "Title (n/n)"."""
    db = get_db()
    row = db.execute('SELECT * FROM focus_sessions WHERE id = ?', (session_id,)).fetchone()
    if not row:
        return jsonify({"status": "error", "message": "session not found"}), 404
    base = FOCUS_PART_RE.sub('', row['title'])
    group = [r for r in db.execute('SELECT id, title FROM focus_sessions WHERE plan_id = ? ORDER BY position, rowid',
                                   (row['plan_id'],)) if FOCUS_PART_RE.sub('', r['title']) == base]
    if len(group) >= 12:
        return jsonify({"status": "error", "message": "a topic can have at most 12 Pomodoros"}), 400
    db.execute('UPDATE focus_sessions SET position = position + 1 WHERE plan_id = ? AND position > ?',
               (row['plan_id'], row['position']))
    cur = db.execute('INSERT INTO focus_sessions (plan_id, position, title, description) VALUES (?, ?, ?, ?)',
                     (row['plan_id'], row['position'] + 1, base, row['description']))
    new_session_id = inserted_id(db, 'focus_sessions', cur)
    ids = [r['id'] for r in group]
    ids.insert(ids.index(session_id) + 1, new_session_id)
    for i, sid in enumerate(ids, 1):
        db.execute('UPDATE focus_sessions SET title = ? WHERE id = ?', (f"{base} ({i}/{len(ids)})"[:200], sid))
    db.execute('UPDATE focus_plans SET updated_at = ? WHERE id = ?', (_focus_now(), row['plan_id']))
    db.commit()
    return jsonify({"status": "success", "id": new_session_id})

@app.route('/api/focus/sessions/<tid:session_id>', methods=['DELETE'])
def focus_delete_session(session_id):
    db = get_db()
    db.execute('DELETE FROM focus_sessions WHERE id = ?', (session_id,))
    db.execute('UPDATE focus_timer SET current_session_id = NULL WHERE current_session_id = ?', (session_id,))
    db.commit()
    return jsonify({"status": "success"})

@app.route('/api/focus/plans/<tid:plan_id>/timer', methods=['PUT'])
def focus_put_timer(plan_id):
    """Stores the client's timer state; the browser does the ticking."""
    db = get_db()
    if not db.execute('SELECT 1 FROM focus_plans WHERE id = ?', (plan_id,)).fetchone():
        return jsonify({"status": "error", "message": "plan not found"}), 404
    data = request.json or {}
    phase, next_phase = data.get('phase'), data.get('next_phase')
    if phase not in FOCUS_PHASES or next_phase not in (None, 'focus', 'short_break', 'long_break'):
        return jsonify({"status": "error", "message": "invalid timer phase"}), 400
    session_id = data.get('current_session_id') or None
    ok_s = session_id is None or text_ids.check_id('focus_sessions', session_id)
    ok_e, ends_at = _gym_number(data.get('ends_at'), int, 0, 2**53)
    ok_r, remaining = _gym_number(data.get('remaining_sec'), int, 0, 6 * 3600)
    ok_c, count = _gym_number(data.get('focus_count_since_long'), int, 0, 99)
    if not (ok_s and ok_e and ok_r and ok_c):
        return jsonify({"status": "error", "message": "invalid timer values"}), 400
    db.execute('''
        INSERT INTO focus_timer (plan_id, current_session_id, phase, next_phase, ends_at, remaining_sec, is_paused, focus_count_since_long)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(plan_id) DO UPDATE SET current_session_id = excluded.current_session_id, phase = excluded.phase,
            next_phase = excluded.next_phase, ends_at = excluded.ends_at, remaining_sec = excluded.remaining_sec,
            is_paused = excluded.is_paused, focus_count_since_long = excluded.focus_count_since_long
    ''', (plan_id, session_id, phase, next_phase, ends_at, remaining, 1 if data.get('is_paused') else 0, count or 0))
    db.execute('UPDATE focus_plans SET updated_at = ? WHERE id = ?', (_focus_now(), plan_id))
    db.commit()
    return jsonify({"status": "success"})


# --- Torn Routes ---
# Read-only proxy to the Torn API. The key stays on the server (TORN_API_KEY env var)
# and results are cached so polling tabs stay far below Torn's 100 calls/minute limit.

TORN_API = 'https://api.torn.com'
TORN_CACHE_SECONDS = 30
# Fetched one by one so a key without access to one of them still shows the rest.
TORN_OPTIONAL = ('money', 'battlestats', 'notifications', 'jobpoints', 'messages')
TORN_MESSAGES_SHOWN = 20
TORN_LOG_CACHE_SECONDS = 60
_torn_cache = {'at': 0, 'data': None}
_torn_lock = threading.Lock()
# The log is fetched on demand per category, apart from the 30s account poll.
_torn_log_cache = {}
_torn_log_categories = []
_torn_item_names = {}
_torn_log_lock = threading.Lock()

class TornError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code

def _torn_get(path, params, key):
    url = f"{TORN_API}{path}?{urllib.parse.urlencode({**params, 'key': key})}"
    req = urllib.request.Request(url, headers={'User-Agent': 'calm-cockpit'})
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.loads(resp.read().decode('utf-8'))
    if 'error' in data:
        err = data['error'] or {}
        raise TornError(err.get('code'), err.get('error') or 'Torn API error')
    return data

def _torn_events(key):
    """Newest-first events; v2 endpoint first, v1 selection as a fallback."""
    try:
        raw = _torn_get('/v2/user/events', {'limit': 25}, key).get('events')
    except TornError:
        raw = _torn_get('/user/', {'selections': 'events'}, key).get('events')
    items = raw.values() if isinstance(raw, dict) else (raw or [])
    events = [{'timestamp': e.get('timestamp') or 0, 'text': e.get('event') or '',
               'seen': bool(e.get('seen', True))} for e in items]
    events.sort(key=lambda e: e['timestamp'], reverse=True)
    return events[:25]

def _torn_messages(raw):
    """Newest-first inbox headers. Torn's API gives titles and senders, not message bodies."""
    items = raw.items() if isinstance(raw, dict) else []
    messages = [{'id': mid, 'timestamp': m.get('timestamp') or 0, 'from': m.get('name') or '',
                 'type': m.get('type') or '', 'title': m.get('title') or '',
                 'read': bool(m.get('read', True))} for mid, m in items]
    messages.sort(key=lambda m: m['timestamp'], reverse=True)
    return messages[:TORN_MESSAGES_SHOWN]

def _torn_company(key, player_id):
    c = _torn_get('/company/', {'selections': 'profile,employees'}, key)
    profile = c.get('company') or {}
    me = (c.get('company_employees') or {}).get(str(player_id)) or {}
    return {
        'name': profile.get('name'), 'type': profile.get('company_type'), 'rating': profile.get('rating'),
        'hired': profile.get('employees_hired'), 'capacity': profile.get('employees_capacity'),
        'daily_income': profile.get('daily_income'), 'weekly_income': profile.get('weekly_income'),
        'position': me.get('position'), 'days_in_company': me.get('days_in_company'),
        'effectiveness': (me.get('effectiveness') or {}).get('total'),
    }

def _torn_fetch(key):
    data = _torn_get('/user/', {'selections': 'profile,bars,cooldowns,travel'}, key)
    missing = []
    for sel in TORN_OPTIONAL:
        try:
            data.update(_torn_get('/user/', {'selections': sel}, key))
        except TornError:
            missing.append(sel)
    data['messages'] = None if 'messages' in missing else _torn_messages(data.get('messages'))
    extras = {
        'events': lambda: _torn_events(key),
        'property': lambda: _torn_get('/v2/user/property', {}, key).get('property'),
        # Fails when the player has no company job (city job or unemployed).
        'company': lambda: _torn_company(key, data.get('player_id')),
    }
    for name, fetch in extras.items():
        try:
            data[name] = fetch()
        except TornError:
            data[name] = None
            missing.append(name)
    data['missing'] = missing
    return data

def _torn_log_items(entries, key):
    """Item names for the ids in log data, looked up once and kept for the server's lifetime."""
    ids = set()
    for e in entries:
        d = e['data']
        if str(d.get('item', '')).isdigit():
            ids.add(str(d['item']))
        items = d.get('items')
        if isinstance(items, list):
            ids.update(str(i.get('id')) for i in items if isinstance(i, dict) and str(i.get('id', '')).isdigit())
        elif isinstance(items, dict):
            ids.update(k for k in items if k.isdigit())
    unknown = sorted(ids - _torn_item_names.keys())
    for start in range(0, len(unknown), 50):
        chunk = unknown[start:start + 50]
        try:
            found = _torn_get(f"/torn/{','.join(chunk)}", {'selections': 'items'}, key).get('items') or {}
        except (TornError, urllib.error.URLError, TimeoutError, ValueError):
            break  # names are a nicety; the log still shows ids
        _torn_item_names.update({k: v.get('name') for k, v in found.items()})
    return {i: _torn_item_names[i] for i in ids if _torn_item_names.get(i)}

def _torn_log(key, cat):
    """Newest-first log entries (Full Access keys only); v2 endpoint first, v1 selection as a fallback."""
    params = {'limit': 100, **({'cat': cat} if cat else {})}
    try:
        raw = _torn_get('/v2/user/log', params, key).get('log')
    except TornError as e:
        if e.code == 16:  # access level too low; v1 would say the same
            raise
        raw = _torn_get('/user/', {**params, 'selections': 'log'}, key).get('log')
    items = raw.values() if isinstance(raw, dict) else (raw or [])
    entries = []
    for e in items:
        details = e.get('details') or {}
        entries.append({'timestamp': e.get('timestamp') or 0,
                        'title': details.get('title') or e.get('title') or '',
                        'category': details.get('category') or e.get('category') or '',
                        'data': e.get('data') if isinstance(e.get('data'), dict) else {}})
    entries.sort(key=lambda e: e['timestamp'], reverse=True)
    return entries

@app.route('/api/torn/user', methods=['GET'])
def torn_user():
    key = os.environ.get('TORN_API_KEY', '').strip()
    if not key:
        return jsonify({"status": "error", "code": "no_key",
                        "message": "Set TORN_API_KEY before starting the server."}), 503
    with _torn_lock:
        cached = _torn_cache['data']
        if cached and time.time() - _torn_cache['at'] < TORN_CACHE_SECONDS:
            return jsonify({"status": "success", "fetched_at": _torn_cache['at'], "stale": False, "data": cached})
        try:
            data = _torn_fetch(key)
        except TornError as e:
            return jsonify({"status": "error", "code": e.code, "message": f"Torn says: {e}"}), 502
        except (urllib.error.URLError, TimeoutError, ValueError) as e:
            if cached:
                return jsonify({"status": "success", "fetched_at": _torn_cache['at'], "stale": True, "data": cached})
            return jsonify({"status": "error", "message": f"Could not reach Torn ({e})."}), 502
        _torn_cache.update(at=time.time(), data=data)
        return jsonify({"status": "success", "fetched_at": _torn_cache['at'], "stale": False, "data": data})

TORN_WAR_CACHE_SECONDS = 20
TORN_WAR_ATTACK_PAGES = 3  # 100 attacks a page; enough for any one player's war
_torn_war_cache = {'at': 0, 'data': None}
_torn_war_me = {}
_torn_war_lock = threading.Lock()

def _torn_war_member_counts(members):
    """Reduce a roster to the few counts the war bar shows."""
    counts = {'total': len(members), 'online': 0, 'idle': 0, 'okay': 0, 'hospital': 0, 'away': 0}
    for m in members:
        last = (m.get('last_action') or {}).get('status')
        state = (m.get('status') or {}).get('state')
        counts['online'] += last == 'Online'
        counts['idle'] += last == 'Idle'
        counts['okay'] += state == 'Okay'
        counts['hospital'] += state == 'Hospital'
        counts['away'] += state in ('Traveling', 'Abroad')
    return counts

def _torn_war_hits(key, me_id, enemy_id, since):
    """My ranked-war attacks on the enemy faction since the war began (newest pages first)."""
    count, respect, to = 0, 0.0, None
    for _ in range(TORN_WAR_ATTACK_PAGES):
        params = {'from': since, 'limit': 100, 'sort': 'desc'}
        if to:
            params['to'] = to
        attacks = _torn_get('/v2/user/attacks', params, key).get('attacks') or []
        for a in attacks:
            if (a.get('attacker') or {}).get('id') == me_id and ((a.get('defender') or {}).get('faction') or {}).get('id') == enemy_id:
                count += 1
                respect += a.get('respect_gain') or 0
        if len(attacks) < 100:
            return {'count': count, 'respect': round(respect, 2), 'capped': False}
        to = min(a['started'] for a in attacks) - 1
    return {'count': count, 'respect': round(respect, 2), 'capped': True}

def _torn_war(key):
    """The active ranked war (or None) with both sides' score, chain and roster counts."""
    if not _torn_war_me:
        me = _torn_cache['data'] or _torn_get('/user/', {'selections': 'profile'}, key)
        _torn_war_me.update(player_id=me.get('player_id'), faction_id=(me.get('faction') or {}).get('faction_id'))
    if not _torn_war_me.get('faction_id'):
        return None
    ranked = (_torn_get('/v2/faction/wars', {}, key).get('wars') or {}).get('ranked')
    if not ranked or ranked.get('end') or ranked.get('winner'):
        return None
    sides = {f['id']: f for f in ranked.get('factions') or []}
    us = sides.get(_torn_war_me['faction_id'])
    them = next((f for fid, f in sides.items() if fid != _torn_war_me['faction_id']), None)
    if not us or not them:
        return None
    war = {'id': ranked.get('war_id'), 'start': ranked.get('start'), 'target': ranked.get('target'),
           'us': {'id': us['id'], 'name': us.get('name'), 'score': us.get('score') or 0},
           'them': {'id': them['id'], 'name': them.get('name'), 'score': them.get('score') or 0},
           'missing': []}
    pieces = {
        'chain_us': lambda: _torn_get('/v2/faction/chain', {}, key).get('chain'),
        'chain_them': lambda: _torn_get(f"/v2/faction/{them['id']}/chain", {}, key).get('chain'),
        'members_us': lambda: _torn_war_member_counts(
            _torn_get('/v2/faction/members', {'striptags': 'true'}, key).get('members') or []),
        'members_them': lambda: _torn_war_member_counts(
            _torn_get(f"/v2/faction/{them['id']}/members", {'striptags': 'true'}, key).get('members') or []),
        'hits': lambda: _torn_war_hits(key, _torn_war_me['player_id'], them['id'], war['start']),
    }
    for name, fetch in pieces.items():
        try:
            war[name] = fetch()
        except TornError:
            war[name] = None
            war['missing'].append(name)
    return war

@app.route('/api/torn/war', methods=['GET'])
def torn_war():
    key = os.environ.get('TORN_API_KEY', '').strip()
    if not key:
        return jsonify({"status": "error", "code": "no_key",
                        "message": "Set TORN_API_KEY before starting the server."}), 503
    with _torn_war_lock:
        cached = _torn_war_cache['data']
        if _torn_war_cache['at'] and time.time() - _torn_war_cache['at'] < TORN_WAR_CACHE_SECONDS:
            return jsonify({"status": "success", "fetched_at": _torn_war_cache['at'], "stale": False, "war": cached})
        try:
            war = _torn_war(key)
        except TornError as e:
            return jsonify({"status": "error", "code": e.code, "message": f"Torn says: {e}"}), 502
        except (urllib.error.URLError, TimeoutError, ValueError) as e:
            if _torn_war_cache['at']:
                return jsonify({"status": "success", "fetched_at": _torn_war_cache['at'], "stale": True, "war": cached})
            return jsonify({"status": "error", "message": f"Could not reach Torn ({e})."}), 502
        _torn_war_cache.update(at=time.time(), data=war)
        return jsonify({"status": "success", "fetched_at": _torn_war_cache['at'], "stale": False, "war": war})

@app.route('/api/torn/log', methods=['GET'])
def torn_log():
    key = os.environ.get('TORN_API_KEY', '').strip()
    if not key:
        return jsonify({"status": "error", "code": "no_key",
                        "message": "Set TORN_API_KEY before starting the server."}), 503
    cat = request.args.get('cat', '').strip()
    if cat and not cat.isdigit():
        return jsonify({"status": "error", "message": "Invalid log category."}), 400
    with _torn_log_lock:
        if not _torn_log_categories:
            try:
                _torn_log_categories[:] = _torn_get('/v2/torn/logcategories', {}, key).get('logcategories') or []
            except (TornError, urllib.error.URLError, TimeoutError, ValueError):
                pass  # the filter falls back to "All" until the next request
        cached = _torn_log_cache.get(cat)
        if not cached or time.time() - cached['at'] >= TORN_LOG_CACHE_SECONDS:
            try:
                entries = _torn_log(key, cat)
            except TornError as e:
                return jsonify({"status": "error", "code": e.code, "message": f"Torn says: {e}",
                                "categories": _torn_log_categories}), 502
            except (urllib.error.URLError, TimeoutError, ValueError) as e:
                return jsonify({"status": "error", "message": f"Could not reach Torn ({e}).",
                                "categories": _torn_log_categories}), 502
            cached = _torn_log_cache[cat] = {'at': time.time(), 'entries': entries,
                                             'item_names': _torn_log_items(entries, key)}
        return jsonify({"status": "success", "fetched_at": cached['at'], "categories": _torn_log_categories,
                        "entries": cached['entries'], "item_names": cached['item_names']})


# --- Resolution Routes ---
# Yearly resolutions. Progress depends on the type: weight (weigh-ins), counter (named entries),
# checkbox (done flag) or github (commit count fetched from GitHub, nothing stored).

RESOLUTION_TYPES = ('weight', 'counter', 'checkbox', 'github')
RESOLUTION_DIFFICULTIES = ('easy', 'medium', 'hard')
RESOLUTION_DEFAULTS = [  # (title, type, target, start_value, difficulty), seeded once
    ('Weigh 60 kg', 'weight', 60, 70, 'medium'),
    ('Get 10 certificates', 'counter', 10, None, 'medium'),
    ('1000 commits on GitHub', 'github', 1000, None, 'hard'),
    ('Build 5 new projects', 'counter', 5, None, 'medium'),
    ('Get a paid internship', 'checkbox', None, None, 'hard'),
    ('Take part in 5 hackathons', 'counter', 5, None, 'easy'),
    ('Finish 50 CTF labs', 'counter', 50, None, 'easy'),
]

def _resolution_year():
    """The year resolutions are being made for: next year once December starts."""
    now = datetime.now()
    return now.year + (1 if now.month == 12 else 0)

def _seed_resolutions(db):
    """Seed the starter list once; deleting them later must not bring them back."""
    if db.execute("SELECT 1 FROM app_settings WHERE key = 'resolutions_seeded'").fetchone():
        return
    year = _resolution_year()
    db.executemany('INSERT INTO resolutions (year, title, type, target, start_value, difficulty, position) '
                   'VALUES (?, ?, ?, ?, ?, ?, ?)', [(year, *r, i) for i, r in enumerate(RESOLUTION_DEFAULTS)])
    db.execute("INSERT INTO app_settings (key, value) VALUES ('resolutions_seeded', '1')")

def _migrate_resolution_difficulty(db):
    """Older DBs predate the difficulty tag: add the column and tag the seeded resolutions still under their seeded title."""
    if 'difficulty' in [c['name'] for c in db.execute('PRAGMA table_info(resolutions)')]:
        return
    db.execute("ALTER TABLE resolutions ADD COLUMN difficulty TEXT "
               "CHECK(difficulty IS NULL OR difficulty IN ('easy', 'medium', 'hard'))")
    db.executemany('UPDATE resolutions SET difficulty = ? WHERE title = ? AND type = ?',
                   [(d, title, kind) for title, kind, _, _, d in RESOLUTION_DEFAULTS])

def _difficulty(value):
    """A difficulty from a payload: (value or None, ok)."""
    if value in (None, ''):
        return None, True
    return value, value in RESOLUTION_DIFFICULTIES

def _opt_float(value):
    if value is None or str(value).strip() == '':
        return None
    return float(value)

@app.route('/api/resolutions', methods=['GET'])
def get_resolutions():
    db = get_db()
    years = [r[0] for r in db.execute('SELECT DISTINCT year FROM resolutions ORDER BY year')]
    year = request.args.get('year', type=int) or _resolution_year()
    if 'year' not in request.args and year not in years and years:
        year = years[-1]
    rows = db.execute('SELECT * FROM resolutions WHERE year = ? ORDER BY position, rowid', (year,)).fetchall()
    entries = {}
    for e in db.execute('''SELECT e.* FROM resolution_entries e JOIN resolutions r ON r.id = e.resolution_id
                           WHERE r.year = ? ORDER BY e.entry_date, e.rowid''', (year,)):
        entries.setdefault(e['resolution_id'], []).append(
            {"id": e['id'], "name": e['name'], "value": e['value'], "date": e['entry_date']})
    data = [{"id": r['id'], "title": r['title'], "type": r['type'], "target": r['target'],
             "start_value": r['start_value'], "done": bool(r['done']), "difficulty": r['difficulty'],
             "entries": entries.get(r['id'], [])}
            for r in rows]
    return jsonify({"status": "success", "year": year, "years": years, "data": data})

@app.route('/api/resolutions', methods=['POST'])
def add_resolution():
    data = request.json or {}
    title = (data.get('title') or '').strip()
    if not title or data.get('type') not in RESOLUTION_TYPES:
        return jsonify({"status": "error", "message": "A title and a valid type are required."}), 400
    try:
        target, start = _opt_float(data.get('target')), _opt_float(data.get('start_value'))
        year = int(data.get('year') or datetime.now().year)
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "Target, start and year must be numbers."}), 400
    if data['type'] != 'checkbox' and not target:
        return jsonify({"status": "error", "message": "Set a target."}), 400
    if data['type'] == 'weight' and start is None:
        return jsonify({"status": "error", "message": "Set a starting weight."}), 400
    difficulty, ok = _difficulty(data.get('difficulty'))
    if not ok:
        return jsonify({"status": "error", "message": "Difficulty must be easy, medium or hard."}), 400
    db = get_db()
    pos = db.execute('SELECT COALESCE(MAX(position), -1) + 1 FROM resolutions WHERE year = ?', (year,)).fetchone()[0]
    cur = db.execute('INSERT INTO resolutions (year, title, type, target, start_value, difficulty, position) '
                     'VALUES (?, ?, ?, ?, ?, ?, ?)', (year, title, data['type'], target, start, difficulty, pos))
    new_id = inserted_id(db, 'resolutions', cur)
    db.commit()
    return jsonify({"status": "success", "id": new_id})

@app.route('/api/resolutions/<tid:id>', methods=['PATCH'])
def update_resolution(id):
    data = request.json or {}
    sets, args = [], []
    if 'title' in data:
        title = (data.get('title') or '').strip()
        if not title:
            return jsonify({"status": "error", "message": "The title can't be empty."}), 400
        sets.append('title = ?'); args.append(title)
    try:
        for col in ('target', 'start_value'):
            if col in data:
                sets.append(f'{col} = ?'); args.append(_opt_float(data[col]))
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "Target and start must be numbers."}), 400
    if 'done' in data:
        sets.append('done = ?'); args.append(1 if data['done'] else 0)
    if 'difficulty' in data:
        difficulty, ok = _difficulty(data['difficulty'])
        if not ok:
            return jsonify({"status": "error", "message": "Difficulty must be easy, medium or hard."}), 400
        sets.append('difficulty = ?'); args.append(difficulty)
    if not sets:
        return jsonify({"status": "error", "message": "Nothing to update."}), 400
    db = get_db()
    db.execute(f'UPDATE resolutions SET {", ".join(sets)} WHERE id = ?', (*args, id))
    db.commit()
    return jsonify({"status": "success"})

@app.route('/api/resolutions/<tid:id>', methods=['DELETE'])
def delete_resolution(id):
    db = get_db()
    db.execute('DELETE FROM resolution_entries WHERE resolution_id = ?', (id,))
    db.execute('DELETE FROM resolutions WHERE id = ?', (id,))
    db.commit()
    return jsonify({"status": "success"})

@app.route('/api/resolutions/<tid:id>/entries', methods=['POST'])
def add_resolution_entry(id):
    data = request.json or {}
    db = get_db()
    res = db.execute('SELECT type FROM resolutions WHERE id = ?', (id,)).fetchone()
    if not res:
        return jsonify({"status": "error", "message": "Resolution not found."}), 404
    name = (data.get('name') or '').strip()
    entry_date = data.get('date') or datetime.now().strftime('%Y-%m-%d')
    try:
        datetime.strptime(entry_date, '%Y-%m-%d')
        value = _opt_float(data.get('value'))
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "Check the date and value."}), 400
    if res['type'] == 'weight' and (value is None or value <= 0):
        return jsonify({"status": "error", "message": "Enter your weight."}), 400
    if res['type'] == 'counter' and not name:
        return jsonify({"status": "error", "message": "Give it a name."}), 400
    if res['type'] not in ('weight', 'counter'):
        return jsonify({"status": "error", "message": "This resolution doesn't take entries."}), 400
    cur = db.execute('INSERT INTO resolution_entries (resolution_id, name, value, entry_date) VALUES (?, ?, ?, ?)',
                     (id, name, value, entry_date))
    new_id = inserted_id(db, 'resolution_entries', cur)
    db.commit()
    return jsonify({"status": "success", "id": new_id})

@app.route('/api/resolution-entries/<tid:id>', methods=['DELETE'])
def delete_resolution_entry(id):
    db = get_db()
    db.execute('DELETE FROM resolution_entries WHERE id = ?', (id,))
    db.commit()
    return jsonify({"status": "success"})

# Commit count for the year from GitHub's contribution graph (same numbers as the green squares).
# The token stays on the server (GITHUB_TOKEN env var); results are cached per year.
GITHUB_GRAPHQL = 'https://api.github.com/graphql'
GITHUB_CACHE_SECONDS = 600
_github_cache = {}
_github_lock = threading.Lock()

def _github_commits(token, year):
    now = datetime.utcnow()
    end = min(now, datetime(year, 12, 31, 23, 59, 59))
    start = datetime(year, 1, 1)
    query = '''query($from: DateTime!, $to: DateTime!) { viewer { login
        contributionsCollection(from: $from, to: $to) { totalCommitContributions restrictedContributionsCount } } }'''
    if end < start:  # the year hasn't started; still ask so a bad token shows up now
        start, end = now - timedelta(days=1), now
    body = json.dumps({'query': query, 'variables': {'from': start.strftime('%Y-%m-%dT%H:%M:%SZ'),
                                                      'to': end.strftime('%Y-%m-%dT%H:%M:%SZ')}}).encode()
    req = urllib.request.Request(GITHUB_GRAPHQL, data=body, headers={
        'Authorization': f'bearer {token}', 'Content-Type': 'application/json', 'User-Agent': 'calm-cockpit'})
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.loads(resp.read().decode('utf-8'))
    if data.get('errors'):
        raise ValueError(data['errors'][0].get('message') or 'GitHub API error')
    viewer = data['data']['viewer']
    coll = viewer['contributionsCollection']
    started = datetime(year, 1, 1) <= now
    return {'login': viewer['login'], 'commits': coll['totalCommitContributions'] if started else 0,
            'private_hidden': coll['restrictedContributionsCount'] if started else 0, 'started': started}

@app.route('/api/resolutions/github', methods=['GET'])
def resolutions_github():
    token = os.environ.get('GITHUB_TOKEN', '').strip()
    if not token:
        return jsonify({"status": "error", "code": "no_key",
                        "message": "Set GITHUB_TOKEN before starting the server."}), 503
    year = request.args.get('year', type=int) or datetime.now().year
    with _github_lock:
        cached = _github_cache.get(year)
        if cached and time.time() - cached['at'] < GITHUB_CACHE_SECONDS:
            return jsonify({"status": "success", "fetched_at": cached['at'], "stale": False, "data": cached['data']})
        try:
            data = _github_commits(token, year)
        except urllib.error.HTTPError as e:
            if e.code == 401:
                return jsonify({"status": "error", "code": "bad_key", "message": "GitHub rejected the token."}), 502
            if cached:
                return jsonify({"status": "success", "fetched_at": cached['at'], "stale": True, "data": cached['data']})
            return jsonify({"status": "error", "message": f"GitHub error ({e.code})."}), 502
        except (urllib.error.URLError, TimeoutError, ValueError, KeyError, TypeError) as e:
            if cached:
                return jsonify({"status": "success", "fetched_at": cached['at'], "stale": True, "data": cached['data']})
            return jsonify({"status": "error", "message": f"Could not reach GitHub ({e})."}), 502
        _github_cache[year] = {'at': time.time(), 'data': data}
        return jsonify({"status": "success", "fetched_at": time.time(), "stale": False, "data": data})


def init_db_schema():
    with app.app_context():
        db = get_db()
        for sql in text_ids.TABLES.values():
            db.execute(sql.replace('CREATE TABLE ', 'CREATE TABLE IF NOT EXISTS ', 1))
        db.execute('''
            CREATE TABLE IF NOT EXISTS app_settings (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        ''')
        stale = [t for t in text_ids.TABLES if not text_ids.table_has_text_id(db, t)]
        if stale:
            raise RuntimeError('This database still uses numeric ids (%s...). Back it up, then run: '
                               'python scripts/migrate_text_ids.py' % ', '.join(stale[:3]))
        if 'set_weights' not in [c['name'] for c in db.execute('PRAGMA table_info(gym_exercise_log)')]:
            db.execute('ALTER TABLE gym_exercise_log ADD COLUMN set_weights TEXT')
        if 'is_backlog' not in [c['name'] for c in db.execute('PRAGMA table_info(weekly_goals)')]:
            db.execute('ALTER TABLE weekly_goals ADD COLUMN is_backlog BOOLEAN NOT NULL DEFAULT 0')
        # Project links moved from boards to nodes; older DBs keep an unused boards.project_id column.
        db.execute('DROP INDEX IF EXISTS ux_boards_project')
        for sql in text_ids.INDEXES:
            db.execute(sql)
        text_ids.install_triggers(db)
        db.executemany('INSERT OR IGNORE INTO board_categories (name, colour, is_preset) VALUES (?, ?, 1)',
                       SCRAP_PRESET_CATEGORIES)
        _migrate_resolution_difficulty(db)
        _seed_resolutions(db)
        db.commit()

init_db_schema()

if __name__ == '__main__':
    app.run(debug=True, port=5000)
