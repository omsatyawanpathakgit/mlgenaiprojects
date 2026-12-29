from contextlib import contextmanager
from datetime import datetime, timezone
from email.message import EmailMessage
from functools import wraps
import hashlib
import hmac
from io import BytesIO
import os
from pathlib import Path
import re
import secrets
import smtplib
import sqlite3
import ssl
import time
from urllib.parse import urlencode

from dotenv import load_dotenv
from flask import Flask, Response, jsonify, render_template, request, session
from psycopg import IntegrityError as PostgresIntegrityError
import psycopg
from psycopg.rows import dict_row
from werkzeug.utils import secure_filename


PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")
MODEL_PATH = PROJECT_ROOT / "resume_shortlisting_model"
DATABASE_PATH = PROJECT_ROOT / "users.sqlite3"
ALLOWED_EXTENSIONS = {"pdf"}
MAX_CONTENT_LENGTH = 10 * 1024 * 1024
SHORTLIST_THRESHOLD = 60.0
EMAIL_AUTH_ENABLED = True
OTP_LIFETIME_SECONDS = 10 * 60
OTP_COOLDOWN_SECONDS = 30
OTP_MAX_REQUESTS_PER_HOUR = 5
OTP_MAX_ATTEMPTS = 5
SIGNUP_FEE_PAISE = 10000
EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
UPI_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{2,256}@[A-Za-z0-9.-]{2,64}$")
UPI_REFERENCE_PATTERN = re.compile(r"^[A-Za-z0-9-]{8,40}$")

app = Flask(
    __name__,
    template_folder=str(PROJECT_ROOT / "templates"),
)
app.config.update(
    SECRET_KEY=os.environ.get("FLASK_SECRET_KEY"),
    DATABASE=str(DATABASE_PATH),
    DATABASE_URL=os.environ.get("DATABASE_URL"),
    MAX_CONTENT_LENGTH=MAX_CONTENT_LENGTH,
    PERMANENT_SESSION_LIFETIME=60 * 60 * 24 * 7,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "").lower() == "true",
)

_model = None


class PostgresConnectionAdapter:
    def __init__(self, connection):
        self.connection = connection

    def execute(self, statement, parameters=()):
        statement = statement.replace("BEGIN IMMEDIATE", "BEGIN").replace("?", "%s")
        return self.connection.execute(statement, parameters)


def allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


