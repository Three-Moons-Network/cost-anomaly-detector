"""Cost data must survive a round trip through DynamoDB.

Uses a moto table: a mocked table would accept floats, which the real one rejects.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from unittest.mock import patch

import pytest

from src import analyzer, query


@pytest.fixture
def table(dynamodb_table):
    with (
        patch.object(analyzer, "table", dynamodb_table),
        patch.object(query, "table", dynamodb_table),
    ):
        yield dynamodb_table


def cost_explorer_response(**services: str) -> dict:
    groups = [
        {"Keys": [name], "Metrics": {"UnblendedCost": {"Amount": amount}}}
        for name, amount in services.items()
    ]
    return {"ResultsByTime": [{"Groups": groups}]}


def test_analyzer_output_is_readable_through_the_api(table):
    """Run the real analyzer, then read its data back through the query Lambda."""
    with (
        patch.object(analyzer, "ce_client") as cost_explorer,
        patch.object(analyzer, "analyze_with_claude", return_value="All normal."),
    ):
        cost_explorer.get_cost_and_usage.return_value = cost_explorer_response(
            EC2="10.1234567891", Lambda="0.2"
        )
        assert analyzer.lambda_handler({}, None)["statusCode"] == 200

    response = query.lambda_handler({"queryStringParameters": {"days": "3"}}, None)
    assert response["statusCode"] == 200
    body = json.loads(response["body"])

    (snapshot,) = body["snapshots"]
    assert snapshot["total_cost"] == pytest.approx(10.3234567891)
    assert snapshot["by_service"] == {"EC2": 10.1234567891, "Lambda": 0.2}
    assert isinstance(snapshot["timestamp"], int)
    assert len(body["baselines"]["data"]) == 1
    assert body["trend"]["latest"] == pytest.approx(10.3234567891)


def test_baseline_round_trip(table):
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    analyzer.store_baseline(
        today, {"average": 100.1, "min": 80.5, "max": 120.25, "count": 30}
    )

    assert query.get_baseline_metrics(days=1)["data"] == [
        {"date": today, "average": 100.1, "min": 80.5, "max": 120.25}
    ]
