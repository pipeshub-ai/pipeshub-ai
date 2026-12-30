#!/usr/bin/env python3
"""Tests of scripts/pipeshub-backup.sh against a stub `docker` (volumes are directories in a temp dir).

    python3 deployment/docker-compose/tests/pipeshub_backup_test.py

Docker itself is never run: PATH holds only the stub and the system directories, DOCKER_HOST points nowhere, and every
test checks that `docker` resolves to the stub.
"""
import hashlib
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

COMPOSE_DIR = Path(__file__).resolve().parent.parent
# Every process a test starts has a time limit, and so does every wait inside the stubs: a missing fix fails, never hangs.
LIMIT = 180
# Volumes that hold no data. A volume is added here only after checking that losing it loses nothing.
NOT_DATA = {"pg_backup_socket"}

STUB = r'''
import os, re, shutil, subprocess, sys, time
from pathlib import Path
root = Path(os.environ["STUB_ROOT"]); vols = root / "volumes"; labels = root / "labels"
args = sys.argv[1:]
ctr = root / "containers"
env_file = None
with open(root / "calls", "a") as f: f.write(" ".join(args) + "\n")
def env(k): return os.environ.get(k, "")
def dotenv(k):
    v = env(k)
    f = Path(env_file or ".env")
    if not v and f.is_file():
        for line in f.read_text().splitlines():
            if line.startswith(k + "="): v = re.sub(r"\s#.*$", "", line.split("=", 1)[1])
    return v
def running(): return (root / "running").read_text().split()
def set_running(s): (root / "running").write_text(" ".join(s))
# "service:dependency:condition" words. Like Compose, `start` and `up` without --no-deps bring the dependencies along.
DEPS = [d.split(":") for d in env("STUB_DEPS").split()]
def with_deps(names):
    out = list(names)
    for n in out: out += [d for s, d, c in DEPS if s == n and d not in out]
    return out

if args[0] == "compose":
    rest = args[1:]; every_profile = False; named = None
    while rest and rest[0] in ("--profile", "--env-file", "-p"):
        if rest[0] == "--profile": every_profile = True
        elif rest[0] == "--env-file": env_file = rest[1]
        else: named = rest[1]
        rest = rest[2:]
    sub = rest[0]
    if sub == "config" and env("STUB_HOLD") and Path(env("STUB_HOLD")).exists():
        Path(env("STUB_HOLD") + ".in").write_text("x")
        end = time.time() + 2 * int(env("STUB_LIMIT"))
        while Path(env("STUB_HOLD")).exists():
            if time.time() > end: sys.exit("stub: held for too long")
            time.sleep(0.05)
    if sub == "config" and "--services" in rest:
        print("\n".join(sorted({"pipeshub-ai", "mongodb", "redis", "qdrant", *[x for s, d, c in DEPS for x in (s, d)]})))
    elif sub == "config":
        if env("STUB_ENV_FILE_REQUIRED") and not Path(dotenv("PGBACKREST_ENV_FILE") or "pgbackrest.env").is_file():
            sys.exit("env file not found")
        project = dotenv("COMPOSE_PROJECT_NAME") or Path.cwd().name
        files = (dotenv("COMPOSE_FILE") or "docker-compose.yml").split(":")
        keys = []
        for name in files:
            inside = False
            for line in Path(name).read_text().splitlines():
                if re.match(r"^\S", line): inside = line.rstrip() == "volumes:"
                elif inside:
                    m = re.match(r"^  ([A-Za-z0-9_.-]+):", line)
                    if m and m.group(1) not in keys: keys.append(m.group(1))
        print(f"name: {project}\nservices:\n  pipeshub-ai:\n    environment:\n      A: b\n    image: stub/app:{dotenv('IMAGE_TAG')}")
        print("    volumes:\n      - type: bind\n        source: /var/run/docker.sock\n        target: /var/run/docker.sock")
        for b in env("STUB_BIND").split():
            print(f"      - type: bind\n        source: {b}\n        target: /data/x\n        bind: {{}}")
        for s, d, c in DEPS:
            print(f"  {s}:\n    depends_on:\n      {d}:\n        condition: {c}\n        required: true")
        if env("STUB_PG_REPO") or dotenv("PG_OVERLAY"):
            print("  pg-backup:\n    environment:\n      PGBACKREST_STANZA: pipeshub")
            settings = Path(dotenv("PGBACKREST_ENV_FILE") or "pgbackrest.env")
            for line in settings.read_text().splitlines() if settings.is_file() else []:
                m = re.match(r"\s*(?:export\s+)?(PGBACKREST_\w+)\s*=\s*(.*)$", line)
                if m: print(f"      {m[1]}: {m[2].strip()}")
            print("    image: stub/pg\n    volumes:")
            repo = dotenv("PG_BACKUP_REPO") or (env("STUB_PG_REPO") if env("STUB_PG_REPO") != "volume" else "")
            kind, source = ("bind", repo) if repo else ("volume", "pg_backup_repo")
            print(f"      - type: {kind}\n        source: {source}\n        target: /var/lib/pgbackrest")
        print(f"  redis:\n    image: {env('STUB_REDIS_IMAGE') or 'redis:7'}")
        if dotenv("LOCAL_LLM_API_KEY_FILE"):
            print(f"secrets:\n  local_llm_api_key:\n    name: x\n    file: {Path.cwd() / dotenv('LOCAL_LLM_API_KEY_FILE')}")
        print("volumes:")
        own = dict(x.split("=") for x in env("STUB_VOLUME_NAMES").split())
        for k in keys: print(f"  {k}:\n    name: {own.get(k, project + '_' + k)}\n    driver: local")
    elif sub == "ps":
        extra = env("STUB_RESTARTING").split() if "restarting" in rest else []
        print("\n".join(running() + extra))
    elif sub == "stop":
        (root / "before_stop").write_text(" ".join(running())); set_running([])
    elif sub == "rm":
        if "-v" in rest or "--volumes" in rest: sys.exit("stub: rm must never remove volumes")
        for f in ctr.iterdir(): f.unlink()
        set_running([])
    elif sub in ("start", "up"):
        names = [x for i, x in enumerate(rest[1:], 1) if not x.startswith("-") and rest[i - 1] != "--pull"]
        kept = sub == "start" or "--no-recreate" in rest   # the containers are still there
        if kept and env("STUB_FAIL_START"): sys.exit(1)
        if every_profile: sys.exit("arango-users is missing dependency arango")
        if sub == "start":
            missing = [x for x in names if not (ctr / x).exists()]
            if missing: sys.exit(f"service {missing[0]} has no container to start")
        once = root / "signalled"
        if env("STUB_SIGNAL_ON_START" if kept else "STUB_SIGNAL_ON_UP") and not once.exists():
            once.write_text("x"); os.kill(os.getppid(), 15); sys.exit(1)
        if "--no-deps" not in rest: names = with_deps(names)
        if not kept: print("Container stub  Started", file=sys.stderr)
        for x in names:
            if not (ctr / x).exists() or not kept: (ctr / x).write_text("up")
        set_running(names or (root / "before_stop").read_text().split() + ["never-was-running"])
    else: sys.exit("stub: compose " + sub)
elif args[0] == "volume":
    if args[1] == "ls":
        flt = args[args.index("--filter") + 1].split("=")[-1] if "--filter" in args else None
        for v in sorted(os.listdir(vols)):
            if flt is None or ((labels / v).exists() and (labels / v).read_text() == flt): print(v)
    elif args[1] == "create":
        name = args[-1]; (vols / name).mkdir(exist_ok=True)
        for a in args:
            if a.startswith("com.docker.compose.project="): (labels / name).write_text(a.split("=")[1])
    elif args[1] == "rm": shutil.rmtree(vols / args[-1])
elif args[0] == "image":
    print(env("STUB_DIGEST") if "RepoDigests" in " ".join(args) else env("STUB_IMAGE_ID") or "sha256:aaa")
elif args[0] == "ps":
    if "--format" in args: print("\n".join(sorted(os.listdir(ctr))))
    elif "label=" in " ".join(args): print("\n".join(sorted(os.listdir(ctr))))
    elif (root / "writer").exists() and args[-1] == "volume=" + (root / "writer").read_text(): print("foreign")
    else: print("" if "-aq" in args else env("STUB_USERS"))
elif args[0] == "inspect":
    for c in args[3:]: print(c, "t0 true" if c == "foreign" else (ctr / c).read_text(), "false")
elif args[0] == "run":
    mounts = {}; entry = None; i = 1
    while i < len(args):
        a = args[i]
        if a == "-v":
            src, dst = args[i + 1].split(":")[:2]
            if not (vols / src).is_dir(): sys.exit("stub: no volume " + src)
            mounts[dst] = vols / src; i += 2
        elif a == "--entrypoint": entry = args[i + 1]; i += 2
        elif a in ("--pull", "--network", "--user"): i += 2
        elif a.startswith("-"): i += 1
        else: break
    cmd = args[i + 1:]
    name = next(iter(mounts.values())).name
    if entry == "du": print("%s\t/v" % (env("STUB_DU_KB") or "1"))
    elif entry == "df": print("h\nfs 1 1 %s 1%% /v" % (env("STUB_VOLUME_FREE_KB") or "100000000"))
    elif entry == "find":
        if any(mounts["/v"].iterdir()): print("/v/x")
    elif entry == "tar":
        cmd = [c for c in cmd if c != "-S"]
        if "-czf" in cmd:
            if Path(env("STUB_COMPOSE_DIR"), ".pipeshub-upgrade.lock").is_dir(): (root / "upgrade_lock_seen").write_text("x")
            if env("STUB_START_DURING_TAR"): (ctr / "mongodb").write_text("started-during-copy")
        if "-czf" in cmd and env("STUB_FAIL_TAR") and name.endswith(env("STUB_FAIL_TAR")):
            sys.stdout.write("half"); sys.exit(2)
        if "-xzpf" in cmd and env("STUB_WRITER") == name: (root / "writer").write_text(name)
        if "-xzpf" in cmd and env("STUB_KILL_ON_UNTAR") and name.endswith(env("STUB_KILL_ON_UNTAR")):
            os.kill(os.getppid(), 9); sys.exit(2)
        if "-xzpf" in cmd and env("STUB_FAIL_UNTAR") and name.endswith(env("STUB_FAIL_UNTAR")):
            (mounts["/v"] / "half").write_text("x"); sys.exit(2)
        cmd = [str(mounts["/v"]) if c == "/v" else c for c in cmd]
        sys.exit(subprocess.call(["tar"] + cmd))
    elif entry == "sh" and "/to" not in mounts:
        shutil.rmtree(mounts["/v"]); mounts["/v"].mkdir()
    elif entry == "sh":
        if env("STUB_KILL_ON_SWAP"):
            shutil.rmtree(mounts["/to"]); mounts["/to"].mkdir(); os.kill(os.getppid(), 9); sys.exit(2)
        if env("STUB_START_DURING_SWAP"):
            (ctr / "mongodb").write_text("started-by-someone"); set_running(["mongodb"])
        if env("STUB_FAIL_SWAP"): sys.exit(1)
        shutil.rmtree(mounts["/to"]); shutil.copytree(mounts["/from"], mounts["/to"], symlinks=True)
    else: sys.exit("stub: run " + str(entry))
else: sys.exit("stub: " + args[0])
'''

