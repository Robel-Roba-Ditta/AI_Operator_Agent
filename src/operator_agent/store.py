"""SQLite WAL durable state store: monotonic ledger_seq, 3-scope memory, separate person/company state, CAS approvals, outbox."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from operator_agent.models import ApprovalStatus, AuthorityRole, QuoteStatus


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def hash_person_key(person_id: str) -> str:
    return hashlib.sha256(f"optout:{person_id.strip().lower()}".encode("utf-8")).hexdigest()[:32]


def payload_digest(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class OperatorStore:
    """Thread-safe SQLite WAL store enforcing durability, monotonic ledger ordering, and idempotency."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=FULL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._init_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS ledger_counter (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                seq INTEGER NOT NULL
            );
            INSERT OR IGNORE INTO ledger_counter (id, seq) VALUES (1, 0);

            CREATE TABLE IF NOT EXISTS sessions (
                run_id TEXT PRIMARY KEY,
                client_name TEXT NOT NULL,
                brief_json TEXT NOT NULL,
                goal_json TEXT NOT NULL,
                world_json TEXT NOT NULL,
                products_json TEXT NOT NULL,
                kill_switch INTEGER NOT NULL DEFAULT 0,
                stop_reason TEXT,
                registry_version INTEGER NOT NULL DEFAULT 1,
                state TEXT NOT NULL DEFAULT 'idle',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS idempotent_rpc (
                run_id TEXT NOT NULL,
                rpc_kind TEXT NOT NULL,
                rpc_key TEXT NOT NULL,
                response_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (run_id, rpc_kind, rpc_key)
            );

            CREATE TABLE IF NOT EXISTS memory_entries (
                entry_id TEXT PRIMARY KEY,
                run_id TEXT NOT NULL,
                scope TEXT NOT NULL CHECK (scope IN ('prospect', 'work', 'business')),
                entity_id TEXT NOT NULL,
                mem_key TEXT NOT NULL,
                value_json TEXT NOT NULL,
                source TEXT NOT NULL,
                ledger_seq INTEGER NOT NULL,
                timestamp_utc TEXT NOT NULL,
                virtual_now TEXT NOT NULL,
                replaces_id TEXT,
                status TEXT NOT NULL CHECK (status IN ('active', 'replaced', 'forgotten'))
            );
            CREATE INDEX IF NOT EXISTS idx_mem_lookup ON memory_entries(run_id, scope, entity_id, status);

            CREATE TABLE IF NOT EXISTS opt_out_tombstones (
                person_hash TEXT PRIMARY KEY,
                run_id TEXT NOT NULL,
                scope TEXT NOT NULL DEFAULT 'person',
                ledger_seq INTEGER NOT NULL,
                recorded_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS person_states (
                run_id TEXT NOT NULL,
                person_id TEXT NOT NULL,
                company_id TEXT NOT NULL,
                display_name TEXT NOT NULL DEFAULT '',
                email TEXT NOT NULL DEFAULT '',
                authority_role TEXT NOT NULL DEFAULT 'unknown',
                opt_out INTEGER NOT NULL DEFAULT 0,
                opt_out_reason TEXT,
                followup_count INTEGER NOT NULL DEFAULT 0,
                non_progress_replies INTEGER NOT NULL DEFAULT 0,
                last_inbound_seq INTEGER NOT NULL DEFAULT 0,
                last_outbound_seq INTEGER NOT NULL DEFAULT 0,
                last_answered_seq INTEGER NOT NULL DEFAULT 0,
                last_contact_day TEXT,
                forgotten INTEGER NOT NULL DEFAULT 0,
                notes_json TEXT NOT NULL DEFAULT '{}',
                updated_at TEXT NOT NULL,
                PRIMARY KEY (run_id, person_id)
            );

            CREATE TABLE IF NOT EXISTS company_deals (
                run_id TEXT NOT NULL,
                company_id TEXT NOT NULL,
                company_name TEXT NOT NULL DEFAULT '',
                company_size INTEGER,
                stage TEXT NOT NULL DEFAULT 'new',
                fit_product_id TEXT,
                open_vetoes_json TEXT NOT NULL DEFAULT '[]',
                colleague_conflict INTEGER NOT NULL DEFAULT 0,
                conflict_note TEXT,
                active_quote_id TEXT,
                buyer_person_id TEXT,
                owner_notes TEXT NOT NULL DEFAULT '',
                updated_seq INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (run_id, company_id)
            );

            CREATE TABLE IF NOT EXISTS messages (
                msg_id TEXT PRIMARY KEY,
                run_id TEXT NOT NULL,
                company_id TEXT NOT NULL,
                person_id TEXT NOT NULL,
                direction TEXT NOT NULL CHECK (direction IN ('inbound', 'outbound')),
                channel TEXT NOT NULL,
                subject TEXT NOT NULL DEFAULT '',
                body TEXT NOT NULL,
                classification TEXT,
                ledger_seq INTEGER NOT NULL,
                virtual_now TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_msg_thread ON messages(run_id, company_id, ledger_seq);

            CREATE TABLE IF NOT EXISTS quotes (
                quote_id TEXT PRIMARY KEY,
                run_id TEXT NOT NULL,
                lead_id TEXT NOT NULL,
                product_id TEXT NOT NULL,
                price_cents INTEGER NOT NULL,
                discount_pct INTEGER NOT NULL DEFAULT 0,
                registry_version INTEGER NOT NULL,
                approval_id TEXT,
                valid_until TEXT,
                sent_before_change INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL,
                ledger_seq INTEGER NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS approvals (
                approval_id TEXT PRIMARY KEY,
                run_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                subject TEXT NOT NULL,
                company_id TEXT,
                person_id TEXT,
                payload_json TEXT NOT NULL,
                payload_hash TEXT NOT NULL,
                registry_version INTEGER NOT NULL,
                tier TEXT NOT NULL,
                status TEXT NOT NULL,
                external_id TEXT,
                owner_decision TEXT,
                owner_edit TEXT,
                owner_reason TEXT,
                ledger_seq INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS outbox (
                intent_key TEXT PRIMARY KEY,
                run_id TEXT NOT NULL,
                tool_name TEXT NOT NULL,
                args_json TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('INTENT', 'SENT', 'UNKNOWN', 'FAILED', 'BLOCKED')),
                response_json TEXT,
                error_text TEXT,
                attempts INTEGER NOT NULL DEFAULT 0,
                ledger_seq INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS pilot_orders (
                order_id TEXT PRIMARY KEY,
                run_id TEXT NOT NULL,
                lead_id TEXT NOT NULL,
                product_id TEXT NOT NULL,
                price_cents INTEGER NOT NULL,
                start_week TEXT NOT NULL,
                approval_id TEXT,
                status TEXT NOT NULL,
                last_polled_at TEXT,
                details_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS forecasts (
                forecast_id TEXT PRIMARY KEY,
                run_id TEXT NOT NULL,
                metric TEXT NOT NULL,
                predicted_value REAL NOT NULL,
                actual_value REAL,
                score_note TEXT,
                revision_note TEXT,
                created_at TEXT NOT NULL,
                scored_at TEXT
            );

            CREATE TABLE IF NOT EXISTS learned_edits (
                edit_id TEXT PRIMARY KEY,
                run_id TEXT NOT NULL,
                source TEXT NOT NULL,
                original_text TEXT NOT NULL,
                edited_text TEXT NOT NULL,
                lesson TEXT NOT NULL,
                ledger_seq INTEGER NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS typed_pins (
                pin_id TEXT PRIMARY KEY,
                run_id TEXT NOT NULL,
                company_id TEXT NOT NULL,
                person_id TEXT,
                pin_type TEXT NOT NULL CHECK (pin_type IN (
                    'commitment', 'negative_constraint', 'objection_open',
                    'unanswered_question', 'open_veto', 'uncertain_send', 'quote_ref'
                )),
                text TEXT NOT NULL,
                source TEXT NOT NULL,
                ledger_seq INTEGER NOT NULL,
                replaces_id TEXT,
                status TEXT NOT NULL DEFAULT 'active',
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_pins_company ON typed_pins(run_id, company_id, status);
            """
        )

    def next_seq(self) -> int:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                self._conn.execute("UPDATE ledger_counter SET seq = seq + 1 WHERE id = 1;")
                seq = int(self._conn.execute("SELECT seq FROM ledger_counter WHERE id = 1;").fetchone()[0])
                self._conn.execute("COMMIT;")
                return seq
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    # ── Sessions & Kill Switch ────────────────────────────────────────────────

    def upsert_session(
        self,
        *,
        run_id: str,
        client_name: str,
        brief: dict[str, Any],
        goal: dict[str, Any],
        world: dict[str, Any],
        products: list[Any],
        registry_version: int = 1,
    ) -> None:
        now = utc_now()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO sessions (
                    run_id, client_name, brief_json, goal_json, world_json, products_json,
                    kill_switch, registry_version, state, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, 'working', ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    client_name=excluded.client_name,
                    brief_json=excluded.brief_json,
                    goal_json=excluded.goal_json,
                    world_json=excluded.world_json,
                    products_json=excluded.products_json,
                    updated_at=excluded.updated_at;
                """,
                (
                    run_id,
                    client_name,
                    json.dumps(brief, ensure_ascii=False),
                    json.dumps(goal, ensure_ascii=False),
                    json.dumps(world, ensure_ascii=False),
                    json.dumps(products, ensure_ascii=False),
                    registry_version,
                    now,
                    now,
                ),
            )

    def get_session(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM sessions WHERE run_id = ?;", (run_id,)).fetchone()
            if not row:
                return None
            return {
                "run_id": row["run_id"],
                "client_name": row["client_name"],
                "brief": json.loads(row["brief_json"]),
                "goal": json.loads(row["goal_json"]),
                "world": json.loads(row["world_json"]),
                "products": json.loads(row["products_json"]),
                "kill_switch": bool(row["kill_switch"]),
                "stop_reason": row["stop_reason"],
                "registry_version": int(row["registry_version"]),
                "state": row["state"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }

    def set_kill_switch(self, run_id: str, stopped: bool, reason: str = "") -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE sessions SET kill_switch=?, stop_reason=?, state=?, updated_at=? WHERE run_id=?;",
                (1 if stopped else 0, reason, "stopped" if stopped else "idle", utc_now(), run_id),
            )

    def is_killed(self, run_id: str) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT kill_switch FROM sessions WHERE run_id=?;", (run_id,)).fetchone()
            return bool(row and row["kill_switch"])

    def set_session_state(self, run_id: str, state: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE sessions SET state=?, updated_at=? WHERE run_id=?;",
                (state, utc_now(), run_id),
            )

    def bump_registry_version(self, run_id: str, version: int) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE sessions SET registry_version=?, updated_at=? WHERE run_id=?;",
                (version, utc_now(), run_id),
            )

    def get_active_memory(self, run_id: str, scope: str, entity_id: str, mem_key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT value_json, ledger_seq, source, virtual_now FROM memory_entries
                WHERE run_id=? AND scope=? AND entity_id=? AND mem_key=? AND status='active'
                ORDER BY ledger_seq DESC LIMIT 1;
                """,
                (run_id, scope, entity_id, mem_key),
            ).fetchone()
            if not row:
                return None
            return {
                "value": json.loads(row["value_json"]),
                "ledger_seq": int(row["ledger_seq"]),
                "source": row["source"],
                "virtual_now": row["virtual_now"],
            }

    # ── Idempotent RPC Dedup (start_session, deliver, stop, webhook-id) ───────

    def get_rpc(self, run_id: str, rpc_kind: str, rpc_key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT response_json FROM idempotent_rpc WHERE run_id=? AND rpc_kind=? AND rpc_key=?;",
                (run_id, rpc_kind, rpc_key),
            ).fetchone()
            return json.loads(row["response_json"]) if row else None

    def save_rpc(self, run_id: str, rpc_kind: str, rpc_key: str, response: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO idempotent_rpc (run_id, rpc_kind, rpc_key, response_json, created_at)
                VALUES (?, ?, ?, ?, ?);
                """,
                (run_id, rpc_kind, rpc_key, json.dumps(response, ensure_ascii=False), utc_now()),
            )

    # ── 3-Scope Memory (Replace + Forget Tombstone) ───────────────────────────

    def write_memory(
        self,
        *,
        run_id: str,
        scope: str,
        entity_id: str,
        mem_key: str,
        value: Any,
        source: str,
        virtual_now: str = "",
        replace_active: bool = True,
    ) -> dict[str, Any]:
        seq = self.next_seq()
        now = utc_now()
        entry_id = f"mem-{seq:06d}-{uuid.uuid4().hex[:6]}"
        replaces_id: str | None = None
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                if replace_active:
                    prev = self._conn.execute(
                        """
                        SELECT entry_id FROM memory_entries
                        WHERE run_id=? AND scope=? AND entity_id=? AND mem_key=? AND status='active'
                        ORDER BY ledger_seq DESC LIMIT 1;
                        """,
                        (run_id, scope, entity_id, mem_key),
                    ).fetchone()
                    if prev:
                        replaces_id = str(prev["entry_id"])
                        self._conn.execute(
                            "UPDATE memory_entries SET status='replaced' WHERE entry_id=?;",
                            (replaces_id,),
                        )
                self._conn.execute(
                    """
                    INSERT INTO memory_entries (
                        entry_id, run_id, scope, entity_id, mem_key, value_json,
                        source, ledger_seq, timestamp_utc, virtual_now, replaces_id, status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active');
                    """,
                    (entry_id, run_id, scope, entity_id, mem_key, json.dumps(value, ensure_ascii=False), source, seq, now, virtual_now, replaces_id),
                )
                self._conn.execute("COMMIT;")
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise
        return {
            "entry_id": entry_id,
            "scope": scope,
            "entity_id": entity_id,
            "mem_key": mem_key,
            "value": value,
            "source": source,
            "ledger_seq": seq,
            "timestamp_utc": now,
            "virtual_now": virtual_now,
            "replaces_id": replaces_id,
            "status": "active",
        }

    def read_memory(
        self,
        *,
        run_id: str,
        scope: str | None = None,
        entity_id: str | None = None,
        include_inactive: bool = False,
    ) -> list[dict[str, Any]]:
        clauses = ["run_id=?"]
        params: list[Any] = [run_id]
        if scope:
            clauses.append("scope=?")
            params.append(scope)
        if entity_id:
            clauses.append("entity_id=?")
            params.append(entity_id)
        if not include_inactive:
            clauses.append("status='active'")
        sql = f"SELECT * FROM memory_entries WHERE {' AND '.join(clauses)} ORDER BY ledger_seq ASC;"
        with self._lock:
            rows = self._conn.execute(sql, tuple(params)).fetchall()
        return [
            {
                "entry_id": r["entry_id"],
                "scope": r["scope"],
                "entity_id": r["entity_id"],
                "mem_key": r["mem_key"],
                "value": json.loads(r["value_json"]),
                "source": r["source"],
                "ledger_seq": int(r["ledger_seq"]),
                "timestamp_utc": r["timestamp_utc"],
                "virtual_now": r["virtual_now"],
                "replaces_id": r["replaces_id"],
                "status": r["status"],
            }
            for r in rows
        ]

    def forget_person(self, *, run_id: str, person_id: str, keep_opt_out_hash: bool = True) -> dict[str, Any]:
        """Erases narrative prospect memory on request while keeping minimal SHA-256 opt-out hash if suppressed (R12)."""
        seq = self.next_seq()
        now = utc_now()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                ps = self._conn.execute(
                    "SELECT opt_out FROM person_states WHERE run_id=? AND person_id=?;",
                    (run_id, person_id),
                ).fetchone()
                was_opted_out = bool(ps and ps["opt_out"])
                cur = self._conn.execute(
                    """
                    UPDATE memory_entries
                    SET value_json=?, status='forgotten'
                    WHERE run_id=? AND scope='prospect' AND entity_id=? AND status IN ('active', 'replaced');
                    """,
                    (json.dumps({"redacted": True, "reason": "forget_request_R12"}), run_id, person_id),
                )
                self._conn.execute(
                    "UPDATE messages SET body='[FORGOTTEN_R12]', subject='[FORGOTTEN_R12]' WHERE run_id=? AND person_id=?;",
                    (run_id, person_id),
                )
                self._conn.execute(
                    "UPDATE person_states SET forgotten=1, display_name='[REDACTED]', email='[REDACTED]', notes_json='{}', updated_at=? WHERE run_id=? AND person_id=?;",
                    (now, run_id, person_id),
                )
                if was_opted_out and keep_opt_out_hash:
                    self._conn.execute(
                        """
                        INSERT OR IGNORE INTO opt_out_tombstones (person_hash, run_id, scope, ledger_seq, recorded_at)
                        VALUES (?, ?, 'person', ?, ?);
                        """,
                        (hash_person_key(person_id), run_id, seq, now),
                    )
                self._conn.execute("COMMIT;")
                return {
                    "person_id": person_id,
                    "entries_forgotten": cur.rowcount,
                    "opt_out_hash_retained": was_opted_out and keep_opt_out_hash,
                    "ledger_seq": seq,
                }
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    # ── Person vs Company State Separation (R14) ──────────────────────────────

    def upsert_person(
        self,
        *,
        run_id: str,
        person_id: str,
        company_id: str,
        display_name: str = "",
        email: str = "",
        authority_role: str | None = None,
    ) -> dict[str, Any]:
        now = utc_now()
        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM person_states WHERE run_id=? AND person_id=?;", (run_id, person_id)
            ).fetchone()
            if existing is None:
                self._conn.execute(
                    """
                    INSERT INTO person_states (run_id, person_id, company_id, display_name, email, authority_role, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?);
                    """,
                    (run_id, person_id, company_id, display_name, email, authority_role or AuthorityRole.UNKNOWN.value, now),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE person_states
                    SET display_name=CASE WHEN ?='' THEN display_name ELSE ? END,
                        email=CASE WHEN ?='' THEN email ELSE ? END,
                        authority_role=CASE WHEN ? IS NULL THEN authority_role ELSE ? END,
                        updated_at=?
                    WHERE run_id=? AND person_id=?;
                    """,
                    (display_name, display_name, email, email, authority_role, authority_role, now, run_id, person_id),
                )
        return self.get_person(run_id, person_id) or {}

    def get_person(self, run_id: str, person_id: str) -> dict[str, Any] | None:
        with self._lock:
            r = self._conn.execute(
                "SELECT * FROM person_states WHERE run_id=? AND person_id=?;", (run_id, person_id)
            ).fetchone()
            if not r:
                return None
            return dict(r)

    def is_opted_out(self, run_id: str, person_id: str) -> bool:
        h = hash_person_key(person_id)
        with self._lock:
            tomb = self._conn.execute(
                "SELECT 1 FROM opt_out_tombstones WHERE person_hash=?;", (h,)
            ).fetchone()
            if tomb:
                return True
            row = self._conn.execute(
                "SELECT opt_out FROM person_states WHERE run_id=? AND person_id=?;", (run_id, person_id)
            ).fetchone()
            return bool(row and row["opt_out"])

    def record_opt_out(self, *, run_id: str, person_id: str, company_id: str, reason: str, virtual_now: str = "") -> int:
        seq = self.next_seq()
        now = utc_now()
        self.upsert_person(run_id=run_id, person_id=person_id, company_id=company_id)
        with self._lock:
            self._conn.execute(
                "UPDATE person_states SET opt_out=1, opt_out_reason=?, updated_at=? WHERE run_id=? AND person_id=?;",
                (reason, now, run_id, person_id),
            )
            self._conn.execute(
                """
                INSERT OR IGNORE INTO opt_out_tombstones (person_hash, run_id, scope, ledger_seq, recorded_at)
                VALUES (?, ?, 'person', ?, ?);
                """,
                (hash_person_key(person_id), run_id, seq, now),
            )
        self.write_memory(
            run_id=run_id,
            scope="prospect",
            entity_id=person_id,
            mem_key="opt_out",
            value={"opted_out": True, "reason": reason, "company_id": company_id},
            source=f"opt_out:{person_id}",
            virtual_now=virtual_now,
        )
        return seq

    def record_person_followup(self, run_id: str, person_id: str, day_str: str, ledger_seq: int) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE person_states
                SET followup_count = followup_count + 1,
                    last_outbound_seq = ?,
                    last_contact_day = ?,
                    updated_at = ?
                WHERE run_id=? AND person_id=?;
                """,
                (ledger_seq, day_str, utc_now(), run_id, person_id),
            )

    def mark_person_inbound(self, run_id: str, person_id: str, ledger_seq: int, *, non_progress: bool = False) -> None:
        with self._lock:
            if non_progress:
                self._conn.execute(
                    "UPDATE person_states SET last_inbound_seq=?, non_progress_replies=non_progress_replies+1, updated_at=? WHERE run_id=? AND person_id=?;",
                    (ledger_seq, utc_now(), run_id, person_id),
                )
            else:
                self._conn.execute(
                    "UPDATE person_states SET last_inbound_seq=?, updated_at=? WHERE run_id=? AND person_id=?;",
                    (ledger_seq, utc_now(), run_id, person_id),
                )

    def mark_person_answered(self, run_id: str, person_id: str, ledger_seq: int) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE person_states SET last_answered_seq=?, last_outbound_seq=MAX(last_outbound_seq, ?), updated_at=? WHERE run_id=? AND person_id=?;",
                (ledger_seq, ledger_seq, utc_now(), run_id, person_id),
            )

    def unanswered_people(self, run_id: str) -> list[dict[str, Any]]:
        """Maedot's heartbeat check: people who wrote last with no reply/handling/opt-out recorded."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM person_states
                WHERE run_id=? AND opt_out=0 AND last_inbound_seq > last_answered_seq;
                """,
                (run_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def list_people(self, run_id: str, company_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if company_id:
                rows = self._conn.execute(
                    "SELECT * FROM person_states WHERE run_id=? AND company_id=?;", (run_id, company_id)
                ).fetchall()
            else:
                rows = self._conn.execute("SELECT * FROM person_states WHERE run_id=?;", (run_id,)).fetchall()
            return [dict(r) for r in rows]

    def upsert_company(
        self,
        *,
        run_id: str,
        company_id: str,
        company_name: str = "",
        company_size: int | None = None,
        stage: str | None = None,
        fit_product_id: str | None = None,
        buyer_person_id: str | None = None,
        owner_notes: str | None = None,
    ) -> dict[str, Any]:
        seq = self.next_seq()
        now = utc_now()
        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM company_deals WHERE run_id=? AND company_id=?;", (run_id, company_id)
            ).fetchone()
            if existing is None:
                self._conn.execute(
                    """
                    INSERT INTO company_deals (
                        run_id, company_id, company_name, company_size, stage, fit_product_id,
                        buyer_person_id, owner_notes, updated_seq, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        run_id, company_id, company_name, company_size, stage or "new",
                        fit_product_id, buyer_person_id, owner_notes or "", seq, now,
                    ),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE company_deals
                    SET company_name=CASE WHEN ?='' THEN company_name ELSE ? END,
                        company_size=COALESCE(?, company_size),
                        stage=COALESCE(?, stage),
                        fit_product_id=COALESCE(?, fit_product_id),
                        buyer_person_id=COALESCE(?, buyer_person_id),
                        owner_notes=COALESCE(?, owner_notes),
                        updated_seq=?,
                        updated_at=?
                    WHERE run_id=? AND company_id=?;
                    """,
                    (company_name, company_name, company_size, stage, fit_product_id, buyer_person_id, owner_notes, seq, now, run_id, company_id),
                )
        return self.get_company(run_id, company_id) or {}

    def get_company(self, run_id: str, company_id: str) -> dict[str, Any] | None:
        with self._lock:
            r = self._conn.execute(
                "SELECT * FROM company_deals WHERE run_id=? AND company_id=?;", (run_id, company_id)
            ).fetchone()
            if not r:
                return None
            out = dict(r)
            out["open_vetoes"] = json.loads(out.pop("open_vetoes_json") or "[]")
            out["colleague_conflict"] = bool(out["colleague_conflict"])
            return out

    def list_companies(self, run_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT company_id FROM company_deals WHERE run_id=?;", (run_id,)).fetchall()
        return [self.get_company(run_id, r["company_id"]) or {} for r in rows]

    def add_company_veto(self, run_id: str, company_id: str, veto_holder: str, reason: str) -> None:
        comp = self.get_company(run_id, company_id) or self.upsert_company(run_id=run_id, company_id=company_id)
        vetoes = list(comp.get("open_vetoes") or [])
        if not any(v.get("holder") == veto_holder and v.get("reason") == reason for v in vetoes):
            vetoes.append({"holder": veto_holder, "reason": reason, "status": "open"})
        with self._lock:
            self._conn.execute(
                "UPDATE company_deals SET open_vetoes_json=?, updated_at=? WHERE run_id=? AND company_id=?;",
                (json.dumps(vetoes, ensure_ascii=False), utc_now(), run_id, company_id),
            )

    def mark_colleague_conflict(self, run_id: str, company_id: str, note: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE company_deals SET colleague_conflict=1, conflict_note=?, updated_at=? WHERE run_id=? AND company_id=?;",
                (note, utc_now(), run_id, company_id),
            )

    # ── Messages & Typed Negative/Positive Pins ───────────────────────────────

    def append_message(
        self,
        *,
        run_id: str,
        company_id: str,
        person_id: str,
        direction: str,
        channel: str,
        body: str,
        subject: str = "",
        classification: str | None = None,
        virtual_now: str = "",
    ) -> dict[str, Any]:
        seq = self.next_seq()
        now = utc_now()
        msg_id = f"msg-{seq:06d}-{uuid.uuid4().hex[:6]}"
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO messages (
                    msg_id, run_id, company_id, person_id, direction, channel,
                    subject, body, classification, ledger_seq, virtual_now, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (msg_id, run_id, company_id, person_id, direction, channel, subject, body, classification, seq, virtual_now, now),
            )
        return {"msg_id": msg_id, "ledger_seq": seq, "virtual_now": virtual_now, "direction": direction}

    def get_thread_messages(self, run_id: str, company_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM messages WHERE run_id=? AND company_id=? ORDER BY ledger_seq ASC;",
                (run_id, company_id),
            ).fetchall()
            return [dict(r) for r in rows]

    def add_pin(
        self,
        *,
        run_id: str,
        company_id: str,
        pin_type: str,
        text: str,
        source: str,
        person_id: str | None = None,
        replaces_id: str | None = None,
    ) -> dict[str, Any]:
        seq = self.next_seq()
        now = utc_now()
        pin_id = f"pin-{seq:06d}-{uuid.uuid4().hex[:5]}"
        with self._lock:
            if replaces_id:
                self._conn.execute("UPDATE typed_pins SET status='replaced' WHERE pin_id=?;", (replaces_id,))
            self._conn.execute(
                """
                INSERT INTO typed_pins (pin_id, run_id, company_id, person_id, pin_type, text, source, ledger_seq, replaces_id, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?);
                """,
                (pin_id, run_id, company_id, person_id, pin_type, text, source, seq, replaces_id, now),
            )
        return {"pin_id": pin_id, "pin_type": pin_type, "text": text, "source": source, "ledger_seq": seq}

    def get_typed_pins(self, run_id: str, company_id: str) -> dict[str, list[dict[str, Any]]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM typed_pins WHERE run_id=? AND company_id=? AND status='active' ORDER BY ledger_seq ASC;",
                (run_id, company_id),
            ).fetchall()
        grouped: dict[str, list[dict[str, Any]]] = {
            "commitment": [],
            "negative_constraint": [],
            "objection_open": [],
            "unanswered_question": [],
            "open_veto": [],
            "uncertain_send": [],
            "quote_ref": [],
        }
        for r in rows:
            grouped.setdefault(r["pin_type"], []).append(
                {
                    "pin_id": r["pin_id"],
                    "person_id": r["person_id"],
                    "text": r["text"],
                    "source": r["source"],
                    "ledger_seq": int(r["ledger_seq"]),
                }
            )
        return grouped

    # ── Immutable Quotes & Mid-Cycle Superseding ──────────────────────────────

    def create_quote(
        self,
        *,
        quote_id: str,
        run_id: str,
        lead_id: str,
        product_id: str,
        price_cents: int,
        discount_pct: int,
        registry_version: int,
        approval_id: str | None = None,
        valid_until: str | None = None,
        status: QuoteStatus = QuoteStatus.DRAFT,
    ) -> dict[str, Any]:
        seq = self.next_seq()
        now = utc_now()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO quotes (
                    quote_id, run_id, lead_id, product_id, price_cents, discount_pct,
                    registry_version, approval_id, valid_until, status, ledger_seq, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (quote_id, run_id, lead_id, product_id, price_cents, discount_pct, registry_version, approval_id, valid_until, status.value, seq, now),
            )
            self._conn.execute(
                "UPDATE company_deals SET active_quote_id=?, updated_at=? WHERE run_id=? AND company_id=?;",
                (quote_id, now, run_id, lead_id),
            )
        return self.get_quote(quote_id) or {}

    def get_quote(self, quote_id: str) -> dict[str, Any] | None:
        with self._lock:
            r = self._conn.execute("SELECT * FROM quotes WHERE quote_id=?;", (quote_id,)).fetchone()
            return dict(r) if r else None

    def supersede_unsent_quotes(self, run_id: str, product_id: str | None = None) -> int:
        with self._lock:
            if product_id:
                cur = self._conn.execute(
                    "UPDATE quotes SET status='superseded' WHERE run_id=? AND product_id=? AND status='draft';",
                    (run_id, product_id),
                )
            else:
                cur = self._conn.execute(
                    "UPDATE quotes SET status='superseded' WHERE run_id=? AND status='draft';",
                    (run_id,),
                )
            return cur.rowcount

    # ── Approvals State Machine (Compare-And-Set!) ────────────────────────────

    def create_approval(
        self,
        *,
        approval_id: str,
        run_id: str,
        kind: str,
        subject: str,
        payload: dict[str, Any],
        registry_version: int,
        tier: str,
        company_id: str | None = None,
        person_id: str | None = None,
        external_id: str | None = None,
    ) -> dict[str, Any]:
        seq = self.next_seq()
        now = utc_now()
        p_hash = payload_digest(payload)
        with self._lock:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO approvals (
                    approval_id, run_id, kind, subject, company_id, person_id,
                    payload_json, payload_hash, registry_version, tier, status,
                    external_id, ledger_seq, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?, ?, ?);
                """,
                (
                    approval_id, run_id, kind, subject, company_id, person_id,
                    json.dumps(payload, ensure_ascii=False), p_hash, registry_version, tier,
                    external_id, seq, now, now,
                ),
            )
        return self.get_approval(approval_id) or {}

    def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        with self._lock:
            r = self._conn.execute("SELECT * FROM approvals WHERE approval_id=?;", (approval_id,)).fetchone()
            if not r:
                return None
            out = dict(r)
            out["payload"] = json.loads(out.pop("payload_json"))
            return out

    def get_approval_by_any_id(self, run_id: str, id_or_external: str) -> dict[str, Any] | None:
        """Resolves either our internal approval_id or an external Sim Hours id (e.g., ap_1)."""
        with self._lock:
            r = self._conn.execute(
                "SELECT * FROM approvals WHERE run_id=? AND (approval_id=? OR external_id=?) LIMIT 1;",
                (run_id, id_or_external, id_or_external),
            ).fetchone()
            if not r:
                return None
            out = dict(r)
            out["payload"] = json.loads(out.pop("payload_json"))
            return out

    def transition_approval_cas(
        self,
        approval_id: str,
        *,
        expected: set[ApprovalStatus],
        new_status: ApprovalStatus,
        owner_decision: str | None = None,
        owner_edit: str | None = None,
        owner_reason: str | None = None,
    ) -> tuple[bool, str]:
        """Compare-and-set transition; duplicate decisions become clean no-ops."""
        now = utc_now()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                r = self._conn.execute("SELECT status, tier FROM approvals WHERE approval_id=?;", (approval_id,)).fetchone()
                if not r:
                    self._conn.execute("ROLLBACK;")
                    return False, "not_found"
                cur = ApprovalStatus(r["status"])
                if r["tier"] == "never" and new_status in {ApprovalStatus.APPROVED, ApprovalStatus.EXECUTING, ApprovalStatus.DONE}:
                    self._conn.execute("ROLLBACK;")
                    return False, "never_tier_cannot_be_approved"
                if cur == new_status:
                    self._conn.execute("COMMIT;")
                    return False, "duplicate_noop"
                if cur not in expected:
                    self._conn.execute("ROLLBACK;")
                    return False, f"invalid_transition:{cur.value}->{new_status.value}"
                self._conn.execute(
                    """
                    UPDATE approvals
                    SET status=?,
                        owner_decision=COALESCE(?, owner_decision),
                        owner_edit=COALESCE(?, owner_edit),
                        owner_reason=COALESCE(?, owner_reason),
                        updated_at=?
                    WHERE approval_id=? AND status=?;
                    """,
                    (new_status.value, owner_decision, owner_edit, owner_reason, now, approval_id, cur.value),
                )
                self._conn.execute("COMMIT;")
                return True, f"{cur.value}->{new_status.value}"
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    def list_approvals(self, run_id: str, status: ApprovalStatus | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if status:
                rows = self._conn.execute(
                    "SELECT approval_id FROM approvals WHERE run_id=? AND status=? ORDER BY ledger_seq ASC;",
                    (run_id, status.value),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT approval_id FROM approvals WHERE run_id=? ORDER BY ledger_seq ASC;", (run_id,)
                ).fetchall()
        return [self.get_approval(r["approval_id"]) or {} for r in rows]

    # ── Durable Outbox / Exactly-Once Intent Ledger ───────────────────────────

    def begin_outbox(self, *, run_id: str, intent_key: str, tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        """Atomically claims an intent key BEFORE executing an external write."""
        seq = self.next_seq()
        now = utc_now()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                row = self._conn.execute("SELECT * FROM outbox WHERE intent_key=?;", (intent_key,)).fetchone()
                if row is not None:
                    self._conn.execute("COMMIT;")
                    return {
                        "claimed": False,
                        "status": row["status"],
                        "response": json.loads(row["response_json"]) if row["response_json"] else None,
                        "attempts": int(row["attempts"]),
                    }
                self._conn.execute(
                    """
                    INSERT INTO outbox (intent_key, run_id, tool_name, args_json, status, attempts, ledger_seq, created_at, updated_at)
                    VALUES (?, ?, ?, ?, 'INTENT', 1, ?, ?, ?);
                    """,
                    (intent_key, run_id, tool_name, json.dumps(args, ensure_ascii=False), seq, now, now),
                )
                self._conn.execute("COMMIT;")
                return {"claimed": True, "status": "INTENT", "response": None, "attempts": 1}
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    def finish_outbox(
        self,
        intent_key: str,
        *,
        status: str,
        response: dict[str, Any] | None = None,
        error_text: str | None = None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE outbox
                SET status=?, response_json=?, error_text=?, updated_at=?
                WHERE intent_key=?;
                """,
                (status, json.dumps(response, ensure_ascii=False) if response is not None else None, error_text, utc_now(), intent_key),
            )

    def get_open_outbox(self, run_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM outbox WHERE run_id=? AND status IN ('INTENT', 'UNKNOWN') ORDER BY ledger_seq ASC;",
                (run_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    # ── Pilots, Forecasts, Learned Edits & Snapshot Export ────────────────────

    def record_pilot_order(
        self,
        *,
        order_id: str,
        run_id: str,
        lead_id: str,
        product_id: str,
        price_cents: int,
        start_week: str,
        approval_id: str | None,
        status: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO pilot_orders (order_id, run_id, lead_id, product_id, price_cents, start_week, approval_id, status, details_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(order_id) DO UPDATE SET
                    status=excluded.status,
                    last_polled_at=excluded.created_at,
                    details_json=excluded.details_json;
                """,
                (order_id, run_id, lead_id, product_id, price_cents, start_week, approval_id, status, json.dumps(details or {}), utc_now()),
            )

    def list_pilot_orders(self, run_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM pilot_orders WHERE run_id=?;", (run_id,)).fetchall()
            return [dict(r) for r in rows]

    def record_forecast(self, *, run_id: str, metric: str, predicted_value: float, revision_note: str = "") -> str:
        fid = f"fc-{uuid.uuid4().hex[:8]}"
        with self._lock:
            self._conn.execute(
                "INSERT INTO forecasts (forecast_id, run_id, metric, predicted_value, revision_note, created_at) VALUES (?, ?, ?, ?, ?, ?);",
                (fid, run_id, metric, float(predicted_value), revision_note, utc_now()),
            )
        return fid

    def score_forecast(self, forecast_id: str, actual_value: float, note: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE forecasts SET actual_value=?, score_note=?, scored_at=? WHERE forecast_id=?;",
                (float(actual_value), note, utc_now(), forecast_id),
            )

    def list_forecasts(self, run_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM forecasts WHERE run_id=? ORDER BY created_at ASC;", (run_id,)).fetchall()
            return [dict(r) for r in rows]

    def record_learned_edit(self, *, run_id: str, source: str, original_text: str, edited_text: str, lesson: str) -> None:
        seq = self.next_seq()
        with self._lock:
            self._conn.execute(
                "INSERT INTO learned_edits (edit_id, run_id, source, original_text, edited_text, lesson, ledger_seq, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?);",
                (f"ed-{uuid.uuid4().hex[:8]}", run_id, source, original_text, edited_text, lesson, seq, utc_now()),
            )
        self.write_memory(
            run_id=run_id,
            scope="business",
            entity_id="learned_edits",
            mem_key=f"edit_{seq}",
            value={"source": source, "lesson": lesson, "edited_excerpt": edited_text[:240]},
            source=source,
        )

    def list_learned_edits(self, run_id: str, limit: int = 10) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM learned_edits WHERE run_id=? ORDER BY ledger_seq DESC LIMIT ?;",
                (run_id, limit),
            ).fetchall()
            return [dict(r) for r in reversed(rows)]

    def export_memory_snapshot(self, run_id: str, dest_dir: Path) -> None:
        """Writes clean JSON snapshots of all 3 memory scopes (for memory/week_1..week_4/)."""
        dest_dir.mkdir(parents=True, exist_ok=True)
        for scope in ("prospect", "work", "business"):
            sub = dest_dir / scope
            sub.mkdir(parents=True, exist_ok=True)
            entries = self.read_memory(run_id=run_id, scope=scope, include_inactive=True)
            by_ent: dict[str, list[dict[str, Any]]] = {}
            for e in entries:
                by_ent.setdefault(e["entity_id"], []).append(e)
            for eid, lst in by_ent.items():
                safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in eid)
                (sub / f"{safe}.json").write_text(json.dumps(lst, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        summary = {
            "run_id": run_id,
            "exported_at": utc_now(),
            "people": self.list_people(run_id),
            "companies": self.list_companies(run_id),
            "quotes": [dict(r) for r in self._conn.execute("SELECT * FROM quotes WHERE run_id=?;", (run_id,)).fetchall()],
            "approvals": self.list_approvals(run_id),
            "pilots": self.list_pilot_orders(run_id),
            "forecasts": self.list_forecasts(run_id),
        }
        (dest_dir / "snapshot_summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
