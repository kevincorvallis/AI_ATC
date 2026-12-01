"""Bound anonymous requests and reserve shared usage before external calls."""

import base64
import binascii
import hashlib
import hmac
import ipaddress
import json
import os
import re
import time

import boto3
from botocore.exceptions import BotoCoreError, ClientError


class RequestError(Exception):
    def __init__(self, message, status=400, retry_after=None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


def bounded_text(value, name, maximum, required=True):
    if not isinstance(value, str) or (required and not value.strip()):
        raise RequestError(name + " must be text")
    if len(value) > maximum:
        raise RequestError(name + " is too long")
    return value


def parse_request(event):
    raw = event.get("body") or "{}"
    if not isinstance(raw, str) or len(raw) > 44000:
        raise RequestError("Request body is too large", 413)
    try:
        encoded = raw.encode("utf-8")
        if event.get("isBase64Encoded"):
            encoded = base64.b64decode(encoded, validate=True)
        if len(encoded) > 32768:
            raise RequestError("Request body is too large", 413)
        body = json.loads(encoded)
    except (ValueError, UnicodeError, binascii.Error):
        raise RequestError("Invalid JSON request") from None
    if not isinstance(body, dict):
        raise RequestError("Request must be an object")
    action = body.get("action", "chat")
    if action == "generate_scenario":
        return action, {"prompt": bounded_text(body.get("prompt"), "Prompt", 1500)}
    if action == "get_charts":
        airport = bounded_text(body.get("airport"), "Airport", 4).upper().strip()
        if not re.fullmatch(r"[A-Z0-9]{3,4}", airport):
            raise RequestError("Invalid airport code")
        return action, {"airport": airport}
    if action != "chat":
        raise RequestError("Unknown action")
    message = bounded_text(body.get("message"), "Message", 500)
    scenario = body.get("scenario", "pattern_work")
    if not isinstance(scenario, str) or scenario not in {"pattern_work", "ground_operations", "flight_following", "emergency"}:
        raise RequestError("Invalid scenario")
    history = body.get("history", [])
    if not isinstance(history, list) or len(history) > 100:
        raise RequestError("History must contain at most 100 messages")
    clean_history = []
    total = 0
    for entry in history:
        if not isinstance(entry, dict) or not isinstance(entry.get("role"), str) or entry.get("role") not in {"user", "assistant"}:
            raise RequestError("Invalid history role")
        content = bounded_text(entry.get("content"), "History message", 1000)
        total += len(content)
        clean_history.append({"role": entry["role"], "content": content})
    # Bound model input while keeping existing clients with longer conversations usable.
    while len(clean_history) > 20 or total > 8000:
        total -= len(clean_history.pop(0)["content"])
    prompt = body.get("customSystemPrompt")
    if prompt is not None:
        prompt = bounded_text(prompt, "Custom prompt", 2000)
    return action, {"message": message, "scenario": scenario, "history": clean_history,
                    "customSystemPrompt": prompt}


def positive_setting(env, name, default, maximum):
    try:
        value = int(env.get(name, str(default)))
        if not 1 <= value <= maximum:
            raise ValueError()
        return value
    except (ValueError, TypeError):
        raise RequestError("Usage controls unavailable", 503) from None


def reserve_usage(event, *, client=None, now=None, env=None):
    env = os.environ if env is None else env
    table = env.get("USAGE_TABLE")
    secret = env.get("USAGE_HASH_SECRET", "")
    if not table or len(secret) < 32:
        raise RequestError("Usage controls unavailable", 503)
    request = event.get("requestContext", {})
    source = request.get("http", {}).get("sourceIp") or request.get("identity", {}).get("sourceIp")
    try:
        address = ipaddress.ip_address(source)
    except (ValueError, TypeError):
        raise RequestError("Request identity unavailable", 503) from None
    # Group IPv6 privacy addresses by /64 so rotating a host address does not reset a quota.
    if address.version == 6:
        source = str(ipaddress.ip_network(str(address) + "/64", strict=False))
    else:
        source = str(address)
    now = int(time.time() if now is None else now)
    day, minute = now // 86400, now // 60
    digest = hmac.new(secret.encode(), (str(day) + ":" + source).encode(), hashlib.sha256).hexdigest()
    expiry = (day + 2) * 86400
    limits = [
        (f"minute:{minute}:{digest}", positive_setting(env, "CLIENT_MINUTE_LIMIT", 10, 60)),
        (f"day:{day}:{digest}", positive_setting(env, "CLIENT_DAILY_LIMIT", 120, 1000)),
        (f"global:{day}", positive_setting(env, "GLOBAL_DAILY_LIMIT", 500, 5000)),
    ]
    updates = []
    for key, limit in limits:
        updates.append({"Update": {
            "TableName": table, "Key": {"pk": {"S": key}},
            "UpdateExpression": "SET expires_at = :expiry ADD #count :one",
            "ConditionExpression": "attribute_not_exists(#count) OR #count < :limit",
            "ExpressionAttributeNames": {"#count": "request_count"},
            "ExpressionAttributeValues": {":expiry": {"N": str(expiry)}, ":one": {"N": "1"},
                                          ":limit": {"N": str(limit)}},
        }})
    try:
        client = boto3.client("dynamodb") if client is None else client
        client.transact_write_items(TransactItems=updates)
    except ClientError as exc:
        reasons = exc.response.get("CancellationReasons", [])
        if exc.response.get("Error", {}).get("Code") == "TransactionCanceledException" and any(
            reason.get("Code") == "ConditionalCheckFailed" for reason in reasons
        ):
            wait = 60 - now % 60 if reasons and reasons[0].get("Code") == "ConditionalCheckFailed" else 86400 - now % 86400
            raise RequestError("Usage limit reached. Please try again later.", 429, wait) from None
        raise RequestError("Usage controls unavailable", 503) from None
    except BotoCoreError:
        raise RequestError("Usage controls unavailable", 503) from None
