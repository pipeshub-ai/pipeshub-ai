"""Run: python3 -m unittest discover -s deployment/helm/tests -p test_eks_deploy_safety.py

deploy.sh must not lose the saved secret-key, take over a DNS record, or rewrite a bucket it was handed. Each case
runs the real deploy.sh and install.sh against stub aws, kubectl, helm, eksctl and curl. PATH holds only the stubs and
links to the few system tools the scripts use, so no real cloud or cluster tool can be reached.

EKS_SCRIPTS_ROOT runs the same cases against another checkout.
"""

import base64
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(os.environ.get("EKS_SCRIPTS_ROOT") or Path(__file__).resolve().parents[3])
DEPLOY = ROOT / "deployment/helm/aws/deploy.sh"

SYSTEM_TOOLS = (
    "awk base64 bash cat chmod cp cut date dirname env grep head mkdir mktemp mv paste rm sed seq sort tail tar touch tr "
    "uname wc"
).split()

DOMAIN = "pipeshub.example.com"
ALB = "k8s-ours-123.us-east-1.elb.amazonaws.com"
OTHER = "somebody-else-9.us-east-1.elb.amazonaws.com"
SAVED = "pipeshub/secret-key"
DEFAULT_BUCKET = "pipeshub-pipeshub-111111111111-us-east-1"
KEY_A = "a" * 64
KEY_B = "b" * 64

STUB = r'''
import base64, json, os, re, signal, sys, time

STATE = os.environ["STUB_STATE"]
tool, args = os.path.basename(sys.argv[0]), sys.argv[1:]
with open(STATE) as handle:
    state = json.load(handle)
loaded = json.dumps(state)


def opt(name, default=""):
    return args[args.index(name) + 1] if name in args else default


def finish(out="", code=0, err=""):
    # install.sh's progress loop runs kubectl beside helm: a call that changed nothing must not write its old copy back.
    if json.dumps(state) != loaded:
        with open(STATE + ".%d" % os.getpid(), "w") as handle:
            json.dump(state, handle)
        os.replace(handle.name, STATE)
    if out:
        print(out)
    if err:
        print(err, file=sys.stderr)
    sys.exit(code)


def api_error(code, operation, message):
    finish(code=254, err="An error occurred (%s) when calling the %s operation: %s" % (code, operation, message))


with open(os.environ["STUB_LOG"], "a") as handle:
    handle.write(json.dumps([tool] + args) + "\n")


def note_unpinned():
    # A kubeconfig that only deploy.sh writes holds the word the update-kubeconfig stub puts there. Any other one is
    # the caller's, whose current context another session can switch at any moment.
    if args[:1] in (["version"], ["repo"], ["show"], ["dependency"], ["config"], ["template"]):
        return
    path = os.environ.get("KUBECONFIG", "")
    if os.path.isfile(path):
        with open(path) as handle:
            if handle.read() == "private":
                return
    with open(os.environ["STUB_LOG"] + ".unpinned", "a") as handle:
        handle.write(" ".join([tool] + args[:3]) + "\n")


def aws():
    service, op = args[0], args[1] if len(args) > 1 else ""
    query = opt("--query")
    if service == "--version":
        finish("aws-cli/2.40.3 Python/3.13")
    if service == "sts":
        finish("111111111111")
    if service == "secretsmanager":
        name = opt("--secret-id") or opt("--name")
        secrets = state["secrets"]
        if state.get("secrets_error"):
            api_error("AccessDeniedException", op, "not authorized")
        if op == "get-secret-value" and state.get("get_secret_error"):
            api_error("AccessDeniedException", "GetSecretValue", "not authorized")
        if op == "get-secret-value" and name in state.get("scheduled", []):
            api_error("InvalidRequestException", "GetSecretValue", "it was marked for deletion.")
        if op in ("describe-secret", "get-secret-value", "delete-secret", "put-secret-value"):
            if name not in secrets:
                api_error("ResourceNotFoundException", op, "Secrets Manager can't find the specified secret.")
        if op == "get-secret-value":
            finish(secrets[name])
        if op == "describe-secret":
            finish("2027-01-23T10:00:00+00:00" if name in state.get("scheduled", []) else "None")
        if op == "create-secret":
            if name in secrets:
                api_error("ResourceExistsException", "CreateSecret", "already exists")
        if op == "list-secrets":
            prefix = opt("--filters").split("Values=", 1)[1]
            finish("\t".join(n for n in sorted(secrets) if n.startswith(prefix)))
        if op in ("create-secret", "put-secret-value"):
            value = open(opt("--secret-string")[len("file://"):]).read()
            if not value:
                api_error("ParamValidation", op, "valid min length: 1")
            secrets[name] = value
        if op == "delete-secret":
            if "--force-delete-without-recovery" in args:
                del secrets[name]
            elif name in state.get("scheduled", []):
                api_error("InvalidRequestException", "DeleteSecret", "the secret is scheduled for deletion.")
            else:
                state.setdefault("scheduled", []).append(name)
        finish()
    if service == "route53":
        if op == "list-hosted-zones-by-name":
            finish("/hostedzone/Z1" if opt("--dns-name") == "example.com." else "None")
        if op == "list-resource-record-sets":
            name = re.search(r"Name=='([^']+)'", query).group(1)
            types = re.findall(r"Type=='([^']+)'", query)
            found = [r for r in state["records"] if r["Name"] == name and r["Type"] in types]
            if opt("--output") == "json":
                finish(json.dumps(found[0] if found else None))
            finish("\n".join("\t".join([
                r["Type"], r.get("SetIdentifier", "None"),
                r.get("AliasTarget", {}).get("DNSName", "None"),
                r.get("ResourceRecords", [{"Value": "None"}])[0]["Value"]]) for r in found))
        if op == "change-resource-record-sets":
            for change in json.loads(opt("--change-batch"))["Changes"]:
                record = dict(change["ResourceRecordSet"])
                record["Name"] = record["Name"].rstrip(".") + "."
                same = [r for r in state["records"] if (r["Name"], r["Type"]) == (record["Name"], record["Type"])]
                if change["Action"] == "CREATE" and same:
                    api_error("InvalidChangeBatch", op, "the record already exists")
                for r in same:
                    state["records"].remove(r)
                if change["Action"] != "DELETE":
                    state["records"].append(record)
                state["dns_changes"].append([change["Action"], record["Name"], record["Type"]])
            finish("/change/C1")
        finish()
    if service == "s3api":
        name = opt("--bucket")
        bucket = state["buckets"].get(name)
        if op == "head-bucket":
            if state.get("head_error"):
                api_error("403", "HeadBucket", "Forbidden")
            if bucket is None:
                api_error("404", "HeadBucket", "Not Found")
            finish()
        if op == "create-bucket":
            state["buckets"].setdefault(name, {})
            state["bucket_writes"].append(op)
            finish()
        if op == "get-public-access-block":
            if "public" not in bucket:
                api_error("NoSuchPublicAccessBlockConfiguration", op, "none")
            finish("\t".join(["True"] * 4) if bucket["public"] else "\t".join(["False"] * 4))
        if op == "get-bucket-encryption":
            if "sse" not in bucket:
                api_error("ServerSideEncryptionConfigurationNotFoundError", op, "none")
            finish(bucket["sse"])
        if op == "get-bucket-versioning":
            finish(bucket.get("versioning", "None"))
        if op.startswith("put-"):
            state["bucket_writes"].append(op)
            if op == "put-public-access-block":
                bucket["public"] = True
            if op == "put-bucket-encryption":
                bucket["sse"] = "aws:kms"
            if op == "put-bucket-versioning":
                bucket["versioning"] = "Enabled"
        finish()
    if service == "eks":
        if op == "describe-cluster" and state.get("cluster_error"):
            api_error("ThrottlingException", "DescribeCluster", "Rate exceeded")
        if op == "list-nodegroups":
            finish("system\tdata\tapp")
        if op == "describe-cluster":
            finish("ACTIVE") if state["cluster"] else api_error("ResourceNotFoundException", op, "no cluster")
        if op == "update-kubeconfig":
            path = opt("--kubeconfig")
            if path:
                with open(path, "w") as handle:
                    handle.write("private")
                state["private_kubeconfig"] = [path, oct(os.stat(path).st_mode & 0o777)]
            else:
                state["user_context_changed"] = True
        if op == "describe-addon":
            finish("ACTIVE")
        if op == "list-pod-identity-associations":
            finish("a-1")
        finish()
    if service == "acm":
        # Someone else changes the bucket while the deploy is between its plan and its S3 step.
        state["buckets"].update(state.pop("buckets_later", {}))
        finish("ISSUED")
    if service == "elbv2":
        finish("ZALB")
    if service == "iam":
        if op == "get-policy":
            api_error("NoSuchEntity", op, "none")
        if op == "create-policy":
            state["policies"][opt("--policy-name")] = open(opt("--policy-document")[len("file://"):]).read()
        finish()
    if service == "ec2":
        finish()
    finish(code=2, err="stub aws: unexpected " + " ".join(args))


def kubectl():
    global args
    note_unpinned()
    if args[:1] == ["--context"]:
        args = args[2:]
    if args[:2] == ["config", "current-context"]:
        finish("stub")
    if args[0] == "patch":
        data = json.loads(open(opt("--patch-file")).read())["data"]
        state["k8s"].update({k: base64.b64decode(v).decode() for k, v in data.items()})
        finish("secret patched")
    if args[0] == "create" and "-f" in args:
        manifest = sys.stdin.read()
        data = dict(re.findall(r"^  ([a-z0-9-]+): (\S+)$", manifest.split("\ndata:\n", 1)[1], re.M))
        state["k8s"] = {k: base64.b64decode(v).decode() for k, v in data.items()}
        finish("secret created")
    if args[0] == "create" and "secret" in args:
        state["k8s"] = dict(a[len("--from-literal="):].split("=", 1) for a in args if a.startswith("--from-literal="))
        finish("secret created")
    if args[0] == "get" and "secret" in args:
        held = list(state.get("k8s_more", []))
        if state["k8s"] is not None:
            owner = state.get("k8s_annotations", {}).get("meta.helm.sh/release-name", "-")
            held.insert(0, dict(ns="pipeshub", name="pipeshub-ai-secrets", key=state["k8s"]["secret-key"], owner=owner))
        namespace = opt("-n")
        template = next((a for a in args if a.startswith("go-template=")), "")
        notes = state.get("k8s_annotations", {})
        if template and "range .items" not in template:
            finish("%s %s" % (notes.get("meta.helm.sh/release-name", "-"), notes.get("helm.sh/resource-policy", "-"))
                   if notes else "")
        if template:
            if state.get("list_error"):
                finish(code=1, err="Error from server (Forbidden): secrets is forbidden")
            if state.get("hang"):
                open(STATE + ".hanging", "w").close()
                signal.signal(signal.SIGINT, signal.SIG_DFL)
                time.sleep(300)
            finish("\n".join("%s %s %s %s" % (x["ns"], x["name"], x.get("rotating") or "-", x.get("owner", "-"))
                             for x in held if "--all-namespaces" in args or x["ns"] == namespace))
        rest = args[args.index("secret") + 1:]
        name = rest[2] if rest[0] == "-n" else rest[0]
        match = [x for x in held if (x["ns"], x["name"]) == (namespace, name)]
        if not match:
            if "--ignore-not-found" in args:
                finish()
            finish(code=1, err='Error from server (NotFound): secrets "%s" not found' % name)
        if "name" in args:
            finish("secret/" + name)
        sys.stdout.write(base64.b64encode(match[0]["key"].encode()).decode())
        finish()
    if args[0] == "annotate":
        key, value = args[-1].split("=", 1)
        state.setdefault("k8s_annotations", {})[key] = value
        finish("secret annotated")
    if args[:2] == ["get", "ingress"] and any("inbound-cidrs" in a for a in args):
        if state.get("access_changes_later") and any(c[:2] == ["helm", "dependency"] for c in map(
                json.loads, open(os.environ["STUB_LOG"]))):
            state["inbound_cidrs"] = state["access_changes_later"]
        finish("|".join(["pipeshub-ai", state.get("live_scheme", "internet-facing"), state.get("inbound_cidrs", ""),
                         state.get("live_groups", "")]) if state["release"] and state["alb"] else "")
    if args[:2] == ["get", "ingress"]:
        finish(state["alb"] if state["release"] and "-o" in args else "")
    if args[:2] == ["get", "deployment"] and args[2] == "pipeshub-ai":
        finish(state.get("app_image", ""))
    if args[:2] == ["get", "storageclass"]:
        finish("WaitForFirstConsumer" if any("volumeBindingMode" in a for a in args) else "gp3")
    if args[:2] == ["get", "nodes"]:
        if opt("-l").startswith("pipeshub/role="):
            finish("\n".join("node%d Ready <none> 1d v1.34" % n for n in range(4)))
        finish("\n".join("node%d Ready <none> 1d v1.34" % n for n in range(1, state.get("nodes", 1) + 1)))
    if args[:2] == ["get", "pods"]:
        finish("pod/app-0" if "-o" in args and "name" in args else "")
    if args[0] == "exec":
        sys.stdin.read()
    finish()


def ingress_annotations(path):
    """The load balancer annotations of a JSON or a plainly indented values file. ValuesFiles runs the real Helm."""
    text = open(path).read()
    if text.startswith("{"):
        return json.loads(text)["ingress"]["annotations"]
    block = re.search(r"^ingress:\n  annotations:\n((?:    .*\n)*)", text, re.M)
    pairs = re.findall(r'^    ([a-z./-]+): *"?([^"#\n]*?)"?(?: +#.*)?$', block.group(1) if block else "", re.M)
    return dict(pairs)


def extra_values():
    return [args[n + 1] for n, a in enumerate(args) if a == "-f" and "/values-eks" not in args[n + 1]]


def helm():
    note_unpinned()
    if args[0] == "template":
        found = {}
        for path in extra_values():
            found.update(ingress_annotations(path))
        finish("\n".join('  %s: "%s"' % (key, found.get("alb.ingress.kubernetes.io/" + key, ""))
                         for key in ("scheme", "inbound-cidrs", "security-groups")))
    if args[0] == "version":
        finish("v4.3.2")
    if args[0] == "list":
        if state.get("bad_release_table"):
            finish("WARNING: something else")
        releases = state.get("releases", [["pipeshub-ai", "pipeshub"]] if state["release"] else [])
        finish("\n".join(["NAME\tNAMESPACE\tREVISION\tUPDATED\tSTATUS\tCHART\tAPP VERSION"] + [
            "%s\t%s\t1\t2026-01-01 00:00:00 +0000 UTC\tdeployed\tpipeshub-ai-0.2.1\t1.0.0" % (n, ns)
            for n, ns in releases]))
    if args[0] == "status" and state.get("status_error"):
        finish(code=1, err="Error: Kubernetes cluster unreachable: connection refused")
    if args[0] == "status":
        finish() if state["release"] else finish(code=1, err="Error: release: not found")
    if args[:2] == ["show", "chart"]:
        # As eks-charts: with no --version it is the newest release, and the 1.x charts carry a v2 controller.
        version = opt("--version") or "9.9.9"
        finish("appVersion: " + state.get("lbc_app_version", "v2" + version[1:] if version[0] == "1" else "v" + version))
    if args[0] == "upgrade" and "aws-load-balancer-controller" in args:
        finish()
    if args[0] == "upgrade":
        # A Secret the release made and the new render leaves out is deleted, unless it is annotated keep.
        notes = state.get("k8s_annotations", {})
        if state["release"] and notes.get("meta.helm.sh/release-name") == "pipeshub-ai" \
                and notes.get("helm.sh/resource-policy") != "keep":
            state["k8s"] = None
        state["release"] = True
        state["applied"] = [ingress_annotations(path) for path in extra_values()]
        state["alb"] = state.get("alb_after_upgrade", state["alb"])
    if args[0] == "uninstall":
        state["release"] = False
    finish()


edit = state.get("edit_values")
if edit and [tool] + args[:len(edit["on"]) - 1] == edit["on"]:
    del state["edit_values"]
    with open(edit["path"], "a") as handle:
        handle.write(edit["text"])

if tool == "aws":
    aws()
elif tool == "kubectl":
    kubectl()
elif tool == "helm":
    helm()
elif tool == "eksctl":
    if args[:2] == ["delete", "cluster"]:
        state["cluster"] = False
    finish("0.231.0" if args[:1] == ["version"] else "")
elif tool == "curl":
    if args[-1].endswith("/iam_policy.json"):
        with open(opt("-o"), "w") as handle:
            handle.write(state["lbc_policy"])
        finish()
    finish("200")
'''


