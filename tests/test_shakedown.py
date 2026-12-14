import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from hopt import executor, loop, shakedown, verification
from tests.test_verification import PREPARED


class VerticalTests(unittest.TestCase):
    def test_rejected_candidate_can_finish_wiring_without_another_discovery_or_executor(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package = root / "package"
            package.mkdir()
            (package / "result.json").write_text(json.dumps(PREPARED))
            evidence = root / "capture.json"
            evidence.write_text("{}")
            manifest = root / "vertical/manifest.json"
            manifest.parent.mkdir()
            manifest.write_text(json.dumps({"repo": str(root), "package": str(package),
                "agent": {"cli": "codex", "model": "gpt-6.1-sol", "effort": "high", "isolate": True},
                "harness": "h", "language": "Python", "tag": "vertical", "diagnostic_evidence": str(evidence),
                "minimum_free_bytes": 1, "api_total_usd": 5,
                "finding": {"title": "candidate", "mechanism": "cache"}}))
            report = {"status": "rejected", "reason_kind": "saving", "measurement": {"saving_pct": -5},
                      "review": None, "wire_format": "anthropic-messages"}
            schemas = []

            def ask(cli, prompt, schema, *args, **kwargs):
                schemas.append(schema)
                self.assertEqual(kwargs["model"], "gpt-6.1-sol")
                self.assertEqual(kwargs["effort"], "high")
                if schema is verification.REVIEW_SCHEMA:
                    return {"verdict": "not supported", "why": "negative", "conditions": "", "issues": [],
                            "scenario_fair": True, "next_experiment": {"kind": "scenario", "goal": "check"}}
                if schema is loop.SYNTHESIZE_SCHEMA:
                    return {"actions": [{"goal": "check cold", "kind": "scenario", "rationale": "negative"}],
                            "consumed": ["R1"]}
                if schema is loop.SELECT_SCHEMA:
                    consumed = ["R2 question supplied in prompt"] if Path(args[0]).name == "selector" else ["R2"]
                    return {"ranking": [{"id": "R2"}], "consumed": consumed, "choices": ["R2"]}
                raise AssertionError("Unexpected agent role")

            proxy = SimpleNamespace(token="session-token", measured_post=lambda: None)
            with patch.object(shakedown.containers, "start", return_value="container"), \
                 patch.object(shakedown.containers, "stop"), \
                 patch.object(shakedown.containers, "_docker", return_value=SimpleNamespace(stdout="input-access-ok")), \
                 patch.object(shakedown.meter, "Meter") as meter, \
                 patch.object(shakedown.meter, "spent", return_value=.54), \
                 patch.object(shakedown.verification, "check_package", return_value=report), \
                 patch.object(shakedown.agents, "ask", side_effect=ask), \
                 patch.object(shakedown.agents, "tree_cost", return_value=.1), \
                 patch.object(shakedown.deps, "clone", side_effect=AssertionError("No clone expected")), \
                 patch.object(shakedown.executor, "run", side_effect=AssertionError("No new Executor expected")), \
                 patch.object(shakedown.loop, "run", side_effect=AssertionError("No investigation round expected")):
                meter.return_value.__enter__.return_value = proxy
                result = shakedown.run(manifest, "real-key-never-shown")
            self.assertTrue(result["passed"])
            self.assertEqual(result["candidate_status"], "rejected")
            self.assertEqual(schemas, [verification.REVIEW_SCHEMA, loop.SYNTHESIZE_SCHEMA,
                                       loop.SELECT_SCHEMA, loop.SELECT_SCHEMA])
            self.assertTrue(json.loads((manifest.parent / "replication-result.json").read_text())["not_applicable"])