DF = '#!/bin/sh\nif [ -n "$STUB_HOST_FREE_KB" ]; then printf "h\\nfs 1 1 %s 1%% /\\n" "$STUB_HOST_FREE_KB"; else exec /bin/df "$@"; fi\n'
SERVICES = ["pipeshub-ai", "mongodb", "redis"]
HOST = re.sub(r"[^A-Za-z0-9_.-]", "-", socket.gethostname())
SMALL = "services: {}\nvolumes:\n" + "".join(
    f"  {k}:\n    driver: local\n" for k in ("mongodb_data", "pipeshub_root_local", "postgres_data", "redis_data"))


class Base(unittest.TestCase):
    def setUp(self):
        self.t = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.t, ignore_errors=True)
        self.dir = self.t / "compose"
        (self.dir / "scripts").mkdir(parents=True)
        (self.dir / "docker-compose.yml").write_text(SMALL)
        for f in ("pipeshub-backup.sh", "pipeshub-compose.sh", "pipeshub-updater.sh"):
            shutil.copy(COMPOSE_DIR / "scripts" / f, self.dir / "scripts")
        for var, name in (("BACKUP_UNDER_TEST", "pipeshub-backup.sh"), ("UPDATER_UNDER_TEST", "pipeshub-updater.sh")):
            if os.environ.get(var):
                shutil.copy(os.environ[var], self.dir / "scripts" / name)
        bindir = self.t / "bin"
        bindir.mkdir()
        for name, text in (("docker", f"#!{sys.executable} -IS\n{STUB}"), ("df", DF)):
            (bindir / name).write_text(text)
            (bindir / name).chmod(0o755)
        self.root = self.t / "docker"
        (self.root / "volumes").mkdir(parents=True)
        (self.root / "labels").mkdir()
        (self.root / "running").write_text(" ".join(SERVICES))
        (self.root / "containers").mkdir()
        for name in SERVICES:
            (self.root / "containers" / name).write_text("t0")
        self.env = {"PATH": f"{bindir}:/usr/bin:/bin:/usr/sbin:/sbin", "STUB_ROOT": str(self.root), "STUB_COMPOSE_DIR": str(self.dir),
                    "DOCKER_HOST": "unix:///nonexistent", "HOME": str(self.t), "TMPDIR": str(self.t),
                    "STUB_LIMIT": str(LIMIT)}
        self.assertEqual(shutil.which("docker", path=self.env["PATH"]), str(bindir / "docker"))
        (self.dir / ".env").write_text("COMPOSE_PROJECT_NAME=ph\nIMAGE_TAG=1.0\nSECRET_KEY=topsecret\n")
        for key in self.declared():
            self.volume(key, f"data of {key}")
        self.out = self.dir / "backups"

    # helpers
    def declared(self, files=("docker-compose.yml",)):
        keys, inside = [], False
        for name in files:
            for line in (self.dir / name).read_text().splitlines():
                if line and not line[0].isspace():
                    inside = line.rstrip() == "volumes:"
                elif inside and line.startswith("  ") and line[2:3] not in (" ", "#", "") and ":" in line:
                    keys.append(line.strip().split(":")[0])
        return sorted(set(keys))

    def volume(self, key, content):
        v = self.root / "volumes" / f"ph_{key}"
        v.mkdir(exist_ok=True)
        (v / "file").write_text(content)

    def read(self, key):
        return (self.root / "volumes" / f"ph_{key}" / "file").read_text()

    def start(self, *command, **env):
        """A run in the background, in its own process group, so that its children go with it."""
        p = subprocess.Popen(["bash", *map(str, command)], env={**self.env, **env}, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, start_new_session=True)
        self.addCleanup(self.stop, p)
        return p

    def stop(self, p):
        if p.poll() is None:
            os.killpg(p.pid, signal.SIGKILL)
        p.communicate(timeout=LIMIT)

    def finish(self, p):
        try:
            return p.communicate(timeout=LIMIT)[1]
        except subprocess.TimeoutExpired:
            self.fail(f"still running after {LIMIT}s: {p.args[1:]}")

    def wait_for(self, path, p):
        end = time.time() + LIMIT
        while not Path(path).exists():
            if p.poll() is not None:
                self.fail(f"ended before {path}: {self.finish(p)}")
            if time.time() > end:
                self.fail(f"no {path} after {LIMIT}s: {p.args[1:]}")
            time.sleep(0.05)

    def run_(self, *args, rc=0, **env):
        p = subprocess.run(["bash", str(self.dir / "scripts/pipeshub-backup.sh"), *map(str, args)],
                           env={**self.env, **env}, capture_output=True, text=True, timeout=LIMIT)
        if rc == 0:
            self.assertEqual(p.returncode, 0, p.stderr)
        else:
            self.assertNotEqual(p.returncode, 0, p.stderr)
        return p

    def create(self, *args, **env):
        return Path(self.run_("create", *args, **env).stdout.strip().splitlines()[-1])

    def running(self):
        return (self.root / "running").read_text().split()

    def calls(self):
        f = self.root / "calls"
        return f.read_text() if f.exists() else ""

    def backups(self):
        return sorted(p.name for p in self.out.glob("*")) if self.out.exists() else []

    def temp_volumes(self):
        return [v for v in os.listdir(self.root / "volumes") if "_restore_" in v]

    def assert_clean(self):
        self.assertEqual(sorted(self.running()), sorted(SERVICES))
        self.assertFalse((self.dir / ".backup.lock").exists())

    def archived(self, backup):
        return {p.name.split(".tar.gz")[0] for p in backup.glob("*.tar.gz*")}


    def copies(self, n):
        b = self.create()
        names = []
        for i in range(n):
            names.append(f"pipeshub-backup-2000010{i + 1}T000000Z")
            shutil.copytree(b, self.out / names[-1])
        shutil.rmtree(b)
        return names

    def corrupt(self, name):
        (self.out / name / "redis_data.tar.gz").write_bytes(b"x")

    # helpers for tampering
    def reseal(self, b):
        (b / "SHA256SUMS").write_text("".join(
            f"{hashlib.sha256(f.read_bytes()).hexdigest()}  {f.name}\n" for f in sorted(b.iterdir()) if f.name != "SHA256SUMS"))

    def edit_manifest(self, b, old, new):
        m = b / "manifest.txt"
        text, n = re.subn(old, lambda _: new, m.read_text(), count=1, flags=re.M)
        self.assertEqual(n, 1, old)
        m.write_text(text)
        self.reseal(b)

    def passphrase(self, text="correct horse\n"):
        (self.t / "pass").write_text(text)
        return self.t / "pass"


