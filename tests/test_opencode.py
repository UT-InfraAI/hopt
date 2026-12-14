import json
import os
import subprocess
import time
from unittest.mock import patch

from hopt import agents, opencode, production, study, three_arm
from tests.helpers import BINARIES, FakeCLITestCase, init_git_repo

SCHEMA = {"type": "object", "properties": {"answer": {"type": "string"}}}


class OpenCodeTests(FakeCLITestCase):
    def test_run_validates_json_records_free_usage_and_isolates_runtime(self):
        self.set_script(result={"answer": "ok"})
        folder = self.tmp / "session"
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "not-for-opencode", "PWD": "/wrong"}):
            result = agents.ask("opencode", "task", SCHEMA, folder, self.tmp, 10, binaries=BINARIES)
        self.assertEqual(result, {"answer": "ok"})
        [call] = self.calls()
        self.assertEqual(call["pwd"], str(self.tmp))
        self.assertFalse(call["api_key_in_env"])
        self.assertIn(opencode.MODEL, call["argv"])
        self.assertIn("--standalone", call["argv"])
        self.assertNotIn("--session", call["argv"])
        self.assertEqual(agents.session_cost(folder), 0)
        self.assertIn("tokens", three_arm.read(folder / "usage.json")["step_usage"][0])
        cfg = three_arm.read(folder / "opencode/config/opencode/opencode.json")
        self.assertEqual(cfg["providers"]["opencode"]["models"]["deepseek-v4.1-flash-free"]["limit"]["context"], 512000)
        rules = cfg["agents"]["hopt"]["permissions"]
        self.assertFalse(any(r["action"] in ("shell", "edit", "subagent") and r["effect"] == "allow" for r in rules))
        self.assertEqual(agents.tree_cost(self.tmp), 0)

    def test_quota_error_is_recorded_without_retry_or_paid_fallback(self):
        self.set_script(exit=1, early_events=[{"type": "error", "error": {"type": "provider.quota", "status": 429,
                                                                          "message": "Free usage limit reached"}}])
        with patch("hopt.agents._sleep") as sleep, self.assertRaises(agents.AgentProcessError):
            agents.ask("opencode", "task", SCHEMA, self.tmp / "s", self.tmp, 10, binaries=BINARIES)
        sleep.assert_not_called()
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(agents.session_cost(self.tmp / "s"), 0)
        self.assertFalse((self.tmp / "s/result.json").exists())

    def test_nemotron_keeps_catalog_limits_and_records_actual_model(self):
        self.set_script(result={"answer": "ok"}, omit_finish=True)
        folder = self.tmp / "nemotron"
        model = "opencode/nemotron-3.5-lightning-free"
        agents.ask("opencode", "task", SCHEMA, folder, self.tmp, 10, binaries=BINARIES, model=model)
        self.assertEqual(three_arm.read(folder / "usage.json")["model"], model)
        self.assertNotIn("providers", three_arm.read(folder / "opencode/config/opencode/opencode.json"))

    def test_incomplete_usage_is_unknown_and_successful_text_still_requires_schema(self):
        folder = self.tmp / "partial"
        folder.mkdir()
        (folder / "events.jsonl").write_text(json.dumps({"type": "step_start", "part": {"messageID": "m"}}))
        self.assertIsNone(opencode.usage(folder, final=True)["total_cost_usd"])
        self.set_script(result={"wrong": 1})
        with self.assertRaises(ValueError):
            agents.ask("opencode", "task", SCHEMA, self.tmp / "bad", self.tmp, 10, binaries=BINARIES)
        self.assertFalse((self.tmp / "bad/result.json").exists())

    def test_free_sessions_still_obey_the_wall_deadline(self):
        policy = self.tmp / "policy.json"
        three_arm.save(policy, {"deadline": time.time() - 1, "proxy_admission_usd": 300, "sessions": []})
        with self.assertRaises(production.ProductionStop):
            agents.ask("opencode", "task", SCHEMA, self.tmp / "s", self.tmp, 10, binaries=BINARIES, production=policy)
        self.assertEqual(self.calls(), [])

    def test_paid_model_or_unmapped_effort_is_rejected(self):
        for option in ({"model": "opencode/deepseek-v4.1-flash"}, {"effort": "high"}):
            with self.assertRaises(ValueError):
                agents.ask("opencode", "task", SCHEMA, self.tmp / "s", self.tmp, 10, binaries=BINARIES, **option)
        self.assertEqual(self.calls(), [])

    def test_go_uses_only_go_provider_and_imports_auth_once_for_shared_session(self):
        state = self.tmp / "go-state"
        with patch("hopt.opencode.import_console_auth") as auth:
            for name in ("first", "second"):
                folder = self.tmp / name
                folder.mkdir()
                command, env, _ = opencode.prepare(folder, self.tmp, SCHEMA, opencode.GO_MODEL,
                    None, None, [], state, "same-session", None, "opencode")
                self.assertIn(opencode.GO_MODEL, command)
                cfg = three_arm.read(folder / "opencode/config/opencode/opencode.json")
                self.assertEqual([p["resource"] for p in cfg["policies"]
                                  if p["action"] == "provider.use" and p["effect"] == "allow"], ["opencode-go"])
                self.assertEqual(cfg["providers"]["opencode-go"]["models"]
                                 ["deepseek-v4.1-flash"]["limit"]["context"], 512000)
            auth.assert_called_once()
        self.assertEqual(state.stat().st_mode & 0o777, 0o700)

    def test_go_auth_transfers_active_credential_without_logging_secrets(self):
        active = {"active": True, "value": {"access": "private-token"}}
        exported = subprocess.CompletedProcess([], 0, json.dumps([active, {"active": False}]), "")
        with patch("hopt.opencode.subprocess.run", side_effect=[exported, subprocess.CompletedProcess([], 0)]) as run:
            opencode.import_console_auth("opencode", {"XDG_DATA_HOME": "private"}, self.tmp)
        self.assertEqual(json.loads(run.call_args.kwargs["input"]), [active])
        self.assertNotIn("private-token", str(run.call_args.args))
        self.assertTrue(run.call_args.kwargs["capture_output"])
        with patch("hopt.opencode.subprocess.run", side_effect=subprocess.CalledProcessError(1, [], stderr="private-token")):
            with self.assertRaisesRegex(ValueError, "Could not import") as error:
                opencode.import_console_auth("opencode", {}, self.tmp)
            self.assertNotIn("private-token", str(error.exception))

    def test_executor_permissions_keep_local_edits_and_named_container_only(self):
        folder = self.tmp / "permissions"
        folder.mkdir()
        _, _, _ = opencode.prepare(folder, self.tmp, SCHEMA, opencode.MODEL, "Read,Edit,Write,Bash",
            "Read,Edit(./**),Write(./**),Bash(docker exec hopt-test *)", [], None, None, None, "opencode")
        cfg = three_arm.read(folder / "opencode/config/opencode/opencode.json")
        rules = cfg["agents"]["hopt"]["permissions"]
        self.assertIn({"action": "edit", "resource": "**", "effect": "allow"}, rules)
        self.assertIn({"action": "shell", "resource": "docker exec hopt-test *", "effect": "allow"}, rules)
        self.assertNotIn({"action": "shell", "resource": "*", "effect": "allow"}, rules)

    def test_isolation_preserves_github_config_for_selector(self):
        folder = self.tmp / "github"
        folder.mkdir()
        for config in ({"GH_CONFIG_DIR": "/existing/gh"}, {"XDG_CONFIG_HOME": "/existing/config"}):
            with patch.dict(os.environ, config, clear=True):
                _, env, _ = opencode.prepare(folder, self.tmp, SCHEMA, opencode.MODEL, None, None,
                                             [], None, None, None, "opencode")
            self.assertEqual(env["GH_CONFIG_DIR"], config.get("GH_CONFIG_DIR", "/existing/config/gh"))
            self.assertNotEqual(env["XDG_CONFIG_HOME"], config.get("XDG_CONFIG_HOME"))

    def test_independent_workers_do_not_share_sqlite_store(self):
        shared = self.tmp / "study-state"
        homes = []
        for i in range(3):
            folder = self.tmp / f"worker{i}"
            folder.mkdir()
            _, env, _ = opencode.prepare(folder, self.tmp, SCHEMA, opencode.MODEL, None, None,
                                         [], shared, None, None, "opencode")
            homes.append(env["XDG_DATA_HOME"])
        self.assertEqual(len(set(homes)), 3)
        folder = self.tmp / "discovery"
        folder.mkdir()
        _, env, _ = opencode.prepare(folder, self.tmp, SCHEMA, opencode.MODEL, None, None,
                                     [], shared, "discovery-alias", None, "opencode")
        self.assertEqual(env["XDG_DATA_HOME"], str(shared / "data"))

    def test_toy_pilot_runner_with_fake_cli(self):
        self.set_script(result={"mechanism": "volatile system prefix", "evidence": "request.py:4",
                                "suggested_change": "move volatile context"})
        ask = agents.ask
        with patch("hopt.agents.ask", side_effect=lambda *a, **kw: ask(*a, binaries=BINARIES, **kw)):
            self.assertEqual(opencode.main(["--out", str(self.tmp / "pilot")]), 0)
        self.assertTrue((self.tmp / "pilot/agent/result.json").exists())
        self.assertEqual(len(self.calls()), 1)

    def test_study_a_uses_the_discovery_session_and_shared_private_store(self):
        root = self.tmp / "study"
        workspace = self.tmp / "workspace"
        repo = init_git_repo(workspace / "repo")
        cfg = {"root": str(root), "repo": str(repo), "language": "Python", "agent": {"cli": "opencode"}}
        three_arm.save(root / "discovery/stage.json", {"spent": {"sub": 0, "api": 0}, "elapsed_seconds": 10,
                                                       "session_id": "shared-id"})
        three_arm.save(root / "discovery/session/run.json", {"workspace": str(workspace), "repo": str(repo)})
        three_arm.save(root / "discovery/session-id.json", {"tag": "probe"})
        three_arm.save(root / "packet/discovery.json", {"findings": []})
        from tests.test_study import bind_packet
        bind_packet(root)
        import hashlib
        three_arm.save(root / "opencode-state/sessions" / (hashlib.sha256(b"shared-id").hexdigest() + ".json"),
                       {"id": "ses_cli_created"})
        self.set_script(result={"done": True, "items": [], "notes": "done"})
        with patch("hopt.containers.start"), patch("hopt.containers.stop"):
            study.stage_a(cfg, "fake-key", binaries=BINARIES)
        [call] = self.calls()
        self.assertEqual(call["argv"][call["argv"].index("--session") + 1], "ses_cli_created")
        self.assertEqual(study.production_agent(cfg)["opencode_state"], str(root / "opencode-state"))
        self.assertEqual(study.AGENT["cli"], "claude")

    def test_export_recovers_missing_finish_and_resume_counts_only_current_messages(self):
        self.set_script(results=[{"answer": "first"}, {"answer": "second"}], omit_finish=True, cost=0.25)
        state = self.tmp / "state"
        first, second = self.tmp / "first", self.tmp / "second"
        agents.ask("opencode", "first", SCHEMA, first, self.tmp, 10, binaries=BINARIES,
                   opencode_state=state, session_id="discovery-uuid")
        answer = agents.ask("opencode", "second", SCHEMA, second, self.tmp, 10, binaries=BINARIES,
                            opencode_state=state, resume="discovery-uuid")
        self.assertEqual(answer, {"answer": "second"})
        self.assertEqual(agents.session_cost(first), 0.25)
        self.assertEqual(agents.session_cost(second), 0.25)
        self.assertEqual(three_arm.read(second / "usage.json")["steps"], 1)
        calls = self.calls()
        self.assertNotIn("--session", calls[0]["argv"])
        self.assertIn("ses_fixture", calls[1]["argv"])

    def test_failed_export_keeps_usage_unknown_and_missing_resume_is_not_recreated(self):
        self.set_script(result={"answer": "ok"}, omit_finish=True, export_error=True)
        folder = self.tmp / "s"
        with self.assertRaisesRegex(ValueError, "completed final answer"):
            agents.ask("opencode", "task", SCHEMA, folder, self.tmp, 10, binaries=BINARIES)
        self.assertIsNone(three_arm.read(folder / "usage.json")["total_cost_usd"])
        with self.assertRaisesRegex(ValueError, "no saved CLI session ID"):
            agents.ask("opencode", "task", SCHEMA, self.tmp / "resume", self.tmp, 10,
                       binaries=BINARIES, resume="missing")
        self.assertEqual(len(self.calls()), 1)
