from __future__ import annotations

from collections import defaultdict
from contextlib import nullcontext
from datetime import date, timedelta
from typing import Any

from app.database import Database, utcnow
from app.raw_audits import payload_criteria, sample_answer
from app.first_checks import METRIC_FIELDS, enabled, metric_counts


def compliance(yes: int, no: int) -> float | None:
    denominator = yes + no
    return round(yes / denominator * 100, 1) if denominator else None


class PerformanceRepository:
    def __init__(self, database: Database):
        self.database = database

    @staticmethod
    def _counts(payload: dict[str, Any]) -> tuple[dict[int, int], dict[tuple[int, str], list[int]]]:
        patients: dict[int, int] = defaultdict(int)
        counts: dict[tuple[int, str], list[int]] = defaultdict(lambda: [0, 0, 0])
        for sample in payload.get("samples", []):
            doctor_id = sample.get("doctor_id")
            if not doctor_id:
                continue
            doctor_id = int(doctor_id)
            patients[doctor_id] += 1
            for criterion in payload_criteria(payload):
                value = sample_answer(sample, criterion["id"])
                if value in {"yes", "no", "na"}:
                    counts[(doctor_id, criterion["id"])][{"yes": 0, "no": 1, "na": 2}[value]] += 1
        return dict(patients), dict(counts)

    def finalize(self, audit_id: str, owner_user_id: int, payload: dict[str, Any], connection=None) -> None:
        patients, counts = self._counts(payload)
        criteria = {item["id"]: item for item in payload_criteria(payload)}
        unmatched = sum(1 for sample in payload.get("samples", []) if not sample.get("doctor_id"))
        with (nullcontext(connection) if connection is not None else self.database.connect()) as db:
            db.execute(
                """INSERT OR IGNORE INTO performance_audits(
                audit_id,owner_user_id,period_start,period_end,finalized_at,correction_deadline,
                selected_count,unmatched_count) VALUES(?,?,?,?,?,?,?,?)""",
                (audit_id, owner_user_id, payload["period_start"], payload["period_end"],
                 payload["finalized_at"], payload["correction_deadline"],
                 len(payload.get("samples", [])), unmatched),
            )
            for doctor_id, total in patients.items():
                db.execute(
                    "INSERT OR IGNORE INTO performance_doctors(audit_id,doctor_id,sampled_patients) VALUES(?,?,?)",
                    (audit_id, doctor_id, total),
                )
            for (doctor_id, criterion_id), values in counts.items():
                criterion = criteria[criterion_id]
                db.execute(
                    """INSERT OR IGNORE INTO performance_metrics(
                    audit_id,doctor_id,criterion_id,label_en,label_ar,position,
                    baseline_yes,baseline_no,baseline_na,current_yes,current_no,current_na
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (audit_id, doctor_id, criterion_id, criterion["label_en"], criterion["label_ar"],
                     int(criterion.get("position", 0)), *values, *values),
                )
            self.sync_first_checks(audit_id, payload, db)

    def sync_first_checks(self, audit_id, payload, db):
        if not enabled(payload):
            return
        db.execute("UPDATE performance_audits SET first_check_version=1 WHERE audit_id=?", (audit_id,))
        for (doctor_id, criterion_id), counts in metric_counts(payload).items():
            db.execute("UPDATE performance_metrics SET " + ",".join(f"{key}=?" for key in METRIC_FIELDS) +
                       " WHERE audit_id=? AND doctor_id=? AND criterion_id=?",
                       (*[counts[key] for key in METRIC_FIELDS], audit_id, doctor_id, criterion_id))
        db.execute("DELETE FROM performance_reminders WHERE audit_id=?", (audit_id,))
        samples = {s["id"]: s for s in payload["samples"]}
        links = set()
        for reminder in payload.get("reminders", []):
            for target in reminder["targets"]:
                sample = samples.get(target["sample_id"])
                if sample and sample.get("doctor_id") and sample.get("first_check", {}).get("answers", {}).get(target["criterion_id"]) == "no":
                    links.add((audit_id, reminder["id"], sample["doctor_id"], target["criterion_id"]))
        db.executemany("INSERT INTO performance_reminders VALUES(?,?,?,?)", sorted(links))

    def record_corrections(
        self, audit_id: str, payload: dict[str, Any], changes: list[dict[str, Any]], user_id: int,
        connection=None,
    ) -> None:
        _, counts = self._counts(payload)
        with (nullcontext(connection) if connection is not None else self.database.connect()) as db:
            for (doctor_id, criterion_id), values in counts.items():
                db.execute(
                    """UPDATE performance_metrics SET current_yes=?,current_no=?,current_na=?
                    WHERE audit_id=? AND doctor_id=? AND criterion_id=?""",
                    (*values, audit_id, doctor_id, criterion_id),
                )
            now = utcnow()
            db.executemany(
                """INSERT INTO audit_corrections(
                audit_id,doctor_id,criterion_id,sample_id,previous_value,new_value,user_id,created_at
                ) VALUES(?,?,?,?,?,?,?,?)""",
                [(audit_id, change.get("doctor_id"), change["criterion_id"], change["sample_id"],
                  change.get("previous"), change.get("value"), user_id, now) for change in changes],
            )
            self.sync_first_checks(audit_id, payload, db)

    def readiness_score(self, audit_id):
        rows = self.database.all("SELECT * FROM performance_metrics WHERE audit_id=?", (audit_id,))
        result = self._readiness_totals(rows)
        result["reminder_events"] = self.database.one(
            "SELECT COUNT(DISTINCT reminder_id) total FROM performance_reminders WHERE audit_id=?", (audit_id,)
        )["total"]
        return result

    @staticmethod
    def _readiness_totals(rows):
        counts = {key: sum(row[key] for row in rows) for key in METRIC_FIELDS}
        counts["readiness"] = compliance(counts["first_yes"], counts["first_no"])
        counts["first_applicable"] = counts["first_yes"] + counts["first_no"]
        return counts

    def audit_score(self, audit_id: str) -> dict[str, float | int | None]:
        row = self.database.one(
            """SELECT SUM(baseline_yes) baseline_yes,SUM(baseline_no) baseline_no,
            SUM(current_yes) current_yes,SUM(current_no) current_no
            FROM performance_metrics WHERE audit_id=?""", (audit_id,),
        )
        if not row:
            return {"baseline": None, "current": None, "delta": None, "applicable": 0}
        baseline = compliance(row["baseline_yes"] or 0, row["baseline_no"] or 0)
        current = compliance(row["current_yes"] or 0, row["current_no"] or 0)
        return {
            "baseline": baseline, "current": current,
            "delta": round(current - baseline, 1) if baseline is not None and current is not None else None,
            "applicable": (row["current_yes"] or 0) + (row["current_no"] or 0),
        }

    def closed_history(self, user_id: int, is_admin: bool) -> list[dict[str, Any]]:
        sql = """SELECT p.*,u.display_name owner_name FROM performance_audits p
        LEFT JOIN users u ON u.id=p.owner_user_id
        WHERE NOT EXISTS (SELECT 1 FROM audit_drafts d WHERE d.id=p.audit_id)"""
        params: tuple[Any, ...] = ()
        if not is_admin:
            sql += " AND p.owner_user_id=?"
            params = (user_id,)
        sql += " ORDER BY p.finalized_at DESC LIMIT 50"
        return [dict(row) for row in self.database.all(sql, params)]

    def dashboard(self, range_key: str = "90", doctor_id: int | None = None, criterion_id: str | None = None) -> dict[str, Any]:
        allowed_ranges = {"14": 14, "30": 30, "90": 90, "all": None}
        if range_key not in allowed_ranges:
            range_key = "90"
        start = date.today() - timedelta(days=allowed_ranges[range_key] - 1) if allowed_ranges[range_key] else None
        today = date.today().isoformat()
        audits = self.database.all(
            "SELECT * FROM performance_audits WHERE (? IS NULL OR period_end>=?) AND period_end<=? ORDER BY period_end",
            (start.isoformat() if start else None, start.isoformat() if start else None, today),
        )
        audit_ids = {row["audit_id"] for row in audits}
        metric_rows = [row for row in self.database.all(
            """SELECT m.*,d.salutation,d.export_order,a.period_end FROM performance_metrics m
            JOIN doctors d ON d.id=m.doctor_id JOIN performance_audits a ON a.audit_id=m.audit_id"""
        ) if row["audit_id"] in audit_ids and (doctor_id is None or row["doctor_id"] == doctor_id)
             and (criterion_id is None or row["criterion_id"] == criterion_id)]
        selected_audits = {row["audit_id"] for row in metric_rows} if doctor_id or criterion_id else audit_ids
        doctor_rows = [row for row in self.database.all(
            "SELECT * FROM performance_doctors"
        ) if row["audit_id"] in selected_audits and (doctor_id is None or row["doctor_id"] == doctor_id)]

        totals = defaultdict(int)
        for row in metric_rows:
            for key in ("baseline_yes", "baseline_no", "current_yes", "current_no"):
                totals[key] += row[key]

        by_doctor: dict[int, dict[str, Any]] = {}
        patient_lookup = defaultdict(int)
        for row in doctor_rows:
            patient_lookup[row["doctor_id"]] += row["sampled_patients"]
        for row in metric_rows:
            item = by_doctor.setdefault(row["doctor_id"], {
                "doctor_id": row["doctor_id"], "doctor": row["salutation"], "export_order": row["export_order"],
                "baseline_yes": 0, "baseline_no": 0, "current_yes": 0, "current_no": 0,
                "latest_date": row["period_end"], "patients": patient_lookup[row["doctor_id"]],
            })
            for key in ("baseline_yes", "baseline_no", "current_yes", "current_no"):
                item[key] += row[key]
            item["latest_date"] = max(item["latest_date"], row["period_end"])
        leaderboard = []
        for item in by_doctor.values():
            item["baseline"] = compliance(item["baseline_yes"], item["baseline_no"])
            item["current"] = compliance(item["current_yes"], item["current_no"])
            item["delta"] = round(item["current"] - item["baseline"], 1) if item["current"] is not None and item["baseline"] is not None else None
            item["applicable"] = item["current_yes"] + item["current_no"]
            leaderboard.append(item)
        leaderboard.sort(key=lambda item: (
            item["current"] is None, -(item["current"] or 0), -item["applicable"], item["doctor"].casefold(),
        ))
        for rank, item in enumerate(leaderboard, 1):
            item["rank"] = rank if item["current"] is not None else None

        trend_map: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        criteria_map: dict[str, dict[str, Any]] = {}
        for row in metric_rows:
            trend = trend_map[row["period_end"]]
            criterion = criteria_map.setdefault(row["criterion_id"], {
                "id": row["criterion_id"], "label_en": row["label_en"], "label_ar": row["label_ar"],
                "position": row["position"], "yes": 0, "no": 0,
            })
            for key in ("baseline_yes", "baseline_no", "current_yes", "current_no"):
                trend[key] += row[key]
            criterion["yes"] += row["current_yes"]
            criterion["no"] += row["current_no"]
        trend = [{"date": key, "baseline": compliance(value["baseline_yes"], value["baseline_no"]),
                  "current": compliance(value["current_yes"], value["current_no"])}
                 for key, value in sorted(trend_map.items())]
        criteria = sorted(criteria_map.values(), key=lambda item: item["position"])
        for item in criteria:
            item["score"] = compliance(item["yes"], item["no"])
        histogram = [{"label": f"{index * 10}-{100 if index == 9 else index * 10 + 9}%", "count": 0} for index in range(10)]
        for item in leaderboard:
            if item["current"] is not None:
                histogram[min(int(item["current"] // 10), 9)]["count"] += 1

        baseline_score = compliance(totals["baseline_yes"], totals["baseline_no"])
        current_score = compliance(totals["current_yes"], totals["current_no"])
        result = {
            "range": range_key, "doctor_id": doctor_id, "criterion_id": criterion_id,
            "summary": {"audits": len(selected_audits), "doctors": len(by_doctor),
                        "patients": (sum(row["sampled_patients"] for row in doctor_rows) if doctor_id else
                                     sum(row["selected_count"] for row in audits if row["audit_id"] in selected_audits)),
                        "baseline": baseline_score, "current": current_score,
                        "applicable": totals["current_yes"] + totals["current_no"],
                        "unmatched": sum(row["unmatched_count"] for row in audits if row["audit_id"] in selected_audits)},
            "trend": trend, "criteria": criteria, "histogram": histogram, "leaderboard": leaderboard,
        }
        tracked_ids = {row["audit_id"] for row in audits if row["first_check_version"] == 1}
        tracked = [row for row in metric_rows if row["audit_id"] in tracked_ids]
        legacy = [row for row in metric_rows if row["audit_id"] not in tracked_ids]
        reminder_links = [row for row in self.database.all("SELECT * FROM performance_reminders")
                          if row["audit_id"] in tracked_ids and (doctor_id is None or row["doctor_id"] == doctor_id)
                          and (criterion_id is None or row["criterion_id"] == criterion_id)]

        def summarize(rows):
            summary = self._readiness_totals(rows)
            summary["current"] = compliance(sum(r["current_yes"] for r in rows), sum(r["current_no"] for r in rows))
            summary["applicable"] = sum(r["current_yes"] + r["current_no"] for r in rows)
            keys = {(r["audit_id"], r["doctor_id"], r["criterion_id"]) for r in rows}
            summary["reminder_events"] = len({(r["audit_id"], r["reminder_id"]) for r in reminder_links
                                              if (r["audit_id"], r["doctor_id"], r["criterion_id"]) in keys})
            return summary

        result["readiness_summary"] = summarize(tracked)
        result["legacy_audits"] = len({r["audit_id"] for r in legacy})
        ready_board = []
        legacy_board = []
        for item in leaderboard:
            doctor_metrics = [r for r in tracked if r["doctor_id"] == item["doctor_id"]]
            old_metrics = [r for r in legacy if r["doctor_id"] == item["doctor_id"]]
            if doctor_metrics:
                ready_board.append({**item, **summarize(doctor_metrics),
                    "patients": sum(r["sampled_patients"] for r in doctor_rows if r["doctor_id"] == item["doctor_id"] and r["audit_id"] in tracked_ids),
                    "latest_date": max(r["period_end"] for r in doctor_metrics)})
            if old_metrics:
                legacy_board.append({**item, "baseline": compliance(sum(r["baseline_yes"] for r in old_metrics), sum(r["baseline_no"] for r in old_metrics)),
                                     "current": compliance(sum(r["current_yes"] for r in old_metrics), sum(r["current_no"] for r in old_metrics)), "rank": None})
        ready_board.sort(key=lambda item: (item["readiness"] is None, -(item["readiness"] or 0), item["doctor"].casefold()))
        last_score, rank = None, 0
        for item in ready_board:
            if item["readiness"] is not None and item["readiness"] != last_score:
                rank += 1
                last_score = item["readiness"]
            item["rank"] = rank if item["readiness"] is not None else None
        result["readiness_leaderboard"] = ready_board
        result["legacy_leaderboard"] = legacy_board
        # The primary interface uses the same readiness order as the visible table.
        result["leaderboard"] = ready_board + legacy_board
        result["readiness_trend"] = [{"date": day, **summarize([r for r in tracked if r["period_end"] == day])}
                                     for day in sorted({r["period_end"] for r in tracked})]
        doctor_trends = defaultdict(lambda: defaultdict(lambda: [0, 0]))
        for row in tracked:
            counts = doctor_trends[row["doctor_id"]][row["period_end"]]
            counts[0] += row["first_yes"]
            counts[1] += row["first_no"]
        result["readiness_doctor_trends"] = [
            {"doctor_id": item["doctor_id"], "doctor": item["doctor"],
             "points": [{"date": day, "readiness": compliance(*counts)}
                        for day, counts in sorted(doctor_trends[item["doctor_id"]].items())]}
            for item in ready_board
        ]
        tracked_audits = {row["audit_id"] for row in tracked}
        contributing_audits = {row["audit_id"] for row in metric_rows}

        def data_period(ids):
            periods = [row for row in audits if row["audit_id"] in ids]
            return {"start": min(row["period_start"] for row in periods),
                    "end": max(row["period_end"] for row in periods)} if periods else None

        result["readiness_data_period"] = data_period(tracked_audits)
        result["data_period"] = data_period(contributing_audits)
        result["readiness_criteria"] = [{**item, **summarize([r for r in tracked if r["criterion_id"] == item["id"]])}
                                        for item in criteria if any(r["criterion_id"] == item["id"] for r in tracked)]
        for bucket in histogram:
            bucket["count"] = 0
        for item in ready_board:
            if item["readiness"] is not None:
                histogram[min(int(item["readiness"] // 10), 9)]["count"] += 1
        return result
