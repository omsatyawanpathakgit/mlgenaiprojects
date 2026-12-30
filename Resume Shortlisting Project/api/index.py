import os
from pathlib import Path

from flask import Flask, jsonify, render_template, request
from werkzeug.utils import secure_filename


PROJECT_ROOT = Path(__file__).resolve().parent.parent
MODEL_PATH = PROJECT_ROOT / "resume_shortlisting_model"
ALLOWED_EXTENSIONS = {"pdf"}
MAX_CONTENT_LENGTH = 10 * 1024 * 1024
SHORTLIST_THRESHOLD = 60.0

app = Flask(
    __name__,
    template_folder=str(PROJECT_ROOT / "templates"),
)
app.config.update(
    MAX_CONTENT_LENGTH=MAX_CONTENT_LENGTH,
)

_model = None


def allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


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
    return render_template("index.html")


@app.route("/api/analyze", methods=["POST"])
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
