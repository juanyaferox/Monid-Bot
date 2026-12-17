import json
import socket
import tempfile
import unittest
from pathlib import Path

from monid_bot.config import Settings
from monid_bot.monid import MonidClient, MonidError, describe_price, estimate_price, money, run_cost_usd
from monid_bot import tools
from monid_bot.tools import MonidToolbox, tool_specs

from .fakes import GOOD_KEY, FakeMonid


class MonidClientTest(unittest.TestCase):
    def setUp(self):
        self.server = FakeMonid().__enter__()
        self.client = MonidClient(GOOD_KEY, self.server.url)
        self.client.poll_interval = 0.01

    def tearDown(self):
        self.server.__exit__(None, None, None)

    def test_discover_and_inspect(self):
        data = self.client.discover("company info", limit=100)
        self.assertEqual(data["count"], 3)
        self.assertEqual(self.server.requests[-1]["body"], {"query": "company info", "limit": 40})
        self.client.discover("x", limit=0)
        self.assertEqual(self.server.requests[-1]["body"]["limit"], 1)
        info = self.client.inspect("pdl", "/linkedin/company/enrich")
        self.assertIn("queryParams", info["input"])

    def test_sync_run_sends_max_cost_and_idempotency_key(self):
        run = self.client.run("pdl", "/linkedin/company/enrich", {"queryParams": {"website": "stripe.com"}},
                              max_cost=0.1, idempotency_key="k1")
        self.assertEqual(run["status"], "COMPLETED")
        req = self.server.runs()[-1]
        self.assertEqual(req["body"]["maxCost"], 0.1)
        self.assertEqual(req["headers"]["idempotency-key"], "k1")
        self.assertAlmostEqual(run_cost_usd(run), 0.003)

    def test_provider_404_is_a_run_not_an_error(self):
        run = self.client.run("pdl", "/linkedin/missing", {})
        self.assertEqual(run["providerResponse"]["httpStatus"], 404)
        self.assertEqual(run_cost_usd(run), 0.0)

    def test_errors_raise_with_code(self):
        with self.assertRaises(MonidError) as ctx:
            self.client.run("pdl", "/linkedin/expensive", {}, max_cost=0.1)
        self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(ctx.exception.error_code, "MAX_COST_EXCEEDED")
        with self.assertRaises(MonidError) as ctx:
            MonidClient("wrong", self.server.url).balance()
        self.assertEqual(ctx.exception.status, 401)

    def test_async_run_is_polled_to_completion(self):
        run = self.client.run("apify", "/linkedin/async", {"body": {"maxItems": 2}})
        self.assertEqual(run["status"], "READY")
        polls = []
        done = self.client.wait_for_run(run["runId"], timeout=5, on_poll=lambda r, t: polls.append(r["status"]))
        self.assertEqual(done["status"], "COMPLETED")
        self.assertEqual(polls, ["RUNNING"])
        self.assertAlmostEqual(run_cost_usd(done), 0.004)

    def test_waiting_backs_off_and_stops_at_the_timeout(self):
        run = self.client.run("apify", "/linkedin/stuck", {})
        slept, polls = [], []
        self.client.sleep = slept.append
        last = self.client.wait_for_run(run["runId"], timeout=5, initial_interval=2,
                                        on_poll=lambda r, waited: polls.append(waited))
        self.assertEqual(last["status"], "RUNNING")
        self.assertEqual(slept, [2, 3])      # 2 s, then 1.5x, cut to what is left of the 5 s
        self.assertEqual(polls, [0, 2, 5])
        slept.clear()
        self.client.wait_for_run(run["runId"], timeout=30, initial_interval=4, max_interval=6)
        self.assertEqual(slept, [4, 6, 6, 6, 6, 2])

    def test_describe_price_edge_cases(self):
        self.assertEqual(describe_price({"type": "PER_CALL", "amount": {"value": 0.5, "currency": "EUR"}}),
                         "0.5 EUR per call")
        self.assertEqual(describe_price({"type": "PER_CALL"}), "per call")
        self.assertEqual(describe_price({}), "unknown price")
        self.assertEqual(describe_price(None), "unknown price")

    def test_describe_price(self):
        self.assertEqual(describe_price({"type": "PER_CALL", "amount": {"value": 0.003, "currency": "USD"}}),
                         "0.003 USD per call")
        self.assertEqual(describe_price({"type": "PER_RESULT", "amount": {"value": 0.001, "currency": "USD"},
                                         "flatFee": {"value": 0.002, "currency": "USD"}}),
                         "0.002 USD + 0.001 USD per result")