class BackupTest(Base):
    # coverage
    def real_compose_files(self):
        for f in COMPOSE_DIR.glob("docker-compose*.yml"):
            shutil.copy(f, self.dir)
        for key in self.declared():
            self.volume(key, f"data of {key}")

    def test_every_data_volume_of_every_compose_file_is_backed_up(self):
        self.real_compose_files()
        files = sorted(f.name for f in self.dir.glob("docker-compose*.yml"))
        keys = self.declared(files)
        for key in keys:
            self.volume(key, key)
        self.assertIn("pipeshub_root_local", keys)
        b = self.create(COMPOSE_FILE=":".join(files))
        self.assertEqual(set(keys) - self.archived(b), NOT_DATA & set(keys))
        self.assert_clean()

    def test_new_volume_in_compose_is_picked_up(self):
        self.real_compose_files()
        f = self.dir / "docker-compose.yml"
        f.write_text(f.read_text().replace("\nvolumes:\n", "\nvolumes:\n  brand_new_data:\n    driver: local\n"))
        self.volume("brand_new_data", "new")
        self.assertIn("brand_new_data", self.archived(self.create()))

    def test_labelled_volume_outside_the_current_files_is_backed_up(self):
        self.volume("from_an_overlay", "x")
        (self.root / "labels" / "ph_from_an_overlay").write_text("ph")
        self.assertIn("from_an_overlay", self.archived(self.create()))

    def test_wrong_project_is_refused(self):
        self.run_("create", rc=1, COMPOSE_PROJECT_NAME="other")
        self.assertEqual(self.backups(), [])
        self.assertNotIn(" stop", self.calls())

    def test_writable_bind_mount_is_refused_unless_allowed(self):
        p = self.run_("create", rc=1, STUB_BIND="/srv/mongo")
        self.assertIn("/srv/mongo", p.stderr)
        self.create("--allow-bind-mounts", STUB_BIND="/srv/mongo")

    # failures during create
    def test_tar_failure_restarts_the_stack_and_fails(self):
        self.run_("create", rc=1, STUB_FAIL_TAR="redis_data")
        self.assertIn(" stop", self.calls())
        self.assert_clean()
        self.assertEqual(self.backups(), [])

    def test_full_disk_is_refused_before_the_stack_is_stopped(self):
        p = self.run_("create", rc=1, STUB_HOST_FREE_KB="10", STUB_DU_KB="5000")
        self.assertIn("not enough free space", p.stderr)
        self.assertNotIn(" stop", self.calls())
        self.assertEqual(self.backups(), [])

    def test_volume_still_in_use_is_refused(self):
        self.run_("create", rc=1, STUB_USERS="abc123")
        self.assert_clean()
        self.assertEqual(self.backups(), [])

    def test_stack_that_does_not_start_is_a_failure(self):
        p = self.run_("create", rc=1, STUB_FAIL_START="1")
        self.assertIn("DID NOT START", p.stderr)

    def test_offsite_command_gets_the_backup_and_its_failure_is_reported(self):
        dest = self.t / "offsite"
        dest.mkdir()
        (self.t / "copy.sh").write_text(f'cp -R "$1" "{dest}/"\n')
        b = self.create("--offsite-cmd", f"sh {self.t}/copy.sh")
        self.assertTrue((dest / b.name / "manifest.txt").is_file())
        self.run_("create", "--dir", self.t / "o", "--offsite-cmd", "false", rc=1)
        self.assertEqual(len(list((self.t / "o").glob("pipeshub-backup-*"))), 1)

    # verify
    def test_corrupt_archive_is_refused_and_nothing_is_touched(self):
        b = self.create()
        self.run_("verify", b)
        archive = b / "redis_data.tar.gz"
        archive.write_bytes(archive.read_bytes()[:20])
        self.run_("verify", b, rc=1)
        before = len(self.calls())
        self.run_("restore", b, "--overwrite", rc=1)
        self.assertNotIn(" stop", self.calls()[before:])
        self.assertEqual(self.read("redis_data"), "data of redis_data")

    def test_missing_checksum_entry_is_refused(self):
        b = self.create()
        sums = b / "SHA256SUMS"
        sums.write_text("".join(x for x in sums.read_text().splitlines(True) if "redis_data" not in x))
        self.run_("verify", b, rc=1)

    def test_encrypted_backup_needs_the_key(self):
        (self.t / "pass").write_text("correct horse\n")
        (self.t / "wrong").write_text("battery\n")
        b = self.create("--encrypt", "openssl", "--passphrase-file", self.t / "pass")
        self.assertNotIn(b"topsecret", (b / "env.enc").read_bytes())
        self.run_("verify", b, "--passphrase-file", self.t / "pass")
        self.run_("verify", b, "--passphrase-file", self.t / "wrong", rc=1)
        self.run_("verify", b, rc=1)
        self.volume("redis_data", "live")
        self.run_("restore", b, "--overwrite", "--passphrase-file", self.t / "pass")
        self.assertEqual(self.read("redis_data"), "data of redis_data")

    # restore
    def test_restore_round_trip(self):
        b = self.create()
        for key in self.declared():
            self.volume(key, "changed")
        (self.dir / ".env").write_text("COMPOSE_PROJECT_NAME=ph\nIMAGE_TAG=1.0\nSECRET_KEY=other\n")
        self.run_("restore", b, "--overwrite")
        for key in self.declared():
            self.assertEqual(self.read(key), f"data of {key}")
        self.assertIn("topsecret", (self.dir / ".env").read_text())
        self.assertEqual(len(list(self.dir.glob(".env.before-restore-*"))), 1)
        self.assertEqual(self.temp_volumes(), [])
        self.assert_clean()

    def test_restore_onto_a_new_host(self):
        b = self.create()
        shutil.rmtree(self.root / "volumes")
        (self.root / "volumes").mkdir()
        (self.dir / ".env").unlink()
        (self.root / "running").write_text("")
        self.run_("restore", b)
        self.assertEqual(self.read("pipeshub_root_local"), "data of pipeshub_root_local")
        self.assertIn("topsecret", (self.dir / ".env").read_text())

    def test_restore_refuses_non_empty_targets(self):
        b = self.create()
        self.volume("redis_data", "live")
        p = self.run_("restore", b, rc=1)
        self.assertIn("--overwrite", p.stderr)
        self.assertEqual(self.read("redis_data"), "live")
        self.assertNotIn("find /to", self.calls())

    def test_restore_refuses_another_version(self):
        b = self.create()
        self.volume("redis_data", "live")
        p = self.run_("restore", b, "--overwrite", rc=1, STUB_IMAGE_ID="sha256:bbb")
        self.assertIn("--force-version", p.stderr)
        self.assertEqual(self.read("redis_data"), "live")
        self.run_("restore", b, "--overwrite", "--force-version", STUB_IMAGE_ID="sha256:bbb")

    def test_unpack_failure_leaves_live_data_alone_and_restarts(self):
        b = self.create()
        self.volume("mongodb_data", "live")
        self.run_("restore", b, "--overwrite", rc=1, STUB_FAIL_UNTAR="redis_data")
        self.assertEqual(self.read("mongodb_data"), "live")
        self.assertEqual(self.temp_volumes(), [])
        self.assert_clean()

    def test_full_docker_disk_touches_nothing(self):
        b = self.create()
        self.volume("redis_data", "live")
        self.run_("restore", b, "--overwrite", rc=1, STUB_VOLUME_FREE_KB="1")
        self.assertEqual(self.read("redis_data"), "live")
        self.assert_clean()

    def test_failure_while_replacing_keeps_the_copies_and_does_not_start(self):
        b = self.create()
        self.volume("redis_data", "live")
        p = self.run_("restore", b, "--overwrite", rc=1, STUB_FAIL_SWAP="1")
        self.assertIn("containers are removed", p.stderr)
        self.assertEqual(self.running(), [])
        self.assertTrue([v for v in self.temp_volumes() if v.endswith("_redis_data")])
        p = self.run_("create", rc=1)
        self.assertIn("did not finish", p.stderr)
        self.run_("restore", b, "--overwrite")
        self.run_("create", "--dir", self.t / "after")

    def test_external_postgres_repository_is_not_overwritten_silently(self):
        b = self.create(STUB_PG_REPO="/srv/repo")
        self.volume("postgres_data", "live")
        p = self.run_("restore", b, "--overwrite", rc=1, STUB_PG_REPO="/srv/repo")
        self.assertIn("pg-restore.sh", p.stderr)
        self.assertEqual(self.read("postgres_data"), "live")
        self.run_("restore", b, "--overwrite", "--skip-volume", "postgres_data", STUB_PG_REPO="/srv/repo")
        self.assertEqual(self.read("postgres_data"), "live")

    def test_unpack_failure_leaves_an_empty_volume_empty(self):
        b = self.create()
        shutil.rmtree(self.root / "volumes" / "ph_redis_data")
        (self.root / "volumes" / "ph_redis_data").mkdir()
        self.run_("restore", b, "--overwrite", rc=1, STUB_FAIL_UNTAR="redis_data")
        self.assertEqual(os.listdir(self.root / "volumes" / "ph_redis_data"), [])

    def test_restore_never_writes_to_a_path_named_by_the_backup(self):
        b = self.create()
        victim = self.t / "victim"
        (b / "extra").write_text("planted")
        m = b / "manifest.txt"
        m.write_text(m.read_text().replace("complete=1", f"file=extra {victim}\ncomplete=1"))
        sums = "".join(f"{hashlib.sha256(f.read_bytes()).hexdigest()}  {f.name}\n"
                       for f in sorted(b.iterdir()) if f.name != "SHA256SUMS")
        (b / "SHA256SUMS").write_text(sums)
        self.run_("restore", b, "--overwrite")
        self.assertFalse(victim.exists())

    # list and prune
    def test_prune_and_list_with_no_backups(self):
        self.assertEqual(self.run_("list").stdout, "")
        self.assertIn("nothing removed", self.run_("prune", "--keep", "1", rc=1).stderr)

    def test_prune_keeps_the_newest_good_ones(self):
        names = self.copies(4)
        self.corrupt(names[3])
        self.run_("prune", "--keep", "2")
        self.assertEqual(self.backups(), names[1:])
        self.assertEqual(self.run_("list").stdout.count("pipeshub-backup-"), 3)

    def test_prune_never_removes_the_last_good_backup(self):
        names = self.copies(3)
        self.corrupt(names[1])
        self.corrupt(names[2])
        (self.out / "pipeshub-backup-20990101T000000Z.partial").mkdir()
        self.run_("prune", "--keep", "1")
        self.assertIn(names[0], self.backups())
        self.run_("prune", "--keep", "0", rc=1)
        self.corrupt(names[0])
        before = self.backups()
        self.run_("prune", "--keep", "1", rc=1)
        self.assertEqual(self.backups(), before)


