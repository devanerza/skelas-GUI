"""Structured conflict detection and unblocked drag edits.

Run: python tests/test_conflicts.py
"""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from main import _apply_move, _apply_swap
from src.models import Course, Lecturer, Room, TimeSlot
from validate_schedule import ScheduleValidator

SLOTS = [TimeSlot(i, f"{7 + i:02d}:15", f"{8 + i:02d}:00") for i in range(1, 10)]
COURSES = [
    Course("C1", "MK1", "Course 1", 3, 2, "CLASSROOM"),
    Course("C2", "MK2", "Course 2", 3, 2, "COMPUTER_LAB"),
    Course("C3", "MK3", "Course 3", 5, 3, "CLASSROOM"),
    Course("C4", "MK4", "Course 4", 5, 2, "CLASSROOM"),
]


def make_data(restricted=False):
    return SimpleNamespace(
        courses=COURSES,
        course_dict={c.id: c for c in COURSES},
        rooms=[Room("R1", "Ruang 1", "CLASSROOM", 40),
               Room("R2", "Ruang 2", "COMPUTER_LAB", 40)],
        lecturer_dict={"D1": Lecturer("D1", "Dr. A"),
                       "D2": Lecturer("D2", "Dr. B")},
        get_course_lecturers=lambda cid: ["D1" if cid in ("C1", "C2") else "D2"],
        get_lecturer_availability=lambda lid: (
            {"MONDAY": [1]} if restricted and lid == "D2" else {}),
    )


def entry(cid, room, day, start, end):
    course = next(c for c in COURSES if c.id == cid)
    return {
        "course_id": cid,
        "course_code": course.code,
        "course_name": course.name,
        "lecturer": "D1" if cid in ("C1", "C2") else "D2",
        "lecturer_ids": ["D1" if cid in ("C1", "C2") else "D2"],
        "student_groups": ["IF-3"],
        "room": room,
        "day": day,
        "start_slot": start,
        "end_slot": end,
        "time": f"{SLOTS[start - 1].start}-{SLOTS[min(end, 9) - 1].end}",
    }


class ConflictTests(unittest.TestCase):
    def test_all_hard_constraints_reported(self):
        schedule = [
            entry("C1", "Ruang 1", "MONDAY", 1, 2),
            entry("C2", "Ruang 1", "MONDAY", 1, 2),
            entry("C3", "Ruang 2", "MONDAY", 1, 2),
            entry("C4", "Ruang 2", "MONDAY", 2, 3),
        ]
        validator = ScheduleValidator(make_data(restricted=True), schedule)
        conflicts = validator.conflicts()
        kinds = {f["kind"] for f in conflicts}
        self.assertTrue({"lecturer", "room", "student", "availability",
                         "room_type", "credits"} <= kinds)
        self.assertTrue(all(f["course_ids"] for f in conflicts))
        self.assertEqual(
            validator.errors,
            [f"[{f['kind']}] {f['message']}" for f in conflicts])

    def test_safe_schedule_has_no_conflicts(self):
        schedule = [
            entry("C1", "Ruang 1", "MONDAY", 1, 2),
            entry("C2", "Ruang 2", "TUESDAY", 1, 2),
            entry("C3", "Ruang 1", "WEDNESDAY", 1, 3),
            entry("C4", "Ruang 1", "THURSDAY", 3, 4),
        ]
        self.assertEqual(ScheduleValidator(make_data(), schedule).conflicts(), [])

    def test_swap_and_move_never_reject_conflicts(self):
        entries = [
            entry("C1", "Ruang 1", "MONDAY", 1, 2),
            entry("C3", "Ruang 2", "TUESDAY", 3, 5),
        ]
        data = SimpleNamespace(course_dict={c.id: c for c in COURSES},
                               time_slots=SLOTS)
        _apply_swap(data, entries, "C1", "C3")
        self.assertEqual((entries[0]["start_slot"], entries[0]["end_slot"]), (3, 5))
        self.assertEqual((entries[1]["start_slot"], entries[1]["end_slot"]), (1, 2))

        _apply_move(data, entries, "C1", "MONDAY", "Ruang 2", 9)
        self.assertEqual(entries[0]["course_id"], "C1")
        self.assertEqual((entries[0]["start_slot"], entries[0]["end_slot"]), (9, 10))


if __name__ == "__main__":
    unittest.main()
