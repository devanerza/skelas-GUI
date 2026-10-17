"""
Phase 4: SQLite data layer tests (TASKS.md 4.1 + 4.2).

Gate: seed.py populates the DB and the engine suite passes against it.

Run: python tests/test_db.py
"""
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src import db
from src.data_loader import SchedulerData


def make_conn() -> "sqlite3.Connection":
    tmp = Path(tempfile.mkdtemp(prefix="skelas_test_")) / "test.db"
    conn = db.connect(tmp)
    import seed
    seed.seed(conn)
    return conn


class TestCrud(unittest.TestCase):
    def setUp(self):
        self.conn = make_conn()

    def tearDown(self):
        self.conn.close()

    def test_create_and_delete_lecturer(self):
        errs = db.create_entity(
            self.conn, "lecturers", {"id": "D999", "name": "Dr. Uji"})
        self.assertEqual(errs, [])
        self.assertIsNotNone(self.conn.execute(
            "SELECT 1 FROM lecturers WHERE id = 'D999'").fetchone())
        self.assertEqual(db.delete_entity(self.conn, "lecturers", "D999"), 1)
        self.assertEqual(db.delete_entity(self.conn, "lecturers", "D999"), 0)

    def test_create_validation_errors_in_bahasa(self):
        errs = db.create_entity(
            self.conn, "courses",
            {"id": "X1", "code": "X1", "name": "X", "credits": 9,
             "curriculum_semester": 3, "room_type_required": "CLASSROOM"})
        self.assertTrue(any("2-4" in e for e in errs), errs)
        errs = db.create_entity(
            self.conn, "courses", {"id": "X2", "code": "X2", "name": ""})
        self.assertTrue(any("wajib diisi" in e for e in errs), errs)

    def test_duplicate_pk_rejected(self):
        errs = db.create_entity(
            self.conn, "lecturers", {"id": "D001", "name": "Duplikat"})
        self.assertTrue(errs and "integritas" in errs[0])

    def test_assignment_requires_existing_fk(self):
        errs = db.add_assignment(self.conn, "COURSE-NOT-THERE", ["D001"])
        self.assertTrue(errs and "tidak ditemukan" in errs[0])


class TestSchedulePersistence(unittest.TestCase):
    def setUp(self):
        self.conn = make_conn()

    def tearDown(self):
        self.conn.close()

    def test_save_and_load_roundtrip(self):
        from src.scheduler import CourseScheduler

        result = CourseScheduler(SchedulerData(conn=self.conn)).schedule()
        run_id = db.save_run(self.conn, result)
        self.assertGreater(run_id, 0)

        latest = db.load_latest(self.conn)
        self.assertEqual(latest["id"], run_id)
        self.assertEqual(latest["status"], result.status)
        self.assertEqual(len(latest["schedule"]), len(result.schedule))
        self.assertEqual(len(latest["dropped"]), len(result.dropped or []))

        # entries decode back to the same shape the engine produced
        for got, want in zip(latest["schedule"], result.schedule):
            self.assertEqual(got["course_id"], want["course_id"])
            self.assertEqual(got["day"], want["day"])
            self.assertEqual(got["start_slot"], want["start_slot"])
            self.assertEqual(got["student_groups"], want.get("student_groups"))
            self.assertEqual(got["lecturer_ids"], want.get("lecturer_ids"))

    def test_load_latest_empty(self):
        self.assertIsNone(db.load_latest(self.conn))


if __name__ == "__main__":
    unittest.main(verbosity=2)
