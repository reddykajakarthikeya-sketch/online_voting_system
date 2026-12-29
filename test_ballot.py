import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from pathlib import Path
from ballot import initialize, record_vote, Rejected


class BallotTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'election.db'
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE users(username TEXT PRIMARY KEY, voted INTEGER);
            INSERT INTO users VALUES ('a',0),('b',0);
            CREATE TABLE candidates(id INTEGER PRIMARY KEY, votes INTEGER);
            INSERT INTO candidates VALUES(1,0);
        """)
        initialize(self.db)

    def cast(self, user='a', candidate=1, photo=b'test', db=None, **kwargs):
        opts = dict(extract=lambda p: [1]*128, voting_open=lambda c: True, threshold=.2)
        opts.update(kwargs)
        return record_vote(db or self.db, user, candidate, photo, **opts)

    def counts(self):
        return self.db.execute("""SELECT (SELECT SUM(voted) FROM users),
            (SELECT COUNT(*) FROM participation), (SELECT SUM(votes) FROM candidates)""").fetchone()

    def test_receipt(self):
        receipt = self.cast()
        self.assertEqual(self.counts(), (1,1,1))
        self.assertEqual(self.db.execute("SELECT receipt FROM participation").fetchone(), (receipt,))
        self.assertEqual([r[1] for r in self.db.execute("PRAGMA table_info(participation)")],
                         ['username','receipt','face_vector'])

    def test_verification_failure(self):
        for opts in [dict(photo=None),dict(extract=lambda p: 1/0),
                     dict(extract=lambda p: [float('nan')]*128),dict(extract=lambda p: [])]:
            with self.assertRaises(Rejected):
                self.cast(**opts)
            self.assertEqual(self.counts(), (0,0,0))

    def test_duplicate_face(self):
        self.cast()
        with self.assertRaises(Rejected):
            self.cast('b')
        self.assertEqual(self.counts(), (1,1,1))

    def test_invalid_candidate(self):
        with self.assertRaises(Rejected):
            self.cast(candidate=2)
        self.assertEqual(self.counts(), (0,0,0))

    def test_deadline_during_vote(self):
        checks = iter([True,False])
        with self.assertRaises(Rejected):
            self.cast(voting_open=lambda c: next(checks))
        self.assertEqual(self.counts(), (0,0,0))

    def test_concurrent_requests(self):
        barrier = Barrier(2)
        def attempt(n):
            db = sqlite3.connect(self.path)
            try:
                barrier.wait(timeout=3)
                self.cast(db=db,extract=lambda p: [(-1)**n]*128)
                return 1
            except Rejected:
                return 0
            finally:
                db.close()
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sum(pool.map(attempt,range(2))),1)
        self.assertEqual(self.counts(), (1,1,1))


if __name__ == '__main__':
    unittest.main()
