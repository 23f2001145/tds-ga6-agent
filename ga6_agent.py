import os
import re
import json
import time
import threading
import urllib.parse
from http.server import HTTPServer, BaseHTTPRequestHandler
import requests
from google import genai
from google.genai import types

EMAIL = "23f2001145@ds.study.iitm.ac.in"
QUESTION_ID = "q-night-chart-server"
BASE_URL = "https://exam.sanand.workers.dev"
GITHUB_OWNER = "23f2001145"
GITHUB_REPO = "tds-ga6-chart"

QUIZ_SIGN = os.environ.get("GA6_QUIZ_SIGN", "")
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")

client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None


class _Health(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, *args):
        pass


def start_health_server():
    port = int(os.environ.get("PORT", 8000))
    server = HTTPServer(("0.0.0.0", port), _Health)
    print(f"[GA6] Health server bound to 0.0.0.0:{port}", flush=True)
    server.serve_forever()


def scrub_secrets(text: str) -> str:
    """Ensures no student email, quizSign, or GitHub token is ever committed publicly."""
    for secret in [EMAIL, QUIZ_SIGN, GITHUB_TOKEN]:
        if secret:
            text = text.replace(secret, "[REDACTED]")
    text = re.sub(r"v2\.\d+\.[A-Za-z0-9+/=%_-]+", "[REDACTED_SIGN]", text)
    text = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "[REDACTED_EMAIL]", text)
    return text


def github_commit_files(files_dict: dict, commit_msg: str) -> str:
    """Atomically commits files to main and returns the exact commit blob permalink."""
    headers = {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
    }
    api = f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}"

    r_repo = requests.get(api, headers=headers, timeout=15)
    if r_repo.status_code == 404:
        requests.post(
            "https://api.github.com/user/repos",
            headers=headers,
            json={"name": GITHUB_REPO, "private": False, "auto_init": True},
            timeout=15,
        )
        time.sleep(2)

    ref = requests.get(f"{api}/git/ref/heads/main", headers=headers, timeout=15).json()
    base_sha = ref["object"]["sha"]
    commit_data = requests.get(f"{api}/git/commits/{base_sha}", headers=headers, timeout=15).json()
    base_tree = commit_data["tree"]["sha"]

    tree_items = []
    for path, content in files_dict.items():
        clean_content = scrub_secrets(content)
        blob = requests.post(
            f"{api}/git/blobs",
            headers=headers,
            json={"content": clean_content, "encoding": "utf-8"},
            timeout=15,
        ).json()
        tree_items.append({"path": path, "mode": "100644", "type": "blob", "sha": blob["sha"]})

    new_tree = requests.post(
        f"{api}/git/trees",
        headers=headers,
        json={"base_tree": base_tree, "tree": tree_items},
        timeout=15,
    ).json()

    new_commit = requests.post(
        f"{api}/git/commits",
        headers=headers,
        json={"message": commit_msg, "tree": new_tree["sha"], "parents": [base_sha]},
        timeout=15,
    ).json()

    commit_sha = new_commit["sha"]
    requests.patch(
        f"{api}/git/refs/heads/main",
        headers=headers,
        json={"sha": commit_sha},
        timeout=15,
    )
    return f"https://github.com/{GITHUB_OWNER}/{GITHUB_REPO}/blob/{commit_sha}/report.json"


def try_direct_extract(html_text: str) -> dict | None:
    """Attempts deterministic regex extraction of assignment ID and D01..D12 values."""
    assignment_match = re.search(r'["\']assignment["\']\s*:\s*["\']([a-f0-9]{16,32})["\']', html_text, re.I)
    if not assignment_match:
        assignment_match = re.search(r'assignment["\']?\s*[:=]\s*["\']?([a-f0-9]{16,32})', html_text, re.I)

    # Match explicit JSON/JS object mappings like "D01": 64592
    pairs = re.findall(r'["\']?(D\d{2})["\']?\s*:\s*(\d+(?:\.\d+)?)', html_text)
    if assignment_match and len(pairs) >= 10:
        values = {k: int(round(float(v))) for k, v in pairs}
        return {"assignment": assignment_match.group(1), "values": values}
    return None