@contextmanager
def get_database():
    database_url = app.config.get("DATABASE_URL")
    if database_url:
        connection = psycopg.connect(database_url, row_factory=dict_row)
        try:
            yield PostgresConnectionAdapter(connection)
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        return

    connection = sqlite3.connect(app.config["DATABASE"], timeout=10)
    connection.row_factory = sqlite3.Row
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def initialize_auth_database():
    with get_database() as connection:
        if app.config.get("DATABASE_URL"):
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    email TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'active',
                    payment_id BIGINT
                )
                """
            )
            connection.execute(
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS "
                "status TEXT NOT NULL DEFAULT 'active'"
            )
            connection.execute(
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS payment_id BIGINT"
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS email_otps (
                    email TEXT PRIMARY KEY,
                    code_digest TEXT NOT NULL,
                    expires_at DOUBLE PRECISION NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    purpose TEXT NOT NULL DEFAULT 'login',
                    payment_id BIGINT
                )
                """
            )
            connection.execute(
                "ALTER TABLE email_otps ADD COLUMN IF NOT EXISTS "
                "purpose TEXT NOT NULL DEFAULT 'login'"
            )
            connection.execute(
                "ALTER TABLE email_otps ADD COLUMN IF NOT EXISTS payment_id BIGINT"
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS otp_requests (
                    id BIGSERIAL PRIMARY KEY,
                    email TEXT NOT NULL,
                    requested_at DOUBLE PRECISION NOT NULL
                )
                """
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS otp_requests_email_time "
                "ON otp_requests(email, requested_at)"
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS signup_payments (
                    id BIGSERIAL PRIMARY KEY,
                    email TEXT NOT NULL,
                    utr TEXT NOT NULL UNIQUE,
                    amount_paise INTEGER NOT NULL,
                    status TEXT NOT NULL
                        CHECK(status IN ('pending', 'approved', 'rejected', 'used')),
                    created_at TEXT NOT NULL,
                    reviewed_at TEXT
                )
                """
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS signup_payments_email_status "
                "ON signup_payments(email, status)"
            )
            connection.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS one_pending_signup_payment_per_email
                ON signup_payments(email) WHERE status = 'pending'
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS admin_login_attempts (
                    id BIGSERIAL PRIMARY KEY,
                    ip_address TEXT NOT NULL,
                    attempted_at DOUBLE PRECISION NOT NULL
                )
                """
            )
            return

        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                email TEXT PRIMARY KEY,
                created_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                payment_id INTEGER
            )
            """
        )
        user_columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(users)").fetchall()
        }
        if "status" not in user_columns:
            connection.execute(
                "ALTER TABLE users ADD COLUMN status TEXT NOT NULL DEFAULT 'active'"
            )
        if "payment_id" not in user_columns:
            connection.execute("ALTER TABLE users ADD COLUMN payment_id INTEGER")
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS email_otps (
                email TEXT PRIMARY KEY,
                code_digest TEXT NOT NULL,
                expires_at REAL NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                purpose TEXT NOT NULL DEFAULT 'login',
                payment_id INTEGER
            )
            """
        )
        otp_columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(email_otps)").fetchall()
        }
        if "purpose" not in otp_columns:
            connection.execute(
                "ALTER TABLE email_otps ADD COLUMN purpose TEXT NOT NULL DEFAULT 'login'"
            )
        if "payment_id" not in otp_columns:
            connection.execute("ALTER TABLE email_otps ADD COLUMN payment_id INTEGER")
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS otp_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT NOT NULL,
                requested_at REAL NOT NULL
            )
            """
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS otp_requests_email_time "
            "ON otp_requests(email, requested_at)"
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS signup_payments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT NOT NULL,
                utr TEXT NOT NULL UNIQUE,
                amount_paise INTEGER NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('pending', 'approved', 'rejected', 'used')),
                created_at TEXT NOT NULL,
                reviewed_at TEXT
            )
            """
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS signup_payments_email_status "
            "ON signup_payments(email, status)"
        )
        connection.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS one_pending_signup_payment_per_email
            ON signup_payments(email) WHERE status = 'pending'
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS admin_login_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ip_address TEXT NOT NULL,
                attempted_at REAL NOT NULL
            )
            """
        )


def activate_approved_signup(connection, email):
    connection.execute(
        """
        UPDATE users
        SET status = 'active'
        WHERE email = ? AND status = 'pending_payment'
          AND EXISTS (
              SELECT 1 FROM signup_payments
              WHERE signup_payments.id = users.payment_id
                AND signup_payments.email = users.email
                AND signup_payments.status = 'approved'
          )
        """,
        (email,),
    )


def email_configuration_error():
    required = {
        "FLASK_SECRET_KEY": app.config.get("SECRET_KEY"),
        "SMTP_HOST": os.environ.get("SMTP_HOST"),
        "SMTP_USERNAME": os.environ.get("SMTP_USERNAME"),
        "SMTP_PASSWORD": os.environ.get("SMTP_PASSWORD"),
        "SMTP_FROM_EMAIL": os.environ.get("SMTP_FROM_EMAIL"),
    }
    missing = [key for key, value in required.items() if not value]
    if missing:
        return (
            "Email verification is not configured. Create a private .env file in "
            "the Resume Shortlisting Project folder (copy .env.example), then set: "
            + ", ".join(missing)
        )
    try:
        port = int(os.environ.get("SMTP_PORT", "587"))
    except ValueError:
        return "SMTP_PORT must be a valid port number."
    if not 1 <= port <= 65535:
        return "SMTP_PORT must be between 1 and 65535."
    return None


def send_email_message(message):
    host = os.environ["SMTP_HOST"]
    port = int(os.environ.get("SMTP_PORT", "587"))
    timeout = 20
    context = ssl.create_default_context()

    if os.environ.get("SMTP_USE_SSL", "").lower() == "true":
        with smtplib.SMTP_SSL(host, port, context=context, timeout=timeout) as server:
            server.login(os.environ["SMTP_USERNAME"], os.environ["SMTP_PASSWORD"])
            server.send_message(message)
    else:
        with smtplib.SMTP(host, port, timeout=timeout) as server:
            server.ehlo()
            server.starttls(context=context)
            server.ehlo()
            server.login(os.environ["SMTP_USERNAME"], os.environ["SMTP_PASSWORD"])
            server.send_message(message)


