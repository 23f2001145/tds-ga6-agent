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

EMAIL = os.environ.get("GA6_EMAIL", "23f2001145@ds.study.iitm.ac.in")
QUESTION_ID = "q-night-chart-server"
BASE_URL = os.environ.get("BASE_URL", "https://exam.sanand.workers.dev")
GITHUB_OWNER = os.environ.get("GITHUB_OWNER", "23f2001145")
GITHUB_REPO = os.environ.get("GITHUB_REPO", "tds-ga6-chart")

QUIZ_SIGN = os.environ.get("GA6_QUIZ_SIGN", "")
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")

client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None
EXPECTED_KEYS = [f"D{i:02d}" for i in range(1, 13)]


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
    text = re.sub(r"gh[pousr]_[A-Za-z0-9_]+", "[REDACTED_TOKEN]", text)
    text = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "[REDACTED_EMAIL]", text)
    return text


def gh(resp: requests.Response) -> dict:
    """Raise on any GitHub API error so a failed step never produces a bad commit."""
    resp.raise_for_status()
    return resp.json()


def github_commit_files(files_dict: dict, commit_msg: str) -> str:
    """Atomically commits files to main with strict error checking and returns the commit permalink."""
    headers = {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
    }
    api = f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}"

    r_repo = requests.get(api, headers=headers, timeout=15)
    if r_repo.status_code == 404:
        gh(requests.post(
            "https://api.github.com/user/repos",
            headers=headers,
            json={"name": GITHUB_REPO, "private": False, "auto_init": True},
            timeout=15,
        ))
        time.sleep(2)
    else:
        r_repo.raise_for_status()

    base_sha = gh(requests.get(f"{api}/git/ref/heads/main", headers=headers, timeout=15))["object"]["sha"]
    base_tree = gh(requests.get(f"{api}/git/commits/{base_sha}", headers=headers, timeout=15))["tree"]["sha"]

    tree_items = []
    for path, content in files_dict.items():
        blob = gh(requests.post(
            f"{api}/git/blobs",
            headers=headers,
            json={"content": scrub_secrets(content), "encoding": "utf-8"},
            timeout=15,
        ))
        tree_items.append({"path": path, "mode": "100644", "type": "blob", "sha": blob["sha"]})

    new_tree = gh(requests.post(
        f"{api}/git/trees",
        headers=headers,
        json={"base_tree": base_tree, "tree": tree_items},
        timeout=15,
    ))
    new_commit = gh(requests.post(
        f"{api}/git/commits",
        headers=headers,
        json={"message": commit_msg, "tree": new_tree["sha"], "parents": [base_sha]},
        timeout=15,
    ))
    commit_sha = new_commit["sha"]

    gh(requests.patch(
        f"{api}/git/refs/heads/main",
        headers=headers,
        json={"sha": commit_sha},
        timeout=15,
    ))
    return f"https://github.com/{GITHUB_OWNER}/{GITHUB_REPO}/blob/{commit_sha}/report.json"


def to_int(val) -> int:
    cleaned = str(val).replace(",", "").replace("$", "").strip()
    return int(round(float(cleaned)))


def validate_report(report: dict) -> None:
    """Refuse to commit or submit anything incomplete or malformed."""
    if not re.fullmatch(r"[a-f0-9]{16,32}", str(report.get("assignment", ""))):
        raise ValueError(f"assignment ID missing or malformed: {report.get('assignment')!r}")
    values = report.get("values", {})
    missing = [k for k in EXPECTED_KEYS if k not in values]
    if missing:
        raise ValueError(f"missing keys: {missing}")
    for k in EXPECTED_KEYS:
        if not isinstance(values[k], int):
            raise ValueError(f"{k} is not an integer: {values[k]!r}")


def try_direct_extract(html_text: str) -> dict | None:
    """Attempts deterministic regex extraction of assignment ID and D01..D12 values."""
    assignment_match = re.search(r'["\']assignment["\']\s*:\s*["\']([a-f0-9]{16,32})["\']', html_text, re.I)
    if not assignment_match:
        assignment_match = re.search(r'assignment["\']?\s*[:=]\s*["\']?([a-f0-9]{16,32})', html_text, re.I)

    pairs = re.findall(r'["\']?(D\d{2})["\']?\s*:\s*["\']?\$?([\d,]+(?:\.\d+)?)["\']?', html_text)
    if assignment_match and pairs:
        values = {k: to_int(v) for k, v in pairs}
        if all(k in values for k in EXPECTED_KEYS):
            report = {
                "assignment": assignment_match.group(1),
                "values": {k: values[k] for k in EXPECTED_KEYS},
            }
            validate_report(report)
            return report
    return None


