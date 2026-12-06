"""FastAPI app for the scheduling system (Phase 4, TASKS.md 4.3-4.5).

Run: uvicorn main:app --reload
Data lives in skelas.db (SQLite); seed it with `python seed.py` before first run.
"""
import io
import sqlite3
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path

from fastapi import Body, Depends, FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles

from src import db
from src.data_loader import SchedulerData
from src.scheduler import CourseScheduler, DAYS
from validate_schedule import ScheduleValidator

app = FastAPI(title="Skelas — Class Schedule Scheduler")


def get_conn():
    conn = db.connect()
    try:
        yield conn
    finally:
        conn.close()


# ------------------------------------------------------------------- CRUD

ENTITY_ROUTES = {
    "courses": "/courses",
    "lecturers": "/lecturers",
    "rooms": "/rooms",
    "student_groups": "/student-groups",
}

for table, route in ENTITY_ROUTES.items():
    def list_route(table=table):
        def handler(conn=Depends(get_conn)):
            return db.list_entities(conn, table)
        return handler

    def create_route(table=table):
        def handler(payload: dict = Body(...), conn=Depends(get_conn)):
            errors = db.create_entity(conn, table, payload)
            if errors:
                raise HTTPException(422, errors)
            return db.list_entities(conn, table)
        return handler

    def update_route(table=table):
        def handler(pk: str, payload: dict = Body(...), conn=Depends(get_conn)):
            errors = db.update_entity(conn, table, pk, payload)
            if errors:
                raise HTTPException(422, errors)
            return db.list_entities(conn, table)
        return handler

    app.get(route)(list_route())
    app.post(route, status_code=201)(create_route())
    app.put(route + "/{pk}")(update_route())


@app.delete("/{table}/{pk}")
def delete_row(table: str, pk: str, conn=Depends(get_conn)):
    table = {"student-groups": "student_groups"}.get(table, table)
    deleted = db.delete_entity(conn, table, pk)
    if not deleted:
        raise HTTPException(404, "Data tidak ditemukan")
    return {"deleted": deleted}


# --------------------------------------------------------------- scheduler

def _silent(func, *args):
    with redirect_stdout(io.StringIO()):
        return func(*args)


@app.post("/schedule/run")
def run_schedule(conn=Depends(get_conn)):
    """Solve with the CP-SAT engine (30s cap) and persist the result."""
    scheduler = CourseScheduler(SchedulerData(conn=conn))
    result = _silent(scheduler.schedule)
    run_id = db.save_run(conn, result)
    return {
        "run_id": run_id,
        "status": result.status,
        "solve_time": result.solve_time,
        "message": result.message,
        "schedule": result.schedule,
        "dropped": result.dropped,
    }


@app.get("/schedule/latest")
def latest_schedule(conn=Depends(get_conn)):
    latest = db.load_latest(conn)
    if latest is None:
        raise HTTPException(404, "Belum ada jadwal tersimpan, jalankan POST /schedule/run")
    return latest


@app.post("/schedule/validate")
def validate_latest(conn=Depends(get_conn)):
    """Re-validate the latest run — never trust the solver output."""
    latest = db.load_latest(conn)
    if latest is None:
        raise HTTPException(404, "Belum ada jadwal tersimpan, jalankan POST /schedule/run")
    validator = ScheduleValidator(SchedulerData(conn=conn), latest["schedule"],
                                  latest["dropped"])
    ok = _silent(validator.validate)
    return {"run_id": latest["id"], "valid": ok, "errors": validator.errors}


def _entry_time(data, start_slot: int, end_slot: int) -> str:
    slots = data.time_slots
    start = slots[start_slot - 1].start
    if end_slot <= len(slots):
        return f"{start}-{slots[end_slot - 1].end}"
    last = slots[-1]
    step = datetime.strptime(last.end, "%H:%M") - datetime.strptime(last.start, "%H:%M")
    end = datetime.strptime(last.end, "%H:%M") + step * (end_slot - len(slots))
    return f"{start}-{end.strftime('%H:%M')}"


def _latest_data(conn):
    latest = db.load_latest(conn)
    if latest is None:
        raise HTTPException(404, "Belum ada jadwal tersimpan. Jalankan POST /schedule/run")
    return latest, SchedulerData(conn=conn)


def _apply_swap(data, entries, source_id, target_id):
    source = next((e for e in entries if e["course_id"] == source_id), None)
    target = next((e for e in entries if e["course_id"] == target_id), None)
    if source is None or target is None:
        raise HTTPException(404, "Blok tidak ditemukan di jadwal terbaru")

    for key in ("day", "room", "start_slot", "end_slot"):
        source[key], target[key] = target[key], source[key]
    for entry in (source, target):
        entry["time"] = _entry_time(data, entry["start_slot"], entry["end_slot"])


