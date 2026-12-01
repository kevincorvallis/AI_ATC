import unittest
from unittest.mock import patch

from configure_security import configure


class ConfigurationTests(unittest.TestCase):
    def run_configuration(self, reservation):
        calls = []
        def operation(*args, payload=None):
            calls.append((args, payload))
            key = args[:2]
            if key == ("sts", "get-caller-identity"):
                return {"Account": "123456789012"}
            if key == ("lambda", "get-function-configuration"):
                return {"Role": "arn:aws:iam::123456789012:role/app", "RevisionId": "version-1",
                        "Environment": {"Variables": {"EXISTING_SECRET": "preserved", "USAGE_HASH_SECRET": "x" * 64}}}
            if key == ("dynamodb", "list-tables"):
                return {"TableNames": ["app-usage"]}
            if key == ("dynamodb", "describe-table"):
                return {"Table": {"TableArn": "arn:aws:dynamodb:us-east-1:123456789012:table/app-usage",
                                  "KeySchema": [{"AttributeName": "pk", "KeyType": "HASH"}]}}
            if key == ("dynamodb", "describe-time-to-live"):
                return {"TimeToLiveDescription": {"TimeToLiveStatus": "ENABLED"}}
            if key == ("lambda", "get-function-concurrency"):
                return {} if reservation is None else {"ReservedConcurrentExecutions": reservation}
            if key == ("lambda", "get-account-settings"):
                return {"AccountLimit": {"UnreservedConcurrentExecutions": 10}}
            if key == ("apigatewayv2", "get-stage"):
                return {"RouteSettings": {"POST /atc": {"DetailedMetricsEnabled": True}}}
            return {}
        with patch("configure_security.aws", side_effect=operation):
            result = configure("app", "us-east-1", "api-id", "123456789012")
        return result, calls

    def test_small_account_still_receives_gateway_and_shared_limits(self):
        result, calls = self.run_configuration(None)
        self.assertIsNone(result["reserved_concurrency"])
        self.assertFalse(any(args[:2] == ("lambda", "put-function-concurrency") for args, _ in calls))
        update = next(payload for args, payload in calls if args[:2] == ("lambda", "update-function-configuration"))
        self.assertEqual(update["Environment"]["Variables"]["EXISTING_SECRET"], "preserved")
        self.assertEqual(update["Environment"]["Variables"]["USAGE_HASH_SECRET"], "x" * 64)
        stage = next(payload for args, payload in calls if args[:2] == ("apigatewayv2", "update-stage"))
        self.assertTrue(stage["RouteSettings"]["POST /atc"]["DetailedMetricsEnabled"])
        self.assertEqual(stage["RouteSettings"]["POST /atc"]["ThrottlingRateLimit"], 1)

    def test_existing_pause_is_never_reopened(self):
        result, calls = self.run_configuration(0)
        self.assertEqual(result["reserved_concurrency"], 0)
        command = next(args for args, _ in calls if args[:2] == ("lambda", "put-function-concurrency"))
        self.assertEqual(command[command.index("--reserved-concurrent-executions") + 1], "0")


if __name__ == "__main__":
    unittest.main()
