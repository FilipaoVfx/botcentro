"""Métricas del monitor: consultas del bot (query_runs), accesos (telegram_updates), fuentes
(ingestion_runs), base de conocimiento, servicios systemd, contenedores y host.

Todo se lee en una transacción de solo lectura con tiempo límite; si una parte falla, las demás
siguen y el error viaja en su propia clave para que el panel lo muestre.
"""

from __future__ import annotations

import os
import subprocess
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
from psycopg.rows import dict_row

WINDOW_DAYS = (1, 7, 30, 90, 365)  # lista cerrada: el endpoint es público vía nginx
SERVICES = ("botcentro-bot", "botcentro-panel", "botcentro-monitor")
JOBS = ("botcentro-actualizar", "botcentro-gacetas", "botcentro-videos", "botcentro-respaldo")
CONTAINERS = ("botcentro-postgres", "botcentro-qdrant", "botcentro-redis")

QUERIES_SQL = """
select q.created_at, q.status, q.intent, q.channel, q.latency_ms, q.question_text, q.principal_id::text,
       a.support_status, t.chat_id, p.display_label
from query_runs q
left join answer_records a on a.query_id = q.id
left join principals p on p.id = q.principal_id
left join lateral (select chat_id from telegram_identities ti where ti.principal_id = q.principal_id limit 1) t on true
where q.created_at >= now() - make_interval(days => %(days)s)
order by q.created_at desc
limit 5000
"""
UPDATES_SQL = """
select status, count(*) as n, count(*) filter (where received_at >= now() - interval '24 hours') as n24,
       max(received_at) as last_at
from telegram_updates where received_at >= now() - make_interval(days => %(days)s) group by status
"""
KNOWLEDGE_SQL = """
select (select count(*) from documents) as documents, (select count(*) from sessions) as sessions,
       (select count(*) from session_actas) as actas, (select count(*) from session_videos) as videos,
       (select count(*) from projects) as projects, (select count(*) from chunks) as chunks,
       (select count(*) from telegram_identities where authorized and revoked_at is null) as authorized_users
"""
SOURCES_SQL = """
select distinct on (s.code) s.code, s.name, r.status, r.started_at, r.finished_at, r.items_normalized,
       r.items_failed, r.error_code
from ingestion_runs r join sources s on s.id = r.source_id
order by s.code, r.started_at desc
"""
USAGE_SQL = """
select coalesce(sum(coalesce(settled_cost, estimated_cost)), 0)::float as cost,
       coalesce(sum(coalesce(settled_cost, estimated_cost)) filter (where reserved_at >= now() - interval '24 hours'), 0)::float as cost24h,
       count(*) as operations
from usage_ledger where reserved_at >= now() - make_interval(days => %(days)s)
"""


def answered(row: dict[str, Any]) -> bool:
    return row["status"] == "answered" and row.get("support_status") != "abstained"


def _p95(values: list[int]) -> int:
    if not values:
        return 0
    values = sorted(values)
    return values[min(len(values) - 1, int(len(values) * 0.95))]


def _user_label(row: dict[str, Any], operators: str) -> str:
    if row.get("display_label"):
        return str(row["display_label"])
    chat = row.get("chat_id")
    if chat is not None:
        tag = " (operador)" if str(chat) in operators else ""
        return f"chat …{str(chat)[-4:]}{tag}"
    return f"principal {row['principal_id'][:8]}"