def solve_chart_html(html_text: str) -> tuple[dict, str]:
    """Extracts exact assignment ID and whole-dollar integer revenue values from /questionData."""
    parsed = try_direct_extract(html_text)
    method = "direct_regex"

    if not parsed:
        method = "gemini_exact"
        prompt = (
            "You are given the HTML/SVG/JS source of an interactive chart page for 'The chart without a CSV'.\n"
            "Extract:\n"
            "1. The exact `assignment` ID string shown on the chart.\n"
            "2. Every date code (e.g., D01, D02, ...) mapped to its EXACT whole-dollar integer revenue.\n\n"
            "CRITICAL: Do NOT round values to Y-axis gridlines or tick marks (like multiples of 25000 or 50000). "
            "Read the exact underlying numeric values from inline JavaScript data arrays, JSON blobs, SVG data-* attributes, "
            "title/tooltip text, or by precisely interpolating SVG coordinates against the axis scale.\n"
            "Return ONLY valid JSON with keys `assignment` (string) and `values` (object mapping date codes to integers). "
            "No markdown fences, no commentary.\n\n"
            f"CHART SOURCE:\n{html_text[:120000]}"
        )
        resp = client.models.generate_content(
            model="gemini-3.5-flash-lite",
            contents=prompt,
            config=types.GenerateContentConfig(temperature=0.0),
        )
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", resp.text.strip(), flags=re.DOTALL).strip()
        parsed = json.loads(raw)
        parsed["values"] = {str(k): int(round(float(v))) for k, v in parsed["values"].items()}

    extract_txt = (
        f"# Reproducible Extraction — The Chart Without a CSV\n"
        f"# Method: {method}\n"
        f"# Assignment: {parsed['assignment']}\n"
        f"# Points extracted: {len(parsed['values'])}\n\n"
        f"## Procedure\n"
        f"1. Fetch `/questionData` using environment-configured session credentials.\n"
        f"2. Attempt deterministic extraction of `assignment` and `Dxx` numeric series from embedded JSON/JS.\n"
        f"3. Fall back to LLM coordinate/data parsing if values are only encoded in SVG/script geometry.\n"
        f"4. Commit `report.json`, `README.md`, and `extract.txt` atomically and submit the commit permalink.\n\n"
        f"## Scrubbed Source Snippet\n"
        f"{scrub_secrets(html_text[:15000])}\n"
    )
    return parsed, extract_txt


def run_ga6_loop():
    if not QUIZ_SIGN or not GITHUB_TOKEN or not client:
        print("[GA6] Missing GA6_QUIZ_SIGN, GITHUB_TOKEN, or GEMINI_API_KEY.", flush=True)
        return

    print("[GA6] Watcher online. Polling /night-chart-status every 30s...", flush=True)
    params = urllib.parse.urlencode({"email": EMAIL, "quizSign": QUIZ_SIGN, "questionId": QUESTION_ID})
    attempts_for_window = 0
    last_deadline = None

    while True:
        try:
            r = requests.get(f"{BASE_URL}/night-chart-status?{params}", timeout=15)
            if r.ok:
                status = r.json()
                deadline = status.get("deadline")
                if deadline != last_deadline:
                    attempts_for_window = 0
                    last_deadline = deadline

                if status.get("active") and float(status.get("score", 0)) < 1.0 and attempts_for_window < 3:
                    attempts_for_window += 1
                    print(f"[GA6] CHART OPEN! Attempt {attempts_for_window}/3. Deadline: {deadline}", flush=True)
                    q_resp = requests.get(f"{BASE_URL}/questionData?{params}", timeout=20)
                    if q_resp.ok:
                        report_obj, extract_txt = solve_chart_html(q_resp.text)
                        readme = (
                            f"# The Chart Without a CSV\n\n"
                            f"- **Assignment:** `{report_obj['assignment']}`\n"
                            f"- **Data Points Extracted:** {len(report_obj['values'])}\n"
                        )
                        permalink = github_commit_files(
                            {
                                "report.json": json.dumps(report_obj, indent=2),
                                "README.md": readme,
                                "extract.txt": extract_txt,
                            },
                            f"Add report.json for {report_obj['assignment']}",
                        )
                        print(f"[GA6] Committed permalink: {permalink}", flush=True)
                        sub = requests.post(
                            f"{BASE_URL}/night-chart-submit",
                            json={"email": EMAIL, "quizSign": QUIZ_SIGN, "url": permalink},
                            timeout=20,
                        )
                        print(f"[GA6] Submit ({sub.status_code}): {sub.text}", flush=True)
        except Exception as e:
            print(f"[GA6] Poll error: {e}", flush=True)

        time.sleep(30)


if __name__ == "__main__":
    threading.Thread(target=start_health_server, daemon=True).start()
    run_ga6_loop()