def _apply_move(data, entries, course_id, day, room, start_slot):
    if not course_id or not day or not room:
        raise HTTPException(422, "course_id, day, dan room wajib diisi")
    if day not in DAYS:
        raise HTTPException(422, f"Hari tidak valid: {day}")
    if not isinstance(start_slot, int) or not 1 <= start_slot <= 9:
        raise HTTPException(422, "start_slot harus antara 1 dan 9")

    entry = next((e for e in entries if e["course_id"] == course_id), None)
    if entry is None:
        raise HTTPException(404, "Blok tidak ditemukan di jadwal terbaru")

    credits = data.course_dict[course_id].credits
    end_slot = start_slot + credits - 1

    entry["day"] = day
    entry["room"] = room
    entry["start_slot"] = start_slot
    entry["end_slot"] = end_slot
    entry["time"] = _entry_time(data, start_slot, end_slot)


def _commit_schedule(conn, latest, entries):
    db.replace_schedule_entries(conn, latest["id"], entries)


def _run_response(latest, entries):
    return {"run_id": latest["id"], "status": latest["status"],
            "schedule": entries, "dropped": latest["dropped"]}


@app.post("/schedule/swap")
def swap_blocks(payload: dict = Body(...), conn=Depends(get_conn)):
    """Tukar penempatan penuh dua blok: ruang, hari, slot, dan jam.

    Perubahan selalu disimpan. Bentrok dihitung setelahnya oleh /diagnose.
    Menjalankan /schedule/run mengembalikan jadwal hasil solver.
    """
    source_id = payload.get("source_course_id")
    target_id = payload.get("target_course_id")
    if not source_id or not target_id:
        raise HTTPException(422, "source_course_id dan target_course_id wajib diisi")
    if source_id == target_id:
        raise HTTPException(422, "Pilih dua blok yang berbeda")

    latest, data = _latest_data(conn)
    entries = latest["schedule"]
    _apply_swap(data, entries, source_id, target_id)
    _commit_schedule(conn, latest, entries)
    return _run_response(latest, entries)


@app.post("/schedule/move")
def move_block(payload: dict = Body(...), conn=Depends(get_conn)):
    """Pindahkan satu blok ke hari, ruang, dan slot awal tertentu.

    Perubahan selalu disimpan. Bentrok dihitung setelahnya oleh /diagnose.
    """
    latest, data = _latest_data(conn)
    entries = latest["schedule"]
    _apply_move(data, entries, payload.get("course_id"), payload.get("day"),
                payload.get("room"), payload.get("start_slot"))
    _commit_schedule(conn, latest, entries)
    return _run_response(latest, entries)


@app.get("/lecturers/{lecturer_id}/availability")
def get_lecturer_availability(lecturer_id: str, conn=Depends(get_conn)):
    if db._check_fk(conn, "lecturers", lecturer_id, "dosen"):
        raise HTTPException(404, "Dosen tidak ditemukan")
    av = {}
    for r in conn.execute(
            "SELECT day, slot FROM lecturer_availability "
            "WHERE lecturer_id = ? ORDER BY day, slot", (lecturer_id,)):
        av.setdefault(r["day"], []).append(r["slot"])
    return {"lecturer_id": lecturer_id, "availability": av}

@app.put("/lecturers/{lecturer_id}/availability")
def set_lecturer_availability(lecturer_id: str, payload: dict = Body(...),
                              conn=Depends(get_conn)):
    errors = db.set_availability(conn, lecturer_id,
                                 payload.get("availability") or {})
    if errors:
        raise HTTPException(422, errors)
    return {"lecturer_id": lecturer_id,
            "availability": payload.get("availability") or {}}

# ----------------------------------------------------------- enrollments

@app.get("/enrollments")
def list_enrollments(conn=Depends(get_conn)):
    return [dict(r) for r in conn.execute(
        "SELECT ce.course_id, c.name as course_name, ce.group_id, sg.program, sg.cohort "
        "FROM course_enrollments ce "
        "JOIN courses c ON ce.course_id = c.id "
        "LEFT JOIN student_groups sg ON ce.group_id = sg.id "
        "ORDER BY ce.course_id, ce.group_id")]

@app.post("/enrollments", status_code=201)
def create_enrollment(payload: dict = Body(...), conn=Depends(get_conn)):
    course_id = payload.get("course_id")
    group_id = payload.get("group_id")
    if not course_id:
        raise HTTPException(422, ["course_id wajib diisi"])
    if db._check_fk(conn, "courses", course_id, "mata kuliah"):
        raise HTTPException(404, "Mata kuliah tidak ditemukan")
    if group_id and db._check_fk(conn, "student_groups", group_id, "kelompok mahasiswa"):
        raise HTTPException(404, "Kelompok mahasiswa tidak ditemukan")
    try:
        conn.execute("INSERT INTO course_enrollments (course_id, group_id) VALUES (?, ?)",
                     (course_id, group_id))
        conn.commit()
    except sqlite3.IntegrityError:
        raise HTTPException(422, ["Enrollment sudah ada"])
    return list_enrollments(conn)

