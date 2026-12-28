#!/usr/bin/env python3
"""Move the stack's database volume to the PostgreSQL major compose.yaml pins (R-81).

PostgreSQL does not read another major's data files, and from 18 the official image
refuses to start on a volume that holds an older major's cluster (D-94). So raising
the pin in compose.yaml leaves a stack that will not start until its data is moved.
This moves it, by dump and restore through the tools that are already tested
(D-112), and keeps the old cluster so the move can be undone.

    make upgrade-db             dump, verify, set the old cluster aside, restore
    make upgrade-db-rollback    put the old cluster back (writes since are not kept)
    make upgrade-db-cleanup     delete what the upgrade set aside, once satisfied
    python3 scripts/upgrade_db.py status

``upgrade-db``, in order, stopping at the first step that fails:

1. stops the stack, so nothing writes while the dump is taken;
2. starts the OLD major's image on the volume, with no network, and dumps it
   (``pg_dump --clean``, as ``make backup`` does) into an encrypted file in
   ``backups/``, which is also the way back if everything else is lost;
3. restores that file into a throwaway of the NEW major (``verify-backup``) and
   stops if it does not restore with its tables, rows and append-only triggers.
   Nothing on the volume has changed yet;
4. sets the old cluster aside inside the volume (``18/docker`` becomes
   ``18/docker.pre-19``), where the new image no longer finds it;
5. starts the stack's ``db`` service, which initializes the new major with the
   stack's own settings, the password rule included (D-18);
6. recreates the roles the dump grants to (the restricted serving role, R-74) with
   the attributes and password hash they had, then restores the dump;
7. checks the result: every table has the rows the old cluster had, the append-only
   triggers fire, those roles match, and remote connections need a password.

The roles are read from the old cluster with ``pg_dumpall --roles-only`` and held in
memory only: the password hashes they carry are never written to a file.

What it cannot do: upgrade a managed database (use the provider's own upgrade), or
upgrade from a major it holds no pinned image for. A restore makes a new database
as far as the retirement-rules acknowledgment is concerned, so clear
``RETIREMENT_RULES_ACK`` before ``make up`` (docs/self-hosting.md).
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shlex
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import NoReturn, Protocol

# The Makefile runs this with the host's python3, which may be 3.10 (as
# agent_tokens.py allows for).
try:
    from enum import StrEnum
except ImportError:  # Python 3.10

    class StrEnum(str, Enum):  # noqa: UP042
        def __str__(self) -> str:
            return str(self.value)


try:
    from typing import assert_never
except ImportError:  # Python 3.10

    def assert_never(value: object) -> NoReturn:
        raise AssertionError(f"unhandled: {value!r}")


sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_backup as vb

ROOT = Path(__file__).resolve().parent.parent
CRYPTO = ROOT / "scripts" / "backup_crypto.sh"

# Where the volume is mounted in every container this starts: the layout of the 18+
# images (D-94). Each major's cluster is <major>/docker beneath it.
MOUNT = vb.DATA_MOUNT
CLUSTER_DIR = "docker"

# The image of each major this can upgrade FROM, pinned by digest (R-43). Only the
# dump step runs it, with no network, against data already on the host. A major not
# listed is refused: dump it from a checkout that still pins it.
PREVIOUS_IMAGES: Mapping[int, str] = {
    18: "postgres:18@sha256:"
    "74935e72241653ca55e0414067e6d8763aceb8a810eb51b452253ec3dcfc4336",
}

# Exit codes.
OK, FAILED, REFUSED = 0, 1, 2


class Command(StrEnum):
    RUN = "run"
    ROLLBACK = "rollback"
    CLEANUP = "cleanup"
    STATUS = "status"


class Answer(StrEnum):
    """The word that confirms a destructive step, as `make restore` and `make prune`."""

    YES = "YES"


class Finding(StrEnum):
    """The first word of each line SCAN prints."""

    CLUSTER = "cluster"
    KEPT = "kept"


class Layout(StrEnum):
    """What the volume holds, against the major compose.yaml pins."""

    EMPTY = "empty"  # no cluster at all: nothing to move
    CURRENT = "current"  # a cluster of the pinned major already
    UPGRADE = "upgrade"  # one older major this can move
    UNSUPPORTED = "unsupported"  # one older major with no pinned image here
    NEWER = "newer"  # a major newer than the pin: a downgrade, refused
    AMBIGUOUS = "ambiguous"  # more than one older major: which is live is unclear


def set_aside_name(old: int, new: int) -> str:
    """Where the old cluster goes, relative to the mount. The image looks for old data
    only at <mount>, <mount>/data and <mount>/*/docker, so this name is not found."""
    return f"{old}/{CLUSTER_DIR}.pre-{new}"


def rolled_back_name(new: int, stamp: str) -> str:
    return f"{new}/{CLUSTER_DIR}.rolled-back-{stamp}"


# Names this script gives the directories it keeps; cleanup deletes only these.
KEPT = re.compile(rf"^\d+/{CLUSTER_DIR}\.(?:pre-\d+|rolled-back-\d{{8}}T\d{{6}}Z)$")


@dataclass
class Volume:
    """A volume's contents: {major: path} for each cluster (a ``PG_VERSION`` in
    ``<n>/docker``), and the directories an earlier upgrade kept."""

    exists: bool = True
    clusters: dict[int, str] = field(default_factory=dict)
    kept: list[str] = field(default_factory=list)


@dataclass
class Assessment:
    layout: Layout
    old: int | None = None
    why: str = ""


def assess(volume: Volume, target: int, known: Mapping[int, str]) -> Assessment:
    """What ``upgrade-db`` should do with ``volume`` for the pinned major ``target``."""
    majors = sorted(volume.clusters)
    if not volume.exists or not majors:
        return Assessment(Layout.EMPTY, why="the volume holds no cluster")
    newer = [m for m in majors if m > target]
    if newer:
        return Assessment(
            Layout.NEWER,
            why=f"the volume holds PostgreSQL {newer[-1]}, newer than the pinned "
            f"{target}; a downgrade is not done here",
        )
    if target in majors:
        return Assessment(Layout.CURRENT, why=f"already on PostgreSQL {target}")
    if len(majors) > 1:
        return Assessment(
            Layout.AMBIGUOUS,
            why="the volume holds clusters of "
            + ", ".join(str(m) for m in majors)
            + "; which one is live cannot be told, so nothing is moved",
        )
    old = majors[0]
    if old not in known:
        return Assessment(
            Layout.UNSUPPORTED,
            old,
            why=f"there is no pinned image for PostgreSQL {old} here; dump it with "
            "`make backup` from a checkout that pins it, then restore",
        )
    return Assessment(Layout.UPGRADE, old)


def parse_scan(text: str) -> Volume:
    """The output of SCAN, one line per finding."""
    volume = Volume()
    for line in text.splitlines():
        kind, _, rest = line.partition(" ")
        if kind == Finding.CLUSTER:
            where, _, version = rest.partition(" ")
            if version.strip().isdigit():
                volume.clusters[int(version)] = where
        elif kind == Finding.KEPT:
            volume.kept.append(rest.strip())
    return volume


# Run in a container with the volume at MOUNT. Prints "cluster <dir> <PG_VERSION>"
# for each cluster and "kept <dir>" for each directory an upgrade set aside.
SCAN = (
    f"cd {MOUNT} && for d in */{CLUSTER_DIR}; do "
    f'[ -s "$d/PG_VERSION" ] && echo "{Finding.CLUSTER} $d $(cat "$d/PG_VERSION")"; '
    f"done; for d in */{CLUSTER_DIR}.*; do "
    f'[ -d "$d" ] && echo "{Finding.KEPT} $d"; done; true'
)