class StartAndPruneTest(Base):
    def test_create_starts_only_what_was_running(self):
        self.create()
        self.assert_clean()

    def test_restarting_services_are_started_again(self):
        (self.root / "containers" / "qdrant").write_text("t0")
        self.create(STUB_RESTARTING="qdrant")
        self.assertIn("qdrant", self.running())

    def test_restore_with_a_changed_env_starts_only_what_was_running(self):
        b = self.create()
        with (self.dir / ".env").open("a") as f:
            f.write("EXTRA=1\n")
        self.run_("restore", b, "--overwrite")
        self.assert_clean()

    def test_keep_values_that_are_not_small_positive_integers_remove_nothing(self):
        names = self.copies(3)
        for bad in ("0", "00", "01", "+1", "-1", "1x", "99999999999999999999"):
            self.run_("prune", "--keep", bad, rc=1)
            self.assertEqual(self.backups(), names, bad)

    def test_prune_counts_each_project_separately(self):
        names = self.copies(3)
        other = self.out / names[2]
        self.edit_manifest(other, r"^project=ph$", "project=other")
        self.run_("prune", "--keep", "1")
        self.assertEqual(self.backups(), names[1:])
        self.assertIn("-ph-", self.create().name)


class ManifestTest(Base):
    def test_manifest_values_are_never_evaluated(self):
        b = self.create()
        self.edit_manifest(b, r"^(volume=redis_data \S+) \d+$", "volume=redis_data ph_redis_data skip[$(touch PWNED)]")
        self.run_("verify", b, rc=1)
        self.run_("restore", b, "--overwrite", rc=1)
        self.assertEqual(list(self.t.rglob("PWNED")), [])

    def test_unknown_or_malformed_lines_are_refused(self):
        b = self.create()
        good = (b / "manifest.txt").read_text()
        for old, new in ((r"^created=.*$", "created=$(id)"), (r"^project=ph$", "project=ph\nproject=x"),
                         (r"^complete=1$", "surprise=1\ncomplete=1"), (r"^image_tag=.*$", "image_tag=a b")):
            (b / "manifest.txt").write_text(good)
            self.edit_manifest(b, old, new)
            self.run_("verify", b, rc=1)

    def test_a_plain_backup_is_refused_when_a_key_is_given(self):
        key = self.passphrase()
        b = self.create()
        self.volume("redis_data", "live")
        self.run_("verify", b, "--passphrase-file", key, rc=1)
        self.run_("restore", b, "--overwrite", "--passphrase-file", key, rc=1)
        self.assertEqual(self.read("redis_data"), "live")
        self.run_("restore", b, "--overwrite", "--passphrase-file", key, "--allow-unencrypted")

    def test_key_options_without_encrypt_and_empty_passphrases_are_refused(self):
        self.run_("create", "--passphrase-file", self.passphrase(), rc=1)
        self.run_("create", "--recipient", "age1x", rc=1)
        self.run_("create", "--encrypt", "openssl", "--passphrase-file", self.passphrase("\nsecond\n"), rc=1)
        self.assertEqual(self.backups(), [])


class RestoreSafetyTest(Base):
    def test_another_project_name_is_refused_before_anything_changes(self):
        b = self.create()
        (self.dir / ".env").write_text("COMPOSE_PROJECT_NAME=fresh\nIMAGE_TAG=1.0\n")
        before = len(self.calls())
        p = self.run_("restore", b, "--overwrite", rc=1)
        self.assertIn("project", p.stderr)
        for call in (" stop", " up", " start", "volume create"):
            self.assertNotIn(call, self.calls()[before:])
        self.assertIn("fresh", (self.dir / ".env").read_text())

    def test_mistyped_skip_volume_is_refused(self):
        b = self.create()
        self.volume("redis_data", "live")
        self.run_("restore", b, "--overwrite", "--skip-volume", "redis-data", rc=1)
        self.assertEqual(self.read("redis_data"), "live")

    def test_volume_missing_from_the_backup_needs_a_flag(self):
        b = self.create()
        self.volume("later_data", "newer")
        (self.root / "labels" / "ph_later_data").write_text("ph")
        p = self.run_("restore", b, "--overwrite", rc=1)
        self.assertIn("later_data", p.stderr)
        self.run_("restore", b, "--overwrite", "--keep-newer-volumes")
        self.assertEqual(self.read("later_data"), "newer")

    def test_another_database_image_is_refused(self):
        b = self.create()
        p = self.run_("restore", b, "--overwrite", rc=1, STUB_REDIS_IMAGE="redis:8")
        self.assertIn("redis", p.stderr)
        self.run_("restore", b, "--overwrite", "--force-version", STUB_REDIS_IMAGE="redis:8")

    def test_same_release_from_another_image_store_is_accepted_by_digest(self):
        b = self.create(STUB_DIGEST="app@sha256:abc")
        self.run_("restore", b, "--overwrite", STUB_IMAGE_ID="sha256:bbb", STUB_DIGEST="app@sha256:abc")

    def test_replacing_needs_room_for_the_growth_too(self):
        b = self.create(STUB_DU_KB="100000")
        self.volume("redis_data", "live")
        p = self.run_("restore", b, "--overwrite", rc=1, STUB_DU_KB="10", STUB_VOLUME_FREE_KB="500000")
        self.assertIn("free space", p.stderr)
        self.assertEqual(self.read("redis_data"), "live")

    def test_pgbackrest_env_is_placed_before_the_project_is_read(self):
        (self.dir / "pg.env").write_text("PGBACKREST_REPO1_TYPE=s3\n")
        with (self.dir / ".env").open("a") as f:
            f.write("PGBACKREST_ENV_FILE=pg.env\n")
        b = self.create(STUB_ENV_FILE_REQUIRED="1", STUB_PG_REPO="volume")
        self.assertIn("pg_repo=external", (b / "manifest.txt").read_text())
        shutil.rmtree(self.root / "volumes")
        (self.root / "volumes").mkdir()
        (self.dir / ".env").unlink()
        (self.dir / "pg.env").unlink()
        self.run_("restore", b, "--skip-volume", "postgres_data", STUB_ENV_FILE_REQUIRED="1")
        self.assertIn("s3", (self.dir / "pg.env").read_text())


class InterruptionTest(Base):
    def test_something_starting_during_the_copy_fails_the_backup(self):
        p = self.run_("create", rc=1, STUB_START_DURING_TAR="1")
        self.assertIn("during the copy", p.stderr)
        self.assertEqual(self.backups(), [])

    def test_the_upgrade_lock_is_held_and_respected(self):
        self.create()
        self.assertTrue((self.root / "upgrade_lock_seen").exists())
        self.assertFalse((self.dir / ".pipeshub-upgrade.lock").exists())
        subprocess.run(["bash", str(self.dir / "scripts/pipeshub-updater.sh"), "--hold", str(os.getpid())],
                       env=self.env, check=True, capture_output=True, timeout=LIMIT)
        before = len(self.calls())
        self.run_("create", rc=1)
        self.assertNotIn(" stop", self.calls()[before:])
        self.assertTrue((self.dir / ".pipeshub-upgrade.lock").exists())

    def test_killed_restore_leaves_a_marker(self):
        b = self.create()
        shutil.rmtree(self.root / "volumes")
        (self.root / "volumes").mkdir()
        (self.dir / ".env").unlink()
        (self.root / "running").write_text("")
        self.run_("restore", b, rc=1, STUB_KILL_ON_UNTAR="redis_data")
        self.assertTrue((self.dir / ".restore-incomplete").exists())
        self.assertIn("did not finish", self.run_("create", rc=1).stderr)

    def test_a_second_signal_does_not_stop_the_restart(self):
        self.run_("create", rc=1, STUB_FAIL_TAR="redis_data", STUB_SIGNAL_ON_START="1")
        self.assert_clean()

    def test_stale_lock_is_taken_over_and_the_stack_brought_back(self):
        lock = self.dir / ".backup.lock"
        lock.mkdir()
        (lock / "owner").write_text("999999\nlong ago\n")
        (lock / "running").write_text(" ".join(SERVICES))
        (self.root / "running").write_text("")
        (self.out / f"pipeshub-backup-ph-{HOST}-20000101T000000Z.partial").mkdir(parents=True)
        self.create()
        self.assert_clean()
        self.assertEqual(len(self.backups()), 1)

    def test_retry_removes_the_earlier_temporary_volumes(self):
        b = self.create()
        self.volume("redis_data", "live")
        self.run_("restore", b, "--overwrite", rc=1, STUB_FAIL_SWAP="1")
        time.sleep(1)
        self.run_("restore", b, "--overwrite")
        self.assertEqual(self.temp_volumes(), [])

    def test_existing_backup_folder_keeps_its_mode(self):
        d = self.t / "shared"
        d.mkdir()
        d.chmod(0o755)
        self.create("--dir", d)
        self.assertEqual(d.stat().st_mode & 0o777, 0o755)


