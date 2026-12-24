#!/usr/bin/env python3
"""
Repo-wide AI Debugger for Jenkins
Deterministically locates errors (file + line) before invoking AI.
"""

import argparse
import datetime
import os
import re
from pathlib import Path

import requests

# ---------------- CONFIG ---------------- #

SUPPORTED_EXTENSIONS = {
    '.py', '.sh', '.bash', '.js', '.ts', '.java', '.go', '.yaml', '.yml',
    '.json', '.groovy', '.tf', '.sql', '.toml', '.ini', '.tpl', '.conf'
}

# Files without a telling extension. Other .txt and .md files are notes and logs, not code.
SUPPORTED_NAMES = {'jenkinsfile', 'dockerfile', 'makefile', 'requirements.txt'}

SKIP_DIRS = {
    '.git', 'node_modules', 'venv', '.venv', '__pycache__',
    'dist', 'build', 'target', '.idea', '.vscode'
}

MAX_FILE_SIZE = 1024 * 1024  # 1 MB

# ---------------- INGESTER ---------------- #

class CodebaseIngester:
    def __init__(self, repo_path):
        self.repo_path = Path(repo_path).resolve()
        self.index = []

    def ingest(self, exclude_files=None):
        if exclude_files is None:
            exclude_files = set()

        for root, dirs, files in os.walk(self.repo_path):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
            for file in files:
                path = Path(root) / file

                # Exclude the report output file and other non-source files
                if file in exclude_files or file == "report.txt" or file.endswith(".log"):
                    continue

                if path.suffix.lower() not in SUPPORTED_EXTENSIONS and file.lower() not in SUPPORTED_NAMES:
                    continue
                if path.stat().st_size > MAX_FILE_SIZE:
                    continue

                try:
                    content = path.read_text(errors="ignore")
                except Exception:
                    continue

                self.index.append({
                    "file": str(path.relative_to(self.repo_path)),
                    "lines": content.splitlines()
                })

        print(f"✓ Indexed {len(self.index)} files")

# ---------------- LOG PARSER ---------------- #

STAGE_MARKER = "[Pipeline] { ("

# Places the log states outright, such as a Python traceback or "path/file.yaml:12:5"
LOCATION_PATTERNS = [
    r'File "(?P<path>[^"\n]+)", line (?P<line>\d+)',
    r'(?P<path>[\w./-]+\.\w+):(?P<line>\d+)(?::\d+)?',
]

# Names to search the code for when the log doesn't say where the error is
NAME_PATTERNS = [
    r"([\w.-]+): command not found",
    r"(\w+): unbound variable",
    r"No matching distribution found for ([\w.-]+)",
    r"No module named '([\w.]+)'",
    r"name '(\w+)' is not defined",
    r"No such file or directory: '([^'\n]+)'",
    r'"/?([^"\s]+)": not found',
]


def failing_stage(log_text):
    """
    Returns the part of a Jenkins log that belongs to the stage that failed.
    Earlier stages can print errors that didn't stop the build.
    """
    for end in ("skipped due to earlier failure", "(Declarative: Post Actions)"):
        if end in log_text:
            # What is left ends with the marker of the skipped or post stage, so drop that too
            log_text = log_text.split(end)[0].rpartition(STAGE_MARKER)[0]
    return log_text.rpartition(STAGE_MARKER)[2]


def find_in_repo(path, repo_index):
    """
    Matches a path from the log to a file in the repo, as the log may show another root folder
    """
    parts = Path(path).parts
    if 'site-packages' in parts:
        return None
    for start in range(len(parts)):
        tail = parts[start:]
        matches = [entry for entry in repo_index if Path(entry["file"]).parts[-len(tail):] == tail]
        if len(matches) == 1:
            return matches[0]
    return None


def locate_from_log(log_text, repo_index):
    """
    Finds the places in the repo that the log names, the last one first: in a traceback it is the closest to the error
    """
    found = []
    for pattern in LOCATION_PATTERNS:
        for match in re.finditer(pattern, log_text):
            entry = find_in_repo(match["path"], repo_index)
            line = int(match["line"])
            if entry and 1 <= line <= len(entry["lines"]):
                found.append((match.start(), {
                    "file": entry["file"],
                    "line": line,
                    "code": entry["lines"][line - 1].strip()
                }))

    findings = []
    for _, finding in sorted(found, key=lambda f: f[0], reverse=True):
        if finding not in findings:
            findings.append(finding)
    return findings


def extract_error_name(log_text):
    """
    Finds the last name an error complains about, such as an unknown command
    """
    matches = [m for pattern in NAME_PATTERNS for m in re.finditer(pattern, log_text)]
    return max(matches, key=lambda m: m.start())[1] if matches else None


def extract_error_message(log_text):
    """
    Finds the last line that reads like an error
    """
    lines = [line.strip() for line in log_text.splitlines()]
    errors = [line for line in lines if re.search(r"errors?\b|not found|unbound variable", line, re.IGNORECASE)]
    return errors[-1] if errors else None

# ---------------- REPO SEARCH ---------------- #

