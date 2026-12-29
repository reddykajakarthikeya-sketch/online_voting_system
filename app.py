import sqlite3
from flask import Flask, render_template, request, redirect, session, flash, Response, jsonify
import os
import secrets
from contextlib import closing
from datetime import datetime, timedelta
from functools import wraps
import time
import hmac
from cryptography.fernet import Fernet
from flask import abort
from flask_wtf.csrf import CSRFProtect
from ballot import initialize, record_vote, Rejected, migrate_vectors
from face import extract_face
from werkzeug.security import generate_password_hash, check_password_hash

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY", secrets.token_hex(32))

app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'

app.config["MAX_CONTENT_LENGTH"] = 2_000_000
app.config["MAX_FORM_MEMORY_SIZE"] = 2_000_000
CSRFProtect(app)


@app.before_request
def block_legacy_uploads():
    if request.endpoint == "static" and request.view_args:
        filename = request.view_args.get("filename", "")
        if "uploads" in filename.replace(chr(92), "/").lower().split("/"):
            abort(404)


def per_minute(limit):
    """Share fixed-window POST counters across processes using the election DB."""
    def decorate(view):
        @wraps(view)
        def limited(*args, **kwargs):
            if request.method == "POST":
                now = int(time.time())
                # A shared per-database salt keeps literal IP addresses out of the table.
                address = (request.remote_addr or "unknown").encode()
                with closing(get_db_connection()) as db, db:
                    db.execute("BEGIN IMMEDIATE")
                    salt = db.execute("SELECT value FROM settings WHERE key='limit_salt'").fetchone()[0]
                    key = (view.__name__, hmac.digest(salt.encode(), address, "sha256").hex())
                    db.execute("DELETE FROM request_limits WHERE expires <= ?", (now,))
                    db.execute("""INSERT INTO request_limits(endpoint, client, expires, hits)
                                  VALUES(?,?,?,1) ON CONFLICT(endpoint, client)
                                  DO UPDATE SET hits=hits+1""", (*key, now + 60))
                    hits, expires = db.execute(
                        "SELECT hits, expires FROM request_limits WHERE endpoint=? AND client=?",
                        key).fetchone()
                if hits > limit:
                    return "Too many attempts. Try again shortly.", 429, {"Retry-After": str(expires-now)}
            return view(*args, **kwargs)
        return limited
    return decorate


def vector_cipher():
    key = os.environ.get("VOTING_VECTOR_KEY")
    if not key:
        raise ValueError("Set VOTING_VECTOR_KEY before voting")
    return Fernet(key.encode("ascii"))


@app.cli.command("encrypt-vectors")
def encrypt_vectors():
    """Explicitly upgrade existing v2 records after making a protected backup."""
    with closing(get_db_connection()) as db:
        db.execute("PRAGMA secure_delete=ON")
        count = migrate_vectors(db, vector_cipher())
    print(f"Encrypted {count} existing vectors.")


@app.after_request
def add_security_headers(response):
    response.headers['X-Frame-Options'] = 'SAMEORIGIN'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['Cache-Control'] = 'no-store'
    return response

DB_PATH = os.environ.get("VOTING_DB", os.path.join(app.root_path, "election-v2.db"))


def get_db_connection():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    conn = get_db_connection()
    cursor = conn.cursor()
    
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        firstname TEXT NOT NULL,
        lastname TEXT NOT NULL,
        age INTEGER,
        email TEXT,
        gender TEXT,
        username TEXT UNIQUE NOT NULL,
        password TEXT NOT NULL,
        phone_number TEXT UNIQUE,
        otp_code TEXT,
        is_verified INTEGER DEFAULT 0,
        voted INTEGER DEFAULT 0
    )
    ''')
    
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS candidates (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT UNIQUE NOT NULL,
        avatar_file TEXT DEFAULT 'default.png',
        votes INTEGER DEFAULT 0
    )
    ''')
    
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='vote_logs'").fetchone():
        conn.close()
        raise RuntimeError("Use a fresh VOTING_DB for the new election format")
    initialize(conn)
    cursor.execute("""CREATE TABLE IF NOT EXISTS request_limits (
        endpoint TEXT, client TEXT, expires INTEGER NOT NULL, hits INTEGER NOT NULL,
        PRIMARY KEY(endpoint, client))""")
    cursor.execute("CREATE INDEX IF NOT EXISTS request_expiry ON request_limits(expires)")
    cursor.execute("""CREATE TABLE IF NOT EXISTS deadline_history (
        changed_at TEXT NOT NULL, previous TEXT NOT NULL, updated TEXT NOT NULL)""")

    try:
        cursor.execute("ALTER TABLE users ADD COLUMN lastname TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass

    cursor.execute('''
    CREATE TABLE IF NOT EXISTS settings (
        key TEXT PRIMARY KEY,
        value TEXT
    )
    ''')
    
    cursor.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('limit_salt', ?)",
                   (secrets.token_hex(32),))
    initial_end = (datetime.now() + timedelta(days=1)).replace(second=0, microsecond=0)
    cursor.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('election_deadline', ?)",
                   (initial_end.isoformat(),))

    cursor.execute("SELECT COUNT(*) FROM candidates")
    if cursor.fetchone()[0] == 0 and not conn.execute("SELECT 1 FROM participation LIMIT 1").fetchone():
        default_candidates = [
            ("🦁 Saketh", "saketh.png"), 
            ("🚀 Karthikeya", "karthikeya.png"), 
            ("💎 Bhargav", "bhargav.png")
        ]
        cursor.executemany("INSERT INTO candidates (name, avatar_file) VALUES (?, ?)", default_candidates)
        
    admin_password = os.environ.get("VOTING_ADMIN_PASSWORD")
    if admin_password and not conn.execute("SELECT 1 FROM users WHERE username='admin'").fetchone():
        if len(admin_password) < 12:
            conn.close()
            raise RuntimeError("Use at least 12 characters for VOTING_ADMIN_PASSWORD")
        conn.execute("INSERT INTO users(firstname,lastname,username,password,is_verified) "
                     "VALUES ('Admin','System','admin',?,1)", (generate_password_hash(admin_password),))

    conn.commit()
    conn.close()

