import subprocess
import sys
from pathlib import Path

CHECK = Path(__file__).resolve().parents[1] / "scripts/check_privacy.py"


def test_privacy_check_sees_staged_files_and_deleted_history_without_printing_values(tmp_path):
    def git(*args):
        return subprocess.check_output(
            [
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            cwd=tmp_path,
        )

    git("init", "-q")
    git("commit", "--allow-empty", "-qm", "base")
    base = git("rev-parse", "HEAD").decode().strip()
    (tmp_path / "app.py").write_text("import os\nkey = os.getenv('OPENROUTER_API_KEY')\n")
    git("add", "app.py")
    subprocess.run([sys.executable, CHECK], cwd=tmp_path, check=True)
    secret = "sk-" + "x" * 32
    (tmp_path / "app.py").write_text(secret)
    (tmp_path / "my voice.wav").write_bytes(bytes(20))
    git("add", ".")
    # Unstaged cleanup must not hide a secret that will actually be committed.
    (tmp_path / "app.py").write_text("clean")
    staged = subprocess.run([sys.executable, CHECK], cwd=tmp_path, text=True, capture_output=True)
    assert staged.returncode != 0 and "possible credential" in staged.stderr
    assert secret not in staged.stderr and "my voice" not in staged.stderr
    git("commit", "-qm", "test fixture")
    git("rm", "-q", "--cached", "app.py", "my voice.wav")
    git("commit", "-qm", "remove fixtures")
    result = subprocess.run([sys.executable, CHECK, "--base", base], cwd=tmp_path, text=True, capture_output=True)
    assert result.returncode != 0
    assert "private artifact" in result.stderr and "possible credential" in result.stderr
    assert secret not in result.stderr and "my voice" not in result.stderr