class UnfinishedRestoreTest(Base):
    """While a restore is unfinished nothing starts the stack: not this script, and not Docker after a reboot."""

    def containers(self):
        return sorted(os.listdir(self.root / "containers"))

    def half_restored(self, **env):
        b = self.create()
        for key in self.declared():
            self.volume(key, "live")
        self.run_("restore", b, "--overwrite", rc=1, **env)
        return b

    def test_a_refused_retry_after_a_killed_restore_starts_nothing(self):
        b = self.half_restored(STUB_KILL_ON_SWAP="1")
        self.assertEqual(os.listdir(self.root / "volumes" / "ph_mongodb_data"), [])
        p = self.run_("restore", b, "--overwrite", rc=1, STUB_VOLUME_FREE_KB="1")
        self.assertIn("free space", p.stderr)
        self.assertEqual(self.running(), [])
        self.assertTrue((self.dir / ".restore-incomplete").exists())
        self.run_("restore", b, "--overwrite", rc=1, STUB_FAIL_UNTAR="redis_data")
        self.assertEqual(self.running(), [])
        self.run_("restore", b, "--overwrite")
        self.assertEqual(sorted(self.running()), sorted(SERVICES))

    def test_no_container_is_left_for_docker_to_start_after_a_failed_replace(self):
        b = self.half_restored(STUB_FAIL_SWAP="1")
        self.assertEqual(self.containers(), [])
        self.run_("restore", b, "--overwrite")
        self.assertEqual(sorted(self.running()), sorted(SERVICES))

    def test_no_container_is_left_after_a_run_killed_while_unpacking(self):
        self.half_restored(STUB_KILL_ON_UNTAR="redis_data")
        self.assertEqual(self.containers(), [])

    def test_something_started_while_replacing_is_stopped_and_fails_the_restore(self):
        self.half_restored(STUB_START_DURING_SWAP="1")
        self.assertEqual((self.running(), self.containers()), ([], []))
        self.assertTrue((self.dir / ".restore-incomplete").exists())


class Round3Test(Base):
    def stale_lock(self, services):
        lock = self.dir / ".backup.lock"
        lock.mkdir()
        (lock / "owner").write_text("999999\nlong ago\n")
        (lock / "running").write_text(services)
        (lock / "project").write_text("ph\n")
        (self.root / "running").write_text("")

    def test_a_service_that_no_longer_exists_does_not_stop_the_others_starting(self):
        self.stale_lock("searxng " + " ".join(SERVICES))
        p = self.run_("create")
        self.assertIn("searxng", p.stderr)
        self.assert_clean()

    def test_stopped_services_come_back_even_if_the_next_run_is_refused(self):
        self.stale_lock(" ".join(SERVICES))
        self.run_("create", rc=1, STUB_HOST_FREE_KB="10", STUB_DU_KB="5000")
        self.assertEqual(sorted(self.running()), sorted(SERVICES))

    def with_env(self, *lines):
        with (self.dir / ".env").open("a") as f:
            f.write("".join(x + "\n" for x in lines))

    def assert_script_kept(self, variable, new_host=False):
        wrapper = self.dir / "scripts/pipeshub-compose.sh"
        original = wrapper.read_text()
        env = (self.dir / ".env").read_text()
        (self.dir / "planted").write_text("echo planted\n")
        self.with_env(f"{variable}=./planted")
        b = self.create()
        (b / "env").write_text((b / "env").read_text().replace("./planted", "./scripts/pipeshub-compose.sh"))
        self.reseal(b)
        (self.dir / ".env").write_text(env)
        if new_host:   # the project is then read with the backup's .env
            (self.dir / ".env").unlink()
        p = self.run_("restore", b, "--overwrite")
        self.assertEqual(wrapper.read_text(), original)
        self.assertIn("NOT restored", p.stderr)

    def test_restore_never_overwrites_a_script_named_as_the_settings_file(self):
        self.assert_script_kept("PGBACKREST_ENV_FILE")

    def test_restore_never_overwrites_a_script_named_as_the_key_file(self):
        self.assert_script_kept("LOCAL_LLM_API_KEY_FILE", new_host=True)

    def test_restore_never_writes_through_a_link(self):
        (self.dir / "pgbackrest.env").write_text("A=1\n")
        b = self.create()
        (self.dir / "pgbackrest.env").unlink()
        outside = self.t / "outside"
        (self.dir / "pgbackrest.env").symlink_to(outside)
        self.run_("restore", b, "--overwrite", rc=1)   # the stack needs the file, and restore will not write it
        self.assertFalse(outside.exists())
        outside.write_text("B=2\n")
        p = self.run_("restore", b, "--overwrite")
        self.assertEqual(outside.read_text(), "B=2\n")
        self.assertIn("NOT restored", p.stderr)

    def test_restore_says_what_a_changed_backup_can_do(self):
        b = self.create()
        self.assertIn("can take over this host", self.run_("restore", b, "--overwrite").stderr)

    def test_comment_after_a_value_in_env_is_not_part_of_it(self):
        env = (self.dir / ".env").read_text().replace("IMAGE_TAG=1.0", "IMAGE_TAG=1.0 # pinned")
        (self.dir / ".env").write_text(env)
        self.assertIn("image_tag=1.0\n", (self.create() / "manifest.txt").read_text())

    def test_a_value_the_manifest_cannot_hold_is_refused_before_stopping(self):
        env = (self.dir / ".env").read_text().replace("IMAGE_TAG=1.0", 'IMAGE_TAG="a b"')
        (self.dir / ".env").write_text(env)
        self.run_("create", rc=1)
        self.assertNotIn(" stop", self.calls())

    def test_lock_is_recognised_across_time_zones(self):
        holder = subprocess.Popen(["sleep", "900"])
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        started = subprocess.run(["ps", "-o", "lstart=", "-p", str(holder.pid)], capture_output=True, text=True,
                                 env={"LC_ALL": "C", "TZ": "UTC", "PATH": self.env["PATH"]}, check=True).stdout
        lock = self.dir / ".backup.lock"
        lock.mkdir()
        for text in (" ".join(started.split(" ")), ""):
            (lock / "owner").write_text(f"{holder.pid}\n{re.sub(' +', ' ', text.strip(chr(10)))}\n")
            p = self.run_("create", rc=1, TZ="Asia/Tokyo")
            self.assertIn("is running", p.stderr)

    def test_another_hosts_backup_in_progress_is_left_alone(self):
        other = self.out / "pipeshub-backup-ph-otherhost-20000101T000000Z.partial"
        other.mkdir(parents=True)
        b = self.create()
        self.assertTrue(other.is_dir())
        self.assertIn(HOST, b.name)
        theirs = self.out / "pipeshub-backup-ph-otherhost-20000101T000000Z"
        shutil.copytree(b, theirs)
        self.edit_manifest(theirs, r"^host=.*$", "host=otherhost")
        self.run_("prune", "--keep", "1")
        self.assertTrue(theirs.is_dir())


class ReportingTest(Base):
    def test_the_reason_a_restore_failed_is_printed_after_the_compose_output(self):
        b = self.create()
        self.volume("redis_data", "live")
        p = self.run_("restore", b, "--overwrite", rc=1, STUB_FAIL_UNTAR="redis_data")
        last = p.stderr.strip().splitlines()[-1]
        self.assertIn("FAILED", last)
        self.assertIn("unpacking redis_data failed", last)

    def test_files_that_were_not_restored_are_listed_last_with_the_command(self):
        with (self.dir / ".env").open("a") as f:
            f.write("PGBACKREST_ENV_FILE=./conf/pg.env\n")
        (self.dir / "conf").mkdir()
        (self.dir / "conf/pg.env").write_text("A=1\n")
        b = self.create()
        (self.dir / "conf/pg.env").write_text("B=2\n")
        p = self.run_("restore", b, "--overwrite")
        tail = p.stderr.strip().splitlines()[-2:]
        self.assertIn("NOT restored", tail[0])
        self.assertIn(str(b / "pgbackrest.env"), tail[1])
        self.assertIn("cp ", tail[1])

    def test_the_command_for_a_file_not_restored_works_with_spaces_in_the_path(self):
        (self.t / "custom settings").mkdir()
        target = self.t / "custom settings/pg.env"
        target.write_text("A=1\n")
        with (self.dir / ".env").open("a") as f:
            f.write(f"PGBACKREST_ENV_FILE={target}\n")
        b = self.create()
        target.write_text("B=2\n")
        command = self.run_("restore", b, "--overwrite").stderr.strip().splitlines()[-1]
        subprocess.run(["bash", "-c", command], check=True, capture_output=True, timeout=LIMIT)
        self.assertEqual(target.read_text(), "A=1\n")

    def test_compose_folder_reached_through_a_link_still_gets_its_settings_back(self):
        (self.dir / "pgbackrest.env").write_text("A=1\n")
        b = self.create()
        (self.dir / "pgbackrest.env").write_text("B=2\n")
        link = self.t / "link"
        link.symlink_to(self.dir)
        self.dir = link
        self.run_("restore", b, "--overwrite")
        self.assertEqual((link / "pgbackrest.env").read_text(), "A=1\n")

    def test_an_interrupted_final_start_of_a_restore_is_retried(self):
        b = self.create()
        self.run_("restore", b, "--overwrite", rc=1, STUB_SIGNAL_ON_UP="1")
        self.assertEqual(sorted(self.running()), sorted(SERVICES))

    def test_a_stale_lock_without_a_service_list_prints_no_shell_error(self):
        lock = self.dir / ".backup.lock"
        lock.mkdir()
        (lock / "owner").write_text("999999\nlong ago\n")
        self.assertNotIn("No such file", self.run_("create").stderr)