def alias(target, record_type="A"):
    return {"Name": DOMAIN + ".", "Type": record_type,
            "AliasTarget": {"HostedZoneId": "ZALB", "DNSName": target, "EvaluateTargetHealth": False}}


class EksCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        for tool in SYSTEM_TOOLS:
            found = shutil.which(tool, path="/usr/bin:/bin")
            self.assertIsNotNone(found, tool)
            (self.bin / tool).symlink_to(found)
        for tool in ("sha256sum", "shasum"):  # Linux has the first, macOS the second
            found = shutil.which(tool, path="/usr/bin:/bin")
            if found:
                (self.bin / tool).symlink_to(found)
        (self.bin / "python3").symlink_to(sys.executable)
        stub = self.tmp / "stub.py"
        stub.write_text(STUB)
        for tool in ("aws", "kubectl", "helm", "eksctl", "curl"):
            self._script(tool, f'exec "{sys.executable}" -S -c \'import sys; sys.argv = sys.argv[1:]; '
                               f'exec(open("{stub}").read())\' "$0" "$@"')
        self._script("sleep", "exec /bin/sleep 0.05")
        self._script("openssl", 'n="$(cat "$STUB_STATE.rand" 2>/dev/null || echo 0)"; echo $((n+1)) >"$STUB_STATE.rand"\n'
                                'printf "generated%0*d\\n" $(( $3 * 2 - 9 )) "$n"')
        self.state_file = self.tmp / "state.json"
        self.log_file = self.tmp / "argv.log"
        self.state = {"cluster": True, "release": False, "k8s": None, "secrets": {}, "records": [],
                      "dns_changes": [], "buckets": {}, "bucket_writes": [], "policies": {}, "alb": ALB}

    def _script(self, name, body):
        path = self.bin / name
        path.write_text(f"#!/bin/bash\n{body}\n")
        path.chmod(0o755)

    def env(self):
        return {
            "PATH": str(self.bin), "HOME": str(self.tmp), "TMPDIR": str(self.tmp),
            "PIPESHUB_BIN_DIR": str(self.bin), "PIPESHUB_STATE_DIR": str(self.tmp / "state-dir"),
            "STUB_STATE": str(self.state_file), "STUB_LOG": str(self.log_file),
            "KUBECONFIG": "/dev/null", "AWS_CONFIG_FILE": "/dev/null", "AWS_SHARED_CREDENTIALS_FILE": "/dev/null",
        }

    def run_deploy(self, *args, stdin="", yes=True, existing=True):
        self.state_file.write_text(json.dumps(self.state))
        self.log_file.write_text("")
        env = self.env()
        topology = ["--existing-cluster", "--zone", "us-east-1a"] if existing else []
        command = ["/bin/bash", str(DEPLOY), "--region", "us-east-1", *topology,
                   "--cluster", "pipeshub", "--cert-arn", "arn:aws:acm:us-east-1:111111111111:certificate/c",
                   "--no-backups", *(["--yes"] if yes else []), *args]
        # Its own process group: a hung run must not leave install.sh's progress loop behind.
        process = subprocess.Popen(command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True, start_new_session=True)
        try:
            out, err = process.communicate(stdin, timeout=600)
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.communicate()
        result = subprocess.CompletedProcess(command, process.returncode, out, err)
        self.state = json.loads(self.state_file.read_text())
        self.calls = [json.loads(line) for line in self.log_file.read_text().splitlines()]
        self.output = result.stdout + result.stderr
        self.assert_no_secret_leaked()
        return result

    def deploy(self, *args, **kwargs):
        return self.run_deploy("--domain", DOMAIN, *args, **kwargs)

    def assert_ok(self, result):
        self.assertEqual(result.returncode, 0, self.output)

    def assert_no_secret_leaked(self):
        if os.environ.get("EKS_SKIP_LEAK_CHECK"):  # to see why a case fails on a checkout that does leak
            return
        values = set(self.state["secrets"].values()) | {KEY_A, KEY_B}
        values |= {v for k, v in (self.state["k8s"] or {}).items() if k != "mongodb-username"}
        values |= {x["key"] for x in self.state.get("k8s_more", [])}
        argv = self.log_file.read_text()
        for value in values:
            for text, where in ((self.output, "output"), (argv, "a command line")):
                self.assertNotIn(value, text, f"a secret reached {where}")
                self.assertNotIn(base64.b64encode(value.encode()).decode(), text, f"a secret reached {where}")

    def installed(self, key):
        self.state["release"] = True
        self.state["k8s"] = {"secret-key": key}

    def unpinned_calls(self):
        log = Path(str(self.log_file) + ".unpinned")
        return log.read_text().splitlines() if log.exists() else []

    def upgraded(self):
        return any(c[:2] == ["helm", "upgrade"] for c in self.calls)


