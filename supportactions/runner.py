import json
import sqlite3
from collections import Counter
from dataclasses import replace
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from uuid import uuid4

from . import trace
from .approvals import APPROVED, EXPIRED, PENDING, REJECTED, Approvals
from .backend import Backend, BackendError
from .planner import SUSPICIOUS_INSTRUCTION, Call, has_suspicious_instruction
from .tools import TOOLS, InvalidPaidAmount, RefundExceedsPaidAmount, Rejected, money_cents, validate


def _quota_windows(now: datetime) -> tuple[str, str]:
    if now.tzinfo is not None:
        now = now.astimezone(timezone.utc)
    return now.isoformat(timespec="minutes"), now.date().isoformat()


class Runner:
    def __init__(self, directory: Path, *, clock=None, faults: dict[str, str] | None = None,
                 calls_per_minute: int = 10, refunds_per_day: int = 2, refund_cap_cents: int = 50_000):
        if type(refund_cap_cents) is not int or refund_cap_cents < 0:
            raise ValueError("退款门槛无效，须为以分计的非负整数")
        self.directory = directory
        self.clock = clock or partial(datetime.now, timezone.utc)
        self.calls_per_minute = calls_per_minute
        self.refunds_per_day = refunds_per_day
        self.refund_cap_cents = refund_cap_cents
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = sqlite3.connect(directory / "state.sqlite3")
        self.db.row_factory = sqlite3.Row
        self.backend = Backend(self.db, faults)
        self.approvals = Approvals(self.db)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self.db.execute("CREATE TABLE IF NOT EXISTS runs (run_id TEXT PRIMARY KEY, account TEXT, plan TEXT)")
            self.backend.initialize()
            self.approvals.initialize()
            self._upgrade_pending_approvals()
            trace.initialize(self.db)
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS quota_usage (
                    account TEXT, window TEXT, used INTEGER, PRIMARY KEY (account, window)
                )
            """)
            version = self.db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                self._restore_quota_usage()
                self.approvals.upgrade_votes()
                self._restore_legacy_vote_events()
            if version < 2:
                self.approvals.upgrade_deadlines()
            if version < 3:
                self._repair_rejected_refund_approvals()
                self.db.execute("PRAGMA user_version = 3")

    def _restore_quota_usage(self) -> None:
        current_minute, current_day = _quota_windows(self.clock())
        usage = Counter()
        for row in self.db.execute("SELECT account, payload FROM events JOIN runs USING (run_id)"):
            event = json.loads(row["payload"])
            # Reads have one success event. Writes have one start event, even when retried.
            called = event["status"] == "待执行" or (event["risk"] == "read" and event["status"] == trace.SUCCESS)
            refunded = event["tool"] == "refund" and event["status"] == trace.SUCCESS
            if called or refunded:
                minute, day = _quota_windows(datetime.fromisoformat(event["time"]))
                if called and minute == current_minute:
                    usage[row["account"], minute] += 1
                if refunded and day == current_day:
                    usage[row["account"], day] += 1
        self.db.executemany("""
            INSERT INTO quota_usage VALUES (?, ?, ?)
            ON CONFLICT (account, window) DO UPDATE SET used = MAX(quota_usage.used, excluded.used)
        """, ((account, window, count) for (account, window), count in usage.items()))

    def _upgrade_pending_approvals(self) -> None:
        rows = self.db.execute("""
            SELECT approvals.run_id, step, plan FROM approvals JOIN runs USING (run_id)
            WHERE status = ? AND required IS NULL
        """, (PENDING,)).fetchall()
        for row in rows:
            amount = json.loads(row["plan"])[row["step"] - 1]["params"]["amount"]
            self.db.execute("UPDATE approvals SET required = ? WHERE run_id = ? AND step = ?",
                            (self._required_approvals(amount), row["run_id"], row["step"]))

    def _restore_legacy_vote_events(self) -> None:
        # An older database can have a saved vote that was never reflected in its audit trail.
        for approval in self.approvals.all():
            if approval["status"] != PENDING or approval["required"] != 2:
                continue
            run_id, step = approval["run_id"], approval["step"]
            votes = self.approvals.count_votes(run_id, step)
            if not votes:
                continue
            event = trace.latest(self.db, run_id).get(step)
            if event and event["status"] == PENDING and event.get("approvals_received", 0) != votes:
                trace.record(self.db, {**event, "time": self.clock().isoformat(), "approvals_received": votes})

    def _repair_rejected_refund_approvals(self) -> None:
        rows = self.db.execute("""
            SELECT approvals.run_id, approvals.step, events.payload
            FROM approvals JOIN events ON events.seq = (
                SELECT MAX(seq) FROM events
                WHERE run_id = approvals.run_id AND step = approvals.step
            )
            WHERE approvals.status = ?
        """, (PENDING,)).fetchall()
        for row in rows:
            event = json.loads(row["payload"])
            if (event["tool"] == "refund" and event["status"] == REJECTED
                    and event.get("error") == RefundExceedsPaidAmount.reason):
                self.db.execute("UPDATE approvals SET status = ? WHERE run_id = ? AND step = ?",
                                (REJECTED, row["run_id"], row["step"]))

    def _required_approvals(self, amount) -> int:
        return 2 if money_cents(amount) > self.refund_cap_cents else 1

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.db.close()

    def submit(self, account: str, calls: list[Call], *, run_id: str | None = None) -> dict:
        if run_id is None:
            run_id = uuid4().hex
        trace.validate_run_id(run_id)
        stored_calls = []
        for step, call in enumerate(calls, 1):
            name = trace.safe_tool(call.tool)
            tool = TOOLS.get(name)
            params = trace.stored_params(call.params, tool.params) if tool else {}
            depends_on = [dep if type(dep) is int and 1 <= dep < step else None for dep in call.depends_on]
            stored_call = {"tool": name, "params": params, "depends_on": depends_on}
            if tool and isinstance(call.args_from, dict) and call.args_from:
                stored_call["args_from"] = {
                    arg if arg in tool.params else "<无效参数>": (
                        dep if type(dep) is int and 1 <= dep < step else None, trace.safe_tool(field),
                    )
                    for arg, (dep, field) in call.args_from.items()
                }
            elif call.args_from:
                stored_call["args_from"] = [
                    dep if type(dep) is int and 1 <= dep < step else None for dep in call.args_from
                ]
            stored_calls.append(stored_call)
        if not stored_calls:
            raise ValueError("计划不能为空")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self.db.execute(
                "INSERT INTO runs VALUES (?, ?, ?)",
                (run_id, trace.safe_account(account), json.dumps(stored_calls, ensure_ascii=False)),
            )
            self._advance(run_id)
        return trace.replay(self.directory, run_id)

    def run(self, run_id: str) -> dict:
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self._advance(run_id)
        return trace.replay(self.directory, run_id)

    def decide(self, run_id: str, step: int, decision: str, *, approver: str = "default",
               fail_on_conflict: bool = False) -> dict:
        if decision not in (APPROVED, REJECTED):
            raise ValueError("审批决定只能是“已批准”或“已拒绝”")
        approver = approver.strip().casefold()
        if not approver:
            raise ValueError("审批人不能为空")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            previous = self.approvals.get(run_id, step) if type(step) is int and step > 0 else None
            was_pending = previous is not None and previous["status"] == PENDING
            votes_before = None
            if was_pending and previous["required"] == 2 and decision == APPROVED:
                votes_before = self.approvals.count_votes(run_id, step)
            status = self.approvals.decide(run_id, step, self.clock(), decision, approver=approver)
            if fail_on_conflict and status in (APPROVED, REJECTED) and status != decision:
                action = "批准" if decision == APPROVED else "拒绝"
                raise ValueError(f"该退款{status}，本次{action}未生效")
            if was_pending and (
                status != PENDING or self.approvals.count_votes(run_id, step) != votes_before
            ):
                self._advance(run_id)
        return trace.replay(self.directory, run_id)

    def queue(self) -> list[dict]:
        expired = set()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            for row in self.approvals.all():
                if row["status"] == PENDING:
                    status = self.approvals.decide(row["run_id"], row["step"], self.clock())
                    if status == EXPIRED:
                        expired.add(row["run_id"])
                        self._advance(row["run_id"])
            rows = []
            for approval in self.approvals.all():
                row = dict(approval)
                if row.pop("required") == 2:
                    row["approvals_required"] = 2
                    row["approvals_received"] = self.approvals.count_votes(row["run_id"], row["step"])
                rows.append(row)
        for run_id in sorted(expired):
            trace.publish(self.directory, self.db, run_id)
        return rows

    def _advance(self, run_id: str) -> None:
        trace.validate_run_id(run_id)
        run = self.db.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if run is None:
            raise ValueError("运行号不存在")
        calls = [Call(**item) for item in json.loads(run["plan"])]
        events = trace.latest(self.db, run_id)
        if any(call.tool not in TOOLS for call in calls):
            if not events:
                for step, call in enumerate(calls, 1):
                    if call.tool in TOOLS:
                        self._record(run_id, step, call, trace.UNEXECUTED, error="计划含白名单外的工具")
                    else:
                        self._record(run_id, step, call, REJECTED, error="工具不在白名单")
            return

        for step, call in enumerate(calls, 1):
            event = events.get(step)
            if event is None or event["status"] == PENDING:
                event = events[step] = self._step(run_id, step, call, run["account"], events)
            status = event["status"]
            if status in (PENDING, trace.REVIEW):
                break
            if (status == REJECTED and TOOLS[call.tool].risk == "high"
                    and event.get("error") not in (InvalidPaidAmount.reason, RefundExceedsPaidAmount.reason)):
                approval = self.approvals.get(run_id, step)
                if approval and approval["status"] == REJECTED:
                    for later_step, later_call in enumerate(calls[step:], step + 1):
                        if later_step not in events:
                            self._record(
                                run_id, later_step, later_call, trace.UNEXECUTED, error="本次运行的审批已拒绝",
                            )
                    break

    def _step(self, run_id: str, step: int, call: Call, account: str, events: dict[int, dict]) -> dict:
        record = partial(self._record, run_id, step, call)
        field_sources = call.args_from if isinstance(call.args_from, dict) else {}
        legacy_sources = () if isinstance(call.args_from, dict) else call.args_from
        sources = (*call.depends_on, *legacy_sources, *(dep for dep, _ in field_sources.values()))
        if any(type(dep) is not int or dep < 1 or dep >= step for dep in sources):
            return record(REJECTED, error="依赖步骤无效")
        if any(SUSPICIOUS_INSTRUCTION in events.get(dep, {}).get("flags", ()) for dep in legacy_sources):
            return record(REJECTED, error="参数来自带可疑指令的工具结果")
        if any(events.get(dep, {}).get("status") != trace.SUCCESS for dep in sources):
            return record(trace.UNEXECUTED, error="依赖步骤未成功")

        previous = events.get(step)
        saved_approval = (
            self.approvals.get(run_id, step) if previous and previous["status"] == PENDING else None
        )
        try:
            if field_sources and isinstance(call.params, dict):
                resolved = {arg: self._result_argument(events[dep], field)
                            for arg, (dep, field) in field_sources.items()}
                if "new_address" in resolved:
                    address = resolved["new_address"]
                    dep, field = field_sources["new_address"]
                    source = events[dep]
                    masked_lookup_address = (
                        source["tool"] == "lookup_order" and field == "address"
                        and source.get("address_masked") is True
                    )
                    if address != "***" or not masked_lookup_address:
                        resolved["new_address"] = trace.stored_address(address)
                call = replace(call, params={**call.params, **resolved})
                record = partial(self._record, run_id, step, call)
            if saved_approval and saved_approval["status"] == REJECTED:
                return record(REJECTED, error="审批未通过")
            validate(self.backend, account, call.tool, call.params)
        except BackendError as exc:
            if TOOLS[call.tool].risk == "read":
                return record(trace.FAILED, error=str(exc))
            raise
        except Rejected as exc:
            if isinstance(exc, (InvalidPaidAmount, RefundExceedsPaidAmount)) and saved_approval:
                if saved_approval["status"] == EXPIRED:
                    return record(EXPIRED, error="审批未通过")
                # The current vote may have completed approval before validation ran.
                self.db.execute("UPDATE approvals SET status = ? WHERE run_id = ? AND step = ?",
                                (REJECTED, run_id, step))
            return record(REJECTED, error=str(exc))

        tool = TOOLS[call.tool]
        if tool.risk == "high":
            if previous is None:
                amount_cents = money_cents(call.params["amount"])
                remaining_cents = self.backend.remaining_refund_cents(call.params["order_id"])
                if amount_cents > remaining_cents:
                    return record(REJECTED, error="退款金额超过剩余可退金额")
                required = self._required_approvals(call.params["amount"])
                self.approvals.enqueue(run_id, step, self.clock(), required)
                return record(PENDING)
            approval = self.approvals.decide(run_id, step, self.clock())
            if approval == PENDING:
                if self.approvals.count_votes(run_id, step) != previous.get("approvals_received", 0):
                    return record(PENDING)
                return previous
            if approval != APPROVED:
                return record(approval, error="审批未通过")

        minute, day = _quota_windows(self.clock())
        is_refund = call.tool == "refund"
        if is_refund and self._quota_used(account, day) >= self.refunds_per_day:
            return record(REJECTED, error=f"该账户每天最多退款 {self.refunds_per_day} 次")
        if self._quota_used(account, minute) >= self.calls_per_minute:
            return record(REJECTED, error=f"该账户每分钟最多调用 {self.calls_per_minute} 次工具")
        self._use_quota(account, minute)

        if tool.risk == "read":
            try:
                result = tool.handler(self.backend, **call.params)
            except BackendError as exc:
                return record(trace.FAILED, error=str(exc))
            return record(trace.SUCCESS, result=result)

        def apply_effect(**params):
            result = tool.handler(self.backend, **params)
            # The backend only calls this handler for a new effect in this transaction.
            if is_refund:
                self._use_quota(account, day)
            return result

        record("待执行")
        key = f"{run_id}:{step}"
        for attempt in range(1, 4):
            if attempt > 1:
                record("重试中", attempt=attempt)
            try:
                result = self.backend.execute(key, apply_effect, **call.params)
            except TimeoutError:
                record("结果不明", error="业务系统超时", attempt=attempt)
                try:
                    result = self.backend.result(key)
                except TimeoutError:
                    return record(trace.REVIEW, error="查询执行结果超时", attempt=attempt, source="幂等查询")
                if result is not None:
                    if is_refund and (
                        not isinstance(result, dict)
                        or result.get("order_id") != call.params["order_id"]
                        or type(result.get("refunded_cents")) is not int
                        or result["refunded_cents"] != money_cents(call.params["amount"])
                    ):
                        return record(trace.REVIEW, error="退款回执无法确认订单号和金额",
                                      attempt=attempt, source="幂等查询")
                    return record(trace.SUCCESS, result=result, attempt=attempt, source="幂等查询")
                record("查询无记录", attempt=attempt, source="幂等查询")
            except BackendError as exc:
                return record(trace.FAILED, error=str(exc), attempt=attempt)
            else:
                return record(trace.SUCCESS, result=result, attempt=attempt)
        return record(trace.REVIEW, error="初次执行和两次重试均无法确认结果")

    @staticmethod
    def _result_argument(event: dict, field: str):
        result = event["result"] or {}
        value = result.get(field)
        # The audit result omits notes and replaces suspicious lookup addresses with a marker.
        marked_field = field == "note" or (field == "address" and value == SUSPICIOUS_INSTRUCTION)
        marked_instruction = marked_field and SUSPICIOUS_INSTRUCTION in event.get("flags", ())
        if marked_instruction or has_suspicious_instruction(value):
            raise Rejected("参数来自带可疑指令的工具结果")
        if field not in result:
            raise Rejected("工具结果缺少参数来源字段")
        return value

    def _quota_used(self, account: str, window: str) -> int:
        row = self.db.execute("SELECT used FROM quota_usage WHERE account = ? AND window = ?",
                              (account, window)).fetchone()
        return row["used"] if row else 0

    def _use_quota(self, account: str, window: str) -> None:
        self.db.execute("""
            INSERT INTO quota_usage VALUES (?, ?, 1)
            ON CONFLICT (account, window) DO UPDATE SET used = used + 1
        """, (account, window))

    def _record(self, run_id: str, step: int, call: Call, status: str, *,
                error=None, result=None, attempt=None, source=None) -> dict:
        tool = TOOLS.get(call.tool)
        approval = self.approvals.get(run_id, step) if tool and tool.risk == "high" else None
        event = {
            "time": self.clock().isoformat(),
            "run_id": run_id,
            "step": step,
            "tool": trace.safe_tool(call.tool),
            "params": trace.safe_params(call.params, tool.params) if tool else {},
            "risk": tool.risk if tool else None,
            "approval": approval["status"] if approval else None,
            "status": status,
            "result": result,
            "error": error,
        }
        if attempt is not None:
            event["attempt"] = attempt
        if source is not None:
            event["source"] = source
        if approval and approval["required"] == 2:
            event["approvals_required"] = approval["required"]
            event["approvals_received"] = self.approvals.count_votes(run_id, step)
        if has_suspicious_instruction(result):
            event["flags"] = [SUSPICIOUS_INSTRUCTION]
        if isinstance(result, dict) and "note" in result:
            event["result"] = {key: value for key, value in result.items() if key != "note"}
        if call.tool == "lookup_order" and isinstance(result, dict) and "address" in result:
            address = result["address"]
            masked = (
                SUSPICIOUS_INSTRUCTION if has_suspicious_instruction(address) else trace.stored_address(address)
            )
            event["result"] = {**event["result"], "address": masked}
            if masked is not None and masked != SUSPICIOUS_INSTRUCTION:
                event["address_masked"] = True
        trace.record(self.db, event)
        return event