def send_email_otp(email, code):
    message = EmailMessage()
    message["Subject"] = "Your Resume Match verification code"
    message["From"] = os.environ["SMTP_FROM_EMAIL"]
    message["To"] = email
    message.set_content(
        "Use this code to sign in to Resume Match: "
        f"{code}\n\nThe code expires in 10 minutes. "
        "If you did not request it, you can ignore this email."
    )
    send_email_message(message)


def send_payment_notification(email, utr, payment_id):
    message = EmailMessage()
    message["Subject"] = f"Resume Match signup payment reference #{payment_id}"
    message["From"] = os.environ["SMTP_FROM_EMAIL"]
    message["To"] = os.environ.get(
        "PAYMENT_NOTIFICATION_EMAIL",
        "omsatyawanpathak@gmail.com",
    )
    message.set_content(
        "A new signup payment reference was submitted.\n\n"
        f"Signup email: {email}\n"
        f"UPI reference: {utr}\n"
        f"Claimed amount: INR {SIGNUP_FEE_PAISE / 100:.2f}\n"
        f"Submission ID: {payment_id}\n\n"
        "Verify the amount and recipient in the UPI/bank app before approving "
        "the signup in the Resume Match admin page."
    )
    send_email_message(message)


def otp_digest(email, code):
    secret_key = app.config["SECRET_KEY"].encode("utf-8")
    message = f"{email}:{code}".encode("utf-8")
    return hmac.new(secret_key, message, hashlib.sha256).hexdigest()


def reserve_otp_request(email):
    now = time.time()
    initialize_auth_database()
    with get_database() as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            "DELETE FROM otp_requests WHERE requested_at < ?",
            (now - 24 * 60 * 60,),
        )
        latest = connection.execute(
            "SELECT requested_at FROM otp_requests "
            "WHERE email = ? ORDER BY requested_at DESC LIMIT 1",
            (email,),
        ).fetchone()
        if latest and now - latest["requested_at"] < OTP_COOLDOWN_SECONDS:
            return None, "Please wait 30 seconds before requesting another code."

        recent_count = connection.execute(
            "SELECT COUNT(*) AS count FROM otp_requests "
            "WHERE email = ? AND requested_at >= ?",
            (email, now - 60 * 60),
        ).fetchone()["count"]
        if recent_count >= OTP_MAX_REQUESTS_PER_HOUR:
            return None, "Too many codes requested. Try again in about an hour."

        cursor = connection.execute(
            "INSERT INTO otp_requests(email, requested_at) VALUES (?, ?) RETURNING id",
            (email, now),
        )
        return cursor.fetchone()["id"], None


def remove_otp_request(request_id):
    with get_database() as connection:
        connection.execute("DELETE FROM otp_requests WHERE id = ?", (request_id,))


def store_otp(email, code, purpose="login", payment_id=None):
    now = time.time()
    with get_database() as connection:
        connection.execute(
            """
            INSERT INTO email_otps(email, code_digest, expires_at, attempts, purpose, payment_id)
            VALUES (?, ?, ?, 0, ?, ?)
            ON CONFLICT(email) DO UPDATE SET
                code_digest = excluded.code_digest,
                expires_at = excluded.expires_at,
                attempts = 0,
                purpose = excluded.purpose,
                payment_id = excluded.payment_id
            """,
            (
                email,
                otp_digest(email, code),
                now + OTP_LIFETIME_SECONDS,
                purpose,
                payment_id,
            ),
        )


def send_otp_for(email, purpose, payment_id=None):
    request_id, rate_limit_error = reserve_otp_request(email)
    if rate_limit_error:
        return rate_limit_error, 429

    code = f"{secrets.randbelow(1_000_000):06d}"
    try:
        send_email_otp(email, code)
        store_otp(email, code, purpose=purpose, payment_id=payment_id)
    except (OSError, smtplib.SMTPException, ssl.SSLError, ValueError):
        remove_otp_request(request_id)
        app.logger.exception("Could not send an email verification code")
        return "We could not send a verification email. Check the email and SMTP setup.", 502
    return None, None


