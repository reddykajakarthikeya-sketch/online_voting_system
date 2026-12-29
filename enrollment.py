"""Roster-based email enrollment. Challenges are bound to the requesting browser."""
from email.message import EmailMessage
import hmac
import os
import re
import secrets
import smtplib
import ssl
import time


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS students(
        roll TEXT PRIMARY KEY, email TEXT NOT NULL UNIQUE,
        username TEXT UNIQUE REFERENCES users(username))""")
    db.execute("""CREATE TABLE IF NOT EXISTS challenges(
        ticket TEXT PRIMARY KEY, roll TEXT NOT NULL, username TEXT NOT NULL,
        first_name TEXT, last_name TEXT, password_hash TEXT,
        digest BLOB NOT NULL, expires INTEGER NOT NULL, attempts INTEGER NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS challenge_expiry ON challenges(expires)")


def identity(roll, email):
    roll, email = roll.strip().upper(), email.strip().lower()
    if not re.fullmatch(r'[A-Z0-9][A-Z0-9/-]{2,31}', roll):
        raise ValueError("Check the roll number.")
    if len(email) > 254 or not re.fullmatch(r'[a-z0-9._+-]+@[a-z0-9.-]+[.][a-z]{2,}', email):
        raise ValueError("Check the college email address.")
    return roll, email


def send_code(address, code):
    host = os.environ.get("SMTP_HOST")
    sender = os.environ.get("SMTP_FROM")
    if not host or not sender:
        raise RuntimeError("Email delivery is not configured")
    message = EmailMessage()
    message["From"], message["To"] = sender, address
    message["Subject"] = "Ballot student verification"
    message.set_content(f"Your verification code is {code}. It expires in 10 minutes. "
                        "Do not share it. If you did not request it, ignore this email.")
    with smtplib.SMTP_SSL(host, int(os.getenv("SMTP_PORT", "465")),
                          context=ssl.create_default_context(), timeout=12) as smtp:
        if os.getenv("SMTP_USER"):
            smtp.login(os.environ["SMTP_USER"], os.environ.get("SMTP_PASSWORD", ""))
        smtp.send_message(message)


def digest(secret, ticket, code):
    return hmac.digest(secret.encode(), (ticket + ":" + code).encode(), "sha256")


def issue(db, secret, roll, email, username, first=None, last=None, password_hash=None):
    approved = db.execute("SELECT email FROM students WHERE roll=? AND email=? AND username IS NULL",
                          (roll, email)).fetchone()
    if not approved:
        return None
    now = int(time.time())
    ticket = secrets.token_urlsafe(32)
    code = f"{secrets.randbelow(1_000_000):06d}"
    with db:
        db.execute("DELETE FROM challenges WHERE expires<=?", (now,))
        db.execute("INSERT INTO challenges VALUES(?,?,?,?,?,?,?,?,5)",
                   (ticket, roll, username, first, last, password_hash,
                    digest(secret, ticket, code), now + 600))
    try:
        send_code(approved[0], code)
    except (OSError, RuntimeError, ValueError):
        with db:
            db.execute("DELETE FROM challenges WHERE ticket=?", (ticket,))
        raise
    return ticket


def verify(db, secret, ticket, code):
    """Resolve the challenge and bind the account in a single transaction."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM challenges WHERE ticket=?", (ticket,)).fetchone()
        if not row or row["expires"] <= time.time() or row["attempts"] <= 0:
            db.execute("DELETE FROM challenges WHERE ticket=?", (ticket,))
            return "expired"
        if not hmac.compare_digest(row["digest"], digest(secret, ticket, code)):
            db.execute("UPDATE challenges SET attempts=attempts-1 WHERE ticket=?", (ticket,))
            return "expired" if row["attempts"] == 1 else "incorrect"
        username, roll = row["username"], row["roll"]
        if row["password_hash"] is not None:
            db.execute("""INSERT INTO users(firstname, lastname, username, password, is_verified)
                          VALUES (?,?,?,?,1)""",
                       (row["first_name"], row["last_name"], username, row["password_hash"]))
        else:
            if not db.execute("UPDATE users SET is_verified=1 WHERE username=?", (username,)).rowcount:
                raise ValueError("Account unavailable")
        if not db.execute("UPDATE students SET username=? WHERE roll=? AND username IS NULL",
                          (username, roll)).rowcount:
            raise ValueError("Registration unavailable")
        db.execute("DELETE FROM challenges WHERE roll=? OR username=?", (roll, username))
        return "verified"