@app.delete("/enrollments/{course_id}/{group_id}")
def delete_enrollment(course_id: str, group_id: str, conn=Depends(get_conn)):
    cur = conn.execute("DELETE FROM course_enrollments WHERE course_id = ? AND group_id = ?",
                       (course_id, group_id))
    conn.commit()
    if cur.rowcount == 0:
        raise HTTPException(404, "Enrollment tidak ditemukan")
    return {"deleted": True}

@app.get("/assignments")
def list_assignments(conn=Depends(get_conn)):
    return [dict(r) for r in conn.execute(
        "SELECT ta.course_id, c.name as course_name, ta.lecturer_id, l.name as lecturer_name "
        "FROM teaching_assignments ta "
        "JOIN courses c ON ta.course_id = c.id "
        "JOIN lecturers l ON ta.lecturer_id = l.id "
        "ORDER BY ta.course_id, ta.lecturer_id")]

@app.post("/assignments", status_code=201)
def create_assignment(payload: dict = Body(...), conn=Depends(get_conn)):
    course_id = payload.get("course_id")
    lecturer_id = payload.get("lecturer_id")
    if not course_id or not lecturer_id:
        raise HTTPException(422, ["course_id dan lecturer_id wajib diisi"])
    if db._check_fk(conn, "courses", course_id, "mata kuliah"):
        raise HTTPException(404, "Mata kuliah tidak ditemukan")
    if db._check_fk(conn, "lecturers", lecturer_id, "dosen"):
        raise HTTPException(404, "Dosen tidak ditemukan")
    try:
        conn.execute("INSERT INTO teaching_assignments (course_id, lecturer_id) VALUES (?, ?)",
                     (course_id, lecturer_id))
        conn.commit()
    except sqlite3.IntegrityError:
        raise HTTPException(422, ["Penugasan sudah ada"])
    return list_assignments(conn)

@app.delete("/assignments/{course_id}/{lecturer_id}")
def delete_assignment(course_id: str, lecturer_id: str, conn=Depends(get_conn)):
    cur = conn.execute("DELETE FROM teaching_assignments WHERE course_id = ? AND lecturer_id = ?",
                       (course_id, lecturer_id))
    conn.commit()
    if cur.rowcount == 0:
        raise HTTPException(404, "Penugasan tidak ditemukan")
    return {"deleted": True}


@app.put("/courses/{course_id}/enrollment")
def set_course_enrollment(course_id: str, payload: dict = Body(...), conn=Depends(get_conn)):
    """Replace lecturers and student groups linked to one course, atomically."""
    lecturers = list(dict.fromkeys(
        str(x) for x in (payload.get("lecturer_ids") or []) if x))
    groups = list(dict.fromkeys(
        None if g in ("", None, "null") else str(g)
        for g in (payload.get("group_ids") or [])))
    if db._check_fk(conn, "courses", course_id, "mata kuliah"):
        raise HTTPException(404, "Mata kuliah tidak ditemukan")
    for lecturer_id in lecturers:
        if db._check_fk(conn, "lecturers", lecturer_id, "dosen"):
            raise HTTPException(404, "Dosen tidak ditemukan")
    for group_id in groups:
        if group_id is not None and db._check_fk(
                conn, "student_groups", group_id, "kelompok mahasiswa"):
            raise HTTPException(404, "Kelompok mahasiswa tidak ditemukan")
    try:
        with conn:
            conn.execute("DELETE FROM course_enrollments WHERE course_id = ?", (course_id,))
            conn.executemany(
                "INSERT INTO course_enrollments (course_id, group_id) VALUES (?, ?)",
                [(course_id, g) for g in groups])
            conn.execute("DELETE FROM teaching_assignments WHERE course_id = ?", (course_id,))
            conn.executemany(
                "INSERT INTO teaching_assignments (course_id, lecturer_id) VALUES (?, ?)",
                [(course_id, l) for l in lecturers])
    except sqlite3.IntegrityError as exc:
        raise HTTPException(422, str(exc))
    return {"course_id": course_id, "lecturer_ids": lecturers, "group_ids": groups}


@app.get("/diagnose")
def diagnose(conn=Depends(get_conn)):
    """Dropped-course cards plus hard-constraint conflicts in the latest schedule."""
    latest = db.load_latest(conn)
    if latest is None:
        raise HTTPException(404, "Belum ada jadwal tersimpan, jalankan POST /schedule/run")
    data = SchedulerData(conn=conn)
    scheduler = CourseScheduler(data)
    if latest["dropped"]:
        items = _silent(scheduler.diagnose_dropped, latest["dropped"])
    elif latest["status"] in ("INFEASIBLE", "UNKNOWN"):
        items = [{"finding": f} for f in _silent(scheduler.diagnose)]
    else:
        items = []
    validator = ScheduleValidator(data, latest["schedule"], latest["dropped"])
    return {"run_id": latest["id"], "status": latest["status"],
            "items": items, "conflicts": validator.conflicts()}


# Phase 5: static GUI (design first, data wiring later).
# Mounted LAST so "/" catch-all doesn't shadow the API routes above.
app.mount("/", StaticFiles(directory=Path(__file__).parent / "static",
                           html=True), name="static")
