import json
import os
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

from botocore.exceptions import ClientError

os.environ.setdefault("OPENAI_API_KEY", "test-not-a-real-key")
import lambda_function
from request_security import RequestError, parse_request, reserve_usage


ENV = {"USAGE_TABLE": "test-usage", "USAGE_HASH_SECRET": "x" * 64}


def event(body=None, ip="192.0.2.1"):
    return {"body": json.dumps({"message": "Tower, ready"} if body is None else body),
            "requestContext": {"http": {"method": "POST", "sourceIp": ip}}}


class AtomicCounters:
    def __init__(self):
        self.items = {}
        self.lock = threading.Lock()

    def transact_write_items(self, TransactItems):
        updates = [item["Update"] for item in TransactItems]
        with self.lock:
            reasons = []
            for update in updates:
                key = update["Key"]["pk"]["S"]
                limit = int(update["ExpressionAttributeValues"][":limit"]["N"])
                reasons.append({"Code": "ConditionalCheckFailed" if self.items.get(key, 0) >= limit else "None"})
            if any(reason["Code"] == "ConditionalCheckFailed" for reason in reasons):
                raise ClientError({"Error": {"Code": "TransactionCanceledException"},
                                   "CancellationReasons": reasons}, "TransactWriteItems")
            for update in updates:
                key = update["Key"]["pk"]["S"]
                self.items[key] = self.items.get(key, 0) + 1


class RequestSecurityTests(unittest.TestCase):
    def test_chat_history_rejects_system_and_tool_messages(self):
        for role in ["system", "tool", [], None]:
            with self.subTest(role=role), self.assertRaises(RequestError):
                parse_request(event({"message": "hello", "history": [{"role": role, "content": "x"}]}))

    def test_history_is_normalized(self):
        _, body = parse_request(event({"message": "hello", "history": [{"role": "assistant", "content": "x", "tool_calls": ["bad"]}]}))
        self.assertEqual(body["history"], [{"role": "assistant", "content": "x"}])

    def test_all_paid_inputs_have_bounds(self):
        bad = [{"action": "generate_scenario", "prompt": "x" * 1501},
               {"message": "x" * 501}, {"message": "x", "customSystemPrompt": "x" * 2001},
               {"message": "x", "history": [{"role": "user", "content": "x"}] * 101},
               {"message": "x", "history": [{"role": "user", "content": "x" * 1001}]},
               {"message": "x", "scenario": {}}, {"action": "get_charts", "airport": "../x"}]
        for body in bad:
            with self.subTest(body_keys=list(body)), self.assertRaises(RequestError):
                parse_request(event(body))

    def test_long_legacy_history_keeps_a_bounded_recent_context(self):
        history = [{"role": "assistant", "content": str(i) + "x" * 497} for i in range(40)]
        _, body = parse_request(event({"message": "hello", "history": history}))
        self.assertLessEqual(len(body["history"]), 20)
        self.assertLessEqual(sum(len(x["content"]) for x in body["history"]), 8000)
        self.assertEqual(body["history"][-1], history[-1])

    def test_body_size_and_json_type(self):
        for raw in ["x" * 44001, "[]", "null", "bad json"]:
            with self.subTest(length=len(raw)), self.assertRaises(RequestError):
                parse_request({"body": raw})

    def test_missing_identity_or_storage_fails_closed(self):
        for request, env in [(event(), {}), (event(ip="not-ip"), ENV), ({"body": "{}"}, ENV)]:
            client = Mock()
            with self.assertRaises(RequestError) as error:
                reserve_usage(request, env=env, client=client, now=1000)
            self.assertEqual(error.exception.status, 503)
            client.transact_write_items.assert_not_called()

    def test_parallel_requests_cannot_exceed_minute_quota(self):
        counters = AtomicCounters()
        def attempt(_):
            try:
                reserve_usage(event(), env=ENV, client=counters, now=1000)
                return True
            except RequestError as exc:
                self.assertEqual(exc.status, 429)
                return False
        with ThreadPoolExecutor(max_workers=20) as pool:
            accepted = list(pool.map(attempt, range(50)))
        self.assertEqual(sum(accepted), 10)
        self.assertEqual(sorted(counters.items.values()), [10, 10, 10])

    def test_global_quota_is_shared_between_clients(self):
        counters = AtomicCounters()
        env = dict(ENV, GLOBAL_DAILY_LIMIT="2")
        for ip in ["192.0.2.1", "192.0.2.2"]:
            reserve_usage(event(ip=ip), env=env, client=counters, now=1000)
        with self.assertRaises(RequestError) as error:
            reserve_usage(event(ip="192.0.2.3"), env=env, client=counters, now=1000)
        self.assertEqual(error.exception.status, 429)
        self.assertEqual(len(counters.items), 5)  # No partial counters for denied client.

    def test_ipv6_addresses_share_network_quota(self):
        clients = [Mock(), Mock()]
        for ip, client in zip(["2001:db8::1", "2001:db8::2"], clients):
            reserve_usage(event(ip=ip), env=ENV, client=client, now=1000)
        keys = [c.transact_write_items.call_args.kwargs["TransactItems"][0]["Update"]["Key"] for c in clients]
        self.assertEqual(keys[0], keys[1])

    def test_forwarded_ip_cannot_override_gateway_identity(self):
        request = event()
        request["headers"] = {"X-Forwarded-For": "203.0.113.1"}
        clients = [Mock(), Mock()]
        reserve_usage(request, env=ENV, client=clients[0], now=1000)
        reserve_usage(event(), env=ENV, client=clients[1], now=1000)
        self.assertEqual(clients[0].call_args, clients[1].call_args)
        self.assertEqual(clients[0].transact_write_items.call_args, clients[1].transact_write_items.call_args)

    def test_storage_errors_do_not_permit_requests(self):
        client = Mock()
        client.transact_write_items.side_effect = ClientError({"Error": {"Code": "AccessDeniedException"}}, "TransactWriteItems")
        with self.assertRaises(RequestError) as error:
            reserve_usage(event(), env=ENV, client=client)
        self.assertEqual(error.exception.status, 503)


