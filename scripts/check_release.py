"""Check tracked files for private artifacts, common secrets, and broken local links.

This is a release guard, not a substitute for code review or a dedicated scanner.
It never prints a matching secret. Run after git add and before committing.
"""
from pathlib import Path
import re
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
PRIVATE_PARTS = {"data", "private", "evidence", "uploads", "exports", "backups", "recordings",
                 ".venv", "venv", "__pycache__", ".pytest_cache", ".aws", ".codex", ".agents"}
PRIVATE_EXTENSIONS = {".db", ".sqlite", ".sqlite3", ".xls", ".xlsx", ".xlsm", ".csv", ".tsv",
                      ".docx", ".pdf", ".zip", ".7z", ".bak", ".log", ".pem", ".key", ".pfx",
                      ".mp4", ".webm", ".wav", ".mp3", ".har", ".pyc"}
SECRET_PATTERNS = [
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})\b"),
    re.compile(r"\bAKIA[A-Z0-9]{16}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{32,}\b"),
    re.compile(r"https?://[^\s/:]+:[^\s/@]+@"),
]


def main():
    files = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT).decode().split("\0")
    files = [Path(name) for name in files if name]
    if not files:
        raise SystemExit("No tracked files. Stage the reviewed source before checking.")
    issues = []
    tracked = {p.as_posix() for p in files}
    for path in files:
        label = path.as_posix()
        if (set(path.parts) & PRIVATE_PARTS or any(part.startswith('.pytest-tmp') for part in path.parts)
                or path.suffix.lower() in PRIVATE_EXTENSIONS or (path.name.startswith('.env') and path.name != '.env.example')):
            issues.append(f"{label}: private/generated artifact")
        if (ROOT / path).is_symlink():
            issues.append(f"{label}: symbolic link requires explicit review")
            continue
        try:
            content = (ROOT / path).read_text(encoding="utf-8")
        except UnicodeError:
            issues.append(f"{label}: unexpected binary file")
            continue
        for pattern in SECRET_PATTERNS:
            if pattern.search(content):
                issues.append(f"{label}: possible credential (value redacted)")
        if re.search(r"[A-Za-z]:\\(?:Users|audit-checker)\\", content):
            issues.append(f"{label}: machine-specific path")
        if path.suffix == ".md":
            for target in re.findall(r"\[[^\]]*\]\(([^\s)]+)\)", content):
                if re.match(r"(?:https?://|mailto:|#)", target):
                    continue
                resolved = (ROOT / path.parent / target.split('#')[0]).resolve()
                try:
                    relative = resolved.relative_to(ROOT).as_posix()
                except ValueError:
                    relative = ""
                if relative not in tracked:
                    issues.append(f"{label}: missing published link target {target}")
    for issue in issues:
        print(issue)
    if issues:
        raise SystemExit(1)
    print(f"Checked {len(files)} tracked text files: no blocked artifacts, common secret patterns, or broken local documentation links.")


if __name__ == "__main__":
    main()
