"""Environment check. Run with:  python -m autoreel.doctor

Checks Python, FFmpeg, FFprobe, Ollama and disk space, then creates
the data folders and the database. Exit code 1 means something failed.
"""

import importlib.util
import json
import shutil
import subprocess
import sys
import urllib.error
import urllib.request

from autoreel.config import get_settings
from autoreel.database import init_db

results: list[tuple[str, str, str]] = []


def report(status: str, name: str, detail: str) -> None:
    results.append((status, name, detail))
    print(f"[{status:4}] {name:<10} {detail}")


def check_python() -> None:
    version = sys.version.split()[0]
    if sys.version_info < (3, 11):  # noqa: UP036
        report("FAIL", "Python", f"{version} - need 3.11 or newer")
    elif sys.version_info >= (3, 14):
        report("WARN", "Python", f"{version} - some AI libraries may not support 3.14 yet")
    else:
        report("OK", "Python", version)


def check_tool(name: str) -> None:
    path = shutil.which(name)
    if path is None:
        report("FAIL", name, "not found - install it and reopen PowerShell")
        return
    try:
        output = subprocess.run(
            [path, "-version"],
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout
        first_line = output.splitlines()[0] if output else "version unknown"
        report("OK", name, first_line[:70])
    except (OSError, subprocess.TimeoutExpired) as exc:
        report("FAIL", name, f"could not run: {exc}")


def check_ollama(url: str, model: str) -> None:
    try:
        with urllib.request.urlopen(f"{url}/api/tags", timeout=5) as response:
            data = json.load(response)
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError):
        report("FAIL", "Ollama", f"not reachable at {url} - open the Ollama app")
        return

    names = [m.get("name", "") for m in data.get("models", [])]
    if any(n == model or n == f"{model}:latest" for n in names):
        report("OK", "Ollama", f"running, model '{model}' available")
    else:
        found = ", ".join(names) or "none"
        report(
            "FAIL", "Ollama", f"model '{model}' missing (found: {found}) - run: ollama pull {model}"
        )


def check_whisper(settings) -> None:
    if importlib.util.find_spec("faster_whisper") is None:
        report("FAIL", "Whisper", "faster-whisper missing - run: pip install -r requirements.txt")
    else:
        detail = (
            f"faster-whisper ready (model: {settings.whisper_model}, {settings.whisper_device})"
        )
        report("OK", "Whisper", detail)


def check_embeddings(settings) -> None:
    from autoreel.llm.ollama import OllamaClient

    if OllamaClient(settings).has_model(settings.embedding_model):
        report("OK", "Embeddings", f"'{settings.embedding_model}' available")
    else:
        report(
            "WARN",
            "Embeddings",
            f"optional - better topic detection: ollama pull {settings.embedding_model}",
        )


def check_disk(settings) -> None:
    settings.ensure_dirs()
    free_gb = shutil.disk_usage(settings.data_dir).free / 1024**3
    status = "OK" if free_gb >= 20 else "WARN"
    report(status, "Disk", f"{free_gb:.1f} GB free at {settings.data_dir}")


def main() -> int:
    settings = get_settings()
    print("AutoReel AI - environment check\n")

    check_python()
    check_tool("ffmpeg")
    check_tool("ffprobe")
    check_ollama(settings.ollama_url, settings.ollama_model)
    check_whisper(settings)
    check_embeddings(settings)
    check_disk(settings)

    try:
        init_db()
        report("OK", "Database", settings.db_url)
    except Exception as exc:  # show any database problem clearly
        report("FAIL", "Database", str(exc))

    failed = sum(1 for status, _, _ in results if status == "FAIL")
    print()
    if failed:
        print(f"{failed} check(s) failed. Fix them and run again.")
        return 1
    print("All good! Your environment is ready.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
