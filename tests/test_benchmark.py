import io
import json
import os
import unittest
from contextlib import redirect_stdout
from pathlib import Path

import queue_db
from scripts import benchmark


class TestBenchmark(unittest.TestCase):
    def test_estimate_tokens(self) -> None:
        self.assertEqual(benchmark.estimate_tokens(""), 0)
        self.assertEqual(benchmark.estimate_tokens("abcd"), 1)
        self.assertEqual(benchmark.estimate_tokens("a" * 400), 100)

    def test_benchmark_compactor_saves_tokens_and_preserves_db_env(self) -> None:
        prev_env = os.environ.get("QUEUE_DB_PATH")
        prev_db_path = queue_db.DB_PATH

        res = benchmark.benchmark_compactor(
            turns=20,
            compact_every=5,
            memory_max_chars=2000,
        )

        self.assertEqual(os.environ.get("QUEUE_DB_PATH"), prev_env)
        self.assertEqual(queue_db.DB_PATH, prev_db_path)

        self.assertIn(res["compaction_runs"], (3, 4))
        self.assertGreater(res["compaction_overhead_tokens"], 0)
        self.assertGreater(res["net_tokens_saved"], 0)
        self.assertGreater(res["net_savings_pct"], 30.0)
        self.assertLess(res["peak_turn_compacted_tokens"], res["peak_turn_baseline_tokens"])
        self.assertIsInstance(res["breakeven_turn"], int)
        self.assertGreaterEqual(res["breakeven_turn"], 1)
        self.assertLessEqual(res["final_memory_chars"], 2000)

    def test_benchmark_router_zero_routing_tokens_and_cost_savings(self) -> None:
        res = benchmark.benchmark_router()

        self.assertEqual(res["routing_tokens_spent"], 0)
        self.assertGreaterEqual(res["total_prompts"], 20)
        self.assertEqual(res["accuracy_pct"], 100.0)
        self.assertEqual(res["misclassifications"], [])
        for tier in ("simple", "medium", "hard", "orchestrator"):
            self.assertGreater(res["tier_counts"].get(tier, 0), 0)
        self.assertGreater(res["savings_vs_always_hard_pct"], 0.0)
        self.assertGreater(res["savings_vs_always_orchestrator_pct"], 30.0)
        mix = res["realistic_dev_mix"]
        self.assertGreater(mix["savings_vs_always_hard_pct"], 30.0)
        self.assertGreater(mix["savings_vs_always_orchestrator_pct"], 50.0)

    def test_benchmark_compaction_recall_three_passes(self) -> None:
        prev_env = os.environ.get("QUEUE_DB_PATH")
        prev_db_path = queue_db.DB_PATH

        res = benchmark.benchmark_compaction_recall(passes=3, memory_max_chars=2000)

        self.assertEqual(os.environ.get("QUEUE_DB_PATH"), prev_env)
        self.assertEqual(queue_db.DB_PATH, prev_db_path)

        self.assertEqual(res["passes"], 3)
        self.assertGreaterEqual(res["seeded_facts"], 6)
        self.assertEqual(res["recall_pct"], 100.0)
        self.assertEqual(res["missing_facts"], [])
        self.assertEqual(res["final_memory_version"], 3)
        self.assertLessEqual(res["final_memory_chars"], 2000)

    def test_benchmark_combined_saves_raw_and_weighted_tokens(self) -> None:
        prev_env = os.environ.get("QUEUE_DB_PATH")
        prev_db_path = queue_db.DB_PATH

        res = benchmark.benchmark_combined(
            turns=20,
            compact_every=5,
            memory_max_chars=2000,
        )

        self.assertEqual(os.environ.get("QUEUE_DB_PATH"), prev_env)
        self.assertEqual(queue_db.DB_PATH, prev_db_path)

        self.assertGreater(res["raw_tokens_saved"], 0)
        self.assertGreater(res["raw_savings_pct"], 30.0)
        self.assertGreater(res["weighted_tokens_saved"], 0)
        self.assertGreater(res["weighted_savings_pct"], 50.0)
        self.assertGreater(res["tier_counts"]["orchestrator"], 0)

    def test_cli_json_and_text_output(self) -> None:
        buf_json = io.StringIO()
        with redirect_stdout(buf_json):
            rc_json = benchmark.main(["--turns", "12", "--compact-every", "4", "--json"])
        self.assertEqual(rc_json, 0)
        payload = json.loads(buf_json.getvalue())
        for key in ("assumptions", "compactor", "router", "combined", "recall"):
            self.assertIn(key, payload)

        buf_text = io.StringIO()
        with redirect_stdout(buf_text):
            rc_text = benchmark.main(["--turns", "12", "--compact-every", "4"])
        self.assertEqual(rc_text, 0)
        text = buf_text.getvalue()
        self.assertIn("Compactor", text)
        self.assertIn("Router", text)
        self.assertIn("Combined", text)
        self.assertIn("Recall", text)


if __name__ == "__main__":
    unittest.main()
