import pytest

from ai_debugger import locate_error

REPO = {
    "Jenkinsfile": ["sh '''", "  deploy_ap", "'''"],
    "app.py": ["import helper", "helper.run()"],
    "helper.py": ["def run():", "    return 1 / 0"],
    "requirements.txt": ["streamlit", "requestss"],
    "helm/chart/templates/hpa.yaml": ["kind: HorizontalPodAutoscaler", "x: {{ .Values.a.b }}"],
}
INDEX = [{"file": file, "lines": lines} for file, lines in REPO.items()]


@pytest.mark.parametrize("log, place", [
    ("script.sh: line 9: deploy_ap: command not found", ("Jenkinsfile", 2)),
    ('  File "/ws/app.py", line 2, in <module>\n  File "/ws/helper.py", line 2, in run\nZeroDivisionError: x', ("helper.py", 2)),
    ('  File "/ws/app.py", line 2, in <module>\n  File "/ws/venv/lib/site-packages/lib/app.py", line 1\nValueError: x', ("app.py", 2)),
    ("ERROR: No matching distribution found for requestss", ("requirements.txt", 2)),
    ("Error: template: chart/templates/hpa.yaml:2:14: nil pointer", ("helm/chart/templates/hpa.yaml", 2)),
])
def test_points_to_the_failing_line(log, place):
    error, findings = locate_error(f"[Pipeline] {{ (Build)\n{log}\n", INDEX)
    assert error
    assert (findings[0]["file"], findings[0]["line"]) == place


def test_ignores_errors_from_other_stages():
    log = """[Pipeline] { (Test)
helper.py:1:1: error: allowed to fail
[Pipeline] { (Deploy)
script.sh: line 9: deploy_ap: command not found
[Pipeline] { (Verify)
Stage "Verify" skipped due to earlier failure(s)
[Pipeline] { (Declarative: Post Actions)
helper.py:1:1: error: printed later
"""
    _, findings = locate_error(log, INDEX)
    assert [f["file"] for f in findings] == ["Jenkinsfile"]


def test_admits_when_nothing_is_found():
    assert locate_error("[Pipeline] { (Build)\nstopped\n", INDEX) == (None, [])