def consume_email_otp(email, code, purpose):
    initialize_auth_database()
    now = time.time()
    verification_error = None
    payment_id = None
    with get_database() as connection:
        connection.execute("BEGIN IMMEDIATE")
        otp = connection.execute(
            """
            SELECT code_digest, expires_at, attempts, purpose, payment_id
            FROM email_otps WHERE email = ?
            """,
            (email,),
        ).fetchone()

        valid = (
            otp is not None
            and otp["expires_at"] > now
            and otp["attempts"] < OTP_MAX_ATTEMPTS
            and otp["purpose"] == purpose
            and hmac.compare_digest(otp["code_digest"], otp_digest(email, code))
        )
        if not valid:
            if otp is not None:
                if otp["expires_at"] <= now or otp["attempts"] >= OTP_MAX_ATTEMPTS:
                    connection.execute("DELETE FROM email_otps WHERE email = ?", (email,))
                else:
                    connection.execute(
                        "UPDATE email_otps SET attempts = attempts + 1 WHERE email = ?",
                        (email,),
                    )
            verification_error = "That code is invalid or expired. Request a new code and try again."
        elif purpose == "login":
            user = connection.execute(
                "SELECT 1 FROM users WHERE email = ? AND status = 'active'",
                (email,),
            ).fetchone()
            if user is None:
                connection.execute("DELETE FROM email_otps WHERE email = ?", (email,))
                verification_error = "No account exists for this email. Please sign up."
            else:
                connection.execute("DELETE FROM email_otps WHERE email = ?", (email,))
        else:
            payment_id = otp["payment_id"]
            payment = connection.execute(
                """
                SELECT id FROM signup_payments
                WHERE id = ? AND email = ? AND status = 'approved'
                """,
                (payment_id, email),
            ).fetchone()
            if payment is None:
                connection.execute("DELETE FROM email_otps WHERE email = ?", (email,))
                verification_error = "An approved signup payment is required for this code."
            else:
                connection.execute(
                    """
                    INSERT INTO users(email, created_at, status, payment_id)
                    VALUES (?, ?, 'active', ?)
                    ON CONFLICT(email) DO UPDATE SET
                        status = 'active',
                        payment_id = excluded.payment_id
                    """,
                    (
                        email,
                        datetime.now(timezone.utc).isoformat(),
                        payment_id,
                    ),
                )
                connection.execute(
                    "UPDATE signup_payments SET status = 'used' WHERE id = ?",
                    (payment_id,),
                )
                connection.execute("DELETE FROM email_otps WHERE email = ?", (email,))

    return verification_error


def get_upi_id():
    upi_id = os.environ.get(
        "PAYMENT_UPI_ID",
        "omsatyawanpathakgit-1@okaxis",
    ).strip()
    if not UPI_ID_PATTERN.fullmatch(upi_id):
        return None
    return upi_id


def build_upi_payment_uri():
    upi_id = get_upi_id()
    if not upi_id:
        return None
    parameters = urlencode({
        "pa": upi_id,
        "pn": "Resume Match",
        "am": "100.00",
        "cu": "INR",
        "tn": "Resume Match signup",
    })
    return f"upi://pay?{parameters}"


def payment_admin_password():
    return os.environ.get("ADMIN_REVIEW_PASSWORD", "")


def admin_login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("is_payment_admin"):
            return jsonify({"error": "Admin sign-in is required."}), 401
        return view(*args, **kwargs)

    return wrapped


def validate_email(value):
    if not isinstance(value, str):
        return None
    email = value.strip().lower()
    if len(email) > 254 or not EMAIL_PATTERN.fullmatch(email):
        return None
    return email


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not EMAIL_AUTH_ENABLED or not session.get("user_email"):
            return jsonify({"error": "Please verify your email address to continue."}), 401
        return view(*args, **kwargs)

    return wrapped


def get_model():
    global _model
    if _model is None:
        try:
            from sentence_transformers import SentenceTransformer
        except ImportError as exc:
            raise RuntimeError(
                "Sentence Transformers is not installed. Install the requirements "
                "before starting the application."
            ) from exc

        if not MODEL_PATH.exists():
            raise RuntimeError("The local resume shortlisting model could not be found.")
        _model = SentenceTransformer(str(MODEL_PATH))
    return _model


def extract_pdf_text(pdf_file):
    try:
        from pypdf import PdfReader
    except ImportError:
        try:
            from PyPDF2 import PdfReader
        except ImportError as exc:
            raise RuntimeError(
                "A PDF parser is not installed. Install pypdf or PyPDF2."
            ) from exc

    pdf_file.seek(0)
    reader = PdfReader(pdf_file)
    pages = []
    for page in reader.pages:
        page_text = page.extract_text() or ""
        if page_text:
            pages.append(page_text)
    text = "\n".join(pages).strip()
    if not text:
        raise ValueError(
            "No readable text was found in this PDF. "
            "Please upload a text-based PDF."
        )
    return text