with app.app_context():
    init_db()

@app.route("/")
def home():
    if "user" in session:
        return redirect("/vote")
    return render_template("login.html")

@app.route("/register", methods=["GET","POST"])
@per_minute(3)
def register():
    if request.method == "POST":
        firstname = request.form.get("firstname", "").strip()
        lastname = request.form.get("lastname", "").strip()
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        
        if not firstname or len(firstname) > 50:
            flash("Please provide a valid first name (1-50 characters).", "error")
            return render_template("register.html")

        if not lastname or len(lastname) > 50:
            flash("Please provide a valid last name (1-50 characters).", "error")
            return render_template("register.html")

        if username.casefold() == "admin":
            flash("Please choose a different username.", "error")
            return render_template("register.html")

        if len(username) < 3 or len(username) > 50:
            flash("Username must be between 3 and 50 characters.", "error")
            return render_template("register.html")

        if not password or len(password) < 6:
            flash("Password must be at least 6 characters.", "error")
            return render_template("register.html")

        hashed_password = generate_password_hash(password)

        conn = get_db_connection()
        cursor = conn.cursor()
        
        try:
            cursor.execute('''
            INSERT INTO users (firstname, lastname, username, password, is_verified)
            VALUES (?,?,?,?,1)
            ''', (firstname, lastname, username, hashed_password))
            conn.commit()
            
            flash("Account successfully created! You may now log in.", "success")
            return redirect("/")
            
        except sqlite3.IntegrityError as e:
            if "username" in str(e).lower():
                flash("Username already exists!", "error")
            else:
                flash("Could not create account.", "error")
        finally:
            conn.close()
    return render_template("register.html")

@app.route("/verify_otp", methods=["GET", "POST"])
def verify_otp():
    if "verify_username" not in session:
        return redirect("/")
    username = session["verify_username"]
    
    if request.method == "POST":
        entered_otp = request.form["otp"]
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT otp_code FROM users WHERE username=?", (username,))
        user = cursor.fetchone()
        
        if user and user["otp_code"] == entered_otp:
            cursor.execute("UPDATE users SET is_verified = 1, otp_code = NULL WHERE username=?", (username,))
            conn.commit()
            conn.close()
            session.pop("verify_username", None)
            flash("Phone number verified successfully! You may now log in.", "success")
            return redirect("/")
        else:
            conn.close()
            flash("Invalid OTP code. Please try again.", "error")
            
    return render_template("verify_otp.html", username=username)

@app.route("/login", methods=["POST"])
@per_minute(5)
def login():
    username = request.form["username"]
    password = request.form["password"]

    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM users WHERE username=?", (username,))
    user = cursor.fetchone()
    conn.close()

    if user and check_password_hash(user["password"], password):
        session.clear()
        session["user"] = username
        if username == "admin":
            return redirect("/admin")
        return redirect("/vote")
    else:
        flash("Invalid Username or Password", "error")
        return redirect("/")

def deadline(conn):
    row = conn.execute("SELECT value FROM settings WHERE key='election_deadline'").fetchone()
    return datetime.fromisoformat(row["value"])


def is_voting_open(conn):
    return datetime.now() < deadline(conn)


@app.route("/api/deadline")
def api_deadline():
    with closing(get_db_connection()) as conn:
        end = deadline(conn)
        return jsonify(deadline=end.astimezone().isoformat(), isOpen=datetime.now() < end)


