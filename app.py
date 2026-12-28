import csv
import io
import os
import sqlite3
import tempfile
import urllib.parse
from dotenv import load_dotenv
from flask import Flask, Response, render_template, request, redirect, url_for, session
from google import genai
from pydantic import BaseModel
from werkzeug.security import generate_password_hash, check_password_hash
from parser import clean_text, extract_text

load_dotenv()

app = Flask(__name__)
app.secret_key = "super_secret_key_change_this"

# Initialize Gemini AI client
client = genai.Client(api_key=os.environ.get("GEMINI_API_KEY"))

LAST_RESULTS = []

# Structured JSON schema for Gemini AI output
class JobRecommendation(BaseModel):
    role: str
    match_pct: int
    matched_skills: list[str]
    reason: str

class ResumeAIAnalysis(BaseModel):
    detected_skills: list[str]
    recommended_skills_to_learn: list[str]
    recommendations: list[JobRecommendation]

def init_db():
    conn = sqlite3.connect("users.db")
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT UNIQUE NOT NULL,
            password TEXT NOT NULL
        )
    """)
    conn.commit()
    conn.close()

init_db()

def analyze_resume_with_ai(resume_text):
    prompt = f"""
    You are an expert AI career advisor and technical recruiter.
    Analyze the following resume text carefully.
    1. Extract all technical, domain, and soft skills found in the resume.
    2. Suggest 3 to 5 complementary skills the candidate should learn to strengthen their profile.
    3. Recommend the top 4 real-world job roles best suited for this candidate based on their projects, skills, and education.
       - For each role, provide a realistic match_pct (0 to 100), the key skills from their resume that qualify them, and a short 1-sentence reason why they fit.

    Resume Text:
    {resume_text}
    """

    response = client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=prompt,
        config={
            "response_mime_type": "application/json",
            "response_schema": ResumeAIAnalysis,
        },
    )

    analysis = ResumeAIAnalysis.model_validate_json(response.text)
    recommendations = []

    for job in analysis.recommendations[:4]:
        top_skills = " ".join(job.matched_skills[:3])
        search_query = f"{job.role} {top_skills}".strip()

        linkedin_params = urllib.parse.urlencode({
            "keywords": search_query,
            "location": "India",
            "f_TPR": "r604800"
        })
        linkedin_link = f"https://www.linkedin.com/jobs/search/?{linkedin_params}"

        clean_role = job.role.replace("/", " ").replace("-", " ")
        naukri_slug = "-".join(clean_role.lower().split())
        naukri_params = urllib.parse.urlencode({"k": search_query})
        naukri_link = f"https://www.naukri.com/{naukri_slug}-jobs?{naukri_params}"

        recommendations.append({
            "role": job.role,
            "match_pct": job.match_pct,
            "matched_skills": job.matched_skills,
            "reason": job.reason,
            "linkedin_url": linkedin_link,
            "naukri_url": naukri_link
        })

    recommendations.sort(key=lambda x: x["match_pct"], reverse=True)
    top_score = recommendations[0]["match_pct"] if recommendations else 0

    return {
        "final_score": top_score,
        "matched_skills": analysis.detected_skills,
        "missing_skills": analysis.recommended_skills_to_learn,
        "recommended_jobs": recommendations
    }

@app.route("/")
def home():
    if "user" in session:
        return redirect(url_for("dashboard"))
    return redirect(url_for("login"))

@app.route("/register", methods=["GET", "POST"])
def register():
    error = None
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")

        if password != confirm_password:
            error = "Passwords do not match!"
        else:
            hashed_pw = generate_password_hash(password)
            try:
                conn = sqlite3.connect("users.db")
                cursor = conn.cursor()
                cursor.execute("INSERT INTO users (email, password) VALUES (?, ?)", (email, hashed_pw))
                conn.commit()
                conn.close()
                return redirect(url_for("login", registered="1"))
            except sqlite3.IntegrityError:
                error = "This Email ID is already registered!"

    return render_template("register.html", error=error)

@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    success = "Account created successfully! Please log in." if request.args.get("registered") else None

    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        conn = sqlite3.connect("users.db")
        cursor = conn.cursor()
        cursor.execute("SELECT password FROM users WHERE email = ?", (email,))
        row = cursor.fetchone()
        conn.close()

        if row and check_password_hash(row[0], password):
            session["user"] = email
            return redirect(url_for("dashboard"))
        else:
            error = "Invalid Email ID or Password!"

    return render_template("login.html", error=error, success=success)

@app.route("/dashboard", methods=["GET", "POST"])
def dashboard():
    if "user" not in session:
        return redirect(url_for("login"))

    global LAST_RESULTS
    results = []
    error = None

    if request.method == "POST":
        uploaded_files = request.files.getlist("resumes")

        if not uploaded_files or not uploaded_files[0].filename:
            error = "Please upload at least one resume."
        else:
            all_analyzed = []

            for file in uploaded_files:
                if file and file.filename:
                    suffix = "." + file.filename.split(".")[-1]
                    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                        file.save(tmp.name)
                        tmp_path = tmp.name

                    try:
                        raw_text = extract_text(tmp_path)
                    finally:
                        if os.path.exists(tmp_path):
                            os.remove(tmp_path)

                    cleaned_resume = clean_text(raw_text)
                    result = analyze_resume_with_ai(cleaned_resume)
                    result["candidate"] = file.filename
                    all_analyzed.append(result)

            all_analyzed.sort(key=lambda x: x["final_score"], reverse=True)
            LAST_RESULTS = all_analyzed
            results = all_analyzed

    return render_template(
        "index.html",
        user=session["user"],
        results=results,
        error=error,
    )

@app.route("/download_csv")
def download_csv():
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "Rank", "Candidate", "Top Role Fit (%)",
        "AI-Detected Skills", "Recommended Skills to Learn", "AI-Recommended Jobs"
    ])
    for idx, r in enumerate(LAST_RESULTS, start=1):
        jobs_str = ", ".join(
            f"{j['role']} ({j['match_pct']}%)" if isinstance(j, dict) else str(j)
            for j in r.get("recommended_jobs", [])
        )
        writer.writerow([
            idx,
            r["candidate"],
            r["final_score"],
            ", ".join(r.get("matched_skills", [])),
            ", ".join(r.get("missing_skills", [])),
            jobs_str
        ])
    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment;filename=ai_resume_analysis.csv"},
    )

@app.route("/logout")
def logout():
    session.pop("user", None)
    return redirect(url_for("login"))

if __name__ == "__main__":
    app.run(debug=True, use_reloader=False)