def major_of(image: str) -> int:
    found = re.match(r"^postgres:(\d+)", image)
    if not found:
        raise RuntimeError(f"cannot tell the major version of {image!r}")
    return int(found.group(1))


def compared(before: vb.Report, after: vb.Report) -> list[str]:
    """Rows that did not come back, table by table."""
    return [
        f"{table} had {count} row(s) on the old cluster and has "
        f"{after.counts.get(table, 'no table')} now"
        for table, count in sorted(before.counts.items())
        if after.counts.get(table) != count
    ]


class Ops(Protocol):
    """The side effects, so the order of the steps can be tested without Docker."""

    def stop_stack(self) -> None: ...
    def start_old(self, image: str) -> None: ...
    def dump_old(self, out: Path) -> list[str]: ...
    def roles_old(self, names: set[str]) -> str: ...
    def report_old(self) -> vb.Report: ...
    def stop_old(self) -> None: ...
    def dump_roles(self, out: Path) -> tuple[set[str], list[str]]: ...
    def verify(self, out: Path) -> bool: ...
    def move(self, src: str, dst: str) -> None: ...
    def start_db(self) -> None: ...
    def apply_roles(self, sql: str) -> list[str]: ...
    def restore(self, out: Path) -> list[str]: ...
    def report_live(self) -> vb.Report: ...
    def roles_live(self, names: set[str]) -> str: ...
    def password_rule(self) -> bool: ...