class DependencyTest(Base):
    """A service that was stopped stays stopped, even when a running one depends on it. One-shots still run."""

    DEPS = ("pipeshub-ai:neo4j:service_healthy pipeshub-ai:neo4j-users:service_completed_successfully "
            "neo4j-users:neo4j:service_healthy pipeshub-ai:mongodb-users:service_completed_successfully "
            "mongodb-users:mongodb:service_healthy")

    def setUp(self):
        super().setUp()
        for name in ("neo4j", "neo4j-users", "mongodb-users"):
            (self.root / "containers" / name).write_text("exited")

    def test_create_does_not_start_a_stopped_dependency(self):
        self.create(STUB_DEPS=self.DEPS)
        self.assertEqual(sorted(self.running()), sorted([*SERVICES, "mongodb-users"]))

    def test_restore_does_not_start_a_stopped_dependency_but_runs_the_one_shots(self):
        b = self.create(STUB_DEPS=self.DEPS)
        (self.root / "running").write_text(" ".join(SERVICES))
        self.run_("restore", b, "--overwrite", STUB_DEPS=self.DEPS)
        self.assertEqual(sorted(self.running()), sorted([*SERVICES, "mongodb-users"]))


class LockTest(Base):
    # `ps` that stops at its first question about pid 999999, so a run can be held just after it has read the owner
    PS = """#!/bin/sh
case "$*" in
  *999999*) if [ -n "$STUB_PAUSE" ]; then
      : >"$STUB_PAUSE.ready"; n=0
      while [ ! -e "$STUB_PAUSE.go" ] && [ "$n" -lt 1200 ]; do sleep 0.1; n=$((n + 1)); done
    fi
    exit 1 ;;
  *etime=*) if [ -n "$STUB_ETIME" ]; then echo "$STUB_ETIME"; exit 0; fi ;;
esac
exec /bin/ps "$@"
"""

    def setUp(self):
        super().setUp()
        (self.t / "bin/ps").write_text(self.PS)
        (self.t / "bin/ps").chmod(0o755)
        self.updater = self.dir / "scripts/pipeshub-updater.sh"
        self.lock = self.dir / ".backup.lock"
        self.upgrade_lock = self.dir / ".pipeshub-upgrade.lock"

    def sleeper(self):
        p = subprocess.Popen(["sleep", "900"])
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        return p.pid

    def dead_owner(self, lock):
        lock.mkdir()
        (lock / "owner").write_text("999999\nlong ago\n")

    def test_only_one_of_two_runs_takes_over_a_dead_lock(self):
        self.dead_owner(self.lock)
        hold = self.t / "hold"
        hold.write_text("x")
        self.addCleanup(hold.unlink, missing_ok=True)
        script = self.dir / "scripts/pipeshub-backup.sh"
        a = self.start(script, "create", STUB_PAUSE=str(self.t / "a"), STUB_HOLD=str(hold))
        b = self.start(script, "create", STUB_PAUSE=str(self.t / "b"))
        self.wait_for(self.t / "a.ready", a)
        self.wait_for(self.t / "b.ready", b)   # both have read the same dead owner
        (self.t / "a.go").write_text("x")
        self.wait_for(f"{hold}.in", a)         # the first holds the lock now
        (self.t / "b.go").write_text("x")
        err = self.finish(b)
        self.assertNotEqual(b.returncode, 0, err)
        self.assertIn("is running", err)
        self.assertTrue((self.lock / "owner").exists(), "the second run removed the lock the first one holds")
        self.assertEqual((self.lock / "owner").read_text().split()[0], str(a.pid))
        hold.unlink()
        err = self.finish(a)
        self.assertEqual(a.returncode, 0, err)
        self.assertFalse(self.lock.exists())

    def test_only_one_of_two_runs_takes_over_a_dead_upgrade_lock(self):
        self.dead_owner(self.upgrade_lock)
        first, second = self.sleeper(), self.sleeper()
        a = self.start(self.updater, "--hold", first, STUB_PAUSE=str(self.t / "a"))
        b = self.start(self.updater, "--hold", second, STUB_PAUSE=str(self.t / "b"))
        self.wait_for(self.t / "a.ready", a)
        self.wait_for(self.t / "b.ready", b)
        (self.t / "a.go").write_text("x")
        self.finish(a)
        (self.t / "b.go").write_text("x")
        self.finish(b)
        self.assertEqual((a.returncode, b.returncode), (0, 1))
        self.assertEqual((self.upgrade_lock / "owner").read_text().split()[0], str(first))
        self.assertEqual(os.listdir(self.upgrade_lock), ["owner"])

    def pausing(self, name, when):
        """A stub for `name` that stops, once, before it makes the lock's owner file."""
        stub = self.t / "bin" / name
        stub.write_text(f"""#!/bin/sh
last=; for a in "$@"; do last="$a"; done
case "$last" in {when}) if [ -n "$STUB_PAUSE_{name}" ]; then
  p="$STUB_PAUSE_{name}"; if [ ! -e "$p.ready" ]; then
  : >"$p.ready"; n=0; while [ ! -e "$p.go" ] && [ "$n" -lt 1200 ]; do sleep 0.1; n=$((n + 1)); done; fi
fi ;; esac
exec /bin/{name} "$@"
""")
        stub.chmod(0o755)

    def check_one_holds(self, lock, command, holder_pid):
        """A makes the lock directory and stops before its owner is there: at proc_start ("ps"), or at the step that
        publishes it ("ln"). B finds no owner and stops before it writes one. Each goes on first once. Never both hold."""
        self.pausing("ln", "*/owner")
        self.pausing("mv", "*/owner")
        (self.t / "bin/ps").write_text("""#!/bin/sh
case "$*" in *lstart=*) if [ -n "$STUB_PAUSE_ps" ] && [ ! -e "$STUB_PAUSE_ps.ready" ]; then
  : >"$STUB_PAUSE_ps.ready"; n=0; while [ ! -e "$STUB_PAUSE_ps.go" ] && [ "$n" -lt 1200 ]; do sleep 0.1; n=$((n + 1)); done; fi ;; esac
exec /bin/ps "$@"
""")
        for at, first in (("ps", "A"), ("ps", "B"), ("ln", "A"), ("ln", "B")):
            case = f"A stalls at {at}, {first} goes on first"
            shutil.rmtree(lock, ignore_errors=True)
            shutil.rmtree(self.upgrade_lock, ignore_errors=True)
            a_at, b_at = self.t / f"a-{at}{first}", self.t / f"b-{at}{first}"
            holds = {"A": self.t / f"ha-{at}{first}", "B": self.t / f"hb-{at}{first}"}
            for hold in holds.values():
                hold.write_text("x")
                self.addCleanup(hold.unlink, missing_ok=True)
            runs = {"A": self.start(*command("A"), **{f"STUB_PAUSE_{at}": str(a_at), "STUB_HOLD": str(holds["A"])})}
            self.wait_for(f"{a_at}.ready", runs["A"])
            runs["B"] = self.start(*command("B"), STUB_PAUSE_ln=str(b_at), STUB_PAUSE_mv=str(b_at),
                                   STUB_HOLD=str(holds["B"]))
            self.wait_for(f"{b_at}.ready", runs["B"])
            codes = {}
            for name in (first, "AB".replace(first, "")):
                Path(f"{a_at if name == 'A' else b_at}.go").write_text("x")
                end = time.time() + LIMIT   # until it has ended, or holds the lock and is inside its run
                while runs[name].poll() is None and not Path(f"{holds[name]}.in").exists():
                    self.assertLess(time.time(), end, case)
                    time.sleep(0.05)
                codes[name] = runs[name].poll()
            holding = [n for n, code in codes.items() if code in (None, 0)]
            self.assertEqual(len(holding), 1, (case, codes))
            self.assertTrue((lock / "owner").exists(), f"{case}: the holder's lock was removed")
            self.assertEqual((lock / "owner").read_text().split()[0], str(holder_pid(holding[0], runs)), case)
            for hold in holds.values():
                hold.unlink()
            for name, p in runs.items():
                err = self.finish(p)
                self.assertEqual(p.returncode == 0, name == holding[0], (case, name, err))

    def test_a_stalled_first_owner_and_a_taker_never_both_hold_the_lock(self):
        script = self.dir / "scripts/pipeshub-backup.sh"
        self.check_one_holds(self.lock, lambda name: (script, "create", "--dir", self.t / f"d{time.time()}{name}"),
                             lambda name, runs: runs[name].pid)

    def test_a_stalled_first_owner_and_a_taker_never_both_hold_the_upgrade_lock(self):
        pids = {"A": self.sleeper(), "B": self.sleeper()}
        self.check_one_holds(self.upgrade_lock, lambda name: (self.updater, "--hold", pids[name]),
                             lambda name, runs: pids[name])

    def test_a_stall_while_reading_the_owners_age_keeps_the_lock(self):
        pid = self.sleeper()
        self.old_helper_lock(pid)
        then = time.time() - 10
        os.utime(self.upgrade_lock / "owner", (then, then))
        (self.t / "bin/ps").write_text("""#!/bin/sh
case "$*" in *etime=*) sleep 4; echo 00:10; exit 0 ;; esac
exec /bin/ps "$@"
""")
        self.assertEqual(self.hold(), 1)

    def ps_without_start_times(self):
        (self.t / "bin/ps").write_text("""#!/bin/sh
case "$*" in *lstart=*) exit 1 ;; esac
exec /bin/ps "$@"
""")

    def test_a_live_owner_without_a_start_time_keeps_the_lock(self):
        pid = self.sleeper()
        for record, blind in ((f"{pid}\n\n", False), (f"{pid}\nsome text\n", True), (f"{pid}\n\n", True)):
            shutil.rmtree(self.upgrade_lock, ignore_errors=True)
            self.upgrade_lock.mkdir()
            (self.upgrade_lock / "owner").write_text(record)
            if blind:
                self.ps_without_start_times()
            self.assertEqual(self.hold(), 1, (record, blind))
            self.assertEqual((self.upgrade_lock / "owner").read_text(), record)

    def test_without_start_times_a_later_process_with_the_pid_is_still_taken_over(self):
        self.ps_without_start_times()
        self.upgrade_lock.mkdir()
        (self.upgrade_lock / "owner").write_text(f"{self.sleeper()}\n\n")
        os.utime(self.upgrade_lock / "owner", (1_700_000_000, 1_700_000_000))
        self.assertEqual(self.hold(), 0)

    def test_an_empty_owner_is_being_written_until_it_is_old(self):
        self.upgrade_lock.mkdir()
        (self.upgrade_lock / "owner").write_text("")
        self.assertEqual(self.hold(), 1)
        self.assertEqual((self.upgrade_lock / "owner").read_text(), "")
        then = time.time() - 300   # a power cut can leave it empty for good
        os.utime(self.upgrade_lock / "owner", (then, then))
        self.assertEqual(self.hold(), 0)

    def test_create_waits_out_an_owner_that_is_still_empty(self):
        self.lock.mkdir()
        (self.lock / "owner").write_text("")
        self.assertIn("another backup or restore is running", self.run_("create", rc=1).stderr)
        then = time.time() - 300
        os.utime(self.lock / "owner", (then, then))
        self.run_("create")

    def test_a_takeover_that_was_cut_short_says_what_to_remove(self):
        self.dead_owner(self.upgrade_lock)
        (self.upgrade_lock / "takeover").mkdir()
        p = subprocess.run(["bash", str(self.updater), "--hold", str(os.getpid())], env=self.env, capture_output=True,
                           text=True, timeout=LIMIT)
        self.assertEqual(p.returncode, 1)
        self.assertIn(f"remove {self.upgrade_lock}", p.stderr)
        shutil.rmtree(self.upgrade_lock)
        self.dead_owner(self.lock)
        (self.lock / "takeover").mkdir()
        self.assertIn(f"remove {self.lock}", self.run_("create", rc=1).stderr)

    def test_a_run_removes_only_its_own_locks(self):
        hold = self.t / "hold"
        hold.write_text("x")
        self.addCleanup(hold.unlink, missing_ok=True)
        a = self.start(self.dir / "scripts/pipeshub-backup.sh", "create", STUB_HOLD=str(hold))
        self.wait_for(f"{hold}.in", a)
        for lock in (self.lock, self.upgrade_lock):
            (lock / "owner").write_text("12345\nsomeone else\n")
        hold.unlink()
        err = self.finish(a)
        self.assertEqual(a.returncode, 0, err)
        for lock in (self.lock, self.upgrade_lock):
            self.assertTrue((lock / "owner").exists(), f"the run removed {lock.name}, which was no longer its own")
            self.assertEqual((lock / "owner").read_text(), "12345\nsomeone else\n")

    def old_helper_lock(self, pid):
        # as the helper wrote it before: the start time in the language and time zone of whoever ran it
        started = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True,
                                 env={"TZ": "Asia/Tokyo", "PATH": "/bin:/usr/bin"}, check=True).stdout
        self.upgrade_lock.mkdir(exist_ok=True)
        (self.upgrade_lock / "owner").write_text(f"{pid}\n{re.sub(' +', ' ', started.strip(chr(10)))}\n")

    def hold(self, **env):
        return subprocess.run(["bash", str(self.updater), "--hold", str(os.getpid())], env={**self.env, **env},
                              capture_output=True, timeout=LIMIT).returncode

    def test_a_live_lock_written_by_the_earlier_helper_is_kept(self):
        self.old_helper_lock(self.sleeper())
        before = (self.upgrade_lock / "owner").read_text()
        p = self.run_("create", rc=1, TZ="Asia/Tokyo")
        self.assertIn("upgrade or install is running", p.stderr)
        self.assertEqual((self.upgrade_lock / "owner").read_text(), before)
        self.assertNotIn(" stop", self.calls())

    def test_a_pid_given_to_a_later_process_is_still_taken_over(self):
        self.old_helper_lock(self.sleeper())
        os.utime(self.upgrade_lock / "owner", (1_700_000_000, 1_700_000_000))   # written long before that process
        self.assertEqual(self.hold(), 0)

    def test_process_age_is_read_in_every_form_ps_prints(self):
        pid = self.sleeper()
        for age, etime, kept in ((200_000, "3-00:00:00", True), (200_000, "2-08:00:00", True),
                                 (200_000, "2-07:00:00", False), (30_000, "08:30:09", True), (30_000, "08:09", False),
                                 (400, "08:09", True), (600, "08:09", False)):
            shutil.rmtree(self.upgrade_lock, ignore_errors=True)
            self.old_helper_lock(pid)
            then = time.time() - age
            os.utime(self.upgrade_lock / "owner", (then, then))
            self.assertEqual(self.hold(STUB_ETIME=etime), 1 if kept else 0, (age, etime))


