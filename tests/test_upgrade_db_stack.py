#!/usr/bin/env python3
"""`make upgrade-db`, end to end, on a real volume of the previous major (R-81).

It builds what an operator has: a Compose project whose `db` runs the PREVIOUS
major's image (an override file, as the pin was before D-112), with the real
migrations, the restricted serving role and rows. Then it runs the real Makefile
targets against compose.yaml's pin and checks:

* the data is on the new major, every row as it was, the append-only triggers firing;
* the serving role logs in over TCP with its own password, and remote connections
  need a scram-sha-256 password (the rule `pg_upgrade` would have lost, D-112);
* the old cluster is set aside, untouched, and the dump is kept, encrypted, mode 600;
* a second run does nothing; a rollback brings the old cluster back on the old image;
* cleanup refuses without YES, and when the pinned major has no live cluster.

Everything runs in its own Compose project (`chai-upg-<random>`) and is removed at
the end, volume included. It needs Docker and gpg; under REQUIRE_TESTS=1 their
absence is a failure.

    pixi run test-upgrade-db-stack
"""

from __future__ import annotations

import os
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import upgrade_db as up  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from require import cannot_run  # noqa: E402

PASSPHRASE = "upgrade-db-test-passphrase-0123456789"
OWNER_PASSWORD = secrets.token_hex(12)
APP_PASSWORD = secrets.token_hex(12)
PROJECT = f"chai-upg-{secrets.token_hex(4)}"
OLD = min(up.PREVIOUS_IMAGES)
OLD_IMAGE = up.PREVIOUS_IMAGES[OLD]

failures: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  {'ok  ' if ok else 'FAIL'}  {name}" + ("" if ok else f"  <- {detail}"))
    if not ok:
        failures.append(name)


ENV = {
    **os.environ,
    "POSTGRES_USER": "chai",
    "POSTGRES_DB": "chai",
    "POSTGRES_PASSWORD": OWNER_PASSWORD,
    "APP_POSTGRES_PASSWORD": APP_PASSWORD,
    "BACKUP_PASSPHRASE": PASSPHRASE,
    # compose.yaml requires it for the proxy, though only db runs here.
    "IDENTITY_ID_SOURCE": "{http.request.header.X-Test-User}",
}
ENV.pop("CONFIRM", None)
# The test's own calls into upgrade_db (Stack.load) run compose in this process, so
# the process needs the same variables. CI has no .env; without these, compose
# refuses to interpolate POSTGRES_PASSWORD.
COMPOSE_VARIABLES = (
    "POSTGRES_USER",
    "POSTGRES_DB",
    "POSTGRES_PASSWORD",
    "APP_POSTGRES_PASSWORD",
    "IDENTITY_ID_SOURCE",
)
os.environ.update({k: ENV[k] for k in COMPOSE_VARIABLES})


def sh(args: list[str], stdin: str | None = None, env: dict | None = None):
    return subprocess.run(
        args,
        input=stdin,
        capture_output=True,
        text=True,
        cwd=ROOT,
        env=env or ENV,
        timeout=600,
    )


def must(args: list[str], stdin: str | None = None):
    done = sh(args, stdin)
    assert done.returncode == 0, f"{args}: {done.stdout[-400:]} {done.stderr[-600:]}"
    return done.stdout.strip()


def make(target: str, compose: list[str], backups: Path, confirm: bool = True):
    env = {**ENV, **({"CONFIRM": "YES"} if confirm else {})}
    return sh(
        [
            "make",
            target,
            f"COMPOSE={' '.join(compose)}",
            f"BACKUP_DIR={backups}",
        ],
        stdin="" if confirm else "no\n",
        env=env,
    )


def sql(compose: list[str], query: str, user: str = "chai") -> str:
    return must(
        [*compose, "exec", "-T", "db", "psql", "-U", user, "-d", "chai", "-tAc", query]
    )


# A fingerprint of what the records hold: every column of every row, in order.
FINGERPRINT = (
    "SELECT md5(coalesce((SELECT string_agg(p::text, '|' ORDER BY id) FROM projects p),"
    " '') || '#' || coalesce((SELECT string_agg(l::text, '|' ORDER BY seq)"
    " FROM project_log l), ''))"
)


