"""Cost data must survive a round trip through DynamoDB.

Uses a moto table: a mocked table would accept floats, which the real one rejects.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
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


# ---------------------------------------------------------------------------
# Dates and baseline
# ---------------------------------------------------------------------------


def seed(day: str, cost: float, timestamp: int = 1) -> None:
    analyzer.store_cost_snapshot(analyzer.CostData(day, cost, {}, timestamp))


def days_before(day: str, count: int) -> str:
    return (date.fromisoformat(day) - timedelta(days=count)).isoformat()


def run_analyzer(cost: str) -> dict:
    """Run the analyzer for a day with this total cost. Returns the parsed body."""
    with (
        patch.object(analyzer, "ce_client") as cost_explorer,
        patch.object(analyzer, "analyze_with_claude", return_value="Analysis."),
        patch.object(analyzer, "sns_client") as sns,
    ):
        cost_explorer.get_cost_and_usage.return_value = cost_explorer_response(EC2=cost)
        body = json.loads(analyzer.lambda_handler({}, None)["body"])
        body["alerts_sent"] = sns.publish.call_count
    return body


def test_costs_are_labelled_with_the_day_they_belong_to():
    """Cost Explorer returns the days from Start up to, but not including, End."""
    with patch.object(analyzer, "ce_client") as cost_explorer:
        cost_explorer.get_cost_and_usage.return_value = cost_explorer_response(EC2="1")
        result = analyzer.fetch_daily_costs()

    period = cost_explorer.get_cost_and_usage.call_args.kwargs["TimePeriod"]
    assert result.date == period["Start"] == days_before(period["End"], 1)


def test_baseline_averages_every_day_in_the_window(table):
    for days_ago, cost in ((1, 10.0), (2, 20.0), (30, 60.0), (31, 999.0)):
        seed(days_before("2026-04-01", days_ago), cost)
    seed("2026-04-01", 999.0)  # the day being checked is not part of its own baseline

    baseline = analyzer.calculate_baseline(before="2026-04-01", days=30)

    assert baseline == {"average": 30.0, "min": 10.0, "max": 60.0, "count": 3}


def test_rerun_counts_a_day_once_with_the_newest_value(table):
    seed("2026-03-31", 10.0, timestamp=1700000000)
    seed("2026-03-31", 30.0, timestamp=1700000001)

    assert analyzer.get_historical_costs(before="2026-04-01") == [30.0]


@pytest.mark.parametrize(
    ("history_days", "cost", "alerts"),
    [
        (7, "150", 1),  # 50% over a week of history
        (6, "150", 0),  # not enough history yet
        (7, "110", 0),  # 10% is under the 20% threshold
        (0, "150", 0),  # first run
    ],
)
def test_alerts_need_a_spike_and_enough_history(table, history_days, cost, alerts):
    analyzed_day = (datetime.now(UTC).date() - timedelta(days=2)).isoformat()
    for days_ago in range(1, history_days + 1):
        seed(days_before(analyzed_day, days_ago), 100.0)

    result = run_analyzer(cost)

    assert result["analysis_date"] == analyzed_day
    assert result["baseline_days"] == history_days
    assert result["is_anomaly"] is bool(alerts)
    assert result["alerts_sent"] == alerts