def summarize_queries(rows: list[dict[str, Any]], *, now: datetime, operators: str = "", top_n: int = 10) -> dict[str, Any]:
    """Convierte las filas de query_runs en la analítica del panel (sin tocar la base: se prueba aparte)."""
    day, hour = now - timedelta(hours=24), now - timedelta(hours=1)
    last24 = [r for r in rows if r["created_at"] >= day]
    lat_src = last24 if len(last24) >= 5 else rows
    latencies = [r["latency_ms"] for r in lat_src if r.get("latency_ms")]
    ok = [r for r in rows if answered(r)]

    hourly, hourly_bad = [0] * 24, [0] * 24
    for r in last24:
        i = 23 - min(23, int((now - r["created_at"]).total_seconds() // 3600))
        hourly[i] += 1
        hourly_bad[i] += 0 if answered(r) else 1

    def grouped(key: str) -> list[dict[str, Any]]:
        counts: dict[str, int] = {}
        for r in rows:
            counts[r.get(key) or "—"] = counts.get(r.get(key) or "—", 0) + 1
        return [{"name": k, "count": v} for k, v in sorted(counts.items(), key=lambda kv: -kv[1])]

    top: dict[str, dict[str, Any]] = {}
    for r in rows:  # filas en orden descendente: la primera vista de cada pregunta es la más reciente
        text = " ".join((r.get("question_text") or "").split()).lower()
        if text:
            top.setdefault(text, {"query": text[:140], "count": 0, "lastAt": r["created_at"]})["count"] += 1
    users: dict[str, dict[str, Any]] = {}
    for r in rows:
        users.setdefault(r["principal_id"], {"label": _user_label(r, operators), "count": 0, "lastAt": r["created_at"]})["count"] += 1

    unanswered = [{"query": (r.get("question_text") or "")[:140], "reason": r.get("support_status") if r["status"] == "answered" else r["status"],
                   "intent": r.get("intent") or "—", "created_at": r["created_at"]} for r in rows if not answered(r)]
    return {
        "totals": {"all": len(rows), "last24h": len(last24), "lastHour": sum(1 for r in rows if r["created_at"] >= hour)},
        "successRate": round(100 * len(ok) / len(rows)) if rows else 100,
        "latency": {"avg": round(sum(latencies) / len(latencies)) if latencies else 0, "p95": _p95(latencies)},
        "uniqueUsers": len(users),
        "hourly": hourly, "hourlyBad": hourly_bad,
        "byIntent": grouped("intent"), "byChannel": grouped("channel"),
        "unanswered": {"total": len(unanswered), "last24h": sum(1 for u in unanswered if u["created_at"] >= day),
                       "recent": unanswered[:15]},
        "topQueries": sorted(top.values(), key=lambda x: -x["count"])[:top_n],
        "topUsers": sorted(users.values(), key=lambda x: -x["count"])[:top_n],
    }


def collect_db(dsn: str, days: int) -> dict[str, Any]:
    now = datetime.now(UTC)
    operators = os.environ.get("BOTCENTRO_PANEL_OPERATORS", "")
    with psycopg.connect(dsn, row_factory=dict_row, connect_timeout=5) as conn:
        conn.read_only = True
        conn.execute("set local statement_timeout = '5s'")
        rows = conn.execute(QUERIES_SQL, {"days": days}).fetchall()
        updates = conn.execute(UPDATES_SQL, {"days": days}).fetchall()
        knowledge = conn.execute(KNOWLEDGE_SQL).fetchone()
        sources = conn.execute(SOURCES_SQL).fetchall()
        usage = conn.execute(USAGE_SQL, {"days": days}).fetchone()
    by_status = {u["status"]: u for u in updates}
    rejected = [u for s, u in by_status.items() if s.startswith("rejected_unauthorized")]
    return {
        "queries": summarize_queries(rows, now=now, operators=operators),
        "access": {
            "accepted": by_status.get("accepted", {}).get("n", 0),
            "rejected": sum(u["n"] for u in rejected),
            "rejected24h": sum(u["n24"] for u in rejected),
            "lastRejectedAt": max((u["last_at"] for u in rejected), default=None),
            "byStatus": [{"name": u["status"], "count": u["n"]} for u in sorted(updates, key=lambda u: -u["n"])],
        },
        "knowledge": knowledge,
        "sources": sources,
        "usage": usage,
    }


def _systemctl_show(units: list[str], props: str) -> list[dict[str, str]]:
    out = subprocess.run(["systemctl", "show", "-p", props, *units], capture_output=True, text=True, timeout=5).stdout
    blocks = [dict(line.split("=", 1) for line in block.splitlines() if "=" in line) for block in out.strip().split("\n\n")]
    return blocks if len(blocks) == len(units) else [{} for _ in units]


def collect_services() -> dict[str, Any]:
    svc = _systemctl_show([f"{u}.service" for u in SERVICES],
                          "ActiveState,SubState,NRestarts,MemoryCurrent,ActiveEnterTimestamp")
    jobs = _systemctl_show([f"{u}.service" for u in JOBS], "ActiveState,Result,ExecMainStatus,ExecMainExitTimestamp")
    timers = _systemctl_show([f"{u}.timer" for u in JOBS], "ActiveState,LastTriggerUSec,NextElapseUSecRealtime")
    mem = lambda v: int(v) if v and v.isdigit() else None  # noqa: E731 — "[not set]" cuando no hay contabilidad
    return {
        "services": [{"name": n, "state": s.get("ActiveState", "unknown"), "sub": s.get("SubState"),
                      "restarts": s.get("NRestarts"), "memBytes": mem(s.get("MemoryCurrent")),
                      "since": s.get("ActiveEnterTimestamp") or None} for n, s in zip(SERVICES, svc)],
        "jobs": [{"name": n, "state": j.get("ActiveState", "unknown"), "result": j.get("Result"),
                  "exitStatus": j.get("ExecMainStatus"), "lastExit": j.get("ExecMainExitTimestamp") or None,
                  "timer": t.get("ActiveState"), "lastTrigger": t.get("LastTriggerUSec") or None,
                  "next": t.get("NextElapseUSecRealtime") or None} for n, j, t in zip(JOBS, jobs, timers)],
    }


def collect_containers() -> list[dict[str, str]]:
    out = subprocess.run(["docker", "ps", "-a", "--format", "{{.Names}}|{{.State}}|{{.Status}}"],
                         capture_output=True, text=True, timeout=5).stdout
    found = {n: (st, status) for n, st, status in (line.split("|", 2) for line in out.splitlines() if line.count("|") == 2)}
    return [{"name": n, "state": found.get(n, ("ausente", ""))[0], "status": found.get(n, ("", "—"))[1]} for n in CONTAINERS]


def collect_host() -> dict[str, Any]:
    meminfo = {}
    with open("/proc/meminfo") as fh:
        for line in fh:
            key, value = line.split(":", 1)
            meminfo[key] = int(value.split()[0]) * 1024
    total, avail = meminfo.get("MemTotal", 0), meminfo.get("MemAvailable", 0)
    load1, _, _ = os.getloadavg()
    cpus = os.cpu_count() or 1
    with open("/proc/uptime") as fh:
        uptime = float(fh.read().split()[0])
    return {"hostLabel": os.environ.get("HOST_LABEL") or os.uname().nodename, "cpus": cpus, "load1": round(load1, 2),
            "loadPct": min(100, round(load1 / cpus * 100)), "memTotal": total, "memUsed": total - avail,
            "memPct": round(100 * (total - avail) / total) if total else 0, "uptimeSec": round(uptime)}


def collect(dsn: str, days: int = 7) -> dict[str, Any]:
    days = days if days in WINDOW_DAYS else 7
    result: dict[str, Any] = {"ok": True, "ts": datetime.now(UTC).isoformat(), "windowDays": days}
    for key, fn in (("db", lambda: collect_db(dsn, days)), ("systemd", collect_services),
                    ("containers", collect_containers), ("host", collect_host)):
        try:
            result[key] = fn()
        except Exception as exc:  # noqa: BLE001 — una parte caída no apaga el panel
            result[key] = {"error": f"{type(exc).__name__}: {exc}"[:300]}
    return result