class RetryTest(unittest.TestCase):
    def setUp(self):
        self.server = FakeMonid().__enter__()
        self.client = MonidClient(GOOD_KEY, self.server.url)

    def tearDown(self):
        self.server.__exit__(None, None, None)

    def test_rate_limits_and_server_errors_are_retried(self):
        self.server.failures["/v1/discover"] = [(429, {"Retry-After": "0.5"}), (503, {})]
        slept = []
        self.client.sleep = slept.append
        self.assertEqual(self.client.discover("x")["count"], 3)
        self.assertEqual(len([r for r in self.server.requests if r["path"] == "/v1/discover"]), 3)
        self.assertEqual(slept, [0.5, 2])  # Retry-After when given, else exponential back-off

    def test_unreachable_api_backs_off_then_fails(self):
        with socket.socket() as sock:  # a port nothing listens on
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        client = MonidClient(GOOD_KEY, f"http://127.0.0.1:{port}")
        slept = []
        client.sleep = slept.append
        with self.assertRaises(MonidError) as ctx:
            client.discover("x")
        self.assertEqual(ctx.exception.status, 0)
        self.assertIn("Could not reach", ctx.exception.message)
        self.assertEqual(slept, [1, 2])

    def test_retries_give_up(self):
        self.server.failures["/v1/discover"] = [(429, {"Retry-After": "0"})] * 3
        with self.assertRaises(MonidError) as ctx:
            self.client.discover("x")
        self.assertEqual(ctx.exception.status, 429)

    def test_runs_are_retried_only_with_an_idempotency_key(self):
        self.server.failures["/v1/run"] = [(503, {"Retry-After": "0"})]
        with self.assertRaises(MonidError) as ctx:
            self.client.run("pdl", "/linkedin/company/enrich")
        self.assertEqual(ctx.exception.status, 503)
        self.server.failures["/v1/run"] = [(503, {"Retry-After": "0"})]
        self.assertEqual(self.client.run("pdl", "/linkedin/company/enrich", idempotency_key="k")["status"], "COMPLETED")

    def test_requests_time_out(self):
        self.server.delays["/v1/discover"] = 1.0
        self.client.timeout, self.client.max_retries = 0.2, 0
        with self.assertRaises(MonidError) as ctx:
            self.client.discover("x")
        self.assertEqual(ctx.exception.status, 0)

    def test_an_error_body_with_a_status_field_is_still_an_error(self):
        with self.assertRaises(MonidError) as ctx:
            self.client.run("pdl", "/linkedin/conflict")
        self.assertEqual((ctx.exception.status, ctx.exception.message), (409, "Run conflict"))

    def test_errors_carry_the_request_id(self):
        self.server.failures["/v1/inspect"] = [(400, {"x-request-id": "req-7"})]
        with self.assertRaises(MonidError) as ctx:
            self.client.inspect("pdl", "/x")
        self.assertEqual(ctx.exception.to_dict(), {"error": "try again", "httpStatus": 400, "requestId": "req-7"})