class ToolIsolation(EksCase):
    def test_only_stubs_are_reachable(self):
        for tool in ("aws", "kubectl", "helm", "eksctl", "curl"):
            self.assertEqual(shutil.which(tool, path=str(self.bin)), str(self.bin / tool))


class SavedKey(EksCase):
    def test_new_install_saves_the_key_it_generated(self):
        self.assert_ok(self.deploy())
        self.assertEqual(self.state["secrets"][SAVED], self.state["k8s"]["secret-key"])
        self.assertEqual(len(self.state["k8s"]), 6)
        self.assertEqual(self.state["k8s"]["mongodb-username"], "root")

    def test_the_image_it_reports_is_the_one_the_cluster_runs(self):
        self.state["app_image"] = "pipeshubai/pipeshub-ai:9.9.9"
        self.assert_ok(self.deploy())
        self.assertRegex(self.output, r"Image +pipeshubai/pipeshub-ai:9\.9\.9\n")

    def test_same_key_is_reported_and_left_alone(self):
        self.installed(KEY_A)
        self.state["secrets"][SAVED] = KEY_A
        self.assert_ok(self.deploy())
        self.assertIn("matches the running secret-key", self.output)
        self.assertEqual(self.state["secrets"][SAVED], KEY_A)

    def test_different_key_stops_before_the_upgrade(self):
        self.installed(KEY_B)
        self.state["secrets"][SAVED] = KEY_A
        result = self.deploy()
        self.assertNotEqual(result.returncode, 0, self.output)
        self.assertIn("differs from the copy saved", self.output)
        self.assertIn("put-secret-value", self.output)
        self.assertFalse(self.upgraded())
        self.assertEqual(self.state["secrets"][SAVED], KEY_A)
        self.assertEqual(self.state["k8s"]["secret-key"], KEY_B)

    def test_no_saved_copy_saves_the_running_key(self):
        self.installed(KEY_B)
        self.assert_ok(self.deploy())
        self.assertEqual(self.state["secrets"][SAVED], KEY_B)

    def test_no_release_reuses_the_saved_key(self):
        self.state["secrets"][SAVED] = KEY_A
        self.assert_ok(self.deploy())
        self.assertEqual(self.state["k8s"]["secret-key"], KEY_A)
        self.assertEqual(self.state["secrets"][SAVED], KEY_A)

    def test_declining_the_reuse_stops_without_installing(self):
        self.state["secrets"][SAVED] = KEY_A
        result = self.deploy(yes=False, stdin="n\n")
        self.assertNotEqual(result.returncode, 0, self.output)
        self.assertFalse(self.upgraded())
        self.assertIsNone(self.state["k8s"])
        self.assertEqual(self.state["secrets"][SAVED], KEY_A)

    def test_release_without_secret_or_saved_copy_stops(self):
        self.state["release"] = True
        result = self.deploy()
        self.assertNotEqual(result.returncode, 0, self.output)
        self.assertFalse(self.upgraded())
        self.assertIsNone(self.state["k8s"])

    def test_unreadable_secrets_manager_stops(self):
        self.state["secrets_error"] = True
        result = self.deploy()
        self.assertNotEqual(result.returncode, 0, self.output)
        self.assertFalse(self.upgraded())


class DnsDeploy(EksCase):
    def test_absent_record_is_created(self):
        self.assert_ok(self.deploy())
        self.assertEqual(self.state["dns_changes"], [["CREATE", DOMAIN + ".", "A"]])

    def test_record_at_our_load_balancer_is_ours(self):
        self.installed(KEY_A)
        self.state["records"] = [alias(f"dualstack.{ALB.upper()}.")]
        self.assert_ok(self.deploy())
        self.assertEqual(self.state["dns_changes"], [["UPSERT", DOMAIN + ".", "A"]])

    def test_record_at_a_replaced_load_balancer_of_ours_is_updated(self):
        self.assert_ok(self.deploy())
        self.state["alb"] = "k8s-ours-456.us-east-1.elb.amazonaws.com"
        self.assert_ok(self.deploy())
        self.assertEqual(self.state["records"][0]["AliasTarget"]["DNSName"], self.state["alb"])

    def assert_record_kept(self, record):
        self.state["records"] = [record]
        result = self.deploy()
        self.assertEqual(result.returncode, 3, self.output)
        self.assertIn("WARNING", self.output)
        self.assertIn("then re-run", self.output)
        self.assertEqual(self.state["secrets"][SAVED], self.state["k8s"]["secret-key"])
        self.assertEqual(self.state["records"], [record])
        self.assertEqual(self.state["dns_changes"], [])
        self.assertIn("already points somewhere else", self.output)
        self.assertFalse(any(c[0] == "curl" for c in self.calls), "the health check would ask the other host")

    def test_someone_elses_alias_is_kept(self):
        self.assert_record_kept(alias(OTHER))

    def test_someone_elses_address_is_kept(self):
        self.assert_record_kept({"Name": DOMAIN + ".", "Type": "A", "ResourceRecords": [{"Value": "203.0.113.7"}]})

    def test_someone_elses_cname_is_kept(self):
        self.assert_record_kept({"Name": DOMAIN + ".", "Type": "CNAME", "ResourceRecords": [{"Value": OTHER}]})

    def test_printed_fix_points_the_record_here(self):
        self.state["records"] = [alias(OTHER)]
        self.assertEqual(self.deploy().returncode, 3, self.output)
        command = next(line for line in self.output.splitlines() if "change-resource-record-sets" in line)
        self.state_file.write_text(json.dumps(self.state))
        env = {"PATH": str(self.bin), "STUB_STATE": str(self.state_file), "STUB_LOG": str(self.log_file)}
        subprocess.run(["/bin/bash", "-c", command], env=env, check=True, capture_output=True, timeout=300)
        records = json.loads(self.state_file.read_text())["records"]
        self.assertEqual([r["AliasTarget"]["DNSName"] for r in records], [ALB])

    def test_weighted_record_is_kept(self):
        self.assert_record_kept(dict(alias(ALB), SetIdentifier="blue"))


    def test_first_upgrade_that_replaces_the_load_balancer_moves_the_record(self):
        # An install made before this script kept a note of its load balancer.
        self.installed(KEY_A)
        self.state["records"] = [alias(ALB)]
        self.state["alb_after_upgrade"] = "k8s-ours-456.us-east-1.elb.amazonaws.com"
        self.assert_ok(self.deploy())
        self.assertEqual(self.state["records"][0]["AliasTarget"]["DNSName"], self.state["alb_after_upgrade"])


class DnsDestroy(EksCase):
    def destroy(self):
        result = self.deploy("--destroy")
        self.assert_ok(result)

    def test_absent_record(self):
        self.installed(KEY_A)
        self.destroy()
        self.assertEqual(self.state["dns_changes"], [])

    def test_our_record_is_deleted(self):
        self.installed(KEY_A)
        self.state["records"] = [alias(ALB)]
        self.destroy()
        self.assertEqual(self.state["records"], [])

    def test_our_record_is_deleted_on_a_rerun_after_the_load_balancer_is_gone(self):
        self.assert_ok(self.deploy())
        self.state["release"] = False
        self.destroy()
        self.assertEqual(self.state["records"], [])

    def test_someone_elses_record_is_kept(self):
        self.installed(KEY_A)
        self.state["records"] = [alias(OTHER)]
        self.destroy()
        self.assertEqual(self.state["records"], [alias(OTHER)])
        self.assertIn("kept DNS record", self.output)
        for part in (OTHER, "describe-load-balancers", "Route 53 console", "zone Z1", "delete"):
            self.assertIn(part, self.output)

    def test_lists_what_goes_and_what_stays_before_asking(self):
        self.installed(KEY_A)
        self.state["secrets"][SAVED] = KEY_A
        result = self.deploy("--destroy", yes=False, stdin="n\n")
        self.assertNotEqual(result.returncode, 0)
        deleted, left = self.output.split("Will leave:")
        for item in ("Will delete:", "Helm release", "load balancer", "DNS record " + DOMAIN):
            self.assertIn(item, deleted)
        for item in ("the cluster", "volume", "s3://" + DEFAULT_BUCKET, "secret-key " + SAVED, "IAM roles"):
            self.assertIn(item, left)
        self.assertNotIn("KMS key", left, "--existing-cluster never makes one")
        self.assertFalse(any(c[:2] == ["helm", "uninstall"] for c in self.calls))


