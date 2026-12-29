# Resume Match

The app compares PDF resumes and job descriptions with the included Sentence-BERT model. Existing users sign in by email OTP. New users submit a ₹100 UPI payment reference; the app emails the signup email and reference to the review inbox, then creates a pending account. Once an admin verifies and approves the payment, the account becomes active and the user can sign in with an email OTP.

## Configure the app

Copy `.env.example` to `.env` and set your values. Do not commit `.env`.

- `FLASK_SECRET_KEY`: a long random secret for Flask sessions and OTP hashing.
- `DATABASE_URL`: optional hosted Postgres connection string; if unset, the app uses local SQLite.
- `SMTP_*`: SMTP mail settings; for Gmail use an App Password, not your normal account password.
- `PAYMENT_NOTIFICATION_EMAIL`: inbox receiving submitted email addresses and UPI references (defaults to `omsatyawanpathak@gmail.com`).
- `PAYMENT_UPI_ID`: the VPA encoded in the static ₹100 QR.
- `ADMIN_REVIEW_PASSWORD`: a strong password for the payment review page at `/admin`.
- `COOKIE_SECURE=true` when serving the site over HTTPS.

## Payment review is manual

A static UPI QR cannot tell this Flask server whether money was received. A successful notification email is not proof of payment. Signup remains pending until an administrator checks the amount, recipient, and transaction reference in the UPI/bank app and approves it at `/admin`. After approval, the user can request a sign-in OTP; access still requires control of the registered email. Never approve based only on the UTR submitted by the user.

## Install and run

```powershell
Copy-Item .env.example .env
python -m pip install -r requirements.txt
python api/app.py
```

Or, from the project directory when using the workspace virtual environment:

```powershell
& "..\.venv\Scripts\python.exe" -m pip install -r requirements.txt
& "..\.venv\Scripts\python.exe" api\app.py
```

Email accounts, submitted payment references, and short-lived OTP hashes are stored in the local `users.sqlite3` database. Codes expire after 10 minutes, allow at most five guesses, and requests are limited to one every 30 seconds and five per address per hour.

## Deploy to Vercel

The Flask app serves both the pages in `templates/` and the API. The root `app.py` is the Vercel WSGI entrypoint. In Vercel, set the project root to `Resume Shortlisting Project`.

Vercel Functions do not provide durable storage for SQLite. For deployment, connect a Neon Postgres database through the Vercel Marketplace and set its connection string as `DATABASE_URL`. The app uses SQLite locally when `DATABASE_URL` is unset, and Postgres when it is configured. The local `users.sqlite3` is intentionally excluded from deployment; local accounts and payment submissions are not migrated.

Add the other private settings from `.env.example` to the Vercel project's environment variables, including `FLASK_SECRET_KEY`, the `SMTP_*` settings, `ADMIN_REVIEW_PASSWORD`, and `PAYMENT_UPI_ID`. Set `COOKIE_SECURE=true` for the HTTPS deployment. Never commit `.env` or paste secret values into chat.

The resume matcher runs on CPU, so `requirements.txt` pins the CPU-only PyTorch wheel instead of allowing an unnecessary GPU/CUDA build. The model and Python dependencies still exceed Vercel's standard 500 MB Python function limit. The project includes `vercel.json` for the Flask function and model files; deployment also requires Vercel Large Functions support (up to 5 GB, currently beta) and the project environment variable `VERCEL_SUPPORT_LARGE_FUNCTIONS=1`. Vercel Hobby functions have 2 GB memory, so confirm the model loads and analyze requests stay within memory and execution limits; otherwise use a larger supported plan or host inference separately.

To deploy, sign in to Vercel with the CLI or import the GitHub repository, select `Resume Shortlisting Project` as the root directory, connect Neon, add the environment variables above, and deploy. The first deployment may go to production; verify the environment and payment configuration before deploying.
