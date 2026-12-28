#!/usr/bin/env python3
"""`make upgrade-db`'s decisions and order of steps, with no Docker (R-81).

The real side effects are run by tests/test_upgrade_db_stack.py against a real
volume. This drives scripts/upgrade_db.py's ``upgrade()`` with a fake that records
every step, so it can show what the stack test cannot cheaply show: that nothing on
the volume moves unless the dump was taken AND restored into the new major, that the
old cluster is always stopped, and that each check after the restore can fail it.
Then it breaks the script, one mutation at a time, and demands that a check notice.

    pixi run test-upgrade-db
"""

from __future__ import annotations

import fnmatch
import importlib.util
import re
import sys
import tempfile
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "upgrade_db.py"
sys.path.insert(0, str(ROOT / "scripts"))

import verify_backup as vb  # noqa: E402

# The directories the official 18+ image searches for an old cluster before it
# initializes an empty one (its docker-entrypoint.sh). A name matching any of these
# would stop the new major from starting.
ENTRYPOINT_SEARCH = ("/var/lib/postgresql", "/var/lib/postgresql/data")
ENTRYPOINT_GLOB = "/var/lib/postgresql/*/docker"


def load(source: str | None = None) -> ModuleType:
    """The script as a module, or a mutated copy of it."""
    if source is None:
        path = SCRIPT
    else:
        path = Path(tempfile.mkdtemp(prefix="chai-upg-unit-")) / "upgrade_db.py"
        path.write_text(source, encoding="utf-8")
    spec = importlib.util.spec_from_file_location(f"upg_{abs(hash(source))}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


GOOD = vb.Report(
    counts={
        "projects": 2,
        "project_log": 3,
        "project_version": 1,
        "schema_migrations": 3,
    },
    triggers={"project_log": 1, "project_version": 1},
    migrations=["001_init.sql"],
)
ROLES = "CREATE ROLE chai_app;\nALTER ROLE chai_app WITH LOGIN PASSWORD 'SCRAM';\n"


class Fake:
    """Records each step. Every answer is good unless a test changes it."""

    def __init__(self, **overrides) -> None:
        self.calls: list[str] = []
        self.answers = {
            "dump_old": [],
            "dump_roles": ({"chai", "chai_app"}, []),
            "roles_old": ROLES,
            "report_old": GOOD,
            "verify": True,
            "apply_roles": [],
            "restore": [],
            "report_live": GOOD,
            "roles_live": ROLES,
            "password_rule": True,
            **overrides,
        }
        self.roles_asked: set[str] | None = None
        self.raise_in: str | None = None

    def _step(self, name: str, *args):
        self.calls.append(name if not args else f"{name} {' '.join(map(str, args))}")
        if self.raise_in == name:
            raise RuntimeError(f"{name} broke")
        return self.answers.get(name)

    def stop_stack(self):
        return self._step("stop_stack")

    def start_old(self, image):
        return self._step("start_old")

    def dump_old(self, out):
        return self._step("dump_old")

    def dump_roles(self, out):
        roles, problems = self._step("dump_roles")
        return set(roles), problems

    def roles_old(self, names):
        self.roles_asked = set(names)
        return self._step("roles_old")

    def report_old(self):
        return self._step("report_old")

    def stop_old(self):
        return self._step("stop_old")

    def verify(self, out):
        return self._step("verify")

    def move(self, src, dst):
        return self._step("move", src, dst)

    def start_db(self):
        return self._step("start_db")

    def apply_roles(self, sql):
        return self._step("apply_roles")

    def restore(self, out):
        return self._step("restore")

    def report_live(self):
        return self._step("report_live")

    def roles_live(self, names):
        return self._step("roles_live")

    def password_rule(self):
        return self._step("password_rule")


def drive(up: ModuleType, fake: Fake) -> tuple[int | str, list[str]]:
    """upgrade() with the fake, 18 to 19; the exit code (or the exception) and what
    it said."""
    said: list[str] = []
    try:
        code = up.upgrade(
            fake, 18, 19, Path("/nowhere/x.sql.gz.gpg"), "chai", said.append
        )
    except RuntimeError as exc:
        code = f"raised: {exc}"
    return code, said


def moved(fake: Fake) -> bool:
    return any(c.startswith("move ") for c in fake.calls)


def checks(up: ModuleType) -> list[tuple[str, bool, str]]:
    """Every check, as (name, passed, detail). Run on the script and on each mutant."""
    out: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        out.append((name, bool(ok), detail))

    # --- The happy path, in order -------------------------------------------------
    fake = Fake()
    code, said = drive(up, fake)
    order = [c.split(" ")[0] for c in fake.calls]
    check("a good upgrade exits 0", code == up.OK, f"{code} {said[-3:]}")
    expected = [
        "stop_stack",
        "start_old",
        "dump_old",
        "dump_roles",
        "roles_old",
        "report_old",
        "stop_old",
        "verify",
        "move",
        "start_db",
        "apply_roles",
        "restore",
        "report_live",
        "roles_live",
        "password_rule",
    ]
    check("the steps run in the documented order", order == expected, str(order))
    check(
        "the old cluster is moved to its set-aside name and nowhere else",
        [c for c in fake.calls if c.startswith("move ")]
        == ["move 18/docker 18/docker.pre-19"],
        str(fake.calls),
    )
    check(
        "the owner is not among the roles carried over (initdb made it)",
        fake.roles_asked == {"chai_app"},
        str(fake.roles_asked),
    )

    # --- Nothing moves until the dump is taken and restores into the new major ----
    for label, fake in (
        ("the dump fails", Fake(dump_old=["the pg_dump step failed (exit 1)"])),
        ("the dump cannot be read back", Fake(dump_roles=(set(), ["decrypt failed"]))),
        ("the dump does not restore into the new major", Fake(verify=False)),
    ):
        code, said = drive(up, fake)
        check(f"{label}: it fails", code == up.FAILED, str(code))
        check(f"{label}: nothing on the volume moves", not moved(fake), str(fake.calls))
        check(
            f"{label}: the old cluster was stopped",
            "stop_old" in fake.calls,
            str(fake.calls),
        )
    fake = Fake()
    fake.raise_in = "report_old"
    code, _ = drive(up, fake)
    check(
        "an error while the old cluster runs still stops it, and moves nothing",
        "stop_old" in fake.calls and not moved(fake),
        str(fake.calls),
    )
    fake = Fake(dump_old=["the pg_dump step failed (exit 1)"])
    drive(up, fake)
    check(
        "a failed dump does not restore into the new major or start it",
        "verify" not in fake.calls and "start_db" not in fake.calls,
        str(fake.calls),
    )

    # --- After the move, every check can fail it ----------------------------------
    lost = vb.Report(
        counts={**GOOD.counts, "project_log": 2},
        triggers=GOOD.triggers,
        migrations=GOOD.migrations,
    )
    untriggered = vb.Report(
        counts=GOOD.counts, triggers={"project_version": 1}, migrations=GOOD.migrations
    )
    for label, fake in (
        ("the roles cannot be recreated", Fake(apply_roles=["role failed"])),
        ("the restore fails", Fake(restore=["the restore step failed (exit 3)"])),
        ("a row did not come back", Fake(report_live=lost)),
        ("a trigger did not come back", Fake(report_live=untriggered)),
        ("the serving role's password changed", Fake(roles_live="CREATE ROLE x;\n")),
        ("remote connections need no password", Fake(password_rule=False)),
    ):
        code, said = drive(up, fake)
        check(f"{label}: it fails", code == up.FAILED, f"{code} {said[-2:]}")
        check(
            f"{label}: it says how to roll back",
            any("upgrade-db-rollback" in line for line in said),
            str(said[-2:]),
        )
    fake = Fake(apply_roles=["role failed"])
    drive(up, fake)
    check(
        "a role that cannot be recreated stops the restore",
        "restore" not in fake.calls,
        str(fake.calls),
    )

    # --- What the volume holds ------------------------------------------------------
    known = up.PREVIOUS_IMAGES
    layouts = {
        "no volume": (up.Volume(exists=False), up.Layout.EMPTY),
        "no cluster": (up.Volume(), up.Layout.EMPTY),
        "already on the pin": (
            up.Volume(clusters={19: "19/docker"}),
            up.Layout.CURRENT,
        ),
        "one older, known": (up.Volume(clusters={18: "18/docker"}), up.Layout.UPGRADE),
        "one older, unknown": (
            up.Volume(clusters={16: "16/docker"}),
            up.Layout.UNSUPPORTED,
        ),
        "newer than the pin": (up.Volume(clusters={20: "20/docker"}), up.Layout.NEWER),
        "two older": (
            up.Volume(clusters={17: "17/docker", 18: "18/docker"}),
            up.Layout.AMBIGUOUS,
        ),
        "the pin beside a newer one": (
            up.Volume(clusters={19: "19/docker", 20: "20/docker"}),
            up.Layout.NEWER,
        ),
    }
    for label, (volume, layout) in layouts.items():
        got = up.assess(volume, 19, known)
        check(f"assess: {label} is {layout}", got.layout is layout, str(got))
    check(
        "assess: an upgrade names the old major",
        up.assess(up.Volume(clusters={18: "18/docker"}), 19, known).old == 18,
    )

    scan = up.parse_scan(
        "cluster 18/docker 18\nkept 17/docker.pre-18\ncluster 19/docker 19\n"
        "cluster 20/docker \nnoise\n"
    )
    check(
        "the scan reads clusters by PG_VERSION and lists what was kept",
        scan.clusters == {18: "18/docker", 19: "19/docker"}
        and scan.kept == ["17/docker.pre-18"],
        str(scan),
    )

    # --- Names on the volume ----------------------------------------------------------
    aside = f"/var/lib/postgresql/{up.set_aside_name(18, 19)}"
    check(
        "the set-aside cluster is not where the new image looks for an old one",
        aside not in ENTRYPOINT_SEARCH and not fnmatch.fnmatch(aside, ENTRYPOINT_GLOB),
        aside,
    )
    check(
        "cleanup may delete what an upgrade kept",
        all(
            up.KEPT.match(p)
            for p in (
                up.set_aside_name(18, 19),
                up.rolled_back_name(19, "20261228T101500Z"),
            )
        ),
    )
    check(
        "cleanup may not delete a live cluster, the mount, or a path that escapes",
        not any(
            up.KEPT.match(p)
            for p in (
                "18/docker",
                "19/docker",
                ".",
                "",
                "18",
                "../x",
                "18/docker.pre-19/../../etc",
                "18/docker.pre-19 ",
                "*/docker.pre-*",
            )
        ),
    )

    # --- Images and roles -------------------------------------------------------------
    check(
        "every previous image is pinned by digest (R-43) and is the major it says",
        all(
            re.fullmatch(rf"postgres:{major}@sha256:[0-9a-f]{{64}}", image)
            for major, image in up.PREVIOUS_IMAGES.items()
        ),
        str(up.PREVIOUS_IMAGES),
    )
    dumped = (
        "--\n-- Roles\n--\n\nCREATE ROLE chai;\nALTER ROLE chai WITH SUPERUSER LOGIN;\n"
        "CREATE ROLE chai_app;\n"
        "ALTER ROLE chai_app WITH NOSUPERUSER LOGIN PASSWORD 'SCRAM-SHA-256$4096:x';\n"
        'CREATE ROLE "Read Only";\nALTER ROLE "Read Only" WITH NOLOGIN;\n'
        "CREATE ROLE other;\n"
    )
    picked = up.roles_sql(dumped, {"chai_app", "Read Only"})
    check(
        "roles_sql keeps the named roles, password hash included, and no others",
        picked == "CREATE ROLE chai_app;\n"
        "ALTER ROLE chai_app WITH NOSUPERUSER LOGIN PASSWORD 'SCRAM-SHA-256$4096:x';\n"
        'CREATE ROLE "Read Only";\nALTER ROLE "Read Only" WITH NOLOGIN;\n',
        picked,
    )
    check("roles_sql with no roles is empty", up.roles_sql(dumped, set()) == "")
    check(
        "the password rule asks for host, all, all, scram-sha-256",
        all(
            w in up.PASSWORD_RULE
            for w in (
                "'host'",
                "'all' = ANY(database)",
                "'all' = ANY(user_name)",
                "'scram-sha-256'",
            )
        ),
    )
    check(
        "a table that lost rows is named",
        up.compared(GOOD, vb.Report(counts={**GOOD.counts, "projects": 1})) != []
        and up.compared(GOOD, GOOD) == [],
    )
    check(
        "a table missing after the restore is named",
        any("projects" in p for p in up.compared(GOOD, vb.Report(counts={}))),
    )
    return out


# Each mutant breaks one thing a check above must notice.
MUTANTS: list[tuple[str, str, str]] = [
    (
        "move the cluster before the dump is verified",
        '    say(f"3. restoring the dump into a throwaway PostgreSQL {new} '
        '(verify-backup)")\n    if not ops.verify(out):',
        '    ops.move(f"{old}/{CLUSTER_DIR}", set_aside_name(old, new))\n'
        '    say(f"3. restoring the dump into a throwaway PostgreSQL {new} '
        '(verify-backup)")\n    if not ops.verify(out):',
    ),
    (
        "ignore a failed verify",
        "    if not ops.verify(out):",
        "    if not ops.verify(out) and False:",
    ),
    (
        "ignore a failed dump",
        "        problems = ops.dump_old(out)\n        if problems:",
        "        problems = ops.dump_old(out)\n        if problems and False:",
    ),
    (
        "leave the old cluster running on an error",
        "    finally:\n        ops.stop_old()",
        "    except ZeroDivisionError:\n        pass\n    ops.stop_old()",
    ),
    (
        "do not stop the stack before the dump",
        '    ops.stop_stack()\n\n    say(f"2.',
        '    pass\n\n    say(f"2.',
    ),
    (
        "carry the owner over too",
        "        names.discard(owner)\n",
        "",
    ),
    (
        "restore even when the roles failed",
        "    problems = ops.apply_roles(roles) or ops.restore(out)",
        "    problems = ops.restore(out) or ops.apply_roles(roles)",
    ),
    (
        "skip the row comparison",
        "    problems = [*vb.problems_for(after), *compared(before, after)]",
        "    problems = [*vb.problems_for(after)]",
    ),
    (
        "skip the trigger check after the restore",
        "    problems = [*vb.problems_for(after), *compared(before, after)]",
        "    problems = [*compared(before, after)]",
    ),
    (
        "skip the role comparison",
        "    if ops.roles_live(names) != roles:",
        "    if ops.roles_live(names) != roles and False:",
    ),
    (
        "skip the password rule",
        "    if not ops.password_rule():",
        "    if not ops.password_rule() and False:",
    ),
    (
        "set the old cluster aside where the image still finds it",
        '    return f"{old}/{CLUSTER_DIR}.pre-{new}"',
        '    return f"{old}.pre-{new}/{CLUSTER_DIR}"',
    ),
    (
        "let cleanup match more than what it kept",
        'KEPT = re.compile(rf"^\\d+/{CLUSTER_DIR}\\.(?:pre-\\d+|rolled-back-'
        '\\d{{8}}T\\d{{6}}Z)$")',
        'KEPT = re.compile(rf"^\\d+/{CLUSTER_DIR}.*")',
    ),
    (
        "treat two older clusters as an upgrade of the newest",
        "    if len(majors) > 1:",
        "    if len(majors) > 9:",
    ),
    (
        "allow a downgrade",
        "    newer = [m for m in majors if m > target]",
        "    newer = []",
    ),
    (
        "upgrade from a major with no pinned image",
        "    if old not in known:",
        "    if old not in known and False:",
    ),
    (
        "drop the password from the role lines",
        "        if found and vb._unquote(found.group(1)) in names:",
        "        if found and vb._unquote(found.group(1)) in names"
        ' and "PASSWORD" not in line:',
    ),
    (
        "read a cluster with no PG_VERSION",
        "            if version.strip().isdigit():",
        "            if True:",
    ),
    (
        "accept a floating previous image",
        '    18: "postgres:18@sha256:"\n'
        '    "74935e72241653ca55e0414067e6d8763aceb8a810eb51b452253ec3dcfc4336",',
        '    18: "postgres:18",',
    ),
]


def main() -> int:
    failures = 0
    print("upgrade-db: the script")
    for name, ok, detail in checks(load()):
        print(
            f"  {'ok  ' if ok else 'FAIL'}  {name}" + ("" if ok else f"  <- {detail}")
        )
        failures += not ok

    print("\nupgrade-db: each mutation is noticed")
    source = SCRIPT.read_text(encoding="utf-8")
    for label, old, new in MUTANTS:
        if source.count(old) != 1:
            print(f"  FAIL  {label}  <- the text to break is not in the script once")
            failures += 1
            continue
        try:
            results = checks(load(source.replace(old, new, 1)))
            caught = [n for n, ok, _ in results if not ok]
        except Exception as exc:  # a mutant that will not load is caught too
            caught = [f"{type(exc).__name__}: {exc}"]
        print(
            f"  {'ok  ' if caught else 'FAIL'}  {label}"
            + (f"  ({caught[0]})" if caught else "  <- no check noticed")
        )
        failures += not caught

    if failures:
        print(f"\n{failures} check(s) failed")
        return 1
    print("\nupgrade-db checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
