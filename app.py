import sqlite3
import json
import enrollment
from dotenv import load_dotenv
from werkzeug.exceptions import HTTPException
from flask import Flask, render_template, request, redirect, session, flash, Response, jsonify
import os
import secrets
from contextlib import closing
from datetime import datetime, timedelta
from functools import wraps, lru_cache
import time
import hmac
from cryptography.fernet import Fernet
from flask import abort
from flask_wtf.csrf import CSRFProtect
from ballot import initialize, record_vote, Rejected, migrate_vectors
from face import extract_face
from werkzeug.security import generate_password_hash, check_password_hash

app = Flask(__name__)
load_dotenv(os.path.join(app.root_path, ".env"))
app.config["SESSION_COOKIE_SECURE"] = os.getenv("VOTING_HTTPS") == "1"
if os.getenv("VOTING_TRUST_CADDY") == "1":
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)
app.secret_key = os.getenv("FLASK_SECRET_KEY") or secrets.token_hex(32)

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


@app.errorhandler(HTTPException)
def http_error(error):
    response = error.get_response()
    if request.path.startswith("/api/"):
        response.data = json.dumps({"error": error.name})
        response.mimetype = "application/json"
    else:
        response.set_data(render_template("error.html", code=error.code, title=error.name,
                                          retry=response.headers.get("Retry-After")))
    return response


