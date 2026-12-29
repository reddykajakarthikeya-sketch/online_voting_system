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
                                **creds).location, '/')
        self.assertEqual(submit('/', '/login', **creds).location, '/vote')
        with patch.object(self.server, 'extract_face', return_value=[1]*128):
            res = submit('/vote', '/cast_vote', candidate=2, voter_photo='frame')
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
            res = self.client.post('/cast_vote', data=dict(candidate=1, voter_photo='test'))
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
            self.assertEqual(self.client.post('/cast_vote', data=dict(candidate=1, voter_photo='frame')).location, '/receipt')
        with self.client.session_transaction() as session:
            session['user'] = 'admin'
        end = (datetime.now() + timedelta(hours=2)).isoformat(timespec='minutes')
        self.assertIn(b'Update deadline', self.client.get('/admin').data)
        self.assertEqual(self.client.post('/admin/settings/deadline', data=dict(deadline=end)).status_code, 302)
        self.assertIn(b'Recent deadline changes', self.client.get('/admin').data)
        with closing(self.server.get_db_connection()) as db, db:
            self.assertEqual(self.server.deadline(db), datetime.fromisoformat(end))
            db.execute("UPDATE settings SET value='2000-01-01T00:00' WHERE key='election_deadline'")
        self.assertEqual(self.client.post('/admin/settings/deadline', data=dict(deadline=end)).status_code, 409)

    def test_admin_settings(self):
        with self.client.session_transaction() as session:
            session['user'] = 'admin'
        self.assertIn(b'Update deadline', self.client.get('/admin').data)
        self.assertEqual(self.client.post('/admin/settings/deadline', data={'deadline':'invalid'}).status_code, 400)
        self.assertEqual(self.client.post('/admin/candidate/add', data={'name':'Example'}).status_code, 302)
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
        with self.client.session_transaction() as session:
            session['user'] = 'voter'

    def test_camera_failure(self):
        self.voter()
        for image in ['', 'data:image/jpeg;base64,bad!']:
            response = self.client.post('/cast_vote', data=dict(candidate=1, voter_photo=image))
            self.assertEqual(response.location, '/vote')
        with closing(self.server.get_db_connection()) as db:
            self.assertEqual(db.execute('SELECT SUM(votes) FROM candidates').fetchone()[0], 0)

    def test_ballot_flow(self):
        self.voter()
        self.assertIn(b'vote-form', self.client.get('/vote').data)
        with patch.object(self.server, 'extract_face', return_value=[1]*128):
            data = dict(candidate=1, voter_photo='frame')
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
            'email': 'karthik_ln@example.com',
            'username': uname,
            'password': 'password123'
        }, follow_redirects=True)
        self.assertEqual(response.status_code, 200)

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

if __name__ == '__main__':
    unittest.main()