class CostTest(unittest.TestCase):
    PER_CALL = {"type": "PER_CALL", "amount": {"value": 0.003, "currency": "USD"}}
    PER_RESULT = {"type": "PER_RESULT", "amount": {"value": 0.001, "currency": "USD"},
                  "flatFee": {"value": 0.002, "currency": "USD"}}

    def test_settled_cost_wins(self):
        self.assertEqual(run_cost_usd({"cost": {"value": 0.05, "currency": "USD"}, "price": self.PER_CALL}), 0.05)
        micro = {"billing": {"actualCost": {"value": 1000, "unit": "MICRO_DOLLAR"},
                             "reportedCost": {"value": 3000, "unit": "MICRO_DOLLAR"}}}
        self.assertAlmostEqual(run_cost_usd(micro), 0.003)  # the higher of actual and reported

    def test_unsettled_runs_are_estimated_from_the_price(self):
        self.assertAlmostEqual(run_cost_usd({"status": "COMPLETED", "price": self.PER_CALL}), 0.003)
        self.assertAlmostEqual(run_cost_usd({"status": "COMPLETED", "price": self.PER_RESULT, "billedUnits": 5}), 0.007)
        self.assertAlmostEqual(estimate_price(self.PER_RESULT), 0.003)  # one result when units are unknown
        self.assertAlmostEqual(estimate_price(self.PER_RESULT, 0), 0.003)
        self.assertAlmostEqual(estimate_price(self.PER_RESULT, 0.5), 0.0025)  # metered units can be fractional
        self.assertEqual(estimate_price(None), 0.0)

    def test_failed_and_empty_runs_cost_nothing(self):
        for run in ({"status": "FAILED", "price": self.PER_CALL}, {"status": "STOPPED", "price": self.PER_CALL},
                    {"status": "COMPLETED", "price": self.PER_CALL, "providerResponse": {"httpStatus": 404}},
                    {"status": "COMPLETED", "price": self.PER_CALL, "providerResponse": {"httpStatus": 400}}):
            self.assertEqual(run_cost_usd(run), 0.0)

    def test_money(self):
        self.assertEqual(money(2), 2.0)
        self.assertEqual(money({"value": 250, "unit": "CENTS"}), 2.5)
        self.assertIsNone(money({"value": "x"}))
        self.assertIsNone(money(None))


