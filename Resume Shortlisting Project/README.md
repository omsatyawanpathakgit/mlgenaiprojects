# Resume Match

The app compares PDF resumes and job descriptions with the included Sentence-BERT model. Applicants do not need an account or payment.
Optional resume feedback is generated with Groq only when the applicant selects the consent option. The extracted resume text and job description are sent to Groq for that request.

## Configuration

Copy `.env.example` to `.env` to customize the project settings:

- `PROJECT_ROOT`: project directory (`.` uses the project directory automatically).
- `MODEL_PATH`: Sentence-BERT model directory, relative to the project root or as an absolute path.
- `ALLOWED_EXTENSIONS`: comma-separated allowed resume extensions.
- `MAX_CONTENT_LENGTH`: maximum upload size in bytes.
- `SHORTLIST_THRESHOLD`: minimum match percentage used for shortlist results.
- `GROQ_API_KEY`: Groq API key for optional AI-generated resume feedback.
- `FLASK_DEBUG`: set to `true` only for local development.

Add your Groq API key to `.env` as `GROQ_API_KEY=...`; do not commit the key. Install dependencies again with `python -m pip install -r requirements.txt` to install the Groq SDK.

## Install and run

```powershell
python -m pip install -r requirements.txt
python api/index.py
```

Or, from the project directory using the workspace virtual environment:

```powershell
& "..\.venv\Scripts\python.exe" -m pip install -r requirements.txt
& "..\.venv\Scripts\python.exe" api\index.py
```

## Deploy to Vercel

The Flask app serves both the page in `templates/` and the API. [api/index.py](api/index.py) contains all backend code and is the Vercel WSGI entrypoint. Set the project root to `Resume Shortlisting Project`.

Vercel Functions limit request bodies to about 4.5 MB. On Vercel the app therefore accepts resume files up to 4 MB, leaving room for the multipart form data; locally, the limit remains controlled by `MAX_CONTENT_LENGTH`.

For deployed feedback, add `GROQ_API_KEY` under **Vercel Project Settings → Environment Variables**. Select **Production** (and **Preview** if needed), save, and redeploy. Vercel intentionally excludes local `.env` files; do not commit the key or add it to `vercel.json`.

The resume matcher runs on CPU, so `requirements.txt` pins the CPU-only PyTorch wheel instead of allowing an unnecessary GPU/CUDA build. The model and Python dependencies may exceed Vercel's standard Python function limit. The project includes `vercel.json` for the Flask function and model files; deployment may require Vercel Large Functions support and the project environment variable `VERCEL_SUPPORT_LARGE_FUNCTIONS=1`.
