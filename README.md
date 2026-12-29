# Online Voting System

A classroom election demo with Flask, SQLite, Facenet duplicate detection and a Windows Jenkins pipeline. Voters get a participation reference. Candidate totals appear after the deadline.

**For supervised demos only.** An administrator supplies the eligible student list. Matching a roll number and verifying its registered mailbox establishes control of that address only. The face check combines passive anti-spoofing with duplicate detection. A single image cannot prove identity or liveness. The model can accept a spoof or reject a legitimate voter. The database cannot provide a formal guarantee of ballot secrecy.

## Run locally

Use Python 3.11 or 3.12. Start in the repository root.

```sh
python -m venv .venv
# Windows PowerShell
.\.venv\Scripts\Activate.ps1
# macOS or Linux
# source .venv/bin/activate
python -m pip install -r requirements.txt
```

For a local demo, generate credentials once with the following command. It creates a new ignored file and refuses to overwrite an existing one. Keep the file private.

```sh
python -c "import secrets,base64; f=open('.env','x'); print('VOTING_VECTOR_KEY='+base64.urlsafe_b64encode(secrets.token_bytes(32)).decode(),file=f); print('FLASK_SECRET_KEY='+secrets.token_hex(32),file=f); print('VOTING_ADMIN_PASSWORD='+secrets.token_hex(16),file=f); f.close()"
```

Python reads .env from the repository root. Existing environment variables take priority. The admin password applies when creating the administrator, and changing it in .env does not rotate an existing password. Keep the session key stable across workers.

### Set up student email

Use an approved outbound email account that supports implicit TLS. Add these settings to .env using your own server and sender values. Keep secrets and student lists out of Git. The sample domain is a placeholder.

```dotenv
SMTP_HOST=smtp.college.example
SMTP_PORT=465
SMTP_FROM=elections@college.example
SMTP_USER=elections@college.example
SMTP_PASSWORD=replace_with_private_mail_credential
```