@app.route("/vote")
def vote():
    if "user" not in session: return redirect("/")
    conn = get_db_connection()
    cursor = conn.cursor()
    if session["user"] == "admin":
        conn.close()
        return redirect("/admin")
    candidates = cursor.execute("SELECT id,name,avatar_file FROM candidates").fetchall()
    user_info = cursor.execute("SELECT voted FROM users WHERE username=?", (session["user"],)).fetchone()
    is_open = is_voting_open(conn)
    conn.close()
    
    has_voted = user_info["voted"] == 1 if user_info else False
    return render_template("vote.html", candidates=candidates, has_voted=has_voted, is_open=is_open)

@app.post("/cast_vote")
@per_minute(5)
def cast_vote():
    user = session.get("user")
    if not user or user == "admin":
        return redirect("/")
    candidate = request.form.get("candidate", type=int)
    if not candidate or not 0 < candidate < 2**63:
        abort(400)
    with closing(get_db_connection()) as conn:
        if not is_voting_open(conn):
            return redirect("/results")
        try:
            cipher = vector_cipher()
        except ValueError:
            abort(503, "Voting unavailable. Ask the administrator to check the biometric key.")
        try:
            record_vote(conn, user, candidate, request.form.get("voter_photo"), cipher=cipher,
                        extract=extract_face, voting_open=is_voting_open, threshold=0.4)
        except Rejected as error:
            flash(str(error), "error")
            return redirect("/vote")
        except sqlite3.OperationalError:
            app.logger.exception("Ballot storage unavailable")
            abort(503)
    return redirect("/receipt")


@app.get("/receipt")
def receipt():
    with closing(get_db_connection()) as conn:
        row = conn.execute("SELECT receipt AS receipt_id FROM participation WHERE username=?",
                           (session.get("user"),)).fetchone()
    return render_template("receipt.html", log=row) if row else redirect("/")


@app.get("/api/results")
@app.get("/results")
def results():
    with closing(get_db_connection()) as conn:
        opened = is_voting_open(conn)
        rows = [] if opened else [dict(r) for r in conn.execute(
            "SELECT name, votes FROM candidates ORDER BY votes DESC, name")]
    if request.path == "/api/results":
        return (jsonify(error="Voting still open"), 403) if opened else jsonify(rows)
    return render_template("results.html", results=rows, opened=opened)


@app.get("/logout")
def logout():
    session.clear()
    return redirect("/")


@app.get("/admin")
def admin():
    if session.get("user") != "admin":
        return redirect("/")
    with closing(get_db_connection()) as conn:
        candidates = conn.execute("SELECT id,name,avatar_file FROM candidates").fetchall()
        count = conn.execute("SELECT COUNT(*) FROM participation").fetchone()[0]
        try:
            vector_cipher()
        except ValueError:
            flash("Voting is paused. Configure VOTING_VECTOR_KEY on the server.", "error")
        history = conn.execute("SELECT * FROM deadline_history ORDER BY rowid DESC LIMIT 5").fetchall()
        return render_template("admin.html", candidates=candidates, count=count, history=history,
                               deadline=deadline(conn).isoformat(), opened=is_voting_open(conn))


@app.get("/admin/export")
def export_csv():
    if session.get("user") != "admin":
        abort(403)
    with closing(get_db_connection()) as conn:
        count = conn.execute("SELECT COUNT(*) FROM participation").fetchone()[0]
    return Response(f"ballots_cast\n{count}\n", mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=turnout.csv"})


@app.post("/admin/settings/deadline")
@app.post("/admin/candidate/add")
@app.post("/admin/candidate/delete/<int:cid>")
def configure_election(cid=None):
    if session.get("user") != "admin":
        abort(403)
    with closing(get_db_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        started = conn.execute("SELECT 1 FROM participation LIMIT 1").fetchone()
        if started and (not is_voting_open(conn) or request.path != "/admin/settings/deadline"):
            abort(409, "The roster is locked after voting starts. Closed elections cannot reopen.")
        if cid is not None:
            if conn.execute("SELECT COUNT(*) FROM candidates").fetchone()[0] <= 1:
                abort(409, "At least one candidate is required.")
            conn.execute("DELETE FROM candidates WHERE id=?", (cid,))
        elif request.path.endswith("/add"):
            name = request.form.get("name", "").strip()
            if not 1 <= len(name) <= 80:
                abort(400)
            try:
                conn.execute("INSERT INTO candidates(name) VALUES (?)", (name,))
            except sqlite3.IntegrityError:
                flash("Candidate name already exists.", "error")
        else:
            try:
                end = datetime.fromisoformat(request.form.get("deadline", ""))
            except ValueError:
                abort(400)
            if end.tzinfo is not None or end <= datetime.now():
                abort(400, "Choose a future time in the server time zone.")
            conn.execute("INSERT INTO deadline_history VALUES (?,?,?)",
                         (datetime.now().isoformat(), deadline(conn).isoformat(), end.isoformat()))
            conn.execute("UPDATE settings SET value=? WHERE key='election_deadline'", (end.isoformat(),))
    return redirect("/admin")


if __name__ == "__main__":
    app.run(port=5000)
