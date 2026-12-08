"""Stamping on the directory layout: designs/<slug>/state.json."""

import json
import os
import subprocess
import sys
import tempfile
import unittest

MODULE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, MODULE_DIR)

import sdlc_check as flow  # noqa: E402


def git(repo, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    return subprocess.run(["git", "-C", repo, *args], check=True, env=env,
                          capture_output=True, text=True).stdout.strip()



class StampLayoutTest(unittest.TestCase):
    def test_stamp_writes_state_json_beside_a_directory_design(self):
        with tempfile.TemporaryDirectory() as base:
            state = os.path.join(base, "state")
            code = os.path.join(base, "code")
            for path in (state, code):
                os.makedirs(path)
            with open(os.path.join(code, "app.py"), "w") as handle:
                handle.write("PORT = 8080\n")
            git(code, "init", "-q")
            git(code, "add", "-A")
            git(code, "commit", "-qm", "baseline")
            design = os.path.join(state, "designs", "svc", "design.md")
            os.makedirs(os.path.dirname(design))
            with open(os.path.join(state, "flow.toml"), "w") as handle:
                handle.write('[repos]\ncode = "../code"\n')
            with open(design, "w") as handle:
                handle.write("\n".join([
                    "+++", 'title = "Service"', 'state = "current"',
                    'scope = ["code:**"]', "", "[[claims]]", 'id="C1"',
                    'text = "port"',
                    'check = { kind = "file", path = "code:app.py" }',
                    "+++", "", "Body.", ""]))
            git(state, "init", "-q")
            git(state, "add", "-A")
            git(state, "commit", "-qm", "state")
            cfg = flow.config(state)
            nodes, _ = flow.load(state)
            found, _ = flow.dream(state, cfg, nodes)
            stamped, why = flow.stamp(state, cfg, nodes,
                                      flow.verify(state, cfg, nodes), found)
            self.assertEqual((stamped, why), (["design:svc"], []))
            with open(os.path.join(state, "designs", "svc", "state.json")) as handle:
                verified = json.load(handle)["verified"]
            self.assertEqual(verified["commits"],
                             {"code": git(code, "rev-parse", "HEAD")})




class StampSafetyTest(unittest.TestCase):
    def test_a_dirty_scope_repo_is_not_stamped(self):
        with tempfile.TemporaryDirectory() as base:
            state = os.path.join(base, "state")
            code = os.path.join(base, "code")
            for path in (state, code):
                os.makedirs(path)
            with open(os.path.join(code, "app.py"), "w") as handle:
                handle.write("PORT = 8080\n")
            git(code, "init", "-q")
            git(code, "add", "-A")
            git(code, "commit", "-qm", "baseline")
            design = os.path.join(state, "designs", "svc", "design.md")
            os.makedirs(os.path.dirname(design))
            with open(os.path.join(state, "flow.toml"), "w") as handle:
                handle.write('[repos]\ncode = "../code"\n')
            with open(design, "w") as handle:
                handle.write("\n".join([
                    "+++", 'title = "Service"', 'state = "current"',
                    'scope = ["code:**"]', "", "[[claims]]", 'id="C1"',
                    'text = "port"',
                    'check = { kind = "file", path = "code:app.py" }',
                    "+++", "", "Body.", ""]))
            git(state, "init", "-q")
            git(state, "add", "-A")
            git(state, "commit", "-qm", "state")
            with open(os.path.join(code, "app.py"), "a") as handle:
                handle.write("PORT = 9090\n")
            cfg = flow.config(state)
            nodes, _ = flow.load(state)
            found, _ = flow.dream(state, cfg, nodes)
            stamped, why = flow.stamp(state, cfg, nodes,
                                      flow.verify(state, cfg, nodes), found)
            self.assertEqual(stamped, [])
            self.assertTrue(any("uncommitted" in reason for reason in why), why)

    def test_a_hanging_cmd_claim_times_out(self):
        with tempfile.TemporaryDirectory() as root:
            cfg = {"repos": {}, "claims": {"cmd_timeout": 1, "cmd_allow": ["sleep"]}}
            ok, detail = flow.run_check(
                root, cfg, {"kind": "cmd", "run": "sleep 5"})
            self.assertFalse(ok)
            self.assertIn("timed out", detail)
