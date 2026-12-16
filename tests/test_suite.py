import tempfile, unittest
from pathlib import Path
from src.database import InstahyreDatabase

class TestInstahyre(unittest.TestCase):
    def test_db_and_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = InstahyreDatabase(Path(tmp) / "ih.db")
            db.record_job("j1", "AI Engineer", "ProductCo", "https://instahyre.com/1", "applied", match_score=88)
            self.assertTrue(db.is_job_seen("j1"))
            ok, cnt = db.can_apply_today(1)
            self.assertFalse(ok)
            self.assertEqual(cnt, 1)

if __name__ == "__main__":
    unittest.main()