def build_old(compose: list[str]) -> None:
    """The previous major with the real schema, the serving role and rows."""
    must([*compose, "up", "-d", "--wait", "db"])
    sql(
        compose,
        "CREATE TABLE schema_migrations (version text PRIMARY KEY, "
        "applied_at timestamptz NOT NULL DEFAULT now())",
    )
    for migration in sorted((ROOT / "server" / "migrations").glob("*.sql")):
        must(
            [
                *compose,
                "exec",
                "-T",
                "db",
                "psql",
                "-U",
                "chai",
                "-d",
                "chai",
                "-v",
                "ON_ERROR_STOP=1",
                "-q",
                "-f",
                "-",
            ],
            stdin=migration.read_text(encoding="utf-8"),
        )
        sql(compose, f"INSERT INTO schema_migrations VALUES ('{migration.name}')")
    # The serving role as R-74 provisions it: login, no superuser, table privileges.
    sql(compose, f"CREATE ROLE chai_app LOGIN PASSWORD '{APP_PASSWORD}'")
    sql(compose, "GRANT SELECT, INSERT, UPDATE ON projects, project_log TO chai_app")
    sql(
        compose,
        "INSERT INTO projects (id, doc, created_by, updated_by) VALUES "
        "('p1', '{\"meta\":{\"solution\":\"One\"}}', 'a@x', 'a@x'), "
        "('p2', '{\"meta\":{\"solution\":\"Two \\u00e9\"}}', 'b@x', 'b@x')",
    )
    sql(
        compose,
        "INSERT INTO project_log (project_id, by_id, entry) VALUES "
        "('p1', 'a@x', '{\"text\":\"one\"}'), ('p2', 'b@x', '{\"text\":\"two\"}')",
    )


def status(compose: list[str]) -> str:
    return sh(
        [sys.executable, "scripts/upgrade_db.py", "status"],
        env={**ENV, "COMPOSE": " ".join(compose)},
    ).stdout