class HandlerTests(unittest.TestCase):
    @patch.object(lambda_function, "get_atc_response")
    @patch.object(lambda_function, "reserve_usage")
    def test_invalid_input_never_reserves_or_calls_ai(self, quota, ai):
        result = lambda_function.lambda_handler(event({"action": "generate_scenario", "prompt": "x" * 2000}), None)
        self.assertEqual(result["statusCode"], 400)
        quota.assert_not_called()
        ai.assert_not_called()

    @patch.object(lambda_function, "get_atc_response")
    @patch.object(lambda_function, "reserve_usage", side_effect=RequestError("Usage controls unavailable", 503))
    def test_quota_outage_never_calls_ai(self, quota, ai):
        self.assertEqual(lambda_function.lambda_handler(event(), None)["statusCode"], 503)
        ai.assert_not_called()

    @patch.object(lambda_function, "get_atc_response")
    @patch.object(lambda_function, "reserve_usage", side_effect=RequestError("Usage limit reached", 429, 30))
    def test_exhausted_quota_returns_retry_header(self, quota, ai):
        result = lambda_function.lambda_handler(event(), None)
        self.assertEqual(result["statusCode"], 429)
        self.assertEqual(result["headers"]["Retry-After"], "30")
        ai.assert_not_called()

    @patch.object(lambda_function, "reserve_usage")
    def test_preflight_does_not_consume_quota(self, quota):
        request = event()
        request["requestContext"]["http"]["method"] = "OPTIONS"
        self.assertEqual(lambda_function.lambda_handler(request, None)["statusCode"], 204)
        quota.assert_not_called()

    @patch.object(lambda_function, "get_atc_response", return_value={"success": True, "atc_response": "Test"})
    @patch.object(lambda_function, "reserve_usage")
    def test_bounded_request_reserves_before_ai(self, quota, ai):
        calls = Mock()
        calls.attach_mock(quota, "reserve")
        calls.attach_mock(ai, "model")
        result = lambda_function.lambda_handler(event(), None)
        self.assertEqual(result["statusCode"], 200)
        self.assertEqual([c[0] for c in calls.mock_calls], ["reserve", "model"])


if __name__ == "__main__":
    unittest.main()