ROLLBACK_HINT = (
    "The old cluster is set aside and unchanged. `make upgrade-db-rollback` puts it "
    "back; then pin the previous postgres image in compose.yaml and `make up`."
)


def upgrade(
    ops: Ops, old: int, new: int, out: Path, owner: str, say: Callable[[str], None]
) -> int:
    """Steps 1 to 7 of the module docstring. Returns an exit code."""
    say("1. stopping the stack, so nothing writes during the dump")
    ops.stop_stack()

    say(f"2. dumping PostgreSQL {old}, with no network, into {out}")
    ops.start_old(PREVIOUS_IMAGES[old])
    try:
        problems = ops.dump_old(out)
        if problems:
            return _fail(say, problems, "Nothing on the volume was changed.")
        names, problems = ops.dump_roles(out)
        if problems:
            return _fail(say, problems, "Nothing on the volume was changed.")
        names.discard(owner)
        roles = ops.roles_old(names)
        before = ops.report_old()
    finally:
        ops.stop_old()

    say(f"3. restoring the dump into a throwaway PostgreSQL {new} (verify-backup)")
    if not ops.verify(out):
        return _fail(
            say,
            [f"the dump does not restore into PostgreSQL {new}"],
            "Nothing on the volume was changed. Pin the previous postgres image "
            "again to keep running.",
        )

    say(f"4. setting PostgreSQL {old}'s cluster aside as {set_aside_name(old, new)}")
    ops.move(f"{old}/{CLUSTER_DIR}", set_aside_name(old, new))

    say(f"5. starting PostgreSQL {new} with the stack's own settings")
    ops.start_db()

    say("6. recreating the roles the dump grants to, then restoring it")
    problems = ops.apply_roles(roles) or ops.restore(out)
    if problems:
        return _fail(say, problems, ROLLBACK_HINT)

    say("7. checking the result against the old cluster")
    after = ops.report_live()
    problems = [*vb.problems_for(after), *compared(before, after)]
    if ops.roles_live(names) != roles:
        problems.append(
            "the roles the dump grants to differ from the old cluster's "
            "(attributes or password)"
        )
    if not ops.password_rule():
        problems.append(
            "no pg_hba rule asks remote connections for a scram-sha-256 password"
        )
    if problems:
        return _fail(say, problems, ROLLBACK_HINT)
    for table, count in sorted(after.counts.items()):
        say(f"   {table:<24} {count:>8} row(s), as before")
    return OK