class ToolboxTest(unittest.TestCase):
    def setUp(self):
        self.server = FakeMonid().__enter__()
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = Settings(monid_api_key=GOOD_KEY, monid_api_base=self.server.url,
                                 max_cost_per_run=0.10, session_budget=0.20,
                                 output_dir=Path(self.tmp.name) / "not" / "there" / "yet", max_result_chars=3000)
        client = MonidClient(GOOD_KEY, self.server.url)
        client.poll_interval = 0.01
        self.events = []
        self.tb = MonidToolbox(client, self.settings, on_event=lambda k, d: self.events.append(k), session_id="s1")

    def tearDown(self):
        self.server.__exit__(None, None, None)
        self.tmp.cleanup()

    def call(self, name, args, call_id="c1"):
        text, is_error = self.tb.execute(name, args, call_id)
        return json.loads(text), is_error

    def test_flat_input_goes_where_the_schema_says(self):
        self.call("monid_inspect", {"provider": "pdl", "endpoint": "/linkedin/company/enrich"})
        result, err = self.call("monid_run", {"provider": "pdl", "endpoint": "/linkedin/company/enrich",
                                              "input": {"website": "stripe.com"}})
        self.assertFalse(err)
        self.assertEqual(result["output"]["echo"], {"queryParams": {"website": "stripe.com"}})
        self.assertEqual(self.server.runs()[-1]["headers"]["idempotency-key"], "monid-bot:s1:c1")

    def test_json_string_input_is_accepted(self):
        result, err = self.call("monid_run", {"provider": "pdl", "endpoint": "/linkedin/company/enrich",
                                              "input": json.dumps({"queryParams": {"website": "x.com"}})})
        self.assertFalse(err)
        self.assertEqual(result["output"]["echo"], {"queryParams": {"website": "x.com"}})

    def test_budget_caps_max_cost_and_blocks_when_spent(self):
        self.call("monid_run", {"provider": "pdl", "endpoint": "/linkedin/company/enrich", "max_cost_usd": 0.05})
        self.assertEqual(self.server.runs()[-1]["body"]["maxCost"], 0.05)
        self.assertAlmostEqual(self.tb.spent, 0.003)
        self.tb.ledger.record({"session": "s1", "costUsd": 0.147})  # 0.05 left of 0.20
        self.call("monid_run", {"provider": "pdl", "endpoint": "/linkedin/company/enrich"}, "c2")
        self.assertEqual(self.server.runs()[-1]["body"]["maxCost"], 0.05)
        self.tb.ledger.record({"session": "s1", "costUsd": 0.05})
        self.tb.ledger.record({"session": "someone-else", "costUsd": 9})  # other sessions don't count
        result, err = self.call("monid_run", {"provider": "pdl", "endpoint": "/linkedin/company/enrich"}, "c3")
        self.assertTrue(err)
        self.assertIn("budget", result["error"])

    def test_get_run_does_not_charge_twice(self):
        first, _ = self.call("monid_run", {"provider": "apify", "endpoint": "/linkedin/async"})
        again, _ = self.call("monid_get_run", {"run_id": first["runId"]})
        self.assertEqual(again["status"], "COMPLETED")
        self.assertEqual(again["costUsd"], 0.004)
        self.assertAlmostEqual(self.tb.spent, 0.004)
        self.assertEqual(len(self.tb.ledger.entries()), 1)

    def test_async_run_waits_and_tracks_cost(self):
        result, err = self.call("monid_run", {"provider": "apify", "endpoint": "/linkedin/async", "input": {"body": {"maxItems": 2}}})
        self.assertFalse(err)
        self.assertEqual(result["status"], "COMPLETED")
        self.assertEqual(len(result["output"]), 2)
        self.assertAlmostEqual(self.tb.spent, 0.004)
        self.assertIn("run_poll", self.events)

    def test_big_output_is_trimmed_and_saved(self):
        result, _ = self.call("monid_run", {"provider": "x", "endpoint": "/linkedin/big"})
        self.assertTrue(result["outputTruncated"])
        self.assertEqual(result["outputItemsTotal"], 200)
        self.assertLess(len(json.dumps(result["output"])), 3100)
        saved = json.loads(Path(result["fullOutputSavedTo"]).read_text())
        self.assertEqual(len(saved["output"]), 200)

    def test_provider_miss_suggests_another_endpoint(self):
        result, err = self.call("monid_run", {"provider": "pdl", "endpoint": "/linkedin/missing"})
        self.assertFalse(err)
        self.assertEqual(result["providerHttpStatus"], 404)
        self.assertIn("another endpoint", result["note"])
        self.assertEqual(result["costUsd"], 0)

    def test_monid_errors_become_tool_errors(self):
        result, err = self.call("monid_run", {"provider": "pdl", "endpoint": "/linkedin/expensive"})
        self.assertTrue(err)
        self.assertEqual(result["errorCode"], "MAX_COST_EXCEEDED")

    def test_only_linkedin_endpoints_can_be_inspected_or_run(self):
        for tool in ("monid_inspect", "monid_run"):
            result, err = self.call(tool, {"provider": "pdl", "endpoint": "/company/enrich"})
            self.assertTrue(err)
            self.assertIn("only works with LinkedIn", result["error"])
            self.assertIn("pdl /company/enrich", result["error"])
        self.assertEqual([r for r in self.server.requests if r["path"] != "/v1/discover"], [])  # Monid never asked
        self.assertEqual(self.events, [])

    def test_linkedin_counts_in_the_provider_or_the_path_in_any_case(self):
        for provider, endpoint in (("LinkedIn-data", "/profile"), ("apify", "/harvestapi/LinkedIn-profile-search")):
            result, err = self.call("monid_inspect", {"provider": provider, "endpoint": endpoint})
            self.assertFalse(err)
            self.assertEqual((result["provider"], result["endpoint"]), (provider, endpoint))

    def test_discover_finds_linkedin_endpoints_only(self):
        result, err = self.call("monid_discover", {"query": "company", "limit": 1})
        self.assertFalse(err)
        self.assertEqual(self.server.requests[-1]["body"]["query"], "linkedin company")
        self.assertEqual(result["query"], "linkedin company")
        self.assertEqual([(r["provider"], r["endpoint"]) for r in result["results"]], [("pdl", "/linkedin/company/enrich")])
        self.assertEqual(result["count"], 1)  # Monid ranked Google Maps first; the bot still finds one LinkedIn match

    def test_discover_keeps_a_query_that_already_names_linkedin(self):
        result, _ = self.call("monid_discover", {"query": "LinkedIn company"})
        self.assertEqual(self.server.requests[-1]["body"]["query"], "LinkedIn company")
        self.assertEqual([r["endpoint"] for r in result["results"]], ["/linkedin/company/enrich", "/linkedin/async"])

    def test_discover_is_compact(self):
        result, _ = self.call("monid_discover", {"query": "company"})
        self.assertEqual(result["results"][0]["price"], "0.003 USD per call")
        self.assertNotIn("hints", json.dumps(result))

    def test_blocked_and_provider_failures_are_explained(self):
        blocked, err = self.call("monid_run", {"provider": "pdl", "endpoint": "/linkedin/blocked"})
        self.assertFalse(err)
        self.assertEqual((blocked["status"], blocked["reason"], blocked["costUsd"]),
                         ("BLOCKED", "Workspace budget reached", 0))
        self.assertNotIn("fullOutputSavedTo", blocked)
        failed, _ = self.call("monid_run", {"provider": "pdl", "endpoint": "/linkedin/provider-error"}, "c2")
        self.assertEqual(failed["providerHttpStatus"], 500)
        self.assertIn("upstream down", failed["providerError"])
        self.assertIn("another endpoint", failed["note"])

    def test_wrapped_lists_and_huge_items_are_trimmed(self):
        wrapped, _ = self.call("monid_run", {"provider": "x", "endpoint": "/linkedin/wrapped"})
        self.assertEqual(wrapped["output"]["total"], 100)
        self.assertLess(len(wrapped["output"]["items"]), 100)
        self.assertEqual(wrapped["outputItemsTotal"], 100)
        self.assertLessEqual(len(json.dumps(wrapped["output"])), 3000)
        self.assertTrue(wrapped["outputTruncated"])
        items = wrapped["output"]["items"]
        bigger = {**wrapped["output"], "items": items + [{"i": len(items), "text": "y" * 200}]}
        self.assertGreater(len(json.dumps(bigger)), 3000)  # as many items as fit
        huge, _ = self.call("monid_run", {"provider": "x", "endpoint": "/linkedin/one-huge"}, "c2")
        self.assertTrue(huge["outputTruncated"])
        self.assertTrue(huge["output"].endswith(" ...[truncated]"))
        self.assertEqual(len(huge["output"]), 3000 + len(" ...[truncated]"))
        self.assertNotIn("outputItemsTotal", huge)

    def test_trimmed_output_fits_the_limit_and_keeps_all_that_fit(self):
        result, _ = self.call("monid_run", {"provider": "x", "endpoint": "/linkedin/many-small"})
        kept = result["output"]
        self.assertLessEqual(len(json.dumps(kept, ensure_ascii=False)), 3000)
        self.assertGreater(len(json.dumps(kept + [{"i": len(kept)}], ensure_ascii=False)), 3000)
        self.assertEqual(kept[:3], [{"i": 0}, {"i": 1}, {"i": 2}])

    def test_exact_fits_keep_every_item_that_fits(self):
        exact, _ = self.call("monid_run", {"provider": "x", "endpoint": "/linkedin/exact-fit"})
        self.assertEqual((len(exact["output"]), exact["outputItemsTotal"]), (100, 101))
        self.assertEqual(len(json.dumps(exact["output"])), 3000)
        wrapped, _ = self.call("monid_run", {"provider": "x", "endpoint": "/linkedin/wrapped-small"}, "c2")
        items = wrapped["output"]["items"]
        self.assertLessEqual(len(json.dumps(wrapped["output"])), 3000)
        self.assertGreater(len(json.dumps({**wrapped["output"], "items": items + [{"i": len(items)}]})), 3000)

    def test_every_run_output_is_saved(self):
        first, _ = self.call("monid_run", {"provider": "x", "endpoint": "/linkedin/unicode"})
        second, _ = self.call("monid_run", {"provider": "x", "endpoint": "/linkedin/cjk"}, "c2")
        self.assertTrue(Path(first["fullOutputSavedTo"]).is_file())
        self.assertTrue(Path(second["fullOutputSavedTo"]).is_file())

    def test_input_shapes(self):
        run = lambda inp, cid: self.call("monid_run", {"provider": "pdl", "endpoint": "/linkedin/company/enrich", "input": inp}, cid)
        result, _ = run({"queryParams": {"a": 1}, "website": "x.com"}, "c1")  # mixed, schema not inspected yet
        self.assertEqual(result["output"]["echo"], {"queryParams": {"a": 1}, "body": {"website": "x.com"}})
        result, _ = run({"body": {}, "queryParams": None, "pathParams": {"id": 7}}, "c2")  # empty parts dropped
        self.assertEqual(result["output"]["echo"], {"pathParams": {"id": 7}})
        result, err = run(["not", "an", "object"], "c3")
        self.assertTrue(err)
        self.assertIn("input must be an object", result["error"])
        result, err = run("{not json", "c4")
        self.assertTrue(err)
        self.assertIn("Bad arguments for monid_run", result["error"])

    def test_unknown_tool(self):
        result, err = self.call("monid_delete_everything", {})
        self.assertTrue(err)
        self.assertEqual(result, {"error": "Unknown tool 'monid_delete_everything'."})

    def test_inspect_shows_schema_price_notes_and_how_to_call(self):
        plain, _ = self.call("monid_inspect", {"provider": "pdl", "endpoint": "/linkedin/company/enrich"})
        self.assertEqual(plain["input"], {"queryParams": {"type": "object", "properties": {"website": {"type": "string"}}}})
        self.assertEqual(plain["howToCall"], 'Call monid_run with input={"queryParams": {...}}')
        self.assertEqual(plain["notes"], ["be nice"])
        self.assertNotIn("priceNotes", plain)
        noted, _ = self.call("monid_inspect", {"provider": "pdl", "endpoint": "/linkedin/noted"})
        self.assertEqual(noted["priceNotes"], ["min 10 results"])

    def test_inspect_cuts_huge_schemas(self):
        huge, _ = self.call("monid_inspect", {"provider": "x", "endpoint": "/linkedin/huge-schema"})
        self.assertTrue(huge["input"].endswith("... [schema truncated]"))
        self.assertEqual(len(huge["input"]), 10000 + len("... [schema truncated]"))
        exact, _ = self.call("monid_inspect", {"provider": "x", "endpoint": "/linkedin/exact-schema"})
        self.assertEqual(exact["input"], {"x": "a" * 9991})

    def test_zero_cap_means_free_runs_only(self):
        self.call("monid_run", {"provider": "pdl", "endpoint": "/linkedin/company/enrich", "max_cost_usd": 0})
        self.assertEqual(self.server.runs()[-1]["body"]["maxCost"], 0)

    def test_successful_runs_have_no_note_and_small_outputs_stay_whole(self):
        result, _ = self.call("monid_run", {"provider": "pdl", "endpoint": "/linkedin/company/enrich"})
        for key in ("note", "outputTruncated", "outputItemsTotal"):
            self.assertNotIn(key, result)
        exact, _ = self.call("monid_run", {"provider": "x", "endpoint": "/linkedin/exact-3000"}, "c2")  # JSON of exactly 3000
        self.assertEqual(exact["output"], "x" * 2998)
        self.assertNotIn("outputTruncated", exact)

    def test_provider_400_is_a_miss(self):
        result, _ = self.call("monid_run", {"provider": "pdl", "endpoint": "/linkedin/provider-400"})
        self.assertEqual(result["note"], tools.NO_DATA_NOTE)
        self.assertEqual(result["costUsd"], 0)

    def test_non_english_text_stays_readable_and_counts_as_characters(self):
        text, _ = self.tb.execute("monid_run", {"provider": "x", "endpoint": "/linkedin/unicode"}, "c1")
        self.assertIn("Café 東京", text)
        saved = json.loads(text)["fullOutputSavedTo"]
        self.assertIn("Café 東京", Path(saved).read_text(encoding="utf-8"))
        cjk, _ = self.call("monid_run", {"provider": "x", "endpoint": "/linkedin/cjk"}, "c2")  # ~2200 characters
        self.assertEqual(len(cjk["output"]), 20)
        self.assertNotIn("outputTruncated", cjk)

    def test_long_descriptions_are_clipped_to_300(self):
        result, _ = self.call("monid_discover", {"query": "long descriptions"})
        short, long = (r["description"] for r in result["results"])
        self.assertEqual(short, "d" * 300)
        self.assertEqual(long, "e" * 299 + "…")

    def test_tool_specs_simple_mode_uses_string_input(self):
        run_spec = next(t for t in tool_specs(simple_schemas=True) if t["name"] == "monid_run")
        self.assertEqual(run_spec["parameters"]["properties"]["input"]["type"], "string")
        run_spec = next(t for t in tool_specs() if t["name"] == "monid_run")
        self.assertEqual(run_spec["parameters"]["properties"]["input"]["type"], "object")
        for part in ("body", "queryParams", "pathParams"):
            self.assertTrue(run_spec["parameters"]["properties"]["input"]["properties"][part]["additionalProperties"])


if __name__ == "__main__":
    unittest.main()
