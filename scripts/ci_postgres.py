"""Start and stop a throwaway PostgreSQL 16 for the CI test step.

The CI runner (``ci-dev``) is a host executor with no Docker daemon, so
neither a job ``container:`` nor ``services:`` nor ``docker run`` can provide a
database. The ``pgserver`` wheel (requirements-dev.txt) ships PostgreSQL 16
binaries for Linux, macOS and Windows; this script runs those binaries
directly on a private data directory and a free TCP port on 127.0.0.1, so
concurrent jobs on the same runner never collide.

    python scripts/ci_postgres.py start   # prints the URL; exports it in CI
    python scripts/ci_postgres.py stop    # stops the server, deletes the data

``start`` appends ``FLUX_TEST_POSTGRES_URL`` and ``FLUX_TEST_POSTGRES_DIR`` to
``$GITHUB_ENV`` when that file exists (Gitea/GitHub Actions), so later steps
see them. ``stop`` reads ``FLUX_TEST_POSTGRES_DIR`` (or ``--data-dir``).

PostgreSQL refuses to run as root. When the script runs as root (a host
runner often does), the binaries are copied into the private directory and
the server runs as ``nobody``; nothing outside that directory changes.

Durability is switched off (fsync, synchronous_commit, full_page_writes):
the data is discarded after the run. Local use needs nothing of this; the
PostgreSQL tests skip when FLUX_TEST_POSTGRES_URL is unset.
"""
from __future__ import annotations

import argparse
import importlib.util
import os
from pathlib import Path
import platform
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid

DATABASE = "flux_test"
SUPERUSER = "flux"
READY_TIMEOUT_SECONDS = 60.0


def _pginstall() -> Path:
    # Located, not imported: importing pgserver starts its own server
    # machinery (runtime dirs, lock files) that this script does not use.
    spec = importlib.util.find_spec("pgserver")
    if spec is None or not spec.submodule_search_locations:
        raise SystemExit(
            "pgserver is not installed; pip install -r requirements-dev.txt"
        )
    root = Path(list(spec.submodule_search_locations)[0]).resolve() / "pginstall"
    if not (root / "bin").is_dir():
        raise SystemExit(f"pgserver has no PostgreSQL binaries at {root}")
    return root


def _exe(bin_dir: Path, name: str) -> str:
    suffix = ".exe" if platform.system() == "Windows" else ""
    return str(bin_dir / f"{name}{suffix}")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _is_root() -> bool:
    return platform.system() != "Windows" and os.geteuid() == 0


def _run_as() -> dict:
    """subprocess kwargs that drop root to ``nobody``; empty otherwise."""
    if not _is_root():
        return {}
    import pwd

    entry = pwd.getpwnam("nobody")
    return {"user": entry.pw_uid, "group": entry.pw_gid, "extra_groups": []}


def _chown_tree(path: Path, uid: int, gid: int) -> None:
    os.chown(path, uid, gid)
    for base, dirs, files in os.walk(path):
        for name in dirs + files:
            os.chown(os.path.join(base, name), uid, gid, follow_symlinks=False)


def _call(command: list[str], **kwargs) -> tuple[int, str]:
    """Run a command, returning (exit code, combined output).

    Output goes through a temporary file, not a pipe: pg_ctl start leaves
    the postmaster holding the pipe's write end, so reading a pipe to EOF
    would block until the server stops.
    """
    with tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace") as out:
        code = subprocess.run(
            command, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, **kwargs
        ).returncode
        out.seek(0)
        return code, out.read()


def _run(command: list[str], **kwargs) -> None:
    code, output = _call(command, **kwargs)
    if code != 0:
        print(output, file=sys.stderr)
        raise SystemExit(f"{Path(command[0]).name} failed with exit {code}")


def _wait_until_ready(port: int) -> None:
    import pg8000.dbapi

    deadline = time.monotonic() + READY_TIMEOUT_SECONDS
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            connection = pg8000.dbapi.connect(
                user=SUPERUSER, host="127.0.0.1", port=port, database="postgres"
            )
        except Exception as error:  # noqa: BLE001 - retried until the deadline
            last_error = error
            time.sleep(0.5)
            continue
        try:
            connection.autocommit = True
            cursor = connection.cursor()
            cursor.execute("SELECT 1 FROM pg_database WHERE datname = %s", (DATABASE,))
            if cursor.fetchone() is None:
                cursor.execute(f"CREATE DATABASE {DATABASE}")
            cursor.execute("SELECT version()")
            print(cursor.fetchone()[0])
        finally:
            connection.close()
        return
    raise SystemExit(f"PostgreSQL did not accept connections: {last_error}")


