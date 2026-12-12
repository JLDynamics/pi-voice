"""Check the staged snapshot or every outgoing commit without printing matched content."""

from __future__ import annotations

import argparse
import re
import subprocess
from pathlib import PurePosixPath

PRIVATE_SUFFIXES = {
    ".wav",
    ".aif",
    ".aiff",
    ".pcm",
    ".m4a",
    ".mp3",
    ".flac",
    ".ogg",
    ".webm",
    ".mov",
    ".mp4",
    ".npz",
    ".npy",
    ".sqlite",
    ".sqlite3",
    ".db",
    ".jsonl",
    ".ndjson",
    ".log",
    ".pem",
    ".key",
    ".p12",
}
SECRET = re.compile(
    rb"(?i)-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:sk-(?:or-v1-|proj-)?|gh[pousr]_|github_pat_|xox[baprs]-)[\w-]{16,}"
    rb"|\bAKIA[A-Z0-9]{16}\b|\bBearer\s+[A-Za-z0-9._-]{20,}|https?://[^\s/:@]+:[^\s/@]+@"
    rb"|\b(?:\w+_)?(?:api[_-]?key|password|access[_-]?token|client[_-]?secret)[\"']?\s*[:=]\s*[\"']?(?!LOCAL_GATEWAY_API_KEY\b)[\w./+=-]{20,}"
    rb"|chatgpt\.com/(?:s|share|c)/[\w-]{10,}"
)


def private_path(name: str) -> bool:
    p = PurePosixPath(name.lower())
    return (
        p.suffix in PRIVATE_SUFFIXES
        or p.name in {"env", ".env", ".envrc", "credentials.json", "auth.json", "session.json", "id_rsa", "id_ed25519"}
        or p.name.startswith(
            (".env.", "pi-session-", "voice-history", "transcript.", "transcript-", "pi conversation ")
        )
        or p.name.endswith((".sqlite-shm", ".sqlite-wal", ".sqlite-journal"))
        or bool({"recordings", "transcripts", "research_notes", "reports", ".pi", ".ssh"} & set(p.parts))
    )


def git(*args: str) -> bytes:
    return subprocess.check_output(["git", *args])


def inspect(base: str | None) -> list[str]:
    # Range checks include intermediate snapshots, even if a later commit deleted the file.
    revisions = [""]
    if base:
        parent = git("rev-parse", "--verify", "--end-of-options", base + "^{commit}").decode().strip()
        revisions = git("rev-list", parent + "..HEAD").decode().splitlines()
    findings = []
    seen = set()
    for rev in revisions:
        label = rev[:10] or "index"
        if rev and SECRET.search(git("show", "-s", "--format=%B", rev)):
            findings.append(f"{label}: sensitive content in commit message")
        command = ["diff-tree", "--root", "--no-commit-id", "-r", "-m"] if rev else ["diff", "--cached"]
        names = git(*command, "--diff-filter=ACMRT", "--no-renames", "--name-only", "-z", *([rev] if rev else []))
        for raw in names.split(b"\0"):
            if not raw:
                continue
            name = raw.decode(errors="surrogateescape")
            if private_path(name) or SECRET.search(raw):
                findings.append(f"{label}: private artifact (filename withheld)")
                continue
            blob = git("rev-parse", "--verify", "--end-of-options", f"{rev}:{name}").strip()
            if blob in seen:
                continue
            seen.add(blob)
            data = git("cat-file", "blob", blob.decode())
            if SECRET.search(data):
                findings.append(f"{label}: possible credential or private link in {name!r}")
    return findings


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", help="Scan every commit in BASE..HEAD. Default checks the Git index.")
    findings = inspect(parser.parse_args().base)
    if findings:
        raise SystemExit("\n".join(findings))
    print("Privacy check passed for known private files and credential patterns.")
