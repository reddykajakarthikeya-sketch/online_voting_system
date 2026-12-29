"""Active election transactions. Use a dedicated SQLite connection per request."""
import math
import numpy as np
from functools import lru_cache
from itertools import islice
from time import monotonic
from cryptography.fernet import InvalidToken
import secrets
import struct


class Rejected(Exception):
    pass


def initialize(conn):
    """Run on a fresh election database after creating users and candidates."""
    conn.execute("""CREATE TABLE IF NOT EXISTS participation (
        username TEXT PRIMARY KEY NOT NULL,
        receipt TEXT UNIQUE NOT NULL,
        face_vector BLOB NOT NULL
    )""")


def migrate_vectors(conn, cipher):
    """Upgrade old v2 rows in one transaction, validating encrypted rows too."""
    conn.execute("BEGIN IMMEDIATE")
    with conn:
        count = 0
        for user, data in conn.execute("SELECT username, face_vector FROM participation").fetchall():
            if len(data) == struct.calcsize("<128d"):
                normalize(struct.unpack("<128d", data))
                conn.execute("UPDATE participation SET face_vector=? WHERE username=?",
                             (cipher.encrypt(data), user))
                count += 1
            else:
                unpack_vector(cipher, data)
        return count


def unpack_vector(cipher, data):
    try:
        return normalize(struct.unpack("<128d", cipher.decrypt(data)))
    except (InvalidToken, ValueError, struct.error) as exc:
        raise Rejected("Stored verification data unavailable. Contact the administrator.") from exc


def normalize(values):
    vector = tuple(float(v) for v in values)
    length = math.hypot(*vector)
    if len(vector) != 128 or not math.isfinite(length) or length == 0:
        raise ValueError("Invalid Facenet vector")
    return tuple(v / length for v in vector)


@lru_cache(maxsize=64)
def _block(cipher, tokens, interval):
    # Exact encrypted input (including order) and key identity determine reuse.
    return np.asarray([unpack_vector(cipher, token) for token in tokens], dtype=np.float64)


def clear_cache():
    _block.cache_clear()


def check_duplicate(db, cipher, vector, threshold):
    # Keep encrypted rows on disk. Avoid decrypting unchanged full blocks on each vote.
    rows = iter(db.execute("SELECT face_vector FROM participation ORDER BY rowid"))
    cutoff = 1.0 - threshold
    interval = int(monotonic() // 300)
    while tokens := tuple(row[0] for row in islice(rows, 128)):
        if len(tokens) == 128:
            matrix = _block(cipher, tokens, interval)
        else:
            matrix = np.asarray([unpack_vector(cipher, item) for item in tokens])
        if np.any(np.einsum("ij,j->i", matrix, vector) >= cutoff):
            raise Rejected("Duplicate face")


def record_vote(conn, username, candidate_id, photo, *, cipher, extract, voting_open, threshold):
    """extract returns a single validated Facenet embedding or raises.
    voting_open must check the current election status using conn.
    threshold is the configured maximum cosine distance for a duplicate.
    """
    if conn.in_transaction:
        raise ValueError("Requires an idle connection")
    if not 0 < threshold < 1:
        raise ValueError("Invalid distance threshold")
    if not photo:
        raise Rejected("Photo required")
    try:
        vector = normalize(extract(photo))
    except Exception as exc:
        raise Rejected("Verification unavailable") from exc

    conn.execute("BEGIN IMMEDIATE")
    try:
        if not voting_open(conn):
            raise Rejected("Voting closed")
        changed = conn.execute(
            "UPDATE users SET voted=1 WHERE username=? AND voted=0", (username,)
        )
        if changed.rowcount != 1:
            raise Rejected("Ineligible or already voted")
        check_duplicate(conn, cipher, vector, threshold)
        receipt = secrets.token_hex(16)
        conn.execute("INSERT INTO participation VALUES (?,?,?)",
                     (username, receipt, cipher.encrypt(struct.pack("<128d", *vector))))
        updated = conn.execute(
            "UPDATE candidates SET votes=votes+1 WHERE id=?", (candidate_id,)
        )
        if updated.rowcount != 1:
            raise Rejected("Unknown candidate")
        if not voting_open(conn):
            raise Rejected("Voting closed")
        conn.commit()
        return receipt
    except BaseException:
        conn.rollback()
        raise