def extract_report(html_text: str) -> tuple[dict, str]:
    """Regex-first extraction with Gemini fallback, null guard, and strict validation."""
    report = try_direct_extract(html_text)
    if report:
        return report, "direct_regex"

    if client is None:
        raise RuntimeError("no Gemini client configured")

    prompt = (
        "You are given the HTML/SVG/JS source of a chart page for 'The chart without a CSV'.\n"
        "Return ONLY a JSON object with keys `assignment` (string, the hex ID shown on the chart) "
        "and `values` (object mapping D01..D12 to EXACT whole-number integers read from the page's own data). "
        "CRITICAL: Do NOT round values to Y-axis gridlines or tick marks (like multiples of 25000 or 50000). "
        "If a value cannot be read exactly from the source, use null for it. "
        "No markdown fences, no commentary.\n\n"
        f"CHART SOURCE:\n{html_text[:120000]}"
    )
    resp = client.models.generate_content(
        model=GEMINI_MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(temperature=0.0),
    )
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", resp.text.strip(), flags=re.DOTALL).strip()
    parsed = json.loads(raw)
    values = {str(k): (to_int(v) if v is not None else None) for k, v in parsed.get("values", {}).items()}
    if any(values.get(k) is None for k in EXPECTED_KEYS):
        raise ValueError("some values could not be read exactly (returned null); not submitting")

    report = {
        "assignment": str(parsed.get("assignment", "")).strip(),
        "values": {k: values[k] for k in EXPECTED_KEYS},
    }
    validate_report(report)
    return report, f"gemini ({GEMINI_MODEL})"


def run_ga6_loop():
    if not (QUIZ_SIGN and GITHUB_TOKEN and client):
        print("[GA6] Missing GA6_QUIZ_SIGN, GITHUB_TOKEN, or GEMINI_API_KEY.", flush=True)
        return

    print(f"[GA6] Watcher online (model={GEMINI_MODEL}). Polling /night-chart-status every 30s...", flush=True)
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
                    q_resp.raise_for_status()

                    report, method = extract_report(q_resp.text)
                    readme = (
                        "# The Chart Without a CSV\n\n"
                        f"- **Assignment:** `{report['assignment']}`\n"
                        f"- **Data Points Extracted:** {len(report['values'])}\n"
                        f"- **Method:** `{method}`\n"
                    )
                    extract_txt = (
                        "# Reproducible Extraction — The Chart Without a CSV\n"
                        f"# Method: {method}\n\n"
                        "1. Fetch `/questionData` with environment-configured session credentials.\n"
                        "2. Attempt deterministic regex extraction of `assignment` and `D01`–`D12` numeric series.\n"
                        "3. Fall back to Gemini structured parsing with strict exact-value instructions and null guard.\n"
                        "4. Validate hex `assignment` ID and all 12 integer keys (D01–D12) before committing.\n"
                        "5. Commit `report.json`, `README.md`, and `extract.txt` atomically and submit the commit permalink.\n"
                    )
                    permalink = github_commit_files(
                        {
                            "report.json": json.dumps(report, indent=2),
                            "README.md": readme,
                            "extract.txt": extract_txt,
                        },
                        f"Add report.json for {report['assignment']}",
                    )
                    print(f"[GA6] Committed ({method}): {permalink}", flush=True)

                    sub = requests.post(
                        f"{BASE_URL}/night-chart-submit",
                        json={"email": EMAIL, "quizSign": QUIZ_SIGN, "url": permalink},
                        timeout=20,
                    )
                    print(f"[GA6] Submit ({sub.status_code}): {sub.text}", flush=True)
        except Exception as e:
            print(f"[GA6] Error: {e}", flush=True)

        time.sleep(30)


if __name__ == "__main__":
    threading.Thread(target=start_health_server, daemon=True).start()
    run_ga6_loop()