def calculate_matching_score(resume_text, job_description):
    model = get_model()

    resume_embedding = model.encode(resume_text)
    job_embedding = model.encode(job_description)

    import numpy as np

    resume_vector = np.asarray(resume_embedding, dtype=float)
    job_vector = np.asarray(job_embedding, dtype=float)
    similarity = float(
        np.dot(resume_vector, job_vector)
        / (np.linalg.norm(resume_vector) * np.linalg.norm(job_vector))
    )
    return round(max(0.0, similarity * 100), 2)


@app.errorhandler(413)
def file_too_large(_error):
    return jsonify({"error": "The uploaded PDF must be 10 MB or smaller."}), 413


@app.route("/", methods=["GET"])
def index():
    return render_template(
        "index.html",
        authenticated=bool(session.get("user_email")),
        email=session.get("user_email"),
    )


@app.route("/signup/upi-qr.svg", methods=["GET"])
def signup_upi_qr():
    uri = build_upi_payment_uri()
    if not uri:
        return jsonify({"error": "The signup UPI ID is not configured correctly."}), 503
    try:
        import qrcode
        from qrcode.image.svg import SvgPathImage
    except ImportError as exc:
        app.logger.error("The qrcode package is not installed")
        return jsonify({"error": "The signup QR generator is not installed."}), 500

    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=8,
        border=4,
    )
    qr.add_data(uri)
    qr.make(fit=True)
    image = qr.make_image(image_factory=SvgPathImage)
    output = BytesIO()
    image.save(output)
    return Response(output.getvalue(), mimetype="image/svg+xml")


@app.route("/auth/login/send-code", methods=["POST"])
def login_send_code():
    config_error = email_configuration_error()
    if config_error:
        return jsonify({"error": config_error}), 503

    payload = request.get_json(silent=True)
    email = validate_email(payload.get("email")) if isinstance(payload, dict) else None
    if not email:
        return jsonify({"error": "Enter a valid email address."}), 400

    initialize_auth_database()
    with get_database() as connection:
        connection.execute("BEGIN IMMEDIATE")
        activate_approved_signup(connection, email)
        user = connection.execute(
            "SELECT 1 FROM users WHERE email = ? AND status = 'active'",
            (email,),
        ).fetchone()
    if user is None:
        return jsonify({"error": "No account exists for this email. Please sign up."}), 404

    error, status = send_otp_for(email, purpose="login")
    if error:
        return jsonify({"error": error}), status

    return jsonify({
        "message": "A sign-in verification code has been sent to your email."
    })


@app.route("/auth/login/verify-code", methods=["POST"])
def login_verify_code():
    config_error = email_configuration_error()
    if config_error:
        return jsonify({"error": config_error}), 503

    payload = request.get_json(silent=True)
    email = validate_email(payload.get("email")) if isinstance(payload, dict) else None
    code = payload.get("code", "") if isinstance(payload, dict) else ""
    code = code.strip()
    if not email:
        return jsonify({"error": "Enter the same valid email address used to request the code."}), 400
    if not re.fullmatch(r"\d{6}", code):
        return jsonify({"error": "Enter the six-digit verification code from your email."}), 400

    verification_error = consume_email_otp(email, code, purpose="login")
    if verification_error:
        return jsonify({"error": verification_error}), 400

    session.clear()
    session["user_email"] = email
    session.permanent = True
    return jsonify({"message": "Signed in.", "redirect": "/"})


@app.route("/auth/signup/start", methods=["POST"])
def signup_start():
    payload = request.get_json(silent=True)
    email = validate_email(payload.get("email")) if isinstance(payload, dict) else None
    if not email:
        return jsonify({"error": "Enter a valid email address."}), 400

    upi_id = get_upi_id()
    if not upi_id:
        return jsonify({"error": "The signup UPI ID is not configured correctly."}), 503

    initialize_auth_database()
    with get_database() as connection:
        connection.execute("BEGIN IMMEDIATE")
        activate_approved_signup(connection, email)
        user = connection.execute(
            "SELECT status FROM users WHERE email = ?",
            (email,),
        ).fetchone()
        latest_payment = connection.execute(
            """
            SELECT status FROM signup_payments
            WHERE email = ? AND status IN ('pending', 'approved')
            ORDER BY id DESC LIMIT 1
            """,
            (email,),
        ).fetchone()

    if user is not None and user["status"] == "active":
        return jsonify({"error": "An account already exists. Please sign in instead."}), 409

    return jsonify({
        "email": email,
        "upi_id": upi_id,
        "amount": SIGNUP_FEE_PAISE // 100,
        "qr_url": "/signup/upi-qr.svg",
        "payment_status": latest_payment["status"] if latest_payment else None,
    })