def main() -> int:
    if not shutil.which("docker") or not shutil.which("gpg"):
        return cannot_run("docker or gpg unavailable; upgrade-db not tested")
    if subprocess.run(["docker", "info"], capture_output=True).returncode != 0:
        return cannot_run("the docker daemon is not reachable; upgrade-db not tested")

    work = Path(tempfile.mkdtemp(prefix="chai-upg-"))
    backups = work / "backups"
    override = work / "previous.yaml"
    override.write_text(yaml.safe_dump({"services": {"db": {"image": OLD_IMAGE}}}))
    # An empty env file, so a developer's .env cannot supply what CI's run lacks.
    empty = work / "empty.env"
    empty.write_text("")
    pinned = [
        "docker",
        "compose",
        "-p",
        PROJECT,
        "--env-file",
        str(empty),
        "-f",
        str(ROOT / "compose.yaml"),
    ]
    previous = [*pinned, "-f", str(override)]
    new = up.major_of(up.Stack.load(pinned).image)
    print(f"upgrade-db: PostgreSQL {OLD} to {new}, in project {PROJECT}")
    try:
        build_old(previous)
        before = sql(previous, FINGERPRINT)
        counts = sql(previous, "SELECT count(*) FROM projects")
        must([*previous, "stop"])
        check("the old stack holds the rows", counts == "2", counts)

        print("upgrade-db refuses without a passphrase or a YES")
        bare = {k: v for k, v in ENV.items() if k != "BACKUP_PASSPHRASE"}
        refused = sh(
            [
                "make",
                "upgrade-db",
                f"COMPOSE={' '.join(pinned)}",
                f"BACKUP_DIR={backups}",
            ],
            env={**bare, "CONFIRM": "YES"},
        )
        check(
            "no BACKUP_PASSPHRASE: refused, nothing moved",
            refused.returncode != 0
            and f"cluster  PostgreSQL {OLD}" in status(pinned)
            and "kept" not in status(pinned),
            refused.stdout[-300:],
        )
        no = make("upgrade-db", pinned, backups, confirm=False)
        check(
            "anything but YES: aborted, nothing moved",
            no.returncode != 0 and "kept" not in status(pinned),
            no.stdout[-300:],
        )

        print("upgrade-db moves the data")
        done = make("upgrade-db", pinned, backups)
        check(
            "make upgrade-db succeeds",
            done.returncode == 0,
            done.stdout[-1500:] + done.stderr[-600:],
        )
        version = sql(pinned, "SHOW server_version_num")
        check(
            f"the database runs PostgreSQL {new}",
            version[:-4] == str(new),
            version,
        )
        check("every row is as it was", sql(pinned, FINGERPRINT) == before)

        # From another container on the stack's data network, as the API connects:
        # inside the db container 127.0.0.1 is trusted (D-18), which tests nothing.
        def login(password: str):
            return sh(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--network",
                    f"{PROJECT}_data",
                    "-e",
                    f"PGPASSWORD={password}",
                    "--entrypoint",
                    "psql",
                    up.Stack.load(pinned).image,
                    "-h",
                    "db",
                    "-U",
                    "chai_app",
                    "-d",
                    "chai",
                    "-tAc",
                    "SELECT count(*) FROM projects",
                ]
            )

        tcp = login(APP_PASSWORD)
        check(
            "the serving role logs in from the data network with its own password",
            tcp.returncode == 0 and tcp.stdout.strip() == "2",
            tcp.stdout + tcp.stderr[-300:],
        )
        wrong = login("wrong")
        check(
            "and a wrong password is refused (the scram-sha-256 rule is there)",
            wrong.returncode != 0 and "password" in wrong.stderr.lower(),
            wrong.stdout + wrong.stderr[-300:],
        )
        rewrite = sh(
            [
                *pinned,
                "exec",
                "-T",
                "db",
                "psql",
                "-U",
                "chai",
                "-d",
                "chai",
                "-tAc",
                "UPDATE project_log SET by_id = 'x'",
            ]
        )
        check(
            "the append-only trigger still refuses a rewrite of the log",
            rewrite.returncode != 0,
            rewrite.stdout + rewrite.stderr[-200:],
        )
        after = status(pinned)
        check(
            f"PostgreSQL {OLD}'s cluster is set aside, not deleted",
            f"kept     {up.set_aside_name(OLD, new)}" in after
            and f"cluster  PostgreSQL {new}" in after,
            after,
        )
        dumps = list(backups.glob(f"*-pre-pg{new}.sql.gz.gpg"))
        check(
            "the dump it restored is kept, encrypted, mode 600",
            len(dumps) == 1
            and stat.S_IMODE(dumps[0].stat().st_mode) == 0o600
            and not dumps[0].read_bytes().startswith(b"\x1f\x8b"),
            str(dumps),
        )
        again = make("upgrade-db", pinned, backups)
        check(
            "a second run does nothing",
            again.returncode == 0 and "nothing to do" in again.stdout,
            again.stdout[-300:],
        )

        print("cleanup and rollback")
        keep = make("upgrade-db-cleanup", pinned, backups, confirm=False)
        check(
            "cleanup without YES deletes nothing",
            keep.returncode != 0 and up.set_aside_name(OLD, new) in status(pinned),
            keep.stdout[-300:],
        )
        sql(
            pinned,
            "INSERT INTO project_log (project_id, by_id, entry) VALUES "
            "('p1', 'c@x', '{\"text\":\"written on the new major\"}')",
        )
        back = make("upgrade-db-rollback", pinned, backups)
        check(
            "make upgrade-db-rollback succeeds",
            back.returncode == 0,
            back.stdout[-800:] + back.stderr[-400:],
        )
        must([*previous, "up", "-d", "--wait", "db"])
        check(
            f"the old image starts on PostgreSQL {OLD}'s cluster, rows as before",
            sql(previous, "SHOW server_version_num")[:-4] == str(OLD)
            and sql(previous, FINGERPRINT) == before,
        )
        must([*previous, "stop"])
        refuse = make("upgrade-db-cleanup", pinned, backups)
        check(
            f"cleanup refuses while PostgreSQL {new} has no live cluster",
            refuse.returncode != 0 and "refused" in refuse.stdout,
            refuse.stdout[-300:],
        )
        clean = make("upgrade-db-cleanup", previous, backups)
        left = status(previous)
        check(
            "cleanup under the old pin deletes what was set aside, and only that",
            clean.returncode == 0
            and "kept" not in left
            and f"cluster  PostgreSQL {OLD}" in left,
            clean.stdout[-400:] + left,
        )
    except AssertionError as exc:
        check("the test ran to the end", False, str(exc)[-800:])
    finally:
        sh([*pinned, "--profile", "agent-mcp", "down", "-v", "--remove-orphans"])
        shutil.rmtree(work, ignore_errors=True)
        stray = sh(
            [
                "docker",
                "ps",
                "-a",
                "--format",
                "{{.Names}}",
                "--filter",
                "name=chai-upgrade-",
            ]
        ).stdout.split()
        check("no dump container is left running", stray == [], str(stray))

    if failures:
        print(f"\n{len(failures)} check(s) failed")
        return 1
    print("\nupgrade-db stack checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