def start(args: argparse.Namespace) -> None:
    pginstall = _pginstall()
    run_id = os.getenv("GITHUB_RUN_ID") or os.getenv("GITEA_RUN_ID") or "local"
    # Not tempfile.mkdtemp: on Windows (CPython 3.12.4+) its 0o700 mode becomes
    # an owner-only ACL that initdb's restricted token cannot write through.
    workdir = Path(
        args.data_dir
        or Path(tempfile.gettempdir()) / f"flux-pg-{run_id}-{uuid.uuid4().hex[:12]}"
    ).resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    as_user = _run_as()

    bin_dir = pginstall / "bin"
    if as_user:
        # nobody must be able to read the binaries; copy them into the
        # private directory instead of loosening permissions elsewhere. The
        # Linux wheel's shared libraries sit in a sibling ``pgserver.libs``
        # found through a relative RPATH, so keep that layout.
        site = workdir / "site"
        shutil.copytree(pginstall, site / "pgserver" / "pginstall", symlinks=True)
        libs = pginstall.parent.parent / "pgserver.libs"
        if libs.is_dir():
            shutil.copytree(libs, site / "pgserver.libs", symlinks=True)
        bin_dir = site / "pgserver" / "pginstall" / "bin"
    pgdata = workdir / "data"
    log = workdir / "postgres.log"
    if as_user:
        _chown_tree(workdir, as_user["user"], as_user["group"])

    _run(
        [
            _exe(bin_dir, "initdb"),
            "-D", str(pgdata),
            "-U", SUPERUSER,
            "--auth=trust",
            "--encoding=UTF8",
            "--no-sync",
        ],
        **as_user,
    )

    # A free port can be taken between the probe and the bind; retry.
    for attempt in range(1, 4):
        port = _free_port()
        (pgdata / "postgresql.auto.conf").write_text(
            "\n".join(
                [
                    "listen_addresses = '127.0.0.1'",
                    f"port = {port}",
                    "unix_socket_directories = ''",
                    "max_connections = 200",
                    "fsync = off",
                    "synchronous_commit = off",
                    "full_page_writes = off",
                    "",
                ]
            ),
            encoding="utf-8",
        )
        if as_user:
            os.chown(pgdata / "postgresql.auto.conf", as_user["user"], as_user["group"])
        code, output = _call(
            [_exe(bin_dir, "pg_ctl"), "-D", str(pgdata), "-l", str(log), "-w", "-t", "60", "start"],
            **as_user,
        )
        if code == 0:
            break
        print(output, file=sys.stderr)
        if log.exists():
            print(log.read_text(errors="replace"), file=sys.stderr)
        if attempt == 3:
            raise SystemExit("PostgreSQL failed to start")

    _wait_until_ready(port)
    url = f"postgresql://{SUPERUSER}@127.0.0.1:{port}/{DATABASE}?sslmode=disable"
    print(f"FLUX_TEST_POSTGRES_URL={url}")
    print(f"FLUX_TEST_POSTGRES_DIR={workdir}")
    github_env = os.getenv("GITHUB_ENV")
    if github_env:
        with open(github_env, "a", encoding="utf-8") as handle:
            handle.write(f"FLUX_TEST_POSTGRES_URL={url}\n")
            handle.write(f"FLUX_TEST_POSTGRES_DIR={workdir}\n")


def stop(args: argparse.Namespace) -> None:
    raw = args.data_dir or os.getenv("FLUX_TEST_POSTGRES_DIR", "")
    if not raw:
        print("No throwaway PostgreSQL to stop.")
        return
    workdir = Path(raw)
    pgdata = workdir / "data"
    bin_dir = workdir / "site" / "pgserver" / "pginstall" / "bin"
    if not bin_dir.is_dir():
        bin_dir = _pginstall() / "bin"
    if (pgdata / "postmaster.pid").exists():
        code, output = _call(
            [_exe(bin_dir, "pg_ctl"), "-D", str(pgdata), "-m", "immediate", "-w", "stop"],
            **_run_as(),
        )
        if code != 0:
            print(output, file=sys.stderr)
    shutil.rmtree(workdir, ignore_errors=True)
    print(f"Stopped PostgreSQL and removed {workdir}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("action", choices=("start", "stop"))
    parser.add_argument("--data-dir", default="", help="private working directory")
    args = parser.parse_args()
    start(args) if args.action == "start" else stop(args)


if __name__ == "__main__":
    main()