def _fail(say: Callable[[str], None], problems: list[str], then: str) -> int:
    for problem in problems:
        say(f"   FAIL  {problem}")
    say(then)
    return FAILED


# ---------------------------------------------------------------------------
# The real side effects.
# ---------------------------------------------------------------------------


def run(
    args: list[str], stdin: bytes | None = None, check: bool = True
) -> subprocess.CompletedProcess:
    done = subprocess.run(args, input=stdin, capture_output=True)
    if check and done.returncode != 0:
        tail = done.stderr.decode("utf-8", "replace").strip()[-400:]
        raise RuntimeError(f"{shlex.join(args[:4])} ... failed: {tail}")
    return done


@dataclass
class Stack:
    """The Compose project: how to call it and what it resolves to."""

    compose: list[str]
    volume: str
    image: str
    owner: str
    database: str

    @classmethod
    def load(cls, compose: list[str]) -> Stack:
        config = json.loads(run([*compose, "config", "--format", "json"]).stdout)
        db = config["services"]["db"]
        env = db.get("environment") or {}
        mount = next(
            v for v in db.get("volumes", []) if v.get("target") == MOUNT
        )  # the named volume at the mount, as compose.yaml declares it
        volume = config.get("volumes", {}).get(mount["source"], {})
        return cls(
            compose=compose,
            volume=volume.get("name") or mount["source"],
            image=db["image"],
            owner=env.get("POSTGRES_USER", "chai"),
            database=env.get("POSTGRES_DB", "chai"),
        )


