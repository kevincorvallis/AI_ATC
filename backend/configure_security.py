#!/usr/bin/env python3
"""Configure persistent quotas without replacing existing function secrets."""

import argparse
import json
import os
from pathlib import Path
import secrets
import subprocess
import tempfile


def aws(*args, payload=None):
    command = ["aws", *args, "--output", "json", "--no-cli-pager"]
    path = None
    try:
        if payload is not None:
            descriptor, path = tempfile.mkstemp(prefix="atc-config-", suffix=".json")
            with os.fdopen(descriptor, "w") as target:
                json.dump(payload, target)
            command.extend(["--cli-input-json", "file://" + path])
        result = subprocess.run(command, capture_output=True, text=True)
        if result.returncode:
            # AWS errors can include parameter values. Do not copy them into logs.
            raise RuntimeError("AWS operation failed: " + " ".join(args[:2]))
        return json.loads(result.stdout) if result.stdout.strip() else {}
    finally:
        if path is not None:
            Path(path).unlink(missing_ok=True)


def configure(function, region, api_id, expected_account):
    account = aws("sts", "get-caller-identity")["Account"]
    if account != expected_account:
        raise RuntimeError("The AWS account does not match the expected account")
    config = aws("lambda", "get-function-configuration", "--function-name", function, "--region", region)
    if config.get("Environment", {}).get("Error"):
        raise RuntimeError("Cannot read existing environment; refusing to replace it")
    table = function + "-usage"
    existing_tables = aws("dynamodb", "list-tables", "--region", region).get("TableNames", [])
    if table not in existing_tables:
        aws("dynamodb", "create-table", "--region", region, payload={
            "TableName": table, "BillingMode": "PAY_PER_REQUEST",
            "AttributeDefinitions": [{"AttributeName": "pk", "AttributeType": "S"}],
            "KeySchema": [{"AttributeName": "pk", "KeyType": "HASH"}],
            "SSESpecification": {"Enabled": True},
            "Tags": [{"Key": "Application", "Value": "AI_ATC"}],
        })
        aws("dynamodb", "wait", "table-exists", "--table-name", table, "--region", region)
    description = aws("dynamodb", "describe-table", "--table-name", table, "--region", region)["Table"]
    if description["KeySchema"] != [{"AttributeName": "pk", "KeyType": "HASH"}]:
        raise RuntimeError("Existing usage table has an unexpected key schema")
    ttl = aws("dynamodb", "describe-time-to-live", "--table-name", table, "--region", region)["TimeToLiveDescription"]
    if ttl.get("TimeToLiveStatus") not in {"ENABLED", "ENABLING"}:
        aws("dynamodb", "update-time-to-live", "--region", region, payload={
            "TableName": table, "TimeToLiveSpecification": {"Enabled": True, "AttributeName": "expires_at"},
        })
    role = config["Role"].rsplit("/", 1)[1]
    policy = {"Version": "2012-10-17", "Statement": [{
        "Effect": "Allow", "Action": ["dynamodb:UpdateItem"], "Resource": description["TableArn"],
    }]}
    aws("iam", "put-role-policy", payload={"RoleName": role, "PolicyName": "AIATCUsageCounters", "PolicyDocument": json.dumps(policy)})
    environment = dict(config.get("Environment", {}).get("Variables", {}))
    environment["USAGE_TABLE"] = table
    if len(environment.get("USAGE_HASH_SECRET", "")) < 32:
        environment["USAGE_HASH_SECRET"] = secrets.token_hex(32)
    environment.setdefault("CLIENT_MINUTE_LIMIT", "10")
    environment.setdefault("CLIENT_DAILY_LIMIT", "120")
    environment.setdefault("GLOBAL_DAILY_LIMIT", "500")
    aws("lambda", "update-function-configuration", "--region", region, payload={
        "FunctionName": function, "RevisionId": config["RevisionId"],
        "Environment": {"Variables": environment},
    })
    aws("lambda", "wait", "function-updated-v2", "--function-name", function, "--region", region)
    concurrency = aws("lambda", "get-function-concurrency", "--function-name", function, "--region", region)
    previous_limit = concurrency.get("ReservedConcurrentExecutions")
    reserved_limit = min(previous_limit, 2) if previous_limit is not None else 2
    limits = aws("lambda", "get-account-settings", "--region", region)["AccountLimit"]
    # AWS requires 100 unreserved slots. Small accounts cannot add a reservation.
    can_reserve = previous_limit is not None or limits.get("UnreservedConcurrentExecutions", 0) >= 102
    if can_reserve:
        # Preserve a deliberate zero or a lower existing ceiling.
        aws("lambda", "put-function-concurrency", "--function-name", function,
            "--reserved-concurrent-executions", str(reserved_limit), "--region", region)
    else:
        reserved_limit = None
    stage = aws("apigatewayv2", "get-stage", "--api-id", api_id, "--stage-name", "$default", "--region", region)
    routes = dict(stage.get("RouteSettings", {}))
    settings = dict(routes.get("POST /atc", {}))
    settings["ThrottlingBurstLimit"] = min(settings.get("ThrottlingBurstLimit", 5), 5)
    settings["ThrottlingRateLimit"] = min(settings.get("ThrottlingRateLimit", 1), 1)
    routes["POST /atc"] = settings
    aws("apigatewayv2", "update-stage", "--region", region, payload={"ApiId": api_id, "StageName": "$default", "RouteSettings": routes})
    return {"function": function, "usage_table": table, "shared_quotas_configured": True,
            "reserved_concurrency": reserved_limit, "route_settings": settings,
            "concurrency_note": "Account quota prevents a reservation" if reserved_limit is None else "Existing lower ceiling preserved"}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--function", default="ai-atc-function")
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--api-id", required=True)
    parser.add_argument("--expected-account", required=True)
    options = parser.parse_args()
    print(json.dumps(configure(options.function, options.region, options.api_id, options.expected_account)))