@app.route("/auth/signup/submit-payment", methods=["POST"])
def signup_submit_payment():
    payload = request.get_json(silent=True)
    email = validate_email(payload.get("email")) if isinstance(payload, dict) else None
    utr = payload.get("utr", "") if isinstance(payload, dict) else ""
    if not email:
        return jsonify({"error": "Enter a valid email address."}), 400
    if not isinstance(utr, str):
        utr = ""
    utr = utr.strip()
    if not UPI_REFERENCE_PATTERN.fullmatch(utr):
        return jsonify({"error": "Enter a valid UPI transaction reference (8-40 letters or digits)."}), 400
    if not get_upi_id():
        return jsonify({"error": "The signup UPI ID is not configured correctly."}), 503
    config_error = email_configuration_error()
    if config_error:
        return jsonify({"error": config_error}), 503

    initialize_auth_database()
    payment_id = None
    try:
        with get_database() as connection:
            connection.execute("BEGIN IMMEDIATE")
            user = connection.execute(
                "SELECT status FROM users WHERE email = ?",
                (email,),
            ).fetchone()
            if user is not None and user["status"] == "active":
                return jsonify({"error": "An account already exists. Please sign in instead."}), 409

            approved = connection.execute(
                "SELECT 1 FROM signup_payments WHERE email = ? AND status = 'approved'",
                (email,),
            ).fetchone()
            if approved is not None:
                return jsonify({"error": "A payment is already approved for this signup."}), 409

            pending = connection.execute(
                "SELECT 1 FROM signup_payments WHERE email = ? AND status = 'pending'",
                (email,),
            ).fetchone()
            if pending is not None:
                return jsonify({"error": "A payment reference for this email is already awaiting review."}), 409

            cursor = connection.execute(
                """
                INSERT INTO signup_payments(email, utr, amount_paise, status, created_at)
                VALUES (?, ?, ?, 'pending', ?)
                RETURNING id
                """,
                (email, utr, SIGNUP_FEE_PAISE, datetime.now(timezone.utc).isoformat()),
            )
            payment_id = cursor.fetchone()["id"]
    except (sqlite3.IntegrityError, PostgresIntegrityError):
        return jsonify({"error": "That transaction reference was already submitted."}), 409

    try:
        send_payment_notification(email, utr, payment_id)
    except (OSError, smtplib.SMTPException, ssl.SSLError, ValueError):
        app.logger.exception("Could not email the signup payment notification")
        with get_database() as connection:
            connection.execute(
                "DELETE FROM signup_payments WHERE id = ? AND status = 'pending'",
                (payment_id,),
            )
        return jsonify({
            "error": "The payment details could not be emailed. No signup was created; please retry."
        }), 502

    with get_database() as connection:
        connection.execute(
            """
            INSERT INTO users(email, created_at, status, payment_id)
            VALUES (?, ?, 'pending_payment', ?)
            ON CONFLICT(email) DO UPDATE SET
                status = CASE
                    WHEN users.status = 'active' THEN users.status
                    ELSE 'pending_payment'
                END,
                payment_id = CASE
                    WHEN users.status = 'active' THEN users.payment_id
                    ELSE excluded.payment_id
                END
            """,
            (email, datetime.now(timezone.utc).isoformat(), payment_id),
        )

    return jsonify({
        "message": (
            "Payment details emailed to the review inbox. Your account is registered "
            "as pending and will be activated after payment approval and email verification."
        )
    }), 202


@app.route("/auth/signup/status", methods=["POST"])
def signup_status():
    payload = request.get_json(silent=True)
    email = validate_email(payload.get("email")) if isinstance(payload, dict) else None
    if not email:
        return jsonify({"error": "Enter a valid email address."}), 400

    initialize_auth_database()
    with get_database() as connection:
        connection.execute("BEGIN IMMEDIATE")
        activate_approved_signup(connection, email)
        user = connection.execute(
            "SELECT status FROM users WHERE email = ?",
            (email,),
        ).fetchone()
        payment = connection.execute(
            """
            SELECT status FROM signup_payments
            WHERE email = ? ORDER BY id DESC LIMIT 1
            """,
            (email,),
        ).fetchone()

    if user is not None and user["status"] == "active":
        return jsonify({"status": "registered"})
    return jsonify({
        "status": payment["status"] if payment else (
            "pending_review" if user is not None else "not_submitted"
        )
    })