def locate_name_in_repo(name, repo_index):
    whole_word = re.compile(rf"(?<![\w-]){re.escape(name)}(?![\w-])")
    return [
        {"file": entry["file"], "line": number, "code": line.strip()}
        for entry in repo_index
        for number, line in enumerate(entry["lines"], start=1)
        if whole_word.search(line)
    ]


def locate_error(log_text, repo_index):
    """
    Returns the error and where it is in the repo, most likely place first
    """
    stage_log = failing_stage(log_text)
    name = extract_error_name(stage_log)
    error = extract_error_message(stage_log) or name
    findings = locate_from_log(stage_log, repo_index)
    if not findings and name:
        findings = locate_name_in_repo(name, repo_index)
    return error, findings

# ---------------- AI ANALYZER ---------------- #

class OllamaAnalyzer:
    def __init__(self, model, url):
        self.url = url.rstrip("/")
        self.model = model

    def analyze(self, error, findings, log_content):
        if not findings:
            return "AI analysis failed: No codebase findings provided."

        primary_finding = findings[0]

        context = "\n".join(
            f"{f['file']}:{f['line']} -> {f['code']}"
            for f in findings
        )

        prompt = f"""You are a senior DevOps debugging expert.

Error: {error}

Exact source locations:
{context}

Jenkins logs:
{log_content}

Respond in this EXACT format:

## Build Status: FAILURE ❌

## Error Location
**File:** {primary_finding['file']}
**Line Number:** {primary_finding['line']}
**Error String:** {error}

## Issue Analysis
[Explain WHY this specific line caused the failure]

## Proposed Solution
```diff
- {primary_finding['code']}
+ [corrected line]
```

## Additional Context
[Any other relevant information]
"""

        try:
            r = requests.post(
                f"{self.url}/api/generate",
                json={
                    "model": self.model,
                    "prompt": prompt,
                    "stream": False,
                    "options": {"temperature": 0.2, "num_predict": 1024}
                },
                timeout=300
            )
            return r.json().get("response", "AI analysis failed")
        except Exception as e:
            return f"AI analysis failed: {e}"

# ---------------- REPORT ---------------- #

def write_report(text, output):
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(output, "w") as f:
        f.write(f"# AI Debugger Report ({ts})\n\n{text}\n\n---\n**Report Generated:** {ts}\n**Analyzer:** Ollama AI Root Cause Analysis Agent\n")
    print(f"✅ Report saved to {output}")

# ---------------- MAIN ---------------- #

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo-path", required=True)
    parser.add_argument("--log-path", required=True)
    parser.add_argument("--output-path", default="report.txt")
    parser.add_argument("--model", default="deepseek-v3.1:671b-cloud")
    parser.add_argument("--ollama-url", default="http://localhost:11434")
    parser.add_argument("--status", choices=['success', 'failure'], default='failure')
    args = parser.parse_args()

    print("=" * 80)
    print(f"🚀 AI Debugger Agent for Jenkins (Mode: {args.status.upper()})")
    print("=" * 80)

    # Success mode
    if args.status == 'success':
        report = """## Build Status: SUCCESS ✅

All pipeline stages completed successfully. No issues detected.

**Conclusion:** No action required. System is healthy."""
        write_report(report, args.output_path)
        print("✅ Analysis complete")
        return

    # Failure mode
    print("\n📂 Step 1: Ingesting codebase...")
    ingester = CodebaseIngester(args.repo_path)
    ingester.ingest(exclude_files={Path(args.output_path).name})

    print("\n📋 Step 2: Parsing Jenkins logs...")
    log_content = Path(args.log_path).read_text(errors="ignore")
    print(f"✓ Log file loaded: {len(log_content)} characters")

    print("\n🔍 Step 3: Locating the error...")
    error, findings = locate_error(log_content, ingester.index)
    if not error and not findings:
        report = "## Build Status: FAILURE ❌\n\nNo recognizable error found in the log of the failed stage.\nPlease review Jenkins console manually."
        write_report(report, args.output_path)
        print("⚠️  No error found")
        return

    print(f"✓ Found error: {error}")

    automated_block = "\n=== AUTOMATED ERROR LOCATION FINDINGS ===\n"
    for f in findings:
        automated_block += f"**{f['file']}:{f['line']}**  {f['code']}\n"
    automated_block += "=" * 80 + "\n\n"

    if not findings:
        report = f"## Build Status: FAILURE ❌\n\nError: {error}\n\nThe log doesn't point to a place in the codebase.\nThis may be a runtime-only error."
        write_report(report, args.output_path)
        print("⚠️  Error not located in codebase")
        return

    print(automated_block)

    print(f"\n🧠 Step 4: Analyzing with Ollama ({args.model})...")
    analyzer = OllamaAnalyzer(args.model, args.ollama_url)
    ai_result = analyzer.analyze(error, findings, log_content)

    write_report(automated_block + ai_result, args.output_path)

    print("\n" + "=" * 80)
    print("✅ Analysis complete!")
    print("=" * 80)

if __name__ == "__main__":
    main()