class PruneLockTest(Base):
    def leftovers(self):
        return sorted(p.name for p in self.t.glob("pipeshub-*"))

    def test_prune_removes_nothing_while_a_restore_runs(self):
        names = self.copies(3)
        hold = self.t / "hold"
        hold.write_text("x")
        self.addCleanup(hold.unlink, missing_ok=True)
        p = self.start(self.dir / "scripts/pipeshub-backup.sh", "restore", self.out / names[0], "--overwrite",
                       STUB_HOLD=str(hold))
        self.wait_for(f"{hold}.in", p)
        err = self.run_("prune", "--keep", "1", rc=1).stderr
        self.assertIn("is running", err)
        self.assertEqual(self.backups(), names)
        hold.unlink()
        err = self.finish(p)
        self.assertEqual(p.returncode, 0, err)

    def test_prune_leaves_no_temporary_files_or_lock(self):
        names = self.copies(3)
        self.run_("prune", "--keep", "1")
        self.assertEqual(self.backups(), names[2:])
        self.assertEqual(self.leftovers(), [])
        self.assertFalse((self.dir / ".backup.lock").exists())

    def test_prune_after_a_killed_run_starts_nothing_and_keeps_its_list(self):
        self.copies(2)
        lock = self.dir / ".backup.lock"
        lock.mkdir()
        (lock / "owner").write_text("999999\nlong ago\n")
        (lock / "running").write_text(" ".join(SERVICES))
        (lock / "project").write_text("ph\n")
        (self.root / "running").write_text("")
        before = len(self.calls())
        self.run_("prune", "--keep", "1")
        self.assertEqual(self.calls()[before:], "")
        self.create()
        self.assert_clean()

    def test_prune_counts_a_host_name_as_text(self):
        names = self.copies(2)
        self.edit_manifest(self.out / names[0], r"^host=.*$", "host=node.example")
        self.edit_manifest(self.out / names[1], r"^host=.*$", "host=node-example")
        self.edit_manifest(self.out / names[0], r"^created=.*$", "created=20000101T000000Z")
        self.edit_manifest(self.out / names[1], r"^created=.*$", "created=20000102T000000Z")
        self.run_("prune", "--keep", "1")
        self.assertEqual(self.backups(), names)

class NewerFormatTest(Base):
    """A later script's backup is good but not readable here: say so, and never treat it as broken."""

    NEWER = "written by a newer pipeshub-backup.sh (format 2): use the script from that release"

    def newer(self, b):
        # what a later format may do: its own manifest lines, and checksums this script cannot read
        m = b / "manifest.txt"
        m.write_text(m.read_text().replace("format=1\n", "format=2\ncompression=zstd\n"))
        (b / "SHA256SUMS").write_text("sha512 of something\n")

    def test_verify_says_the_backup_is_from_a_newer_script(self):
        b = self.create()
        self.newer(b)
        err = self.run_("verify", b, rc=1).stderr
        self.assertIn(self.NEWER, err)
        self.assertNotIn("corrupt", err)

    def test_restore_says_so_before_anything_stops(self):
        b = self.create()
        self.newer(b)
        before = len(self.calls())
        err = self.run_("restore", b, "--overwrite", rc=1).stderr
        self.assertIn(self.NEWER, err)
        self.assertNotIn(" stop", self.calls()[before:])

    def test_list_says_so(self):
        b = self.create()
        self.newer(b)
        out = self.run_("list").stdout
        self.assertIn(self.NEWER, out)
        self.assertNotIn("altered", out)

    def test_prune_neither_counts_nor_removes_it(self):
        names = self.copies(3)
        self.newer(self.out / names[2])
        p = self.run_("prune", "--keep", "1")
        self.assertEqual(self.backups(), names[1:])
        self.assertIn(self.NEWER, p.stderr)
        self.assertNotIn("fails its check", p.stderr)

    def test_a_missing_or_malformed_format_is_corrupt(self):
        b = self.create()
        good = (b / "manifest.txt").read_text()
        for new in ("", "format=two\n", "format=\n", "format=2\nformat=3\n"):
            (b / "manifest.txt").write_text(good.replace("format=1\n", new))
            self.reseal(b)
            self.assertIn("corrupt", self.run_("verify", b, rc=1).stderr, repr(new))