@app.route("/auth/signup/send-code", methods=["POST"])
def signup_send_code():
    config_error = email_configuration_error()
    if config_error:
        return jsonify({"error": config_error}), 503

    payload = request.get_json(silent=True)
    email = validate_email(payload.get("email")) if isinstance(payload, dict) else None
    if not email:
        return jsonify({"error": "Enter a valid email address."}), 400

    initialize_auth_database()
    with get_database() as connection:
        user = connection.execute(
            "SELECT status FROM users WHERE email = ?",
            (email,),
        ).fetchone()
        payment = connection.execute(
            """
            SELECT id FROM signup_payments
            WHERE email = ? AND status = 'approved'
            ORDER BY id DESC LIMIT 1
            """,
            (email,),
        ).fetchone()

    if user is not None and user["status"] == "active":
        return jsonify({"error": "An account already exists. Please sign in instead."}), 409
    if payment is None:
        return jsonify({"error": "Signup payment has not been approved yet."}), 409

    error, status = send_otp_for(email, purpose="signup", payment_id=payment["id"])
    if error:
        return jsonify({"error": error}), status
    return jsonify({"message": "Signup verification code sent to your email."})


@app.route("/auth/signup/verify-code", methods=["POST"])
def signup_verify_code():
    config_error = email_configuration_error()
    if config_error:
        return jsonify({"error": config_error}), 503

    payload = request.get_json(silent=True)
    email = validate_email(payload.get("email")) if isinstance(payload, dict) else None
    code = payload.get("code", "") if isinstance(payload, dict) else ""
    if not isinstance(code, str):
        code = ""
    code = code.strip()
    if not email:
        return jsonify({"error": "Enter the same valid email address used to request the code."}), 400
    if not re.fullmatch(r"\d{6}", code):
        return jsonify({"error": "Enter the six-digit verification code from your email."}), 400

    verification_error = consume_email_otp(email, code, purpose="signup")
    if verification_error:
        return jsonify({"error": verification_error}), 400

    session.clear()
    session["user_email"] = email
    session.permanent = True
    return jsonify({"message": "Account created and signed in.", "redirect": "/"})


@app.route("/admin", methods=["GET"])
def payment_admin():
    return render_template("admin.html", authenticated=bool(session.get("is_payment_admin")))


@app.route("/admin/login", methods=["POST"])
def payment_admin_login():
    configured_password = payment_admin_password()
    missing_settings = []
    if not app.config.get("SECRET_KEY"):
        missing_settings.append("FLASK_SECRET_KEY")
    if not configured_password:
        missing_settings.append("ADMIN_REVIEW_PASSWORD")
    if missing_settings:
        return jsonify({
            "error": (
                f"Set {', '.join(missing_settings)} in the private .env file, "
                "then restart the app."
            )
        }), 503

    payload = request.get_json(silent=True)
    password = payload.get("password", "") if isinstance(payload, dict) else ""
    if not isinstance(password, str):
        password = ""
    ip_address = request.remote_addr or "unknown"
    now = time.time()
    initialize_auth_database()
    with get_database() as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            "DELETE FROM admin_login_attempts WHERE attempted_at < ?",
            (now - 24 * 60 * 60,),
        )
        recent_failures = connection.execute(
            """
            SELECT COUNT(*) AS count FROM admin_login_attempts
            WHERE ip_address = ? AND attempted_at >= ?
            """,
            (ip_address, now - 15 * 60),
        ).fetchone()["count"]
        if recent_failures >= 5:
            return jsonify({"error": "Too many failed attempts. Try again in 15 minutes."}), 429

        if not hmac.compare_digest(password, configured_password):
            connection.execute(
                "INSERT INTO admin_login_attempts(ip_address, attempted_at) VALUES (?, ?)",
                (ip_address, now),
            )
            return jsonify({"error": "Incorrect admin password."}), 401
        connection.execute(
            "DELETE FROM admin_login_attempts WHERE ip_address = ?",
            (ip_address,),
        )

    session.clear()
    session["is_payment_admin"] = True
    session.permanent = True
    return jsonify({"redirect": "/admin"})