Run `python app.py` and open [localhost:5000](http://localhost:5000). Sign in as **admin**. Under **Add eligible students**, paste up to 2,000 rows at a time from the authorized college list, without a header. For example, `STU001,student@college.example`. Each address and roll number must be unique. Duplicate rows cancel that batch. Use a test mailbox for a supervised demonstration.

New registrations require the matching pair and a six-digit code within 10 minutes. Codes have five attempts and are tied to the browser that requested them. Only a successful check creates the new account. Existing users must also link a roster entry on their next ballot visit. There is no default verification code. If email settings are missing, administrators can still sign in and load the roster, but student verification is unavailable.

## Upgrade an existing demo

1. Back up the database privately and stop any old instances. Keep the existing session and admin settings. If your .env has no VOTING_VECTOR_KEY, generate a new one once with the command below. Add its output as a separate line to your private .env file. Never replace an existing vector key. Losing that key prevents further duplicate checks.
2. Reinstall requirements, configure SMTP and import the student list before opening voting. For Docker, rebuild with `docker compose build`.
3. For an existing v2 database with votes, run `python -m flask --app app encrypt-vectors` against that database, or `docker compose run --rm voting flask --app app encrypt-vectors` for the Compose volume. This upgrades plaintext vectors in a transaction and validates existing encrypted records. Running it again with the same key leaves encrypted data unchanged. Old backups may still contain plaintext. Restrict and dispose of them according to your retention policy.
4. Restart the demo. Voting fails closed if the key is absent or stored vectors cannot be decrypted. Existing deadlines are preserved. An admin can correct the old 2030 deadline on the dashboard.

```sh
python -c "import base64,secrets; print('VOTING_VECTOR_KEY='+base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())"
```

## Run with Docker Compose

Generate the same .env file using Python on the host. Compose loads it automatically. Run `docker compose up --build` and open [localhost:5000](http://localhost:5000). The service binds to loopback. Named volumes retain the election database and model weights across restarts. Stop with `docker compose down`.

### Optional HTTPS on a host you control

Use a server with Docker Compose, ports 80/443 available and a DNS name pointing to that server. Set VOTING_DOMAIN in .env to the hostname alone. Run `docker compose -f compose.yaml -f compose.https.yaml up -d --build`. Use the HTTPS URL and confirm certificate issuance, email delivery, access controls and camera operation before a demonstration. The override trusts a single Caddy proxy. Keep the internal Flask port private. Do not publish the application with real student data for testing.

## Try an election

1. Sign in as **admin** with the generated password. Set the roster before the first vote. Use the server's local time (UTC in the container). Fresh elections default to approximately 24 hours. The administrator can adjust the deadline while voting is open. The dashboard lists the five most recent changes. A closed election with votes cannot reopen. For a quick demo choose a few minutes ahead, allowing time for model downloads.
2. Log out, register a listed test voter, enter the emailed code, sign in, select a candidate, enable the webcam, review the choice and confirm. Use only consenting demo participants. The first submission requires access to download Facenet and anti-spoofing weights. If verification is unavailable, the vote is rejected.
3. Check the receipt and revisit the ballot. A second submission from the same account must not count. The administrator can view turnout and export the total as CSV. Individual vote revocation is unavailable because choices are no longer recorded against accounts.
4. After the deadline, open `/results` or `/api/results`. Both withhold candidate totals while voting is open.
5. After closing, the admin can start another election for the same roster. Confirming archives aggregate results and private receipt references, removes the previous active face vectors, clears deadline history and resets voter status. New candidate names and a future deadline are required. Old ballot pages cannot cast into the new round. See **Election history** on the results page.

## What is stored

- Use **election-v2.db** for one roster and its successive elections. Use a fresh database when changing to a different roster. Set VOTING_DB to an alternate private path if needed. Existing database.db files and old photos are neither imported nor erased. Before deploying, keep legacy databases, backups and static/uploads outside any public web root.
- The server decodes one JPEG in memory. A participation row stores the username, random receipt and normalized 128-value face vector. Treat these vectors as sensitive biometric data. The application encrypts the vector with Fernet using VOTING_VECTOR_KEY. Keep the key separate from database backups. Usernames, receipts and totals remain readable. Restrict file access and remove demo data and backups when no longer needed.
- Candidate rows contain aggregate counts. A SQLite write transaction rechecks the deadline, reserves the account, checks for duplicate vectors and updates one tally. Errors roll back the transaction. Timing and database snapshots could still reveal choices.
- Each submission uses a passive spoof check, one embedding computation and an exact linear scan. NumPy compares blocks of 128. Each process can cache up to 64 decrypted blocks in memory. Five-minute windows limit reuse, not lifetime. Entries may remain in RAM until eviction, local cache clearing or shutdown. Restart workers after a round to release any other caches. The cosine distance cutoff of 0.4 is a demo setting without local calibration. Login and voting each allow five attempts per account per minute. Enrollment allows three per roll or signed-in account. A separate ceiling of 180 requests per IP per endpoint per minute protects shared campus networks. SQLite shares counters between workers. Expired counters are cleared on the next limited request.

## Camera checks

Run `python scripts/evaluate_camera.py /private/dataset` only with authorized, consented samples. The folder must be outside the checkout and contain live/ and spoof/ JPEG sets. Use comparable camera framing and lighting. The report separates accepted, rejected and unprocessed samples. Review false rejections on live images and false acceptances on spoof images separately. Model or input errors make the run inconclusive. A passing sample run does not establish population accuracy.

## Tests and Jenkins

Run `python -m unittest -v test_app` from the repository root. Tests use temporary databases, a simulated mailbox, synthetic embeddings and a mocked model. No live OTP is sent by these tests. A real camera and a working model download are separate manual checks.

The Jenkinsfile targets a Windows agent with Python, pip and Git on PATH. Configure Pipeline from SCM with this repository and Jenkinsfile. It displays team contributions, runs scripts/run_tests.py, builds a dashboard, waits for approval, copies the application to local staging, initializes SQLite and checks the homepage using Flask's test client. Staging requires its own private environment settings. This check does not exercise a running web server or the ML model.

### Project Team & Contributors
* **Pragnay** ([@Pragnay869](https://github.com/Pragnay869)) - *Technical Documentation & Architecture*
* **Karthikeya Reddy** ([@reddykajakarthikeya-sketch](https://github.com/reddykajakarthikeya-sketch)) - *DevOps & CI/CD Pipeline*
* **Bhargav** - *Frontend & Interface Design*
* **Saketh** - *Core Application & Authentication*