class DockerOps:
    def __init__(self, stack: Stack) -> None:
        self.stack = stack
        self.old: str | None = None

    # The volume, through a container of the pinned image, with no network.
    def on_volume(self, script: str) -> str:
        return (
            run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--network",
                    "none",
                    "-v",
                    f"{self.stack.volume}:{MOUNT}",
                    "--entrypoint",
                    "sh",
                    self.stack.image,
                    "-c",
                    script,
                ]
            )
            .stdout.decode()
            .strip()
        )

    def scan(self) -> Volume:
        found = run(["docker", "volume", "inspect", self.stack.volume], check=False)
        if found.returncode != 0:
            return Volume(exists=False)
        return parse_scan(self.on_volume(SCAN))

    def move(self, src: str, dst: str) -> None:
        self.on_volume(
            f'cd {MOUNT} && [ -e "{src}" ] && [ ! -e "{dst}" ] && mv "{src}" "{dst}"'
        )

    def remove(self, path: str) -> None:
        if not KEPT.match(path):
            raise RuntimeError(f"refusing to delete {path!r}: not a kept directory")
        major = path.split("/")[0]
        # The major's directory goes too once it is empty; rmdir refuses otherwise.
        self.on_volume(
            f'cd {MOUNT} && rm -rf -- "{path}" '
            f'&& {{ rmdir "{major}" 2>/dev/null; true; }}'
        )

    def stop_stack(self) -> None:
        run([*self.stack.compose, "--profile", "agent-mcp", "stop"])

    def start_old(self, image: str) -> None:
        name = f"chai-upgrade-{secrets.token_hex(4)}"
        run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                name,
                "--network",
                "none",
                "-v",
                f"{self.stack.volume}:{MOUNT}",
                image,
            ]
        )
        self.old = name
        _wait(lambda: self._ready(["docker", "exec", name]))

    def _ready(self, prefix: list[str]) -> bool:
        return (
            run(
                [
                    *prefix,
                    "pg_isready",
                    "-U",
                    self.stack.owner,
                    "-d",
                    self.stack.database,
                ],
                check=False,
            ).returncode
            == 0
        )

    def _old_sql(self, sql: str) -> str:
        return (
            run(
                [
                    "docker",
                    "exec",
                    self.old,
                    "psql",
                    "-U",
                    self.stack.owner,
                    "-d",
                    self.stack.database,
                    "-tAc",
                    sql,
                ]
            )
            .stdout.decode()
            .strip()
        )

    def dump_old(self, out: Path) -> list[str]:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.parent.chmod(0o700)
        dump = subprocess.Popen(
            [
                "docker",
                "exec",
                self.old,
                "pg_dump",
                "-U",
                self.stack.owner,
                "-d",
                self.stack.database,
                "--clean",
                "--if-exists",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        gzip = subprocess.Popen(
            ["gzip", "-c"],
            stdin=dump.stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        dump.stdout.close()
        encrypt = subprocess.Popen(
            [str(CRYPTO), "encrypt", str(out)],
            stdin=gzip.stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        gzip.stdout.close()
        stages = [("pg_dump", dump), ("gzip", gzip), ("encrypt", encrypt)]
        problems = vb._stage_problems(stages)
        if problems:
            out.unlink(missing_ok=True)
        else:
            out.chmod(0o600)
        return problems

    def dump_roles(self, out: Path) -> tuple[set[str], list[str]]:
        return vb.dump_roles(out)

    def roles_old(self, names: set[str]) -> str:
        if not names:
            return ""
        text = run(
            [
                "docker",
                "exec",
                self.old,
                "pg_dumpall",
                "-U",
                self.stack.owner,
                "--roles-only",
            ]
        ).stdout.decode()
        return roles_sql(text, names)

    def report_old(self) -> vb.Report:
        return vb.inspect(self.old, self._old_sql)

    def stop_old(self) -> None:
        if self.old:
            # A clean shutdown before anything moves: `docker stop` sends SIGTERM,
            # which PostgreSQL answers with a smart shutdown and a checkpoint.
            run(["docker", "stop", "-t", "60", self.old], check=False)
            run(["docker", "rm", "-f", self.old], check=False)
            self.old = None

    def verify(self, out: Path) -> bool:
        return vb.main([str(out)]) == 0

    def start_db(self) -> None:
        run([*self.stack.compose, "up", "-d", "--wait", "db"])

    def _live(self) -> list[str]:
        return [*self.stack.compose, "exec", "-T", "db"]

    def _live_sql(self, sql: str) -> str:
        return (
            run(
                [
                    *self._live(),
                    "psql",
                    "-U",
                    self.stack.owner,
                    "-d",
                    self.stack.database,
                    "-tAc",
                    sql,
                ]
            )
            .stdout.decode()
            .strip()
        )

    def _psql_stdin(self) -> list[str]:
        return [
            *self._live(),
            "psql",
            "-U",
            self.stack.owner,
            "-d",
            self.stack.database,
            "-v",
            "ON_ERROR_STOP=1",
            "-q",
            "-f",
            "-",
        ]

    def apply_roles(self, sql: str) -> list[str]:
        if not sql:
            return []
        done = run(self._psql_stdin(), stdin=sql.encode(), check=False)
        if done.returncode != 0:
            return [
                "recreating the roles failed: "
                + done.stderr.decode("utf-8", "replace").strip()[-300:]
            ]
        return []

    def restore(self, out: Path) -> list[str]:
        return vb.stream_restore(out, "", self._psql_stdin())

    def report_live(self) -> vb.Report:
        return vb.inspect("", self._live_sql)

    def roles_live(self, names: set[str]) -> str:
        if not names:
            return ""
        text = run(
            [*self._live(), "pg_dumpall", "-U", self.stack.owner, "--roles-only"]
        ).stdout.decode()
        return roles_sql(text, names)

    def password_rule(self) -> bool:
        return self._live_sql(PASSWORD_RULE) == "t"


# The rule the official image appends at initdb (D-18): any host, any database, any
# user, scram-sha-256. Without it the API cannot connect from its own container.
PASSWORD_RULE = (
    "SELECT EXISTS (SELECT FROM pg_hba_file_rules WHERE type = 'host'"
    " AND 'all' = ANY(database) AND 'all' = ANY(user_name)"
    " AND auth_method = 'scram-sha-256' AND error IS NULL)"
)

_ROLE_LINE = re.compile(r'^(?:CREATE|ALTER) ROLE ("(?:[^"]|"")+"|[A-Za-z_][\w$]*)')


def roles_sql(text: str, names: set[str]) -> str:
    """The CREATE ROLE and ALTER ROLE lines of ``pg_dumpall --roles-only`` for the
    roles in ``names``, in order. They carry the attributes and the password hash."""
    keep = []
    for line in text.splitlines():
        found = _ROLE_LINE.match(line)
        if found and vb._unquote(found.group(1)) in names:
            keep.append(line)
    return "\n".join(keep) + ("\n" if keep else "")


def _wait(ready: Callable[[], bool], timeout: float = 120.0) -> None:
    """Ready twice in a row, as verify_backup.wait_ready."""
    deadline, streak = time.monotonic() + timeout, 0
    while time.monotonic() < deadline:
        streak = streak + 1 if ready() else 0
        if streak >= 2:
            return
        time.sleep(0.6)
    raise RuntimeError("PostgreSQL did not become ready")


# ---------------------------------------------------------------------------
# The commands.
# ---------------------------------------------------------------------------


def confirmed(question: str) -> bool:
    """CONFIRM=YES, or YES typed at the prompt, as `make restore` and `make prune`."""
    if os.environ.get("CONFIRM") == Answer.YES:
        return True
    try:
        typed = input(f"{question} Type {Answer.YES} to continue: ").strip()
        return typed == Answer.YES
    except EOFError:
        return False


def stamp() -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())


def cmd_run(ops: DockerOps, say: Callable[[str], None]) -> int:
    target = major_of(ops.stack.image)
    volume = ops.scan()
    found = assess(volume, target, PREVIOUS_IMAGES)
    match found.layout:
        case Layout.EMPTY | Layout.CURRENT:
            say(f"upgrade-db: nothing to do: {found.why}.")
            if volume.kept:
                say("  Set aside by an earlier upgrade: " + ", ".join(volume.kept))
                say("  `make upgrade-db-cleanup` deletes them once you are satisfied.")
            return OK
        case Layout.NEWER | Layout.AMBIGUOUS | Layout.UNSUPPORTED:
            say(f"upgrade-db: refused: {found.why}.")
            return REFUSED
        case Layout.UPGRADE:
            pass
        case _:
            assert_never(found.layout)
    old = found.old
    assert old is not None
    if not os.environ.get("BACKUP_PASSPHRASE"):
        say(
            "upgrade-db: BACKUP_PASSPHRASE is not set. The dump this takes is your "
            "way back, and it is encrypted like `make backup`'s."
        )
        return REFUSED
    say(
        f"upgrade-db: {ops.stack.volume} holds PostgreSQL {old}; compose.yaml pins "
        f"{target}. This stops the stack and moves the data (R-81)."
    )
    if not confirmed("The stack will be down until it finishes."):
        say("aborted")
        return REFUSED
    directory = Path(os.environ.get("BACKUP_DIR") or "backups")
    out = directory / f"{stamp()}-pre-pg{target}.sql.gz.gpg"
    try:
        code = upgrade(ops, old, target, out, ops.stack.owner, say)
    except RuntimeError as exc:
        say(f"   FAIL  {exc}")
        code = FAILED
    if code == OK:
        say(
            f"\nupgrade-db: on PostgreSQL {target}, with every row the old cluster had."
            f"\n  The dump it restored is kept: {out}"
            f"\n  PostgreSQL {old}'s cluster is kept as {set_aside_name(old, target)}."
            "\nNext:"
            "\n  1. clear RETIREMENT_RULES_ACK in .env if it is set (a restore is a new"
            " database to the acknowledgment)"
            "\n  2. make up, then make doctor"
            "\n  3. once satisfied, make upgrade-db-cleanup"
        )
    return code


def cmd_rollback(ops: DockerOps, say: Callable[[str], None]) -> int:
    volume = ops.scan()
    pre = [k for k in volume.kept if re.search(rf"/{CLUSTER_DIR}\.pre-\d+$", k)]
    if len(pre) != 1:
        say(
            "upgrade-db-rollback: refused: "
            + (
                "nothing was set aside by an upgrade"
                if not pre
                else "more than one cluster is set aside: " + ", ".join(pre)
            )
        )
        return REFUSED
    old = int(pre[0].split("/")[0])
    new = int(pre[0].rsplit("-", 1)[1])
    if old in volume.clusters:
        say(
            f"upgrade-db-rollback: refused: PostgreSQL {old} already has a live cluster"
        )
        return REFUSED
    say(
        f"upgrade-db-rollback: puts PostgreSQL {old}'s cluster back. Anything written "
        f"on {new} since the upgrade stays in {new}'s cluster, which is set aside, and "
        "is NOT carried back."
    )
    if not confirmed("The stack will be stopped."):
        say("aborted")
        return REFUSED
    ops.stop_stack()
    if new in volume.clusters:
        ops.move(f"{new}/{CLUSTER_DIR}", rolled_back_name(new, stamp()))
    ops.move(pre[0], f"{old}/{CLUSTER_DIR}")
    say(
        f"upgrade-db-rollback: PostgreSQL {old}'s cluster is back. Pin "
        f"{PREVIOUS_IMAGES.get(old, f'postgres:{old}')} again in compose.yaml (and "
        "CI's service, D-112), then make up."
    )
    return OK


def cmd_cleanup(ops: DockerOps, say: Callable[[str], None]) -> int:
    target = major_of(ops.stack.image)
    volume = ops.scan()
    if target not in volume.clusters:
        say(
            f"upgrade-db-cleanup: refused: there is no live PostgreSQL {target} "
            "cluster, so what was set aside may be the only copy"
        )
        return REFUSED
    if not volume.kept:
        say("upgrade-db-cleanup: nothing was set aside")
        return OK
    say("upgrade-db-cleanup: deletes, permanently: " + ", ".join(volume.kept))
    if not confirmed("There is no undo."):
        say("aborted")
        return REFUSED
    for path in volume.kept:
        ops.remove(path)
    say("upgrade-db-cleanup: deleted")
    return OK


def cmd_status(ops: DockerOps, say: Callable[[str], None]) -> int:
    target = major_of(ops.stack.image)
    volume = ops.scan()
    found = assess(volume, target, PREVIOUS_IMAGES)
    say(f"volume   {ops.stack.volume}")
    say(f"pinned   PostgreSQL {target}")
    for major, where in sorted(volume.clusters.items()):
        say(f"cluster  PostgreSQL {major} in {where}")
    for path in volume.kept:
        say(f"kept     {path}")
    say(f"layout   {found.layout}" + (f": {found.why}" if found.why else ""))
    return OK


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    try:
        command = Command(args[0] if args else Command.STATUS)
    except ValueError:
        print(f"usage: {Path(__file__).name} [run|rollback|cleanup|status]")
        return REFUSED
    compose = shlex.split(os.environ.get("COMPOSE") or "docker compose")
    try:
        ops = DockerOps(Stack.load(compose))
        match command:
            case Command.RUN:
                return cmd_run(ops, print)
            case Command.ROLLBACK:
                return cmd_rollback(ops, print)
            case Command.CLEANUP:
                return cmd_cleanup(ops, print)
            case Command.STATUS:
                return cmd_status(ops, print)
            case _:
                assert_never(command)
    except RuntimeError as exc:
        print(f"upgrade-db: {exc}", file=sys.stderr)
        return FAILED


if __name__ == "__main__":
    sys.exit(main())
