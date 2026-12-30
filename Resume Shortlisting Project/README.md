# Resume Match

The app compares PDF resumes and job descriptions with the included Sentence-BERT model.
Analysis is free and public: no account, sign-in, signup, or payment is required.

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

The resume matcher runs on CPU, so `requirements.txt` pins the CPU-only PyTorch wheel instead of allowing an unnecessary GPU/CUDA build. The model and Python dependencies may exceed Vercel's standard Python function limit. The project includes `vercel.json` for the Flask function and model files; deployment may require Vercel Large Functions support and the project environment variable `VERCEL_SUPPORT_LARGE_FUNCTIONS=1`.
