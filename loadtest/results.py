"""A load test's results from the server's side, minute by minute, from Prometheus.

uv run python loadtest/results.py START END [--prometheus URL]

START and END are Unix times (k6 prints its own summary; this adds what only the services
know). Only the load-test SolveStar's series count: those whose target_info says
deployment.environment=loadtest.
"""

import argparse
import json
import urllib.parse
import urllib.request

LOADTEST = 'on(instance, job) group_left() target_info{deployment_environment="loadtest"}'

QUERIES = {
    "turns/s": f"sum(rate(conversation_turns_total[1m]) * {LOADTEST})",
    "answered %": (
        f'100 * sum(rate(conversation_turns_total{{outcome="answered"}}[1m]) * {LOADTEST})'
        f" / sum(rate(conversation_turns_total[1m]) * {LOADTEST})"
    ),
    "first words p50 s": (
        "histogram_quantile(0.5, sum by (le) "
        f"(rate(conversation_turn_ttft_milliseconds_bucket[1m]) * {LOADTEST})) / 1000"
    ),
    "first words p95 s": (
        "histogram_quantile(0.95, sum by (le) "
        f"(rate(conversation_turn_ttft_milliseconds_bucket[1m]) * {LOADTEST})) / 1000"
    ),
    "reply p95 s": (
        "histogram_quantile(0.95, sum by (le) "
        f"(rate(conversation_turn_duration_milliseconds_bucket[1m]) * {LOADTEST})) / 1000"
    ),
    "busy refusals/s": f"sum(rate(chat_busy_refusals_total[1m]) * {LOADTEST})",
    "model calls/s": f"sum(rate(llm_calls_total[1m]) * {LOADTEST})",
    "gateway 429/s": (
        'sum(rate(http_server_duration_milliseconds_count{job="solvestar-gateway",'
        f'http_status_code="429"}}[1m]) * {LOADTEST})'
    ),
    "api db conns": (
        f'sum(db_client_connections_usage{{job="solvestar-api", state="used"}} * {LOADTEST})'
    ),
}


def query_range(prometheus: str, query: str, start: int, end: int) -> dict[int, float]:
    params = urllib.parse.urlencode({"query": query, "start": start, "end": end, "step": 60})
    with urllib.request.urlopen(f"{prometheus}/api/v1/query_range?{params}") as response:
        result = json.load(response)["data"]["result"]
    if not result:
        return {}
    return {int(t): float(v) for t, v in result[0]["values"]}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("start", type=int)
    parser.add_argument("end", type=int)
    parser.add_argument("--prometheus", default="http://localhost:9090")
    args = parser.parse_args()

    columns = {
        name: query_range(args.prometheus, query, args.start, args.end)
        for name, query in QUERIES.items()
    }
    print("min  " + "  ".join(f"{name:>17}" for name in columns))
    for minute, t in enumerate(range(args.start, args.end + 1, 60)):
        cells = []
        for values in columns.values():
            value = values.get(t)
            missing = value is None or value != value  # no data, or NaN
            cells.append(" " * 16 + "-" if missing else f"{value:>17.2f}")
        print(f"{minute:>3}  " + "  ".join(cells))


if __name__ == "__main__":
    main()
