import json
import os
import subprocess
import time
import unittest
from unittest.mock import patch

import router


class TestRouter(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = router.RouterConfig(enabled=True, llm_fallback=False)

    def test_simple_tier_en_and_ro_including_cs_definitions(self) -> None:
        prompts = [
            "Explain in one sentence what a mutex is.",
            "Explica pe scurt ce este un deadlock.",
            "Ce este o functie recursiva?",
            "Reply with exactly: ROUTER_OK",
            "Define semaphore briefly.",
        ]
        for prompt in prompts:
            with self.subTest(prompt=prompt):
                decision = router.route_task(prompt, router_config=self.cfg)
                self.assertEqual(decision.tier, "simple")
                self.assertEqual(decision.model, router.DEFAULT_TIER_MODELS["simple"])

    def test_medium_tier_en_and_ro(self) -> None:
        prompts = [
            "Write a Python function to parse CSV files into dicts.",
            "Scrie un script Python care filtreaza loguri.",
            "Create a Dockerfile for this FastAPI app.",
            "Fix this bug in my SQL query.",
        ]
        for prompt in prompts:
            with self.subTest(prompt=prompt):
                decision = router.route_task(prompt, router_config=self.cfg)
                self.assertEqual(decision.tier, "medium")
                self.assertEqual(decision.model, router.DEFAULT_TIER_MODELS["medium"])

    def test_hard_tier_en_and_ro(self) -> None:
        prompts = [
            "Debug a subtle race condition causing intermittent deadlocks in our thread pool.",
            "Audit de securitate pentru endpoint-ul de login si XSS.",
            "Optimize the time complexity of this graph algorithm.",
            "```python\nTraceback (most recent call last):\nKeyError: 'id'\n```",
        ]
        for prompt in prompts:
            with self.subTest(prompt=prompt):
                decision = router.route_task(prompt, router_config=self.cfg)
                self.assertEqual(decision.tier, "hard")
                self.assertEqual(decision.model, router.DEFAULT_TIER_MODELS["hard"])

    def test_orchestrator_tier_en_and_ro(self) -> None:
        decision_en = router.route_task(
            "Refactor the authentication module across all files and add unit tests",
            workdir=".",
            router_config=self.cfg,
        )
        self.assertEqual(decision_en.tier, "orchestrator")
        self.assertEqual(decision_en.model, router.DEFAULT_TIER_MODELS["orchestrator"])

        decision_ro = router.route_task(
            "Refactoreaza toate fisierele din proiect si adauga teste.",
            router_config=self.cfg,
        )
        self.assertEqual(decision_ro.tier, "orchestrator")
        self.assertEqual(decision_ro.model, router.DEFAULT_TIER_MODELS["orchestrator"])

    def test_aliases_and_case_insensitivity(self) -> None:
        expected = {
            "hydrogen": "gemini-4-hydrogen-low",
            "HELIUM": "gemini-helium-medium",
            "Carbon": "gemini-4-carbon-medium",
            "neon": "gemini-4-neon-high",
            "orchestrator": "gemini-pro-orchestrator-neon",
            "orchestrator-neon": "gemini-pro-orchestrator-neon",
            "orchestrator-carbon": "gemini-pro-orchestrator",
            "sonnet": "claude-sonnet-5-5-medium",
            "opus": "claude-opus-5-5-high",
        }
        for alias, model_id in expected.items():
            with self.subTest(alias=alias):
                decision = router.route_task("hi", requested_model=alias, router_config=self.cfg)
                self.assertEqual(decision.tier, "explicit")
                self.assertEqual(decision.model, model_id)

    def test_override_precedence(self) -> None:
        # Explicit task model wins over everything.
        d1 = router.route_task(
            "hi",
            requested_model="custom-model-id",
            worker_model="neon",
            router_config=self.cfg,
        )
        self.assertEqual(d1.model, "custom-model-id")

        # Task model="auto" overrides pinned worker model and disabled router.
        cfg_off = router.RouterConfig(enabled=False)
        d2 = router.route_task(
            "Reply with exactly: OK",
            requested_model="auto",
            worker_model="neon",
            router_config=cfg_off,
        )
        self.assertEqual(d2.tier, "simple")
        self.assertEqual(d2.model, router.DEFAULT_TIER_MODELS["simple"])

        # Worker pinned model wins when task omits model.
        d3 = router.route_task("hi", worker_model="carbon", router_config=self.cfg)
        self.assertEqual(d3.model, "gemini-4-carbon-medium")
        self.assertEqual(d3.reason, "worker:alias:carbon")

        # Disabled router with no pinned model returns None (CLI default).
        d4 = router.route_task("hi", router_config=cfg_off)
        self.assertIsNone(d4.model)
        self.assertEqual(d4.tier, "default")

    def test_config_from_env_handles_empty_timeout_and_overrides(self) -> None:
        with patch.dict(
            os.environ,
            {
                "WORKER_SMART_ROUTER": "0",
                "ROUTER_MODEL_SIMPLE": "custom-simple",
                "ROUTER_CLASSIFIER_TIMEOUT": "",
                "ROUTER_LLM_FALLBACK": "1",
            },
            clear=False,
        ):
            cfg = router.RouterConfig.from_env()
        self.assertFalse(cfg.enabled)
        self.assertEqual(cfg.model_simple, "custom-simple")
        self.assertEqual(cfg.classifier_timeout, 20)
        self.assertTrue(cfg.llm_fallback)

    def test_llm_fallback_valid_fenced_invalid_and_error(self) -> None:
        cfg_llm = router.RouterConfig(enabled=True, llm_fallback=True)
        # Ambiguous prompt (101..160 chars, no keywords) triggers low confidence -> Stage 2.
        ambiguous = "Please look at this general question carefully and give me your honest perspective on how we should proceed next with it."
        tier, conf, _ = router.classify_heuristic(ambiguous)
        self.assertEqual(conf, "low", f"expected low confidence, got {tier}/{conf}")

        def make_proc(inner: str) -> subprocess.CompletedProcess[str]:
            outer = json.dumps({"status": "SUCCESS", "response": inner})
            return subprocess.CompletedProcess(args=["agy"], returncode=0, stdout=outer, stderr="")

        with patch(
            "router.subprocess.run",
            return_value=make_proc('{"tier": "hard", "reason": "needs deep analysis"}'),
        ) as mock_run:
            d_ok = router.route_task(ambiguous, router_config=cfg_llm, agy_bin="agy.exe")
        mock_run.assert_called_once()
        self.assertTrue(d_ok.used_llm)
        self.assertEqual(d_ok.tier, "hard")
        self.assertIn("auto:hard:llm", d_ok.reason)

        fence = "```"
        fenced = f"{fence}json\n" + '{"tier": "orchestrator", "reason": "multi-step"}\n' + fence
        with patch("router.subprocess.run", return_value=make_proc(fenced)):
            d_fenced = router.route_task(ambiguous, router_config=cfg_llm, agy_bin="agy.exe")
        self.assertTrue(d_fenced.used_llm)
        self.assertEqual(d_fenced.tier, "orchestrator")

        with patch("router.subprocess.run", return_value=make_proc('{"tier": "bogus"}')):
            d_invalid = router.route_task(ambiguous, router_config=cfg_llm, agy_bin="agy.exe")
        self.assertFalse(d_invalid.used_llm)
        self.assertEqual(d_invalid.tier, tier)

        with patch("router.subprocess.run", side_effect=OSError("boom")):
            d_err = router.route_task(ambiguous, router_config=cfg_llm, agy_bin="agy.exe")
        self.assertFalse(d_err.used_llm)
        self.assertEqual(d_err.tier, tier)

    def test_ml_rl_and_systems_prompts_route_to_hard(self) -> None:
        prompts = [
            "fa mi o retea CNN care sa faca un flappy bird in gymnasium bazat pe qlearning ca sa castige",
            "Build me a DQN agent in PyTorch for Gymnasium CartPole with replay buffer",
            "Train a PPO reinforcement learning agent with a custom neural network",
            "Implement a small bytecode interpreter and compiler in Rust",
            "Design a Raft consensus algorithm for a distributed key-value store",
        ]
        for prompt in prompts:
            with self.subTest(prompt=prompt):
                decision = router.route_task(prompt, router_config=self.cfg)
                self.assertEqual(decision.tier, "hard")
                self.assertEqual(decision.model, router.DEFAULT_TIER_MODELS["hard"])

    def test_short_ml_definitions_stay_simple(self) -> None:
        prompts = [
            "What is a CNN?",
            "Ce este DQN pe scurt?",
            "Explica intr-o propozitie ce este backpropagation.",
        ]
        for prompt in prompts:
            with self.subTest(prompt=prompt):
                decision = router.route_task(prompt, router_config=self.cfg)
                self.assertEqual(decision.tier, "simple")

    def test_short_tech_definitions_route_to_simple_and_fast_lane(self) -> None:
        simple_prompts = [
            "Ce inseamna WAL mode in SQLite?",
            "What is FastAPI?",
            "Ce este PostgreSQL pe scurt?",
        ]
        for prompt in simple_prompts:
            with self.subTest(simple_prompt=prompt):
                decision = router.route_task(prompt, router_config=self.cfg)
                self.assertEqual(decision.tier, "simple")
                self.assertEqual(router.infer_task_lane(decision.tier), "fast")

        medium_prompts = [
            "Fix this bug in my SQLite pagination query.",
            "Compare FastAPI vs Flask for a small REST API.",
        ]
        for prompt in medium_prompts:
            with self.subTest(medium_prompt=prompt):
                decision = router.route_task(prompt, router_config=self.cfg)
                self.assertEqual(decision.tier, "medium")

    def test_workdir_alone_does_not_bump_informational_or_web_queries_to_medium(self) -> None:
        simple_with_workdir = [
            "Cauta pe net ultimele stiri despre NVIDIA si da-mi linkuri",
            "Search the web for Python 3.13 release notes and give me the URL",
            "Cat costa un bilet de tren Bucuresti - Brasov?",
            "Ce inseamna WAL mode in SQLite?",
            "Check docs.python.org for asyncio release notes",
            "Vreau sa mi cauti un deal bun pentru rtx 5080 in romania",
            "Vreau sa imi cauti un deal bun pentru RTX 5080 in Romania la magazine de incredere cu pret actualizat si link direct",
            "Find me a good deal for an RTX 5080 in Romania with verified links and current VAT",
        ]
        for prompt in simple_with_workdir:
            with self.subTest(simple_prompt=prompt):
                decision = router.route_task(prompt, workdir=".", router_config=self.cfg)
                self.assertEqual(decision.tier, "simple")
                self.assertEqual(router.infer_task_lane(decision.tier), "fast")

        medium_with_workdir = [
            "Update app.ts",
            "Inspect router.py",
            "What does worker.py do?",
            "Run the tests",
            "Fix the handler in main.py",
            "Cauta in router.py unde e bug-ul",
        ]
        for prompt in medium_with_workdir:
            with self.subTest(medium_prompt=prompt):
                decision = router.route_task(prompt, workdir=".", router_config=self.cfg)
                self.assertEqual(decision.tier, "medium")

        orch_decision = router.route_task("Refactor auth", workdir=".", router_config=self.cfg)
        self.assertEqual(orch_decision.tier, "orchestrator")

    def test_colloquial_ro_and_en_creation_routes_to_medium(self) -> None:
        prompts = [
            "fa mi un script care sorteaza fisierele dupa extensie",
            "fă-mi un bot simplu care trimite notificari",
            "make me a CLI tool that converts CSV to JSON",
            "build me a REST API for todos",
        ]
        for prompt in prompts:
            with self.subTest(prompt=prompt):
                decision = router.route_task(prompt, router_config=self.cfg)
                self.assertEqual(decision.tier, "medium")

    def test_unrecognized_medium_length_prompt_does_not_undershoot_to_simple(self) -> None:
        prompt = "Please look at this general question carefully and give me your honest perspective on how we should proceed next with it."
        decision = router.route_task(prompt, router_config=self.cfg)
        self.assertEqual(decision.tier, "medium")
        self.assertEqual(decision.confidence, "low")

    def test_orchestrator_heuristic_linear_time_no_catastrophic_backtracking(self) -> None:
        adversarial = "implement x and " * 1000
        start = time.perf_counter()
        router.classify_heuristic(adversarial)
        elapsed = time.perf_counter() - start
        self.assertLess(elapsed, 0.2, f"Heuristic took too long: {elapsed:.3f}s")

        self.assertEqual(
            router.route_task("implement auth and add tests", router_config=self.cfg).tier,
            "orchestrator",
        )
        self.assertEqual(
            router.route_task("plan and implement the queue", router_config=self.cfg).tier,
            "orchestrator",
        )

    def test_short_explicit_multifile_routes_to_orchestrator_not_simple(self) -> None:
        self.assertEqual(
            router.route_task("Do a repo-wide cleanup", router_config=self.cfg).tier,
            "orchestrator",
        )
        self.assertEqual(
            router.route_task("Refactor auth", router_config=self.cfg).tier,
            "orchestrator",
        )
        self.assertEqual(
            router.route_task("What is microservices architecture?", router_config=self.cfg).tier,
            "simple",
        )

    def test_extract_json_object_handles_deep_nesting_recursion_error(self) -> None:
        deep_arr = "[" * 5000 + "]" * 5000
        deep_obj = "{" * 5000 + "}" * 5000
        self.assertIsNone(router._extract_json_object(deep_arr))
        self.assertIsNone(router._extract_json_object(deep_obj))

        outer = json.dumps({"status": "SUCCESS", "response": deep_obj})
        proc = subprocess.CompletedProcess(args=["agy"], returncode=0, stdout=outer, stderr="")
        with patch("router.subprocess.run", return_value=proc):
            self.assertIsNone(router.classify_with_llm("test", "agy.exe", self.cfg))


if __name__ == "__main__":
    unittest.main()