@app.route("/admin/payments", methods=["GET"])
@admin_login_required
def admin_list_payments():
    initialize_auth_database()
    with get_database() as connection:
        payments = connection.execute(
            """
            SELECT id, email, utr, amount_paise, created_at
            FROM signup_payments
            WHERE status = 'pending'
            ORDER BY id ASC
            """
        ).fetchall()
    return jsonify({
        "payments": [
            {
                "id": payment["id"],
                "email": payment["email"],
                "utr": payment["utr"],
                "amount": payment["amount_paise"] / 100,
                "created_at": payment["created_at"],
            }
            for payment in payments
        ]
    })


@app.route("/admin/payments/<int:payment_id>/review", methods=["POST"])
@admin_login_required
def admin_review_payment(payment_id):
    payload = request.get_json(silent=True)
    decision = payload.get("decision") if isinstance(payload, dict) else None
    if decision not in {"approve", "reject"}:
        return jsonify({"error": "Decision must be approve or reject."}), 400

    new_status = "approved" if decision == "approve" else "rejected"
    initialize_auth_database()
    with get_database() as connection:
        connection.execute("BEGIN IMMEDIATE")
        payment = connection.execute(
            "SELECT id, email, status FROM signup_payments WHERE id = ?",
            (payment_id,),
        ).fetchone()
        if payment is None:
            return jsonify({"error": "Payment submission not found."}), 404
        if payment["status"] != "pending":
            return jsonify({"error": "This payment submission has already been reviewed."}), 409
        connection.execute(
            """
            UPDATE signup_payments
            SET status = ?, reviewed_at = ?
            WHERE id = ? AND status = 'pending'
            """,
            (new_status, datetime.now(timezone.utc).isoformat(), payment_id),
        )
        if decision == "approve":
            connection.execute(
                """
                INSERT INTO users(email, created_at, status, payment_id)
                VALUES (?, ?, 'active', ?)
                ON CONFLICT(email) DO UPDATE SET
                    status = 'active',
                    payment_id = excluded.payment_id
                """,
                (
                    payment["email"],
                    datetime.now(timezone.utc).isoformat(),
                    payment_id,
                ),
            )
            connection.execute(
                "DELETE FROM email_otps WHERE email = ? AND purpose = 'signup'",
                (payment["email"],),
            )
        else:
            connection.execute(
                """
                UPDATE users
                SET status = 'rejected'
                WHERE email = ? AND payment_id = ? AND status = 'pending_payment'
                """,
                (payment["email"], payment_id),
            )

    if decision == "approve":
        return jsonify({
            "message": (
                "Payment approved. The account is active; the user can sign in "
                "and request an email verification code."
            )
        })
    return jsonify({"message": "Payment rejected."})


@app.route("/admin/logout", methods=["POST"])
@admin_login_required
def payment_admin_logout():
    session.clear()
    return jsonify({"redirect": "/admin"})


@app.route("/auth/logout", methods=["POST"])
def logout():
    session.clear()
    return jsonify({"redirect": "/"})


@app.route("/api/analyze", methods=["POST"])
@login_required
def analyze():
    resume = request.files.get("resume")
    job_description = request.form.get("job_description", "").strip()

    if resume is None or resume.filename == "":
        return jsonify({"error": "Please upload a PDF resume."}), 400
    if not allowed_file(resume.filename):
        return jsonify({"error": "Only PDF resume files are accepted."}), 400
    if len(job_description) < 20:
        return jsonify({
            "error": "Please enter a job description with at least 20 characters."
        }), 400

    try:
        resume_text = extract_pdf_text(resume)
        score = calculate_matching_score(resume_text, job_description)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 500
    except Exception:
        app.logger.exception("Resume analysis failed")
        return jsonify({"error": "The resume could not be analyzed. Please try again."}), 500

    shortlisted = score >= SHORTLIST_THRESHOLD
    return jsonify({
        "score": score,
        "threshold": SHORTLIST_THRESHOLD,
        "shortlisted": shortlisted,
        "result": "Shortlisted" if shortlisted else "Not shortlisted",
        "filename": secure_filename(resume.filename),
    })


if __name__ == "__main__":
    app.run(debug=os.environ.get("FLASK_DEBUG", "").lower() == "true")