def per_minute(limit):
    """A tighter per-account quota plus a larger shared network ceiling."""
    def decorate(view):
        @wraps(view)
        def limited(*args, **kwargs):
            if request.method != "POST":
                return view(*args, **kwargs)
            now = int(time.time())
            if view.__name__ == "login":
                subject = request.form.get("username", "").strip().casefold()
            elif view.__name__ == "register":
                subject = request.form.get("roll", "").strip().upper()
            else:
                subject = session.get("user") or session.get("ticket", "")
            buckets = [("network", request.remote_addr or "unknown", 180),
                       ("account", subject, limit)]
            retry = 0
            with closing(get_db_connection()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                salt = db.execute("SELECT value FROM settings WHERE key='limit_salt'").fetchone()[0]
                db.execute("DELETE FROM request_limits WHERE expires<=?", (now,))
                for scope, identifier, ceiling in buckets:
                    key = (view.__name__ + scope,
                           hmac.digest(salt.encode(), identifier.encode(), "sha256").hex())
                    db.execute("""INSERT INTO request_limits VALUES(?,?,?,1)
                                ON CONFLICT(endpoint, client) DO UPDATE SET hits=hits+1""",
                               (*key, now + 60))
                    hits, expires = db.execute(
                        "SELECT hits, expires FROM request_limits WHERE endpoint=? AND client=?",
                        key).fetchone()
                    if hits > ceiling:
                        retry = expires - now
                        break
            if retry:
                from werkzeug.exceptions import TooManyRequests
                raise TooManyRequests(retry_after=retry)
            return view(*args, **kwargs)
        return limited
    return decorate


@lru_cache(maxsize=1)
def _cipher(key):
    return Fernet(key.encode("ascii"))


def vector_cipher():
    key = os.environ.get("VOTING_VECTOR_KEY")
    if not key:
        raise ValueError("Set VOTING_VECTOR_KEY before voting")
    return _cipher(key)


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
    enrollment.initialize(conn)
    cursor.execute("""CREATE TABLE IF NOT EXISTS archives (
        id INTEGER PRIMARY KEY, title TEXT NOT NULL, deadline TEXT NOT NULL, totals TEXT NOT NULL)""")
    cursor.execute("""CREATE TABLE IF NOT EXISTS archived_receipts (
        election INTEGER, username TEXT, receipt TEXT, PRIMARY KEY(election,username))""")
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
    cursor.execute("INSERT OR IGNORE INTO settings VALUES ('election_name','Campus elections')")
    cursor.execute("INSERT OR IGNORE INTO settings VALUES ('election_id','1')")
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

        return start_verification(username, firstname, lastname, password)
    return render_template("register.html")


def enrolled(db, user):
    return db.execute("SELECT 1 FROM students WHERE username=?", (user,)).fetchone() is not None


def start_verification(username, first=None, last=None, password=None):
    try:
        roll, email = enrollment.identity(request.form.get("roll", ""), request.form.get("email", ""))
    except ValueError as error:
        flash(str(error), "error")
        return redirect(request.path)
    with closing(get_db_connection()) as db:
        if password and db.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
            flash("Choose another username or sign in to verify your existing account.", "error")
            return redirect("/register")
        hashed = generate_password_hash(password) if password else None
        try:
            ticket = enrollment.issue(db, app.secret_key, roll, email, username, first, last, hashed)
        except (OSError, RuntimeError, ValueError):
            return render_template("error.html", code=503, title="Email delivery unavailable",
                                   detail="Ask the election administrator to check email delivery, then try again."), 503
    if not ticket:
        flash("Check your roll number and college email or contact the election administrator.", "error")
        return redirect(request.path)
    session.clear()
    session["ticket"] = ticket
    return redirect("/verify_otp")


@app.route("/enroll", methods=["GET", "POST"])
@per_minute(3)
def enroll():
    user = session.get("user")
    if not user or user == "admin":
        return redirect("/")
    if request.method == "POST":
        return start_verification(user)
    return render_template("register.html", existing=True)


@app.route("/verify_otp", methods=["GET", "POST"])
@per_minute(5)
def verify_otp():
    ticket = session.get("ticket")
    if not ticket:
        return redirect("/")
    if request.method == "POST":
        with closing(get_db_connection()) as db:
            try:
                result = enrollment.verify(db, app.secret_key, ticket, request.form.get("otp", "").strip())
            except (sqlite3.IntegrityError, ValueError):
                result = "expired"
        if result == "incorrect":
            flash("Incorrect code. Please try again.", "error")
        else:
            session.clear()
            if result == "verified":
                flash("Student account verified. Sign in to continue.", "success")
            else:
                flash("This code is no longer valid. Start verification again.", "error")
            return redirect("/")
    return render_template("verify_otp.html")


@app.post("/admin/students")
def students():
    if session.get("user") != "admin":
        abort(403)
    try:
        rows = []
        for line in request.form.get("roster", "").splitlines():
            if line.strip():
                roll, email = line.split(",")
                rows.append(enrollment.identity(roll, email))
        if not 1 <= len(rows) <= 2000:
            raise ValueError()
        with closing(get_db_connection()) as db, db:
            db.executemany("INSERT INTO students(roll,email) VALUES(?,?)", rows)
    except (ValueError, sqlite3.IntegrityError):
        flash("No students added. Check the format and remove duplicate rolls or emails.", "error")
    else:
        flash(f"Added {len(rows)} eligible students.", "success")
    return redirect("/admin")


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

def election(db):
    return dict(db.execute("SELECT key,value FROM settings WHERE key IN ('election_id','election_name')"))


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
    if not enrolled(conn, session["user"]):
        conn.close()
        return redirect("/enroll")
    conn.execute("BEGIN")
    current = election(conn)
    candidates = cursor.execute("SELECT id,name,avatar_file FROM candidates").fetchall()
    user_info = cursor.execute("SELECT voted FROM users WHERE username=?", (session["user"],)).fetchone()
    is_open = is_voting_open(conn)
    conn.close()
    
    has_voted = user_info["voted"] == 1 if user_info else False
    if is_open and not has_voted:
        try:
            vector_cipher()
        except ValueError:
            abort(503)
    return render_template("vote.html", current=current, candidates=candidates, has_voted=has_voted, is_open=is_open)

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
        if not enrolled(conn, user):
            return redirect("/enroll")
        round_id = request.form.get("election_id")
        if election(conn)["election_id"] != round_id:
            abort(409)
        if not is_voting_open(conn):
            return redirect("/results")
        if conn.execute("SELECT 1 FROM participation WHERE username=?", (user,)).fetchone():
            flash("Your vote has already been recorded.", "error")
            return redirect("/vote")
        try:
            cipher = vector_cipher()
        except ValueError:
            abort(503, "Voting unavailable. Ask the administrator to check the biometric key.")
        try:
            record_vote(conn, user, candidate, request.form.get("voter_photo"), cipher=cipher,
                        extract=extract_face, threshold=0.4,
                        voting_open=lambda db: (is_voting_open(db) and
                                                election(db)["election_id"] == round_id and
                                                enrolled(db, user)))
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
        if request.args.get("round"):
            row = conn.execute("SELECT receipt AS receipt_id FROM archived_receipts WHERE username=? AND election=?",
                               (session.get("user"), request.args["round"])).fetchone()
        else:
            row = conn.execute("SELECT receipt AS receipt_id FROM participation WHERE username=?",
                               (session.get("user"),)).fetchone()
    return render_template("receipt.html", log=row) if row else redirect("/")


@app.get("/api/results")
@app.get("/results")
def results():
    with closing(get_db_connection()) as conn:
        conn.execute("BEGIN")
        archives = conn.execute("""SELECT a.id, a.title, a.deadline, r.username IS NOT NULL AS participated
                FROM archives a LEFT JOIN archived_receipts r ON a.id=r.election AND r.username=?
                ORDER BY a.id DESC""", (session.get("user"),)).fetchall()
        if request.args.get("round"):
            past = conn.execute("SELECT * FROM archives WHERE id=?", (request.args["round"],)).fetchone()
            if not past:
                abort(404)
            opened = False
            title, rows = past["title"], json.loads(past["totals"])
        else:
            opened = is_voting_open(conn)
            title = election(conn)["election_name"]
            rows = [] if opened else [dict(r) for r in conn.execute(
                "SELECT name, votes FROM candidates ORDER BY votes DESC, name")]
    if request.path == "/api/results":
        return (jsonify(error="Voting still open"), 403) if opened else jsonify(rows)
    return render_template("results.html", results=rows, opened=opened, title=title, archives=archives)


@app.get("/logout")
def logout():
    session.clear()
    return redirect("/")


@app.get("/admin")
def admin():
    if session.get("user") != "admin":
        return redirect("/")
    with closing(get_db_connection()) as conn:
        conn.execute("BEGIN")
        total, verified = conn.execute("SELECT count(*), count(username) FROM students").fetchone()
        verified_votes = conn.execute("SELECT count(*) FROM participation JOIN students USING(username)").fetchone()[0]
        candidates = conn.execute("SELECT id,name,avatar_file FROM candidates").fetchall()
        count = conn.execute("SELECT COUNT(*) FROM participation").fetchone()[0]
        try:
            vector_cipher()
        except ValueError:
            flash("Voting is paused. Configure VOTING_VECTOR_KEY on the server.", "error")
        if not os.getenv("SMTP_HOST") or not os.getenv("SMTP_FROM"):
            flash("Email setup required. Set SMTP_HOST and SMTP_FROM before registration.", "error")
        history = conn.execute("SELECT * FROM deadline_history ORDER BY rowid DESC LIMIT 5").fetchall()
        return render_template("admin.html", candidates=candidates, count=count, history=history,
                               total=total, verified=verified, verified_votes=verified_votes, current=election(conn),
                               deadline=deadline(conn).isoformat(), opened=is_voting_open(conn))


@app.get("/admin/export")
def export_csv():
    if session.get("user") != "admin":
        abort(403)
    with closing(get_db_connection()) as conn:
        count = conn.execute("SELECT COUNT(*) FROM participation").fetchone()[0]
    return Response(f"ballots_cast\n{count}\n", mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=turnout.csv"})


@app.post("/admin/next")
def next_election():
    if session.get("user") != "admin":
        abort(403)
    title = request.form.get("title", "").strip()
    names = [n.strip() for n in request.form.get("candidates", "").splitlines() if n.strip()]
    try:
        end = datetime.fromisoformat(request.form.get("deadline", ""))
    except ValueError:
        abort(400)
    if (not 1 <= len(title) <= 80 or end.tzinfo or end <= datetime.now()
            or not 2 <= len(names) <= 100 or any(len(n)>80 for n in names)
            or len({n.casefold() for n in names}) != len(names) or not request.form.get("confirm")):
        abort(400)
    with closing(get_db_connection()) as db, db:
        db.execute("PRAGMA secure_delete=ON")
        db.execute("BEGIN IMMEDIATE")
        current = election(db)
        if is_voting_open(db) or request.form.get("election_id") != current["election_id"]:
            abort(409)
        number = int(current["election_id"])
        totals = [dict(row) for row in db.execute("SELECT name,votes FROM candidates ORDER BY votes DESC,name")]
        db.execute("INSERT INTO archives VALUES(?,?,?,?)",
                   (number, current["election_name"], deadline(db).isoformat(), json.dumps(totals)))
        db.execute("INSERT INTO archived_receipts SELECT ?,username,receipt FROM participation", (number,))
        db.execute("DELETE FROM participation")
        db.execute("DELETE FROM candidates")
        db.execute("DELETE FROM deadline_history")
        db.execute("UPDATE users SET voted=0")
        db.executemany("INSERT INTO candidates(name) VALUES(?)", [(name,) for name in names])
        db.executemany("UPDATE settings SET value=? WHERE key=?",
                       [(title, "election_name"), (str(number+1), "election_id"), (end.isoformat(), "election_deadline")])
    from ballot import clear_cache
    clear_cache()
    flash("Previous results archived. The new election is open.", "success")
    return redirect("/admin")


@app.post("/admin/settings/deadline")
@app.post("/admin/candidate/add")
@app.post("/admin/candidate/delete/<int:cid>")
def configure_election(cid=None):
    if session.get("user") != "admin":
        abort(403)
    with closing(get_db_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if request.form.get("election_id") != election(conn)["election_id"]:
            abort(409)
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
