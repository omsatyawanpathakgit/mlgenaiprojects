import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlparse

import app as resume_app


class EmailPaymentAuthenticationTests(unittest.TestCase):
    def setUp(self):
        self.temp_directory = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temp_directory.name) / "test_users.sqlite3"
        self.original_config = {
            "TESTING": resume_app.app.config["TESTING"],
            "SECRET_KEY": resume_app.app.config["SECRET_KEY"],
            "DATABASE": resume_app.app.config["DATABASE"],
            "DATABASE_URL": resume_app.app.config["DATABASE_URL"],
        }
        resume_app.app.config.update(
            TESTING=True,
            SECRET_KEY="unit-test-secret",
            DATABASE=str(self.database_path),
            DATABASE_URL=None,
        )
        self.environment = patch.dict(os.environ, {
            "SMTP_HOST": "smtp.example.com",
            "SMTP_PORT": "587",
            "SMTP_USERNAME": "sender@example.com",
            "SMTP_PASSWORD": "test-password",
            "SMTP_FROM_EMAIL": "sender@example.com",
            "SMTP_USE_SSL": "false",
            "PAYMENT_UPI_ID": "sample-payee@okaxis",
            "PAYMENT_NOTIFICATION_EMAIL": "omsatyawanpathak@gmail.com",
            "ADMIN_REVIEW_PASSWORD": "test-admin-password",
        })
        self.environment.start()
        self.client = resume_app.app.test_client()

    def tearDown(self):
        resume_app.app.config.update(self.original_config)
        self.environment.stop()
        self.temp_directory.cleanup()

    def test_guest_sees_separate_flows_and_cannot_use_analyzer(self):
        page = self.client.get("/")
        analysis = self.client.post("/api/analyze")

        self.assertEqual(page.status_code, 200)
        self.assertIn(b'id="loginTab"', page.data)
        self.assertIn(b'id="signupTab"', page.data)
        self.assertNotIn(b'id="analyzeForm"', page.data)
        self.assertEqual(analysis.status_code, 401)

    def test_postgres_adapter_translates_placeholders_and_write_lock(self):
        connection = Mock()
        adapter = resume_app.PostgresConnectionAdapter(connection)

        adapter.execute("BEGIN IMMEDIATE")
        adapter.execute("SELECT id FROM users WHERE email = ?", ("member@example.com",))

        connection.execute.assert_any_call("BEGIN", ())
        connection.execute.assert_any_call(
            "SELECT id FROM users WHERE email = %s",
            ("member@example.com",),
        )

    def test_existing_user_can_sign_in_by_email_code(self):
        resume_app.initialize_auth_database()
        with resume_app.get_database() as connection:
            connection.execute(
                "INSERT INTO users(email, created_at) VALUES (?, ?)",
                ("member@example.com", "2026-01-01T00:00:00+00:00"),
            )

        with patch.object(resume_app, "send_email_otp") as send_email:
            response = self.client.post(
                "/auth/login/send-code",
                json={"email": "Member@Example.com"},
            )

        self.assertEqual(response.status_code, 200)
        email, code = send_email.call_args.args
        self.assertEqual(email, "member@example.com")
        verify_response = self.client.post(
            "/auth/login/verify-code",
            json={"email": email, "code": code},
        )

        self.assertEqual(verify_response.status_code, 200)
        with self.client.session_transaction() as user_session:
            self.assertEqual(user_session["user_email"], email)

    def test_approved_payment_activates_account_for_email_otp_signin(self):
        start = self.client.post(
            "/auth/signup/start",
            json={"email": "new@example.com"},
        )
        self.assertEqual(start.status_code, 200)
        self.assertEqual(start.get_json()["amount"], 100)
        self.assertEqual(start.get_json()["upi_id"], "sample-payee@okaxis")

        qr = self.client.get("/signup/upi-qr.svg")
        self.assertEqual(qr.status_code, 200)
        self.assertEqual(qr.mimetype, "image/svg+xml")
        qr_parameters = parse_qs(urlparse(resume_app.build_upi_payment_uri()).query)
        self.assertEqual(qr_parameters["pa"], ["sample-payee@okaxis"])
        self.assertEqual(qr_parameters["am"], ["100.00"])
        self.assertEqual(qr_parameters["cu"], ["INR"])

        with patch.object(resume_app, "send_payment_notification") as notify_payment:
            submitted = self.client.post(
                "/auth/signup/submit-payment",
                json={"email": "new@example.com", "utr": "123456789012"},
            )
        self.assertEqual(submitted.status_code, 202)
        notify_payment.assert_called_once()
        notification_email, notification_utr, payment_id = notify_payment.call_args.args
        self.assertEqual(notification_email, "new@example.com")
        self.assertEqual(notification_utr, "123456789012")
        with resume_app.get_database() as connection:
            pending_user = connection.execute(
                "SELECT status, payment_id FROM users WHERE email = ?",
                ("new@example.com",),
            ).fetchone()
        self.assertEqual(tuple(pending_user), ("pending_payment", payment_id))

        pending_login = self.client.post(
            "/auth/login/send-code",
            json={"email": "new@example.com"},
        )
        self.assertEqual(pending_login.status_code, 404)

        with patch.object(resume_app, "send_email_otp") as send_email:
            blocked = self.client.post(
                "/auth/signup/send-code",
                json={"email": "new@example.com"},
            )
        self.assertEqual(blocked.status_code, 409)
        send_email.assert_not_called()

        admin_login = self.client.post(
            "/admin/login",
            json={"password": "test-admin-password"},
        )
        self.assertEqual(admin_login.status_code, 200)
        pending = self.client.get("/admin/payments")
        payment_id = pending.get_json()["payments"][0]["id"]

        with patch.object(resume_app, "send_email_otp") as send_email:
            approved = self.client.post(
                f"/admin/payments/{payment_id}/review",
                json={"decision": "approve"},
            )
        self.assertEqual(approved.status_code, 200)
        self.assertIn("account is active", approved.get_json()["message"])
        send_email.assert_not_called()
        with resume_app.get_database() as connection:
            active_user = connection.execute(
                "SELECT status FROM users WHERE email = ?",
                ("new@example.com",),
            ).fetchone()
        self.assertEqual(active_user["status"], "active")
        signup_status = self.client.post(
            "/auth/signup/status",
            json={"email": "new@example.com"},
        )
        self.assertEqual(signup_status.get_json()["status"], "registered")

        with patch.object(resume_app, "send_email_otp") as send_email:
            login_code_sent = self.client.post(
                "/auth/login/send-code",
                json={"email": "new@example.com"},
            )
        self.assertEqual(login_code_sent.status_code, 200)
        login_email, login_code = send_email.call_args.args
        self.assertEqual(login_email, "new@example.com")
        verify = self.client.post(
            "/auth/login/verify-code",
            json={"email": "new@example.com", "code": login_code},
        )
        self.assertEqual(verify.status_code, 200)
        with self.client.session_transaction() as user_session:
            self.assertEqual(user_session["user_email"], "new@example.com")

        connection = sqlite3.connect(self.database_path)
        try:
            user = connection.execute(
                "SELECT email, status FROM users WHERE email = ?",
                ("new@example.com",),
            ).fetchone()
            status = connection.execute(
                "SELECT status FROM signup_payments WHERE id = ?",
                (payment_id,),
            ).fetchone()
        finally:
            connection.close()
        self.assertEqual(user, ("new@example.com", "active"))
        self.assertEqual(status, ("approved",))

    def test_existing_approved_payment_enables_signin(self):
        resume_app.initialize_auth_database()
        with resume_app.get_database() as connection:
            cursor = connection.execute(
                """
                INSERT INTO signup_payments(email, utr, amount_paise, status, created_at)
                VALUES (?, ?, ?, 'approved', ?)
                """,
                (
                    "legacy@example.com",
                    "555566667777",
                    10000,
                    "2026-01-01T00:00:00+00:00",
                ),
            )
            connection.execute(
                """
                INSERT INTO users(email, created_at, status, payment_id)
                VALUES (?, ?, 'pending_payment', ?)
                """,
                (
                    "legacy@example.com",
                    "2026-01-01T00:00:00+00:00",
                    cursor.lastrowid,
                ),
            )

        with patch.object(resume_app, "send_email_otp"):
            response = self.client.post(
                "/auth/login/send-code",
                json={"email": "legacy@example.com"},
            )

        self.assertEqual(response.status_code, 200)

    def test_account_is_not_created_when_payment_notification_fails(self):
        with patch.object(
            resume_app,
            "send_payment_notification",
            side_effect=ValueError("test email failure"),
        ):
            response = self.client.post(
                "/auth/signup/submit-payment",
                json={"email": "retry@example.com", "utr": "987654321012"},
            )

        self.assertEqual(response.status_code, 502)
        self.assertIn("could not be emailed", response.get_json()["error"])
        with resume_app.get_database() as connection:
            user = connection.execute(
                "SELECT 1 FROM users WHERE email = ?",
                ("retry@example.com",),
            ).fetchone()
            payment = connection.execute(
                "SELECT 1 FROM signup_payments WHERE email = ?",
                ("retry@example.com",),
            ).fetchone()
        self.assertIsNone(user)
        self.assertIsNone(payment)

    def test_payment_notification_contains_signup_details_and_review_inbox(self):
        with patch.object(resume_app, "send_email_message") as send_message:
            resume_app.send_payment_notification(
                "person@example.com",
                "123456789012",
                17,
            )

        message = send_message.call_args.args[0]
        self.assertEqual(message["To"], "omsatyawanpathak@gmail.com")
        self.assertIn("person@example.com", message.get_content())
        self.assertIn("123456789012", message.get_content())

    def test_rejected_payment_releases_pending_account_for_retry(self):
        with patch.object(resume_app, "send_payment_notification"):
            first = self.client.post(
                "/auth/signup/submit-payment",
                json={"email": "retry@example.com", "utr": "111122223333"},
            )
        self.assertEqual(first.status_code, 202)

        admin_login = self.client.post(
            "/admin/login",
            json={"password": "test-admin-password"},
        )
        self.assertEqual(admin_login.status_code, 200)
        with resume_app.get_database() as connection:
            payment_id = connection.execute(
                "SELECT id FROM signup_payments WHERE email = ?",
                ("retry@example.com",),
            ).fetchone()["id"]
        rejected = self.client.post(
            f"/admin/payments/{payment_id}/review",
            json={"decision": "reject"},
        )
        self.assertEqual(rejected.status_code, 200)
        with resume_app.get_database() as connection:
            account_status = connection.execute(
                "SELECT status FROM users WHERE email = ?",
                ("retry@example.com",),
            ).fetchone()["status"]
        self.assertEqual(account_status, "rejected")

        with patch.object(resume_app, "send_payment_notification"):
            retried = self.client.post(
                "/auth/signup/submit-payment",
                json={"email": "retry@example.com", "utr": "444455556666"},
            )
        self.assertEqual(retried.status_code, 202)
        with resume_app.get_database() as connection:
            retry_user = connection.execute(
                "SELECT status, payment_id FROM users WHERE email = ?",
                ("retry@example.com",),
            ).fetchone()
        self.assertEqual(retry_user["status"], "pending_payment")
        self.assertNotEqual(retry_user["payment_id"], payment_id)

    def test_email_without_account_cannot_use_login_or_duplicate_signup(self):
        login = self.client.post(
            "/auth/login/send-code",
            json={"email": "unregistered@example.com"},
        )
        self.assertEqual(login.status_code, 404)

        resume_app.initialize_auth_database()
        with resume_app.get_database() as connection:
            connection.execute(
                "INSERT INTO users(email, created_at) VALUES (?, ?)",
                ("existing@example.com", "2026-01-01T00:00:00+00:00"),
            )
        signup = self.client.post(
            "/auth/signup/start",
            json={"email": "existing@example.com"},
        )
        self.assertEqual(signup.status_code, 409)

    def test_admin_login_reports_only_missing_admin_password_setting(self):
        with patch.dict(os.environ, {"ADMIN_REVIEW_PASSWORD": ""}):
            response = self.client.post(
                "/admin/login",
                json={"password": "not-configured"},
            )

        self.assertEqual(response.status_code, 503)
        self.assertEqual(
            response.get_json()["error"],
            "Set ADMIN_REVIEW_PASSWORD in the private .env file, then restart the app.",
        )


if __name__ == "__main__":
    unittest.main()
