from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from botcentro.monitor.metrics import summarize_queries
from botcentro.monitor.server import create_monitor_app

NOW = datetime(2026, 10, 14, 12, tzinfo=UTC)


def row(hours_ago: float, status: str = "answered", support: str | None = "supported", text: str = "votos",
        principal: str = "p-1", chat: int | None = 5843262768, intent: str = "structured") -> dict:
    return {"created_at": NOW - timedelta(hours=hours_ago), "status": status, "intent": intent, "channel": "telegram",
            "latency_ms": 100, "question_text": text, "principal_id": principal, "support_status": support,
            "chat_id": chat, "display_label": None}


def test_summary_counts_answers_gaps_and_users() -> None:
    rows = [row(0.5), row(2, text="Votos  "), row(3, support="abstained", text="gacetas 2019"),
            row(30, status="needs_clarification", support=None, text="¿cuál?", principal="p-2", chat=None)]
    s = summarize_queries(rows, now=NOW, operators="juan:5843262768")
    assert s["totals"] == {"all": 4, "last24h": 3, "lastHour": 1}
    assert s["successRate"] == 50
    assert s["unanswered"]["total"] == 2 and s["unanswered"]["last24h"] == 1
    assert s["unanswered"]["recent"][0]["reason"] == "abstained"
    assert s["topQueries"][0] == {"query": "votos", "count": 2, "lastAt": rows[0]["created_at"]}
    assert s["topUsers"][0]["label"] == "chat …2768 (operador)" and s["uniqueUsers"] == 2
    assert sum(s["hourly"]) == 3 and s["hourly"][23] == 1 and s["hourlyBad"][20] == 1


def test_token_gate() -> None:
    client = TestClient(create_monitor_app("s3cret", "dsn", collector=lambda dsn, days: {"ok": True, "days": days}))
    assert client.get("/healthz").status_code == 200
    assert client.get("/api/metrics").status_code == 401
    assert client.get("/api/metrics?token=nope").status_code == 401
    r = client.get("/api/metrics?days=30", headers={"x-dashboard-token": "s3cret"})
    assert r.status_code == 200 and r.json() == {"ok": True, "days": 30}
    assert "botcentro" in client.get("/?token=s3cret").text