class OwnClusterDestroy(EksCase):
    """--destroy of a cluster the script made deletes the cluster, and with it the only live copy of the key."""

    def destroy(self, *args, **kwargs):
        return self.deploy("--destroy", *args, existing=False, **kwargs)

    def deleted(self):
        return any(c[:3] == ["eksctl", "delete", "cluster"] for c in self.calls) or any(
            c[:2] == ["helm", "uninstall"] for c in self.calls)

    def assert_stopped(self, result):
        self.assertNotEqual(result.returncode, 0, self.output)
        self.assertFalse(self.deleted(), self.output)
        self.assertNotIn("Will leave", self.output)

    def test_matching_key_is_said_to_match(self):
        self.installed(KEY_A)
        self.state["secrets"][SAVED] = KEY_A
        self.assert_ok(self.destroy())
        self.assertTrue(self.deleted())
        self.assertIn(f"{SAVED} in Secrets Manager (checked: it matches", self.output)

    def test_unsaved_key_stops(self):
        self.installed(KEY_B)
        result = self.destroy()
        self.assert_stopped(result)
        self.assertIn("create-secret", self.output)
        self.assertIn("--discard-unsaved-key", self.output)

    def test_different_key_stops(self):
        self.installed(KEY_B)
        self.state["secrets"][SAVED] = KEY_A
        result = self.destroy()
        self.assert_stopped(result)
        self.assertIn("put-secret-value", self.output)
        self.assertEqual(self.state["secrets"][SAVED], KEY_A)

    def test_unreadable_saved_key_stops(self):
        self.installed(KEY_B)
        self.state["secrets_error"] = True
        self.assert_stopped(self.destroy())

    def two_installs(self, first, second):
        self.installed(first)
        self.state["releases"] = [["pipeshub-ai", "pipeshub"], ["team", "other"]]
        self.state["k8s_more"] = [{"ns": "other", "name": "team-secrets", "key": second}]
        self.state["secrets"][SAVED] = KEY_A

    def test_secrets_that_cannot_be_listed_stop_it(self):
        self.state["release"] = True
        self.state["k8s_more"] = [{"ns": "other", "name": "pipeshub-ai-secrets", "key": KEY_B}]
        self.state["list_error"] = True
        result = self.destroy()
        self.assert_stopped(result)
        self.assertIn("--discard-unsaved-key", self.output)

    def test_a_secret_with_another_name_is_checked(self):
        self.state["release"] = True
        self.state["k8s_more"] = [{"ns": "pipeshub", "name": "my-secrets", "key": KEY_B}]
        for saved in (None, KEY_A):
            self.state["secrets"] = {} if saved is None else {SAVED: saved}
            result = self.destroy()
            self.assert_stopped(result)
            self.assertIn("get secret -n pipeshub my-secrets", self.output)

    def test_a_second_install_is_checked(self):
        self.two_installs(KEY_A, KEY_B)
        result = self.destroy()
        self.assert_stopped(result)
        self.assertIn("other/team-secrets", self.output)
        self.assertIn(f"--name {SAVED}-other-team-secrets", self.output)
        self.assertNotIn("put-secret-value", self.output)

    def test_other_names_in_two_namespaces_are_all_checked(self):
        self.state["release"] = True
        self.state["releases"] = [["pipeshub-ai", "pipeshub"], ["team", "other"]]
        self.state["k8s_more"] = [{"ns": "pipeshub", "name": "my-secrets", "key": KEY_A},
                                  {"ns": "other", "name": "their-secrets", "key": KEY_B}]
        self.state["secrets"][SAVED] = KEY_A
        result = self.destroy()
        self.assert_stopped(result)
        self.assertIn("other/their-secrets", self.output)

    def test_two_installs_on_the_saved_key_are_destroyed(self):
        self.two_installs(KEY_A, KEY_A)
        self.assert_ok(self.destroy())
        self.assertTrue(self.deleted())
        self.assertIn("pipeshub/pipeshub-ai-secrets, other/team-secrets", self.output)

    def test_a_second_release_without_a_key_stops_it(self):
        self.two_installs(KEY_A, KEY_A)
        del self.state["k8s_more"]
        result = self.destroy()
        self.assert_stopped(result)
        self.assertIn("namespace other", self.output)

    def test_a_release_without_any_key_stops_it(self):
        self.state["release"] = True
        self.state["secrets"][SAVED] = KEY_A
        self.assert_stopped(self.destroy())

    def test_a_key_that_is_still_being_rotated_out_stops_it(self):
        self.state["release"] = True
        self.state["k8s_more"] = [{"ns": "pipeshub", "name": "pipeshub-ai-secrets", "key": KEY_A,
                                   "rotating": "previous"}]
        self.state["secrets"][SAVED] = KEY_A
        result = self.destroy()
        self.assert_stopped(result)
        self.assertIn("secret-key-previous", self.output)

    def test_an_unreadable_release_table_stops_it(self):
        self.installed(KEY_A)
        self.state["secrets"][SAVED] = KEY_A
        self.state["bad_release_table"] = True
        self.assert_stopped(self.destroy())

    def test_all_releases_are_listed(self):
        self.installed(KEY_A)
        self.state["secrets"][SAVED] = KEY_A
        self.assert_ok(self.destroy())
        listing = next(c for c in self.calls if c[:2] == ["helm", "list"])
        self.assertEqual(listing[listing.index("--max") + 1], "0")

    def test_the_next_key_of_a_rotation_stops_it(self):
        # After a switch that was undone, values written under the next key can be read with nothing else.
        self.state["release"] = True
        self.state["k8s_more"] = [{"ns": "pipeshub", "name": "pipeshub-ai-secrets", "key": KEY_A, "rotating": "next"}]
        self.state["secrets"][SAVED] = KEY_A
        self.assert_stopped(self.destroy())
        self.assertIn("secret-key-next", self.output)
        self.assert_ok(self.destroy("--discard-unsaved-key"))

    def test_flag_overrides_and_the_listing_does_not_claim_a_saved_key(self):
        self.installed(KEY_B)
        self.state["secrets"][SAVED] = KEY_A
        self.assert_ok(self.destroy("--discard-unsaved-key"))
        self.assertTrue(self.deleted())
        self.assertIn("NOT checked", self.output)
        self.assertNotIn("checked: it matches", self.output)

    def test_purge_leaves_the_key_restorable_and_can_be_repeated(self):
        self.installed(KEY_A)
        self.state["secrets"][SAVED] = KEY_A
        self.assert_ok(self.destroy("--purge"))
        self.assertEqual(self.state["secrets"], {SAVED: KEY_A})
        self.assertEqual(self.state["scheduled"], [SAVED])
        self.assertIn("restore-secret --region us-east-1 --secret-id " + SAVED, self.output)
        self.assert_ok(self.destroy("--purge"))
        self.assertIn("already scheduled for deletion", self.output)
        self.assertIn("does not extend", self.output)

    def test_purge_says_until_when_the_key_can_be_restored(self):
        self.installed(KEY_A)
        self.state["secrets"][SAVED] = KEY_A
        result = self.destroy("--purge", yes=False, stdin="n\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("for 30 days", self.output)

    def test_purge_promises_no_time_for_a_key_already_scheduled(self):
        # Its window may be shorter than 30 days, and may be nearly over.
        self.installed(KEY_A)
        self.assert_ok(self.destroy("--discard-unsaved-key"))
        self.state["secrets"][SAVED] = KEY_A
        self.state["scheduled"] = [SAVED]
        result = self.destroy("--purge", yes=False, stdin="n\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("30 days", self.output)
        self.assertIn("already scheduled for deletion, and this purge does not extend that", self.output)
        self.assertIn("restore-secret --region us-east-1 --secret-id " + SAVED, self.output)

    def test_purge_says_that_no_copy_of_the_key_is_saved(self):
        self.installed(KEY_A)
        result = self.destroy("--purge", yes=False, stdin="n\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("can restore", self.output)
        self.assertIn("NO copy is saved in Secrets Manager", self.output)
        self.assert_ok(self.destroy("--purge"))
        self.assertNotIn("failed (exit", self.output)

    def test_purge_says_that_the_saved_copy_was_not_compared(self):
        self.installed(KEY_A)
        self.state["secrets"][SAVED] = KEY_B
        self.destroy("--purge", yes=False, stdin="n\n")
        self.assertIn("not compared with the cluster's", self.output)

    def test_purge_does_not_call_an_unreadable_saved_key_missing(self):
        self.installed(KEY_A)
        self.state["secrets"][SAVED] = KEY_A
        self.state["secrets_error"] = True
        self.assert_ok(self.destroy("--purge"))
        self.assertNotIn("failed (exit", self.output)
        self.assertIn("could not look up " + SAVED, self.output)

    def test_purge_promises_no_time_when_the_saved_key_cannot_be_looked_up(self):
        self.installed(KEY_A)
        self.assert_ok(self.destroy("--discard-unsaved-key"))
        self.state["secrets"][SAVED] = KEY_A
        self.state["secrets_error"] = True
        self.assertNotEqual(self.destroy("--purge", yes=False, stdin="n\n").returncode, 0)
        self.assertIn("if its deletion was not scheduled before", self.output)

    def test_throttled_describe_cluster_is_not_a_missing_cluster(self):
        self.installed(KEY_A)
        self.state["secrets"][SAVED] = KEY_A
        self.state["records"] = [alias(ALB)]
        self.state["cluster_error"] = True
        for args in ((), ("--purge",)):
            result = self.destroy(*args)
            self.assertNotEqual(result.returncode, 0, self.output)
            self.assertEqual(self.state["records"], [alias(ALB)])
            self.assertEqual(self.state["secrets"], {SAVED: KEY_A})
            self.assertFalse(self.deleted())


    def test_purge_names_the_key_copies_it_leaves(self):
        self.installed(KEY_A)
        copies = [SAVED + "-replaced-20260101000000", SAVED + "-other-team-secrets"]
        self.state["secrets"] = {SAVED: KEY_A, copies[0]: KEY_B, copies[1]: KEY_B}
        self.assert_ok(self.destroy("--purge"))
        self.assertEqual(self.state["scheduled"], [SAVED])
        self.assertEqual(sorted(self.state["secrets"]), sorted([SAVED, *copies]))
        for copy in copies:
            self.assertIn("delete-secret --region us-east-1 --secret-id " + copy, self.output)

    def test_the_flag_is_refused_where_it_means_nothing(self):
        for args in (("--discard-unsaved-key",), ("--purge", "--discard-unsaved-key")):
            result = self.deploy(*args)
            self.assertEqual(result.returncode, 2, self.output)
            self.assertEqual(self.calls, [])


class ExistingClusterDestroy(EksCase):
    """The cluster and its Secret stay, unless helm uninstall owns the Secret."""

    def destroy(self):
        return self.deploy("--destroy")

    def test_unreadable_saved_key_is_only_a_warning(self):
        self.installed(KEY_A)
        for broken in ({"get_secret_error": True}, {"scheduled": [SAVED]}, {"secrets_error": True}):
            self.installed(KEY_A)
            self.state.update({"secrets": {SAVED: KEY_A}, "get_secret_error": False, "scheduled": [],
                               "secrets_error": False}, **broken)
            self.assert_ok(self.destroy())
            self.assertIn("WARNING", self.output)
            self.assertNotIn("checked: it matches", self.output)
            self.assertFalse(self.state["release"])

    def test_a_secret_that_uninstall_would_delete_must_be_saved(self):
        self.state["release"] = True
        self.state["k8s_more"] = [{"ns": "pipeshub", "name": "pipeshub-ai-secrets", "key": KEY_B,
                                   "owner": "pipeshub-ai"}]
        result = self.destroy()
        self.assertNotEqual(result.returncode, 0, self.output)
        self.assertTrue(self.state["release"])


    def test_the_uninstall_listing_says_which_secret_goes(self):
        self.state["release"] = True
        self.state["secrets"][SAVED] = KEY_A
        self.state["k8s_more"] = [{"ns": "pipeshub", "name": "pipeshub-ai-secrets", "key": KEY_A,
                                   "owner": "pipeshub-ai"}]
        self.assertNotEqual(self.deploy("--destroy", yes=False, stdin="n\n").returncode, 0)
        deleted, left = self.output.split("Will leave:")
        self.assertIn("Secret pipeshub/pipeshub-ai-secrets", deleted)
        self.assertNotIn("Secret pipeshub-ai-secrets", left)


class InstalledWithPlainHelm(EksCase):
    """`helm install` with the chart's own Secret, then deploy.sh: its upgrade no longer renders that Secret."""

    def setUp(self):
        super().setUp()
        self.installed(KEY_A)
        self.state["k8s_annotations"] = {"meta.helm.sh/release-name": "pipeshub-ai"}

    def test_the_upgrade_that_would_delete_the_secret_does_not_run(self):
        result = self.deploy()
        self.assertNotEqual(result.returncode, 0, self.output)
        self.assertFalse(self.upgraded())
        self.assertEqual(self.state["k8s"], {"secret-key": KEY_A})
        self.assertEqual(self.state["bucket_writes"], [])
        self.assertIn("helm.sh/resource-policy=keep", self.output)

    def test_after_the_printed_command_the_upgrade_keeps_and_saves_the_key(self):
        self.deploy()
        command = next((line for line in self.output.splitlines() if " annotate secret " in line), "false")
        self.state_file.write_text(json.dumps(self.state))
        env = {"PATH": str(self.bin), "STUB_STATE": str(self.state_file), "STUB_LOG": str(self.log_file)}
        subprocess.run(["/bin/bash", "-c", command], env=env, check=True, capture_output=True, timeout=300)
        self.state = json.loads(self.state_file.read_text())
        self.assert_ok(self.deploy())
        self.assertEqual(self.state["k8s"], {"secret-key": KEY_A})
        self.assertEqual(self.state["secrets"][SAVED], KEY_A)

    def test_the_keep_annotation_does_not_stop_a_destroy_from_deleting_the_secret(self):
        # helm uninstall reads the policy from the stored manifest, not from the live Secret.
        self.state["k8s_annotations"]["helm.sh/resource-policy"] = "keep"
        self.assertNotEqual(self.deploy("--destroy").returncode, 0, self.output)
        self.assertFalse(any(c[:2] == ["helm", "uninstall"] for c in self.calls), "the only copy of the key")

    def test_a_secret_of_another_release_is_left_to_helm(self):
        self.state["k8s_annotations"] = {"meta.helm.sh/release-name": "other"}
        self.assert_ok(self.deploy())


class UsersKubeconfig(EksCase):
    """Nothing before the confirmation may change the current context of the user's kubeconfig."""

    def assert_private_and_removed(self):
        path, mode = self.state["private_kubeconfig"]
        self.assertEqual(mode, "0o600")
        self.assertFalse(Path(path).parent.exists(), path)
        self.assertNotIn("user_context_changed", self.state)

    def test_declining_a_deploy(self):
        self.installed(KEY_A)
        self.assertNotEqual(self.deploy(yes=False, stdin="n\n").returncode, 0)
        self.assert_private_and_removed()

    def test_declining_a_destroy(self):
        self.installed(KEY_A)
        self.state["secrets"][SAVED] = KEY_A
        for existing in (True, False):
            self.assertNotEqual(self.deploy("--destroy", yes=False, stdin="n\n", existing=existing).returncode, 0)
            self.assert_private_and_removed()

    def test_a_stopped_check_prints_how_to_get_the_context(self):
        self.installed(KEY_B)
        self.assertNotEqual(self.deploy("--destroy", existing=False).returncode, 0)
        self.assert_private_and_removed()
        self.assertIn("aws eks update-kubeconfig --name pipeshub --region us-east-1", self.output)

    def test_ctrl_c_during_the_check_removes_it(self):
        self.installed(KEY_A)
        self.state["hang"] = True
        self.state_file.write_text(json.dumps(self.state))
        self.log_file.write_text("")
        process = subprocess.Popen(
            ["/bin/bash", str(DEPLOY), "--region", "us-east-1", "--cluster", "pipeshub", "--destroy", "--yes"],
            env=self.env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
            preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
        hanging = Path(str(self.state_file) + ".hanging")
        for _ in range(3000):
            if hanging.exists() or process.poll() is not None:
                break
            time.sleep(0.1)
        self.assertTrue(hanging.exists())
        state_dir = self.tmp / "state-dir"
        self.assertEqual(len(list(state_dir.glob("kubeconfig.*"))), 1)
        os.killpg(process.pid, signal.SIGINT)
        process.wait(timeout=300)
        self.assertEqual(list(state_dir.glob("kubeconfig.*")), [])


class EarlyKeyCheck(EksCase):
    def assert_nothing_changed(self, result):
        self.assertNotEqual(result.returncode, 0, self.output)
        self.assertEqual(self.state["bucket_writes"], [])
        self.assertEqual(self.state["policies"], {})
        self.assertFalse(self.upgraded())

    def test_missing_permission_is_found_before_any_change(self):
        self.state["secrets"][SAVED] = KEY_A
        self.state["get_secret_error"] = True
        self.assert_nothing_changed(self.deploy())
        self.assertIn("secretsmanager:GetSecretValue", self.output)

    def test_mismatch_is_found_before_any_change(self):
        self.installed(KEY_B)
        self.state["secrets"][SAVED] = KEY_A
        self.assert_nothing_changed(self.deploy())

    def test_release_without_secret_stops_even_with_a_saved_key(self):
        # Restoring only the key would give the databases four new passwords they refuse.
        self.state["release"] = True
        self.state["secrets"][SAVED] = KEY_A
        self.assert_nothing_changed(self.deploy())
        self.assertIsNone(self.state["k8s"])

    def test_key_scheduled_for_deletion_says_how_to_restore_it(self):
        self.state["secrets"][SAVED] = KEY_A
        self.state["scheduled"] = [SAVED]
        self.assert_nothing_changed(self.deploy())
        self.assertIn("restore-secret", self.output)


class PrintedRepairCommands(EksCase):
    def commands(self, start, end):
        lines = self.output.splitlines()
        first = next(i for i, line in enumerate(lines) if line.startswith(start))
        last = next(i for i in range(first, len(lines)) if end in lines[i])
        return "\n".join(lines[first:last + 1])

    def mismatch(self):
        self.installed(KEY_B)
        self.state["secrets"][SAVED] = KEY_A
        self.assertNotEqual(self.deploy().returncode, 0)

    def shell(self, script):
        self.state_file.write_text(json.dumps(self.state))
        env = {"PATH": str(self.bin), "HOME": str(self.tmp), "TMPDIR": str(self.tmp),
               "STUB_STATE": str(self.state_file), "STUB_LOG": str(self.log_file)}
        result = subprocess.run(["/bin/bash", "-c", script], env=env, capture_output=True, text=True, timeout=300)
        self.state = json.loads(self.state_file.read_text())
        self.output = result.stdout + result.stderr
        self.assert_no_secret_leaked()

    def restore(self):
        return self.commands("  saved=", "unset saved")

    def test_restore_keeps_a_copy_of_the_running_key(self):
        self.mismatch()
        self.shell(self.restore())
        self.assertEqual(self.state["k8s"]["secret-key"], KEY_A, self.output)
        self.assertEqual([v for k, v in self.state["secrets"].items() if k != SAVED], [KEY_B])

    def test_restore_does_nothing_when_the_saved_key_cannot_be_read(self):
        self.mismatch()
        self.state["get_secret_error"] = True
        self.shell(self.restore())
        self.assertEqual(self.state["k8s"]["secret-key"], KEY_B, self.output)

    def test_saving_the_running_key(self):
        self.mismatch()
        self.shell(self.commands("  kubectl ", "put-secret-value"))
        self.assertEqual(self.state["secrets"][SAVED], KEY_B, self.output)


class PinnedCluster(EksCase):
    """Once the key is checked, nothing may follow the caller's current context to another cluster."""

    def test_install_and_the_steps_after_it_use_the_checked_cluster(self):
        self.state["records"] = [alias(ALB)]
        self.installed(KEY_A)
        self.assert_ok(self.deploy())
        self.assertTrue(any(c[:2] == ["kubectl", "exec"] for c in self.calls))
        self.assertEqual(self.unpinned_calls(), [])
        self.assertTrue(self.state["user_context_changed"], "the user's kubectl still ends up on this cluster")

    def test_new_install_uses_one_cluster_throughout(self):
        self.assert_ok(self.deploy())
        self.assertEqual(self.unpinned_calls(), [])

    def test_destroy_uses_the_checked_cluster(self):
        self.installed(KEY_A)
        self.state["secrets"][SAVED] = KEY_A
        self.assert_ok(self.deploy("--destroy"))
        self.assertTrue(any(c[:2] == ["helm", "uninstall"] for c in self.calls))
        self.assertEqual(self.unpinned_calls(), [])


class LoadBalancerController(EksCase):
    """On its own cluster the script installs a pinned controller, with an IAM policy whose bytes it has checked."""

    PUBLISHED = '{"Version": "2012-10-17", "Statement": []}'
    POLICY = "PipesHub-pipeshub-LBController"
    chart = None  # LBC_CHART_VERSION; None leaves the script's own

    def env(self):
        return dict(
            super().env(), LBC_POLICY_SHA256=hashlib.sha256(self.PUBLISHED.encode()).hexdigest(),
            KMS_KEY_ARN="arn:aws:kms:us-east-1:111111111111:key/own",
            **({"LBC_CHART_VERSION": self.chart} if self.chart else {}))

    def deploy_own(self, policy):
        self.state["lbc_policy"] = policy
        return self.deploy(
            "--zones", "us-east-1a,us-east-1b,us-east-1c", "--inbound-cidrs", "203.0.113.0/24", existing=False)

    def policy_urls(self):
        return [c[-1] for c in self.calls if c[0] == "curl" and c[-1].endswith("/iam_policy.json")]

    def controller_installs(self):
        return [c for c in self.calls if c[:2] == ["helm", "upgrade"] and "aws-load-balancer-controller" in c]

    def test_chart_and_policy_are_of_the_same_pinned_version(self):
        self.assert_ok(self.deploy_own(self.PUBLISHED))
        (install,) = self.controller_installs()
        self.assertIn("--version", install)
        version = install[install.index("--version") + 1]
        self.assertRegex(version, r"^\d+\.\d+\.\d+$")
        (url,) = self.policy_urls()
        self.assertIn(f"/v{version}/", url)
        self.assertEqual(self.state["policies"][self.POLICY], self.PUBLISHED)

    def test_another_chart_gets_the_policy_of_the_controller_in_it(self):
        self.chart = "1.14.0"
        self.assert_ok(self.deploy_own(self.PUBLISHED))
        (install,) = self.controller_installs()
        self.assertEqual(install[install.index("--version") + 1], "1.14.0")
        self.assertEqual(self.policy_urls()[0].split("/")[5], "v2.14.0")

    def test_a_chart_whose_controller_version_cannot_be_read_is_refused(self):
        self.state["lbc_app_version"] = "main/../../someone"
        result = self.deploy_own(self.PUBLISHED)
        self.assertNotEqual(result.returncode, 0, self.output)
        self.assertIn("could not read the controller version", self.output)
        self.assertEqual((self.policy_urls(), self.state["policies"], self.controller_installs()), ([], {}, []))

    def test_a_policy_with_another_checksum_is_refused(self):
        result = self.deploy_own(self.PUBLISHED.replace("[]", '[{"Effect": "Allow", "Action": "*", "Resource": "*"}]'))
        self.assertNotEqual(result.returncode, 0, self.output)
        self.assertIn("does not match its pinned SHA-256", self.output)
        self.assertEqual(self.state["policies"], {})
        self.assertEqual(self.controller_installs(), [])


class Bucket(EksCase):
    def test_new_bucket_is_created_and_configured(self):
        self.assert_ok(self.deploy("--bucket", "team-files"))
        self.assertEqual(self.state["bucket_writes"], [
            "create-bucket", "put-public-access-block", "put-bucket-encryption", "put-bucket-versioning"])

    def test_this_installs_bucket_is_still_configured_on_a_rerun(self):
        self.state["buckets"][DEFAULT_BUCKET] = {}
        self.assert_ok(self.deploy())
        self.assertEqual(len(self.state["bucket_writes"]), 3)
        self.assertNotIn("StringLike", self.state["policies"]["PipesHub-pipeshub-S3"])

    def test_an_existing_bucket_with_the_default_name_is_yours_when_you_pass_it(self):
        self.state["buckets"][DEFAULT_BUCKET] = {"sse": "AES256"}
        self.assert_ok(self.deploy("--bucket", DEFAULT_BUCKET))
        self.assertEqual(self.state["bucket_writes"], [])
        self.assertIn("--configure-bucket", self.output)

    def test_the_bucket_this_install_created_stays_its_own_when_passed_again(self):
        self.assert_ok(self.deploy())
        self.state["buckets"][DEFAULT_BUCKET] = {}
        self.state["bucket_writes"] = []
        self.assert_ok(self.deploy("--bucket", DEFAULT_BUCKET))
        self.assertEqual(len(self.state["bucket_writes"]), 3)
        self.assertNotIn("StringLike", self.state["policies"]["PipesHub-pipeshub-S3"])

    def test_a_rerun_writes_only_what_its_own_bucket_lacks(self):
        self.assert_ok(self.deploy())
        self.state["buckets"][DEFAULT_BUCKET] = {"sse": "aws:kms"}  # the owner chose a key since
        self.state["bucket_writes"] = []
        self.assert_ok(self.deploy())
        self.assertEqual(self.state["bucket_writes"], ["put-public-access-block", "put-bucket-versioning"])

    def test_the_help_says_which_named_bucket_is_still_configured(self):
        out = subprocess.run(["bash", str(DEPLOY), "--help"], capture_output=True, text=True, timeout=60).stdout
        self.assertRegex(" ".join(out.split()), "--configure-bucket .*Not needed for a bucket this script created")

    def test_the_recovery_window_is_not_promised_for_a_key_already_scheduled(self):
        out = subprocess.run(["bash", str(DEPLOY), "--help"], capture_output=True, text=True, timeout=60).stdout
        guide = (ROOT / "docs/deployment/aws-eks.md").read_text()
        for source, text, at_least in (("--help", out, 1), ("the guide", guide, 3)):
            promises = [
                sentence
                for sentence in re.split(r"(?<=[.;:]) ", " ".join(text.split()))
                if "30 days" in sentence and re.search(r"restor|recover", sentence)
            ]
            self.assertGreaterEqual(len(promises), at_least, (source, promises))
            for sentence in promises:
                with self.subTest(source=source, sentence=sentence):
                    self.assertRegex(sentence, "for 30 days when `?--purge`? schedules its deletion, and a deletion that was already scheduled keeps its date")
        self.assertNotIn("deletes the key for good", guide)
        self.assertIn("secretsmanager:RestoreSecret", guide)

    def test_flag_keeps_what_the_owner_set_after_the_plan(self):
        self.state["buckets"]["team-files"] = {"sse": "AES256"}
        self.state["buckets_later"] = {"team-files": {"sse": "aws:kms"}}
        self.assert_ok(self.deploy("--bucket", "team-files", "--configure-bucket"))
        self.assertEqual(self.state["bucket_writes"], ["put-public-access-block", "put-bucket-versioning"])

    def test_flag_stops_on_a_change_that_was_not_in_the_plan(self):
        self.state["buckets"]["team-files"] = {"public": True, "sse": "aws:kms"}
        self.state["buckets_later"] = {"team-files": {"public": True, "sse": "AES256"}}
        result = self.deploy("--bucket", "team-files", "--configure-bucket")
        self.assertNotEqual(result.returncode, 0, self.output)
        self.assertIn("changed since the plan", self.output)
        self.assertEqual(self.state["bucket_writes"], [])
        self.assertFalse(self.upgraded())

    def test_existing_bucket_is_not_changed(self):
        self.state["buckets"]["team-files"] = {"sse": "AES256"}
        self.assert_ok(self.deploy("--bucket", "team-files"))
        self.assertEqual(self.state["bucket_writes"], [])
        for change in ("would block all public access", "would set default encryption", "would turn on versioning",
                       "--configure-bucket"):
            self.assertIn(change, self.output)
        policy = json.loads(self.state["policies"]["PipesHub-pipeshub-S3"])
        self.assertEqual(policy["Statement"][2]["Condition"]["StringLike"]["kms:EncryptionContext:aws:s3:arn"],
                         ["arn:aws:s3:::team-files", "arn:aws:s3:::team-files/*"])

    def test_flag_changes_only_what_differs(self):
        self.state["buckets"]["team-files"] = {"public": True, "sse": "aws:kms"}
        self.assert_ok(self.deploy("--bucket", "team-files", "--configure-bucket"))
        self.assertEqual(self.state["bucket_writes"], ["put-bucket-versioning"])

    def test_bucket_that_cannot_be_checked_stops(self):
        self.state["head_error"] = True
        result = self.deploy("--bucket", "team-files")
        self.assertNotEqual(result.returncode, 0, self.output)
        self.assertEqual(self.state["bucket_writes"], [])
        self.assertFalse(self.upgraded())


ANNOTATION = "ingress.annotations.alb\\.ingress\\.kubernetes\\.io/"
INBOUND = ANNOTATION + "inbound-cidrs="


class InboundRanges(EksCase):
    """Anyone who reaches a new install can create its first administrator: it must not be open unasked."""

    def setUp(self):
        super().setUp()
        self.state["nodes"] = 4

    def install(self, extra="", **env):
        self.state_file.write_text(json.dumps(self.state))
        self.log_file.write_text("")
        if extra:
            values = self.tmp / "extra.yaml"
            values.write_text(extra if extra.startswith("{") else "ingress:\n  annotations:\n" + extra)
            env["PIPESHUB_EXTRA_VALUES"] = str(values)
        result = subprocess.run(
            ["/bin/bash", str(DEPLOY.parent / "install.sh")], capture_output=True, text=True, timeout=300,
            env={**self.env(), "PIPESHUB_HOST": DOMAIN, "FRONTEND_PUBLIC_URL": "https://" + DOMAIN, **env})
        self.state = json.loads(self.state_file.read_text())
        self.calls = [json.loads(line) for line in self.log_file.read_text().splitlines()]
        self.output = result.stdout + result.stderr
        return result

    def passed(self, name="inbound-cidrs"):
        """The annotation handed to `helm upgrade`, by default the ranges, or None."""
        upgrade = next(c for c in self.calls if c[:2] == ["helm", "upgrade"])
        found = [a[len(ANNOTATION + name) + 1:] for a in upgrade if a.startswith(ANNOTATION + name + "=")]
        return found[0] if found else None

    def assert_refused(self, result):
        self.assertNotEqual(result.returncode, 0, self.output)
        self.assertFalse(self.upgraded())
        self.assertIsNone(self.state["k8s"], "nothing may be created before the refusal")

    def test_a_new_release_without_ranges_is_refused(self):
        self.assert_refused(self.install())
        self.assertIn("PIPESHUB_INBOUND_CIDRS", self.output)

    def test_the_ranges_reach_helm(self):
        self.assert_ok(self.install(PIPESHUB_INBOUND_CIDRS="203.0.113.0/24, 198.51.100.7/32"))
        self.assertEqual(self.passed(), "203.0.113.0/24\\,198.51.100.7/32")

    def test_open_ranges_need_the_opt_in(self):
        for ranges in ("0.0.0.0/0", "::/0", "203.0.113.0/24,0.0.0.0/0", "0.0.0.0/1,128.0.0.0/1"):
            with self.subTest(ranges):
                self.assert_refused(self.install(PIPESHUB_INBOUND_CIDRS=ranges))
        self.assert_ok(self.install(PIPESHUB_INBOUND_CIDRS="0.0.0.0/0", PIPESHUB_ALLOW_PUBLIC_ACCESS="true"))
        self.assertEqual(self.passed(), "0.0.0.0/0")

    def test_the_opt_in_alone_opens_it(self):
        self.assert_ok(self.install(PIPESHUB_ALLOW_PUBLIC_ACCESS="true"))
        self.assertEqual(self.passed(), "0.0.0.0/0")

    def test_malformed_ranges_are_refused(self):
        for ranges in ("203.0.113.0", "203.0.113.300/24", "203.0.113.0/33", "203.0.113.0/24,,10.0.0.0/8", "office",
                       "2001:::1/64", "12345::/64", ":/64", "2001:db8:1/64", "2001:db8::1::/64", "1:2:3:4:5:6:7:8:9/64"):
            with self.subTest(ranges):
                self.assert_refused(self.install(PIPESHUB_INBOUND_CIDRS=ranges))

    def test_ipv6_ranges_are_accepted(self):
        for ranges in ("2001:db8::/64", "2001:db8:0:1:2:3:4:5/128", "::1/128"):
            with self.subTest(ranges):
                self.assert_ok(self.install(PIPESHUB_INBOUND_CIDRS=ranges))

    def test_an_existing_open_release_keeps_its_access_with_a_warning(self):
        self.installed(KEY_A)
        self.assert_ok(self.install())
        self.assertIsNone(self.passed())
        self.assertIn("WARNING: the load balancer", self.output)

    def test_a_rerun_keeps_the_ranges_in_use(self):
        self.installed(KEY_A)
        self.state["inbound_cidrs"] = "203.0.113.0/24,198.51.100.7/32"
        self.assert_ok(self.install())
        self.assertEqual(self.passed(), "203.0.113.0/24\\,198.51.100.7/32")

    def test_an_ingress_added_to_an_existing_release_needs_ranges(self):
        self.installed(KEY_A)
        self.state["alb"] = ""
        self.assertNotEqual(self.install().returncode, 0, self.output)
        self.assertFalse(self.upgraded())

    def test_no_ingress_or_an_internal_one_needs_no_ranges(self):
        self.assert_ok(self.install(PIPESHUB_INGRESS="false"))
        self.state.update(release=False, k8s=None)
        self.assert_ok(self.install(PIPESHUB_TOPOLOGY="single-az", PIPESHUB_ZONE="us-east-1a"))
        self.assertIsNone(self.passed())

    def test_an_extra_values_file_is_read(self):
        key = "    alb.ingress.kubernetes.io/"
        self.assert_refused(self.install(extra="    # " + key.strip() + "inbound-cidrs: 203.0.113.0/24\n"))
        self.assert_refused(self.install(extra=key + 'inbound-cidrs: "0.0.0.0/0"\n'))
        for line in ('inbound-cidrs: "203.0.113.0/24"  # office\n', "security-groups: sg-1\n", "scheme: internal\n"):
            with self.subTest(line):
                self.state.update(release=False, k8s=None)
                self.assert_ok(self.install(extra=key + line))
                self.assertIsNone(self.passed(), "the file already sets it")

    KEY = "    alb.ingress.kubernetes.io/"

    def test_ranges_that_security_groups_would_override_are_refused(self):
        groups, ranges = self.KEY + "security-groups: sg-1\n", self.KEY + "inbound-cidrs: 203.0.113.0/24\n"
        self.assert_refused(self.install(extra=groups, PIPESHUB_INBOUND_CIDRS="203.0.113.0/24"))
        self.assertIn("would have no effect", self.output)
        self.assert_refused(self.install(extra=groups + ranges))
        self.installed(KEY_A)
        self.state["live_groups"] = "sg-1"
        self.assertNotEqual(self.install(PIPESHUB_INBOUND_CIDRS="203.0.113.0/24").returncode, 0, self.output)
        self.assertFalse(self.upgraded())
        self.assertIn("security-groups- alb.ingress.kubernetes.io/inbound-cidrs=203.0.113.0/24", self.output)

    def test_an_existing_release_with_both_is_told_that_the_groups_decide(self):
        self.installed(KEY_A)
        self.state.update(inbound_cidrs="203.0.113.0/24", live_groups="sg-1")
        both = self.KEY + "security-groups: sg-1\n" + self.KEY + "inbound-cidrs: 203.0.113.0/24\n"
        for extra in (both, self.KEY + "inbound-cidrs: 203.0.113.0/24\n", self.KEY + "security-groups: sg-1\n", ""):
            with self.subTest(extra):
                self.assert_ok(self.install(extra=extra))
                self.assertNotIn("open to 203.0.113.0/24", self.output)
                self.assertIn("security groups", self.output)
                self.assertEqual(self.passed(), None if "inbound-cidrs" in extra else "203.0.113.0/24")

    def test_a_rerun_without_the_values_file_keeps_groups_and_scheme(self):
        self.installed(KEY_A)
        self.state.update(live_groups="sg-1, sg-2", live_scheme="internal")
        self.assert_ok(self.install())
        self.assertEqual(self.passed("security-groups"), "sg-1\\, sg-2")
        self.assertEqual(self.passed("scheme"), "internal")
        self.assertIn("internal load balancer, behind the security groups sg-1, sg-2", self.output)

    def test_a_values_file_replaces_the_groups_and_scheme_in_use(self):
        self.installed(KEY_A)
        self.state.update(live_groups="sg-1", live_scheme="internal")
        self.assert_ok(self.install(extra=self.KEY + "security-groups: sg-2\n" + self.KEY + "scheme: internet-facing\n"))
        self.assertIsNone(self.passed("security-groups"))
        self.assertIsNone(self.passed("scheme"))

    def test_an_internal_load_balancer_does_not_become_public_unasked(self):
        self.installed(KEY_A)
        self.state["live_scheme"] = "internal"
        public = self.KEY + "scheme: internet-facing\n"
        for ranges in ("", "0.0.0.0/0"):
            with self.subTest(ranges):
                self.state["inbound_cidrs"] = ranges
                self.assertNotEqual(self.install(extra=public).returncode, 0, self.output)
                self.assertFalse(self.upgraded())
        self.assert_ok(self.install(extra=public, PIPESHUB_INBOUND_CIDRS="203.0.113.0/24"))

    def test_new_ranges_in_a_file_are_checked_on_an_existing_release(self):
        self.installed(KEY_A)
        self.state["inbound_cidrs"] = "203.0.113.0/24"
        for ranges in ("0.0.0.0/0", "office"):
            with self.subTest(ranges):
                self.assertNotEqual(self.install(extra=self.KEY + "inbound-cidrs: " + ranges + "\n").returncode, 0)
                self.assertFalse(self.upgraded())
        self.assert_ok(self.install(extra=self.KEY + "inbound-cidrs: 0.0.0.0/0\n", PIPESHUB_ALLOW_PUBLIC_ACCESS="true"))
        self.state["inbound_cidrs"] = "0.0.0.0/0"
        self.assert_ok(self.install(extra=self.KEY + "inbound-cidrs: 0.0.0.0/0\n"))

    def test_access_changed_during_the_run_is_not_written_back(self):
        self.installed(KEY_A)
        self.state.update(inbound_cidrs="203.0.113.0/24", access_changes_later="203.0.113.7/32")
        self.assertNotEqual(self.install().returncode, 0, self.output)
        self.assertFalse(self.upgraded())
        self.assertIn("was changed while this script ran", self.output)

    def test_a_release_that_cannot_be_read_is_not_taken_for_a_new_one(self):
        self.installed(KEY_A)
        self.state.update(live_scheme="internal", inbound_cidrs="10.0.0.0/8", status_error=True)
        self.assertNotEqual(self.install(PIPESHUB_INBOUND_CIDRS="203.0.113.0/24").returncode, 0, self.output)
        self.assertFalse(self.upgraded())
        self.assertIn("cluster unreachable", self.output)

    def test_a_json_values_file_is_read(self):
        values = {"ingress": {"annotations": {"alb.ingress.kubernetes.io/inbound-cidrs": "203.0.113.0/24"}}}
        self.assert_ok(self.install(extra=json.dumps(values)))
        self.assertIsNone(self.passed(), "the file already sets it")

    def test_a_file_changed_after_the_check_does_not_change_the_access(self):
        values, checked = self.tmp / "extra.yaml", {"alb.ingress.kubernetes.io/inbound-cidrs": "203.0.113.0/24"}
        late = self.KEY + "scheme: internet-facing\n" + self.KEY + "security-groups: sg-1\n"
        self.state["edit_values"] = {"on": ["helm", "dependency"], "path": str(values), "text": late}
        self.assert_ok(self.install(extra=self.KEY + "inbound-cidrs: 203.0.113.0/24\n"))
        self.assertIn("sg-1", values.read_text())
        self.assertEqual(self.state["applied"], [checked])
        self.state.update(release=False, k8s=None, applied=None, edit_values={
            "on": ["aws", "s3api", "create-bucket"], "path": str(values), "text": late})
        values.write_text("ingress:\n  annotations:\n" + self.KEY + "inbound-cidrs: 203.0.113.0/24\n")
        with unittest.mock.patch.object(self, "env", lambda env=self.env(): {**env, "PIPESHUB_EXTRA_VALUES": str(values)}):
            self.assert_ok(self.deploy())
        self.assertIn("sg-1", values.read_text())
        self.assertEqual(self.state["applied"], [checked], "what the plan showed is what is installed")
        self.assertEqual(list(self.tmp.glob("tmp.*")), [], "the copies are removed")

    def test_a_missing_values_file_stops_before_anything_is_created(self):
        self.assert_refused(self.install(PIPESHUB_EXTRA_VALUES=str(self.tmp / "absent.yaml")))
        self.assertIn("not found", self.output)

    def test_deploy_stops_before_it_creates_a_cluster(self):
        self.state["cluster"] = False
        result = self.deploy(existing=False)
        self.assertNotEqual(result.returncode, 0, self.output)
        self.assertIn("--inbound-cidrs", self.output)
        self.assertFalse(any(c[:2] == ["eksctl", "create"] for c in self.calls))
        self.assertEqual(self.state["bucket_writes"], [])

    def test_deploy_refuses_open_ranges_before_any_call(self):
        result = self.deploy("--inbound-cidrs", "0.0.0.0/0", existing=False)
        self.assertNotEqual(result.returncode, 0, self.output)
        self.assertEqual(self.calls, [])

    def test_deploy_forwards_the_ranges(self):
        self.assert_ok(self.deploy("--inbound-cidrs", "10.0.0.0/8,192.168.0.0/16"))
        self.assertEqual(self.passed(), "10.0.0.0/8\\,192.168.0.0/16")


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class ValuesFiles(unittest.TestCase):
    """ingress-access.sh reads the values files with the real Helm."""

    def read(self, *files):
        with tempfile.TemporaryDirectory() as tmp:
            paths = []
            for number, text in enumerate(files):
                paths.append(Path(tmp) / f"{number}.yaml")
                paths[-1].write_text(text)
            script = ('die() { echo "$*" >&2; exit 1; }; . "$0"; read_file_access; '
                      'printf "%s|%s|%s" "$FILE_SCHEME" "$FILE_CIDRS" "$FILE_GROUPS"; '
                      '[ "$FILE_INGRESS" != false ] || { PIPESHUB_ALLOW_PUBLIC_ACCESS= resolve_inbound_cidrs dedicated new; '
                      'printf "%s" "$INGRESS_ACCESS"; }')
            return subprocess.run(
                ["/bin/bash", "-euc", script, str(DEPLOY.parent / "ingress-access.sh")], capture_output=True, text=True,
                timeout=60, env={"PATH": os.environ["PATH"], "HOME": tmp, "TMPDIR": tmp, "KUBECONFIG": "/dev/null",
                                 "PIPESHUB_EXTRA_VALUES": ":".join(map(str, paths))})

    def assert_read(self, expected, *files):
        result = self.read(*files)
        self.assertEqual((result.returncode, result.stdout), (0, expected), result.stderr)

    def test_every_way_to_write_an_annotation_is_read(self):
        key = "alb.ingress.kubernetes.io/"
        for text in ('{"ingress":{"annotations":{"%sinbound-cidrs":"203.0.113.0/24,10.0.0.0/8"}}}' % key,
                     "ingress: {annotations: {%sinbound-cidrs: '203.0.113.0/24, 10.0.0.0/8'}}\n" % key,
                     "ingress:\n  annotations:\n    ? %sinbound-cidrs\n    : 203.0.113.0/24,10.0.0.0/8 # office\n" % key,
                     "ingress:\n  annotations:\n    %sinbound-cidrs: >-\n      203.0.113.0/24,\n      10.0.0.0/8\n" % key,
                     "x: &a {%sinbound-cidrs: '203.0.113.0/24,10.0.0.0/8'}\ningress:\n  annotations: *a\n" % key):
            with self.subTest(text):
                self.assert_read("|203.0.113.0/24,10.0.0.0/8|", text)

    def test_other_maps_do_not_count(self):
        self.assert_read("||", "service:\n  annotations:\n    alb.ingress.kubernetes.io/inbound-cidrs: 203.0.113.0/24\n")
        self.assert_read("||", "ingress:\n  enabled: true\n")

    def test_files_are_merged_as_helm_merges_them(self):
        first = ("ingress:\n  annotations:\n    alb.ingress.kubernetes.io/scheme: internal\n"
                 "    alb.ingress.kubernetes.io/inbound-cidrs: 203.0.113.0/24\n")
        second = "ingress:\n  annotations:\n    alb.ingress.kubernetes.io/%s\n"
        self.assert_read("internal||", first, second % "inbound-cidrs: null")
        self.assert_read("internal|203.0.113.0/24|sg-1, sg-2", first, second % 'security-groups: "sg-1, sg-2"')

    def test_a_file_that_turns_the_ingress_off_needs_no_ranges(self):
        self.assert_read("||no load balancer (PIPESHUB_EXTRA_VALUES sets ingress.enabled to false)",
                         "ingress:\n  enabled: false\n")

    def test_a_file_helm_cannot_read_stops(self):
        self.assertNotEqual(self.read("ingress: [").returncode, 0)


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class DirectHelmInstall(unittest.TestCase):
    """`helm install -f values-eks.yaml` without install.sh. The guard asks the cluster whether it is a live one, which
    helm template cannot, so the chart is rendered from a copy where that question is answered yes."""

    @classmethod
    def setUpClass(cls):
        chart = ROOT / "deployment/helm/pipeshub-ai"
        subprocess.run(["helm", "dependency", "build", str(chart)], check=True, capture_output=True)
        cls.tmp = Path(tempfile.mkdtemp())
        cls.addClassCleanup(shutil.rmtree, cls.tmp, ignore_errors=True)
        cls.plain, cls.live = chart, cls.tmp / "chart"
        shutil.copytree(chart, cls.live)
        template = cls.live / "templates/ingress.yaml"
        question = 'lookup "v1" "Namespace" "" "default"'
        text = template.read_text()
        assert question in text, "the guard of templates/ingress.yaml is gone"
        template.write_text(text.replace(question, 'dict "kind" "Namespace"'))

    def render(self, chart, *args):
        return subprocess.run(
            ["helm", "template", "pipeshub-ai", str(chart), "-f", str(chart / "values-eks.yaml"),
             "--set", "secretManagement.existingSecrets.enabled=true",
             "--set", "secretManagement.existingSecrets.appSecretName=pipeshub-ai-secrets",
             "--set", "config.frontendPublicUrl=https://" + DOMAIN, "--set", "config.allowedOrigins=https://" + DOMAIN,
             "--set", "ingress.hosts[0].host=" + DOMAIN, "--set", "ingress.hosts[0].paths[0].path=/", *args],
            capture_output=True, text=True, timeout=300)

    def test_a_first_install_without_ranges_is_refused(self):
        result = self.render(self.live)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("inbound-cidrs", result.stderr)

    def test_ranges_an_internal_scheme_or_no_ingress_pass(self):
        for args in (["--set-string", INBOUND + "203.0.113.0/24"], ["--set", "ingress.enabled=false"],
                     ["-f", str(self.live / "values-eks-single-az.yaml")]):
            with self.subTest(args):
                result = self.render(self.live, *args)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_an_upgrade_and_an_offline_render_are_not_refused(self):
        for chart, args in ((self.live, ["--is-upgrade"]), (self.plain, [])):
            with self.subTest(args):
                result = self.render(chart, *args)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("kind: Ingress", result.stdout)


if __name__ == "__main__":
    unittest.main()