class PostgresRepositoryTest(Base):
    """An older data directory must never start archiving into a repository that holds a newer history."""

    COMPOSE = SMALL + "  pg_backup_repo:\n    driver: local\n"

    def setUp(self):
        super().setUp()
        (self.dir / "docker-compose.yml").write_text(self.COMPOSE)
        self.volume("pg_backup_repo", "history at backup time")
        self.dotenv = self.dir / ".env"
        self.dotenv.write_text(self.dotenv.read_text() + "PG_OVERLAY=1\n")
        self.settings = self.dir / "pgbackrest.env"
        self.settings.write_text("PGBACKREST_REPO1_TYPE=s3\nPGBACKREST_REPO1_PATH=/old\n")

    NEW = "PGBACKREST_REPO1_TYPE=s3\nPGBACKREST_REPO1_PATH=/new-and-empty\n"

    def test_an_external_repository_is_seen_however_its_type_is_spelled(self):
        for line in ("PGBACKREST_REPO1_TYPE = s3", "export PGBACKREST_REPO1_TYPE=azure",
                     "PGBACKREST_REPO2_HOST=backup.internal"):
            self.settings.write_text(line + "\n")
            b = self.create("--dir", self.t / hashlib.sha256(line.encode()).hexdigest()[:8])
            self.assertIn("pg_repo=external", (b / "manifest.txt").read_text(), line)
            err = self.run_("restore", b, "--overwrite", rc=1).stderr
            self.assertIn("--force-pg-archive", err, line)

    def test_a_repository_in_the_project_is_not_external(self):
        self.settings.write_text("PGBACKREST_REPO1_TYPE=posix\n")
        b = self.create()
        self.assertNotIn("pg_repo=external", (b / "manifest.txt").read_text())
        self.run_("restore", b, "--overwrite")
        self.assertEqual(self.read("pg_backup_repo"), "history at backup time")

    def test_a_forced_restore_keeps_the_settings_file_the_operator_chose(self):
        b = self.create()
        self.settings.write_text(self.NEW)
        err = self.run_("restore", b, "--overwrite", "--force-pg-archive").stderr
        self.assertEqual(self.settings.read_text(), self.NEW)
        self.assertIn("kept", err)

    def test_a_forced_restore_keeps_the_repository_named_in_env(self):
        b = self.create()
        (self.dir / "new.env").write_text(self.NEW)
        for chosen in ("PGBACKREST_ENV_FILE=new.env", "PGBACKREST_ENV_FILE = new.env", "PG_BACKUP_REPO=/srv/empty"):
            saved = self.dotenv.read_text()
            self.dotenv.write_text(saved + chosen + "\n")
            self.run_("restore", b, "--overwrite", "--force-pg-archive")
            self.assertIn(chosen, self.dotenv.read_text())
            self.assertIn("SECRET_KEY=topsecret", self.dotenv.read_text())
            self.assertIn("/old", self.settings.read_text())
            self.dotenv.write_text(saved)

    def test_a_forced_restore_does_not_write_into_the_repository(self):
        b = self.create()
        self.volume("pg_backup_repo", "the repository chosen now")
        self.run_("restore", b, "--overwrite", "--force-pg-archive")
        self.assertEqual(self.read("pg_backup_repo"), "the repository chosen now")
        self.assertEqual(self.read("postgres_data"), "data of postgres_data")

    def test_keeping_the_database_keeps_its_repository(self):
        b = self.create()
        self.settings.write_text(self.NEW)
        self.volume("postgres_data", "newer")
        self.run_("restore", b, "--overwrite", "--skip-volume", "postgres_data")
        self.assertEqual(self.settings.read_text(), self.NEW)
        self.assertEqual(self.read("postgres_data"), "newer")

    def test_older_data_under_a_newer_archive_is_refused(self):
        self.settings.write_text("")
        b = self.create()
        self.volume("pg_backup_repo", "newer history")
        err = self.run_("restore", b, "--overwrite", "--skip-volume", "pg_backup_repo", rc=1).stderr
        self.assertIn("pg_backup_repo", err)
        self.assertEqual(self.read("postgres_data"), "data of postgres_data")
        self.assertNotIn(" stop", self.calls().split("volume ls")[-1])

    def test_a_forced_restore_needs_the_choice_to_be_there(self):
        b = self.create()
        for missing in (self.dotenv, self.settings):
            saved = missing.read_text()
            missing.unlink()
            before = len(self.calls())
            err = self.run_("restore", b, "--overwrite", "--force-pg-archive", rc=1).stderr
            self.assertIn("--force-pg-archive", err)
            self.assertFalse(missing.exists(), missing.name)
            self.assertNotIn(" stop", self.calls()[before:])
            missing.write_text(saved)

    def test_a_forced_restore_is_refused_when_the_restored_env_would_change_the_repository(self):
        b = self.create()
        # archiving turned off since the backup: its .env would turn it on again
        self.dotenv.write_text(self.dotenv.read_text().replace("PG_OVERLAY=1\n", ""))
        before = len(self.calls())
        err = self.run_("restore", b, "--overwrite", "--force-pg-archive", rc=1).stderr
        self.assertIn("another PostgreSQL repository", err)
        self.assertNotIn(" stop", self.calls()[before:])
        self.assertNotIn("PG_OVERLAY", self.dotenv.read_text())

    def external_after_the_restore(self, directory):
        """The backup's .env names a settings file that was in the project then and points outside it now."""
        (self.dir / directory).mkdir(exist_ok=True)
        other = self.dir / directory / "other.env"
        other.write_text("PGBACKREST_REPO1_TYPE=posix\n")
        self.settings.write_text("PGBACKREST_REPO1_TYPE=posix\n")
        saved = self.dotenv.read_text()
        self.dotenv.write_text(saved + f"PGBACKREST_ENV_FILE={os.path.normpath(directory + '/other.env')}\n")
        b = self.create()
        self.dotenv.write_text(saved)
        other.write_text("PGBACKREST_REPO1_TYPE=s3\n")
        return b, saved

    def test_a_repository_that_the_restored_config_would_use_is_checked(self):
        b, saved = self.external_after_the_restore("conf")   # restore does not write this file
        before = len(self.calls())
        err = self.run_("restore", b, "--overwrite", rc=1).stderr
        self.assertIn("--force-pg-archive", err)
        self.assertNotIn(" stop", self.calls()[before:])
        self.assertEqual(self.dotenv.read_text(), saved)

    def test_a_settings_file_that_restore_replaces_is_judged_by_what_it_will_hold(self):
        b, _ = self.external_after_the_restore(".")   # restore puts the backup's copy back here
        self.run_("restore", b, "--overwrite")
        self.assertIn("posix", (self.dir / "other.env").read_text())


class HelperImageTest(Base):
    def test_the_helper_image_is_not_the_apps_identity(self):
        b = self.create(PIPESHUB_BACKUP_IMAGE="tools/helper:1")
        self.assertIn("app_image=stub/app:1.0\n", (b / "manifest.txt").read_text())
        self.run_("restore", b, "--overwrite")   # made with the override, restored without it
        self.assertIn("image inspect", self.calls())
        self.assertNotIn("tools/helper:1", "".join(x for x in self.calls().splitlines(True) if x.startswith("image ")))


class ConcurrentWriterTest(Base):
    def test_a_writer_on_a_volume_the_restore_creates_fails_it(self):
        b = self.create()
        shutil.rmtree(self.root / "volumes")
        (self.root / "volumes").mkdir()
        err = self.run_("restore", b, "--overwrite", rc=1, STUB_WRITER="ph_redis_data").stderr
        self.assertIn("container", err)


class RestoredConfigTest(Base):
    def test_a_volume_with_its_own_name_is_covered_by_its_backup(self):
        names = {"STUB_VOLUME_NAMES": "redis_data=shared-redis"}
        (self.root / "volumes" / "ph_redis_data").rename(self.root / "volumes" / "shared-redis")
        (self.root / "labels" / "shared-redis").write_text("ph")
        b = self.create(**names)
        (self.root / "volumes" / "shared-redis" / "file").write_text("live")
        self.run_("restore", b, "--overwrite", **names)
        self.assertEqual((self.root / "volumes" / "shared-redis" / "file").read_text(), "data of redis_data")

    def test_the_key_goes_where_the_restored_env_puts_it(self):
        env = self.dir / ".env"
        saved = env.read_text() + "LOCAL_LLM_API_KEY_FILE=./local-ai/api-key\n"
        env.write_text(saved)
        (self.dir / "local-ai").mkdir()
        (self.dir / "local-ai/api-key").write_text("sk-1\n")
        b = self.create()
        (self.dir / "moved").mkdir()
        (self.dir / "local-ai/api-key").rename(self.dir / "moved/api-key")
        env.write_text(saved.replace("./local-ai/api-key", "./moved/api-key"))
        self.run_("restore", b, "--overwrite")
        self.assertEqual((self.dir / "local-ai/api-key").read_text(), "sk-1\n")


if __name__ == "__main__":
    unittest.main()
