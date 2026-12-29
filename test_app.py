import unittest
import os
import tempfile
from cryptography.fernet import Fernet
from datetime import datetime, timedelta
from unittest.mock import patch
from contextlib import closing
from test_ballot import BallotTests  # Include transaction cases in Jenkins discovery.

import jinja2
import py_compile

class OnlineVotingSystemTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = os.path.join(temp.name, 'test.db')
        with patch.dict(os.environ, VOTING_DB=path, VOTING_ADMIN_PASSWORD=''):
            import app as server
            self.server = server
            self.enterContext(patch.object(server, "DB_PATH", path))
            self.enterContext(patch.dict(server.app.config, TESTING=True, WTF_CSRF_ENABLED=False))
            server.init_db()
        self.enterContext(patch.dict(os.environ, VOTING_VECTOR_KEY=Fernet.generate_key().decode()))
        self.client = server.app.test_client()
        self.mail = self.enterContext(patch("enrollment.send_code"))
        with closing(server.get_db_connection()) as db, db:
            db.executemany("INSERT INTO students(roll,email) VALUES(?,?)",
                           [(f"STU{i}",f"demo{i}@college.example") for i in range(10)])

    def test_app_compilation(self):
        """Verify that app.py compiles without syntax errors."""
        res = py_compile.compile('app.py', doraise=True)
        self.assertIsNotNone(res)

    def test_templates_exist_and_render(self):
        """Verify that all core HTML templates exist and parse cleanly."""
        templates = [
            'home.html',
            'login.html',
            'register.html',
            'vote.html',
            'results.html',
            'admin.html',
            'verify_otp.html',
            'receipt.html'
        ]
        env = jinja2.Environment(loader=jinja2.FileSystemLoader('templates'))
        for t in templates:
            with self.subTest(template=t):
                tmpl = env.get_template(t)
                self.assertIsNotNone(tmpl)

    def test_database_schema(self):
        with closing(self.server.get_db_connection()) as db:
            columns = {r[1] for r in db.execute('PRAGMA table_info(participation)')}
            self.assertEqual(columns, {'username', 'receipt', 'face_vector'})
            self.assertFalse(db.execute('PRAGMA table_info(vote_logs)').fetchall())

    def test_full_form_flow(self):
        import re
        self.server.app.config['WTF_CSRF_ENABLED'] = True

        def submit(page, route, **data):
            html = self.client.get(page).data
            token = re.search(rb'name="csrf_token" value="([^"]+)"', html)[1]
            return self.client.post(route, data=dict(data, csrf_token=token.decode()))

        creds = dict(username='demo', password='demo-account')
        self.assertEqual(submit('/register', '/register', firstname='Demo', lastname='Voter',
                                roll='STU1', email='demo1@college.example', **creds).location, '/verify_otp')
        self.assertEqual(submit('/verify_otp','/verify_otp',otp=self.mail.call_args.args[1]).location, '/')
        self.assertEqual(submit('/', '/login', **creds).location, '/vote')
        with patch.object(self.server, 'extract_face', return_value=[1]*128):
            res = submit('/vote', '/cast_vote', election_id='1', candidate=2, voter_photo='frame')
        self.assertEqual(res.location, '/receipt')
        self.assertNotIn(b'Karthikeya', self.client.get('/receipt').data)

    def test_face_processing(self):
        import base64
        import io
        import sys
        from types import SimpleNamespace
        from unittest.mock import Mock
        from PIL import Image
        frame = io.BytesIO()
        Image.new('RGB', (40, 32)).save(frame, 'JPEG')
        photo = 'data:image/jpeg;base64,' + base64.b64encode(frame.getvalue()).decode()
        detect = Mock()
        represent = Mock(return_value=[{'embedding': [1]*128}])
        model = SimpleNamespace(DeepFace=SimpleNamespace(extract_faces=detect, represent=represent))
        with patch.dict(sys.modules, deepface=model):
            for faces in ([], [{}, {}], [{}], [{'is_real': False}]):
                detect.return_value = faces
                with self.assertRaises(ValueError):
                    self.server.extract_face(photo)
            represent.assert_not_called()
            crop = object()
            detect.return_value = [{'is_real': True, 'face': crop}]
            self.assertEqual(self.server.extract_face(photo), [1]*128)
            self.assertTrue(detect.call_args.kwargs['enforce_detection'])
            self.assertTrue(detect.call_args.kwargs['anti_spoofing'])
            self.assertEqual(detect.call_args.kwargs['img_path'].shape, (32, 40, 3))
            self.assertIs(represent.call_args.kwargs['img_path'], crop)

    def test_missing_key(self):
        self.voter()
        with patch.dict(os.environ, VOTING_VECTOR_KEY=''):
            self.assertEqual(self.client.get("/vote").status_code,503)
            res = self.client.post('/cast_vote', data=dict(election_id='1', candidate=1, voter_photo='test'))
            self.assertIn(b"Return to portal",res.data)
            self.assertEqual(res.status_code, 503)
        with closing(self.server.get_db_connection()) as db:
            self.assertEqual(db.execute('SELECT SUM(votes) FROM candidates').fetchone()[0], 0)

    def test_rate_limits(self):
        for _ in range(5):
            client = self.server.app.test_client()
            self.assertEqual(client.post('/login', data=dict(username='demo', password='x')).status_code, 302)
        blocked = self.client.post('/login', data=dict(username='demo', password='x'))
        self.assertEqual(blocked.status_code, 429)
        self.assertGreater(int(blocked.headers['Retry-After']), 0)
        with closing(self.server.get_db_connection()) as db, db:
            db.execute('UPDATE request_limits SET expires=0')
        self.assertEqual(self.client.post('/login', data=dict(username='demo', password='x')).status_code, 302)

    def test_adjust_deadline(self):
        with closing(self.server.get_db_connection()) as db:
            remaining = self.server.deadline(db) - datetime.now()
            self.assertTrue(timedelta(hours=23) < remaining <= timedelta(days=1))
        self.voter()
        with patch.object(self.server, 'extract_face', return_value=[1]*128):
            self.assertEqual(self.client.post('/cast_vote', data=dict(election_id='1', candidate=1, voter_photo='frame')).location, '/receipt')
        with self.client.session_transaction() as session:
            session['user'] = 'admin'
        end = (datetime.now() + timedelta(hours=2)).isoformat(timespec='minutes')
        self.assertIn(b'Update deadline', self.client.get('/admin').data)
        self.assertEqual(self.client.post('/admin/settings/deadline', data=dict(deadline=end,election_id='1')).status_code, 302)
        self.assertIn(b'Recent deadline changes', self.client.get('/admin').data)
        with closing(self.server.get_db_connection()) as db, db:
            self.assertEqual(self.server.deadline(db), datetime.fromisoformat(end))
            db.execute("UPDATE settings SET value='2000-01-01T00:00' WHERE key='election_deadline'")
        self.assertEqual(self.client.post('/admin/settings/deadline', data=dict(deadline=end,election_id='1')).status_code, 409)

    def test_admin_settings(self):
        with self.client.session_transaction() as session:
            session['user'] = 'admin'
        self.assertIn(b'Update deadline', self.client.get('/admin').data)
        self.assertEqual(self.client.post('/admin/settings/deadline', data={'deadline':'invalid','election_id':'1'}).status_code, 400)
        self.assertEqual(self.client.post('/admin/candidate/add', data={'name':'Example','election_id':'1'}).status_code, 302)
        self.assertIn(b'Example', self.client.get('/admin').data)
        self.assertIn(b'default.svg', self.client.get('/admin').data)
        response = self.client.get('/static/default.svg')
        self.assertEqual(response.status_code, 200)
        response.close()

    def test_access(self):
        self.assertEqual(self.client.get('/admin/export').status_code, 403)
        self.assertEqual(self.client.post('/cast_vote').location, '/')
        self.assertEqual(self.client.get('/static/uploads/old.jpg').status_code, 404)
        self.assertEqual(self.client.get('/api/results').status_code, 403)
        self.assertIn(b'still open', self.client.get('/results').data)

    def test_csrf(self):
        import re
        self.server.app.config['WTF_CSRF_ENABLED'] = True
        self.assertEqual(self.client.post('/login').status_code, 400)
        token = re.search(rb'name="csrf_token" value="([^"]+)"', self.client.get('/').data)[1]
        self.assertEqual(self.client.post('/login', data=dict(username='test', password='wrong',
                                                            csrf_token=token.decode())).status_code, 302)

    def voter(self):
        with closing(self.server.get_db_connection()) as db, db:
            db.execute("INSERT INTO users(firstname,lastname,username,password) VALUES ('A','B','voter','x')")
            db.execute("UPDATE students SET username='voter' WHERE roll='STU0'")
        with self.client.session_transaction() as session:
            session['user'] = 'voter'

    def test_camera_failure(self):
        self.voter()
        for image in ['', 'data:image/jpeg;base64,bad!']:
            response = self.client.post('/cast_vote', data=dict(election_id='1', candidate=1, voter_photo=image))
            self.assertEqual(response.location, '/vote')
        with closing(self.server.get_db_connection()) as db:
            self.assertEqual(db.execute('SELECT SUM(votes) FROM candidates').fetchone()[0], 0)

    def test_ballot_flow(self):
        self.voter()
        self.assertIn(b'vote-form', self.client.get('/vote').data)
        with patch.object(self.server, 'extract_face', return_value=[1]*128):
            data = dict(election_id='1', candidate=1, voter_photo='frame')
            self.assertEqual(self.client.post('/cast_vote', data=data).location, '/receipt')
            self.assertEqual(self.client.post('/cast_vote', data=data).location, '/vote')
        receipt = self.client.get('/receipt').data
        self.assertIn(b'Reference', receipt)
        self.assertNotIn(b'Saketh', receipt)
        with self.client.session_transaction() as session:
            session['user'] = 'admin'
        self.assertIn(b'1 ballot recorded', self.client.get('/admin').data)
        self.assertEqual(self.client.get('/admin/export').data, b'ballots_cast\n1\n')
        self.assertEqual(self.client.post('/admin/candidate/delete/1').status_code, 409)
        with closing(self.server.get_db_connection()) as db, db:
            db.execute("UPDATE settings SET value='2000-01-01T00:00' WHERE key='election_deadline'")
        self.assertEqual(self.client.get('/api/results').json[0]['votes'], 1)
        self.assertIn(b'Saketh', self.client.get('/results').data)

    def test_registration_last_name_validation(self):
        """Verify that registration requires a valid, non-empty last name."""
        from app import app
        client = app.test_client()
        response = client.post('/register', data={
            'firstname': 'John',
            'lastname': '   ',
            'age': '25',
            'gender': 'Male',
            'email': 'john@example.com',
            'username': 'john_empty_last',
            'password': 'password123'
        })
        self.assertIn(b'Please provide a valid last name', response.data)

    def test_registration_last_name_persistence(self):
        """Verify that last name is correctly persisted to the database on registration."""
        from app import app, get_db_connection
        client = app.test_client()
        uname = 'testuser_lastname'
        response = client.post('/register', data={
            'firstname': 'Karthikeya',
            'lastname': 'Reddy',
            'age': '22',
            'gender': 'Male',
            'email': 'demo2@college.example', 'roll':'STU2',
            'username': uname,
            'password': 'password123'
        }, follow_redirects=True)
        self.assertEqual(response.status_code, 200)

        client.post('/verify_otp', data={'otp':self.mail.call_args.args[1]})
        conn = get_db_connection()
        user = conn.execute("SELECT firstname, lastname FROM users WHERE username = ?", (uname,)).fetchone()
        conn.close()
        self.assertIsNotNone(user)
        self.assertEqual(user['firstname'], 'Karthikeya')
        self.assertEqual(user['lastname'], 'Reddy')

    def test_backward_compatibility_existing_users(self):
        """Verify backward compatibility: legacy user records without lastname still authenticate and function."""
        from app import app, get_db_connection
        from werkzeug.security import generate_password_hash
        conn = get_db_connection()
        legacy_uname = 'legacy_voter_test'
        conn.execute("DELETE FROM users WHERE username = ?", (legacy_uname,))
        conn.execute('''
            INSERT INTO users (firstname, lastname, age, email, gender, username, password, is_verified)
            VALUES (?, ?, ?, ?, ?, ?, ?, 1)
        ''', ('Legacy', '', 30, 'legacy@example.com', 'Other', legacy_uname, generate_password_hash('legacy123')))
        conn.commit()
        conn.close()

        client = app.test_client()
        login_res = client.post('/login', data={'username': legacy_uname, 'password': 'legacy123'})
        self.assertEqual(login_res.status_code, 302)
        self.assertIn('/vote', login_res.headers['Location'])

    def signup(self, i, **kwargs):
        data = dict(roll=f"STU{i}", email=f"demo{i}@college.example", username=f"demo{i}",
                    firstname="Demo", lastname="Student", password="sample-password")
        data.update(kwargs)
        return self.client.post("/register", data=data)

    def test_shared_campus_network(self):
        for i in range(8):
            self.client = self.server.app.test_client()
            self.assertEqual(self.signup(i).location, "/verify_otp")
            otp = self.mail.call_args.args[1]
            self.assertEqual(self.client.post("/verify_otp",data={"otp":otp}).location, "/")
            self.assertEqual(self.client.post("/login", data=dict(username=f"demo{i}",
                             password="sample-password")).location, "/vote")
            self.assertIn(b"vote-form", self.client.get("/vote").data)

    def test_mismatch(self):
        self.assertEqual(self.signup(1,email="demo2@college.example").location, "/register")
        self.mail.assert_not_called()
        self.assertEqual(self.signup(123).location, "/register")
        self.mail.assert_not_called()

    def test_code_expiry_and_replay(self):
        self.signup(2)
        otp = self.mail.call_args.args[1]
        with closing(self.server.get_db_connection()) as db, db:
            db.execute("UPDATE challenges SET expires=0")
        self.client.post("/verify_otp",data={"otp":otp})
        self.signup(2)
        second = self.mail.call_args.args[1]
        other = self.server.app.test_client()
        other.post("/verify_otp",data={"otp":second})
        with closing(self.server.get_db_connection()) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM users WHERE username='demo2'").fetchone())
        self.client.post("/verify_otp",data={"otp":second})
        self.assertEqual(self.signup(2,username="another").location, "/register")
        self.assertEqual(self.mail.call_count, 2)

    def test_wrong_code_limit(self):
        self.signup(3)
        for _ in range(5):
            self.client.post("/verify_otp",data={"otp":"invalid"})
        self.client.post("/verify_otp",data={"otp":self.mail.call_args.args[1]})
        with closing(self.server.get_db_connection()) as db:
            self.assertIsNone(db.execute("SELECT username FROM students WHERE roll='STU3'").fetchone()[0])

    def test_formatted_errors(self):
        self.mail.side_effect = OSError()
        response = self.signup(1)
        self.assertEqual(response.status_code,503)
        self.assertIn(b"Return to portal", response.data)
        self.assertIn(b"Return to portal", self.client.get("/no-page").data)
        self.assertEqual(self.client.get("/api/not-found").status_code,404)

    def test_enrollment_required_for_old_login(self):
        self.voter()
        with closing(self.server.get_db_connection()) as db, db:
            db.execute("UPDATE students SET username=NULL")
        self.assertEqual(self.client.get("/vote").location,"/enroll")
        self.assertEqual(self.client.post("/cast_vote",data={"candidate":1}).location,"/enroll")
        self.client.post("/enroll", data=dict(roll="STU0",email="demo0@college.example"))
        self.client.post("/verify_otp",data=dict(otp=self.mail.call_args.args[1]))
        with closing(self.server.get_db_connection()) as db:
            self.assertTrue(self.server.enrolled(db, "voter"))

    def test_next_election(self):
        self.voter()
        data = dict(candidate=1,election_id="1",voter_photo="demo")
        with patch.object(self.server,"extract_face",return_value=[1]*128):
            self.assertEqual(self.client.post("/cast_vote",data=data).location, "/receipt")
        with self.client.session_transaction() as sess:
            sess["user"] = "admin"
        new = dict(title="Next round",candidates="A\nB",deadline=(datetime.now()+timedelta(hours=5)).isoformat(),
                   election_id="1",confirm="on")
        self.assertEqual(self.client.post("/admin/next",data=new).status_code,409)
        with closing(self.server.get_db_connection()) as db, db:
            db.execute("UPDATE settings SET value='2020-01-01T00:00' WHERE key='election_deadline'")
        self.assertEqual(self.client.post("/admin/next",data=new).location, "/admin")
        self.assertEqual(self.client.get("/api/results?round=1").json[0]["votes"],1)
        self.assertEqual(self.client.get("/api/results").status_code,403)
        with self.client.session_transaction() as sess:
            sess["user"] = "voter"
        self.assertIn(b"Reference",self.client.get("/receipt?round=1").data)
        self.assertEqual(self.client.post("/cast_vote",data=data).status_code,409)
        with closing(self.server.get_db_connection()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM participation").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT voted FROM users WHERE username='voter'").fetchone()[0],0)
        self.assertIn(b"Next round",self.client.get("/vote").data)

    def test_roster_import_is_atomic(self):
        data=dict(roster="ABC123,someone@college.example\nSTU1,duplicate@college.example")
        self.assertEqual(self.client.post("/admin/students",data=data).status_code,403)
        with self.client.session_transaction() as sess:
            sess["user"]="admin"
        self.client.post("/admin/students",data=data)
        with closing(self.server.get_db_connection()) as db:
            self.assertFalse(self.server.enrolled(db,"ABC123"))
            self.assertIsNone(db.execute("SELECT 1 FROM students WHERE roll='ABC123'").fetchone())

if __name__ == '__main__':
    unittest.main()

