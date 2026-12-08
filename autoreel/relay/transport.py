"""How the laptop talks to the cloud server: SSH and SCP (built into Windows 10/11).

No open web ports and no extra passwords: the same private key you use to log in
to the server also protects every upload. Everything lives in one folder on the
server (default ~/autoreel-relay):

    config.json              accounts, tokens, Telegram (only readable by you)
    files/<job>/...          the video, cover and Story copy of each post
    incoming/<job>.rN.json   new or changed posts (revision N)
    results.json             what the server did (the laptop reads this)
"""

import logging
import shlex
import shutil
import subprocess
import time
from pathlib import Path

log = logging.getLogger(__name__)

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class RelayError(Exception):
    pass


class Transport:
    def put(self, local: Path, remote: str) -> None:
        raise NotImplementedError

    def put_text(self, text: str, remote: str, private: bool = False) -> None:
        raise NotImplementedError

    def get_text(self, remote: str) -> str | None:
        raise NotImplementedError

    def run(self, command: str) -> str:
        raise NotImplementedError


class LocalTransport(Transport):
    """A plain folder standing in for the server (tests, or a server on the same machine)."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def _path(self, remote: str) -> Path:
        path = (self.root / remote).resolve()
        if self.root.resolve() not in path.parents and path != self.root.resolve():
            raise RelayError(f"Bad path: {remote}")
        return path

    def put(self, local: Path, remote: str) -> None:
        target = self._path(remote)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name("." + target.name + ".part")
        shutil.copyfile(local, tmp)
        tmp.replace(target)

    def put_text(self, text: str, remote: str, private: bool = False) -> None:
        target = self._path(remote)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name("." + target.name + ".part")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(target)

    def get_text(self, remote: str) -> str | None:
        path = self._path(remote)
        return path.read_text(encoding="utf-8") if path.exists() else None

    def run(self, command: str) -> str:
        return "ok"


class SshTransport(Transport):
    """Uses the ssh and scp programs. Uploads go to a hidden name first and are renamed
    when complete, so the server never reads a half-copied file."""

    def __init__(self, host: str, key: str = "", folder: str = "autoreel-relay") -> None:
        if not host:
            raise RelayError("No server set. Add AUTOREEL_RELAY_HOST=ubuntu@<server IP> to .env")
        self.host = host
        self.key = key
        self.folder = folder.strip("/") or "autoreel-relay"
        self.ssh = shutil.which("ssh")
        self.scp = shutil.which("scp")
        if not self.ssh or not self.scp:
            raise RelayError(
                "ssh/scp not found. On Windows: Settings > System > Optional features > "
                "add 'OpenSSH Client'."
            )

    def _options(self) -> list[str]:
        options = [
            "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", "ConnectTimeout=20",
            "-o", "ServerAliveInterval=30",
            "-o", "ServerAliveCountMax=6",
        ]  # fmt: skip
        if self.key:
            options += ["-i", str(Path(self.key).expanduser())]
        return options

    def _remote(self, remote: str) -> str:
        return f"{self.folder}/{remote}"

    def _exec(self, args: list[str], timeout: float) -> subprocess.CompletedProcess:
        # stdin from nothing: on Windows, ssh/scp that share the console's input can
        # stay open after the command has finished, until the time limit kills them.
        started = time.monotonic()
        try:
            result = subprocess.run(
                args,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                creationflags=NO_WINDOW,
            )
        except subprocess.TimeoutExpired as exc:
            log.debug("relay: %s timed out after %.0f s", Path(args[0]).name, timeout)
            raise RelayError("The server did not answer in time (internet slow or down?)") from exc
        log.debug("relay: %s took %.1f s", Path(args[0]).name, time.monotonic() - started)
        if result.returncode != 0:
            message = (result.stderr or result.stdout).strip().splitlines()
            raise RelayError(message[-1] if message else f"ssh exit code {result.returncode}")
        return result

    def run(self, command: str, timeout: float = 120) -> str:
        return self._exec([self.ssh, "-n", *self._options(), self.host, command], timeout).stdout

    def put(self, local: Path, remote: str) -> None:
        target = self._remote(remote)
        folder, name = target.rsplit("/", 1)
        tmp = f"{folder}/.{name}.part"
        self.run(f"mkdir -p {shlex.quote(folder)}")
        size_mb = max(Path(local).stat().st_size / 1e6, 1)
        self._exec(
            [self.scp, *self._options(), "-q", str(local), f"{self.host}:{tmp}"],
            timeout=600 + size_mb * 10,  # allow slow home uploads
        )
        self.run(f"mv -f {shlex.quote(tmp)} {shlex.quote(target)}")

    def put_text(self, text: str, remote: str, private: bool = False) -> None:
        target = self._remote(remote)
        folder, name = target.rsplit("/", 1)
        tmp = f"{folder}/.{name}.part"
        mode = "umask 077 && " if private else ""
        command = (
            f"{mode}mkdir -p {shlex.quote(folder)} && cat > {shlex.quote(tmp)} "
            f"&& mv -f {shlex.quote(tmp)} {shlex.quote(target)}"
        )
        try:
            subprocess.run(
                [self.ssh, *self._options(), self.host, command],
                input=text.encode("utf-8"),
                capture_output=True,
                timeout=120,
                check=True,
                creationflags=NO_WINDOW,
            )
        except subprocess.CalledProcessError as exc:
            detail = exc.stderr.decode("utf-8", "replace").strip().splitlines()
            raise RelayError(detail[-1] if detail else "upload failed") from exc
        except subprocess.TimeoutExpired as exc:
            raise RelayError("The server did not answer in time") from exc

    def get_text(self, remote: str) -> str | None:
        path = shlex.quote(self._remote(remote))
        out = self.run(f"if [ -f {path} ]; then cat {path}; else echo __MISSING__; fi")
        return None if out.strip() == "__MISSING__" else out


def transport_from_settings(settings) -> Transport:
    return SshTransport(settings.relay_host, settings.relay_ssh_key, settings.relay_dir)
