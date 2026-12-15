"""Durable terminal jobs, separate from the per-publication attempts in Store.

One module process owns this database. The scheduler and the panel share a queue. A lease
moves a watch job past its cancellable read phase BEFORE publication, in the same database.
"""
from __future__ import annotations

import json
import uuid

from .domain import (
    Activation,
    AdapterKind,
    BindingConfig,
    Channel,
    DomainError,
    SignalPin,
    content_digest,
)
from .recipes import RECIPES, DailyWatchRecipe
from .store import Store


def watch_config(workspace: str, recipe: DailyWatchRecipe) -> BindingConfig:
    origin = recipe.derived_from
    version = origin.get("factorVersionId")
    return BindingConfig(
        binding_id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"talyx:watch:{workspace}:{recipe.recipe_id}")),
        object_id=origin["strategyObjectId"], baseline_run_id=origin["baselineRunId"],
        source_digest=content_digest(origin), params_digest=recipe.digest(),
        settings_digest=content_digest(recipe.specification()["preprocessing"]),
        engine_identity=f"daily-watch/{recipe.recipe_version}", adapter_kind=AdapterKind.RANKED_TARGETS,
        signal_pins=(SignalPin("signal", version),) if version else (), market=recipe.market,
        timezone=recipe.timezone, channels=frozenset({Channel.WATCH}), rolling_policy=recipe.recipe_id,
    )


def refuse(code: str):
    raise DomainError(code=code, message=code)


def _job(row) -> dict:
    if row is None:
        refuse("not_found")
    return {"id": row["id"], "bindingId": row["binding"], "revision": row["revision"],
            "mode": row["mode"], "sessionDate": row["day"], "state": row["state"], "stage": row["stage"],
            "createdAtMs": row["created"], "finishedAtMs": row["ended"], "result": json.loads(row["result"]),
            "cancellable": row["state"] == "queued" or (row["state"] == "running" and row["stage"] == "reading")}


class DeskStore(Store):
    def open_desk(self):
        self.migrate()
        with self._tx() as tx:
            tx.execute("""CREATE TABLE IF NOT EXISTS desk_jobs (
                ws TEXT NOT NULL, id TEXT NOT NULL, binding TEXT NOT NULL, revision INTEGER NOT NULL,
                mode TEXT NOT NULL, day TEXT NOT NULL, request TEXT NOT NULL, state TEXT NOT NULL,
                stage TEXT NOT NULL, created INTEGER NOT NULL, ended INTEGER, result TEXT NOT NULL DEFAULT '{}',
                PRIMARY KEY(ws,id))""")
            tx.execute("CREATE INDEX IF NOT EXISTS desk_recent ON desk_jobs(ws, created DESC)")
            tx.execute("""CREATE TABLE IF NOT EXISTS desk_alerts (
                ws TEXT, binding TEXT, day TEXT, kind TEXT, body TEXT, created INTEGER,
                PRIMARY KEY(ws,binding,day,kind))""")
            tx.execute("CREATE TABLE IF NOT EXISTS desk_preferences(ws TEXT PRIMARY KEY, notifications INTEGER)")
            # No remote submissions: these jobs only read providers and commit locally. The audit
            # receipt is in the exact same transaction as publication, including on reuse.
            for row in tx.execute("SELECT * FROM desk_jobs WHERE state='running'").fetchall():
                owner = 'desk:' + row['id']
                ws = row['ws']
                receipt = tx.execute("SELECT subject_json FROM audit_log WHERE workspace_id=? AND actor=? "
                                     "AND action='watch_revisions_audit' ORDER BY audit_id DESC LIMIT 1",
                                     (ws, owner)).fetchone()
                tx.execute("UPDATE attempts SET job_state='failed', ended_at_ms=?, error_json=? WHERE workspace_id=? "
                           "AND ended_at_ms IS NULL AND job_state!='unknown' AND slot_id IN (SELECT slot_id FROM "
                           "day_slots WHERE workspace_id=? AND lease_owner=?)", (self._now(),
                           '{"code":"interrupted"}', ws, ws, owner))
                tx.execute("UPDATE day_slots SET lease_owner=NULL, lease_token=lease_token+1, lease_expires_at_ms=NULL "
                           "WHERE workspace_id=? AND lease_owner=?", (ws, owner))
                if receipt:
                    fields = json.loads(receipt[0])
                    result = {"snapshotId": fields['snapshotId'], "reused": fields['reused']}
                    self._finish(tx, row, 'succeeded', 'reconciled', result)
                else:
                    # An import can be retried idempotently; never infer a new import from an old run.
                    self._finish(tx, row, 'blocked', 'interrupted', {"blockingCodes": ['interrupted']})

    def summaries(self, ws, *, before=None, limit=1500):
        # Keep all large rankings out of the dashboard. Only a selected snapshot needs its JSON.
        with self._lock:
            rows = self._conn().execute('''SELECT s.snapshot_id AS snapshotId, s.slot_id AS slotId,
                s.revision_no AS revisionNo, s.validity, s.manifest_id AS manifestId, s.request_key AS requestKey,
                s.content_digest AS contentDigest, s.published_at_ms AS publishedAtMs,
                s.previous_snapshot_id AS previousSnapshotId, d.binding_id AS bindingId,
                d.revision AS bindingRevision, d.market, d.session_date AS sessionDate, d.channel, d.mode,
                d.success_snapshot_id=s.snapshot_id AS isLatest,
                json_extract(s.payload_json,'$.outcome') AS outcome, json_extract(s.payload_json,'$.decisionAt') AS decisionAt,
                json_extract(s.payload_json,'$.decisionId') AS decisionId, json_extract(s.payload_json,'$.sourceRunId') AS sourceRunId,
                json_array_length(s.payload_json,'$.targets') AS targetCounts,
                json_array_length(s.payload_json,'$.ranking') AS rankingCount,
                json_array_length(s.payload_json,'$.events') AS eventCounts
                FROM day_slots d JOIN snapshots s USING (workspace_id,slot_id)
                WHERE d.workspace_id=? AND (? IS NULL OR d.session_date<?)
                ORDER BY d.session_date DESC,s.published_at_ms DESC,s.revision_no DESC,s.snapshot_id LIMIT ?''',
                (ws, before, before, limit)).fetchall()
        return [{**dict(r), 'isLatest': bool(r['isLatest'])} for r in rows]

    def dashboard(self, ws):
        with self._lock:
            db = self._conn()
            bindings, imported, names = [], {}, {}
            for b in self.list_bindings(ws):
                rev = self.get_revision_config(ws, b['bindingId'], b['currentRevision'])
                cfg = rev['config']
                recipe_id = cfg.get('rollingPolicy') if 'watch' in cfg['channels'] else None
                recipe = RECIPES.get(recipe_id)
                if not recipe_id:
                    imported[cfg['baselineRunId']] = b['bindingId']
                names[b['bindingId']] = recipe.strategy_name if recipe else (
                    (rev['validation'] or {}).get('strategyName') or None)
                bindings.append({**b, 'baselineRunId': cfg['baselineRunId'], 'recipeId': recipe_id,
                                 'name': names[b['bindingId']],
                                 'verified': bool(rev['verifiedAtMs'] and (rev['validation'] or {}).get('parity') == 'passed'
                                                  and (not recipe_id or (recipe and cfg['paramsDigest'] == recipe.digest())))})
            jobs = [_job(r) for r in db.execute('SELECT * FROM desk_jobs WHERE ws=? ORDER BY created DESC,rowid DESC LIMIT 100', (ws,))]
            preferences = db.execute('SELECT notifications FROM desk_preferences WHERE ws=?', (ws,)).fetchone()
            notices = [json.loads(r[0]) for r in db.execute('SELECT body FROM desk_alerts WHERE ws=? ORDER BY created DESC LIMIT 20', (ws,))]
            recipes = [{**r.specification(), **r.identity(), 'bindingId': watch_config(ws, r).binding_id,
                        'historyBindingId': imported.get(r.derived_from['baselineRunId'])} for r in RECIPES.values()]
            history = [{**row, 'bindingName': names.get(row['bindingId'])} for row in self.summaries(ws)]
            return {'recipes': recipes, 'bindings': bindings, 'history': history, 'jobs': jobs,
                    'notifications': bool(preferences and preferences[0]), 'notices': notices}

    def latest_watch_session_date(self, ws):
        """Newest published watch snapshot date in this workspace, read-only and indexed; never scans payloads."""
        with self._lock:
            row = self._conn().execute(
                "SELECT MAX(d.session_date) AS day FROM day_slots d JOIN snapshots s"
                " ON s.workspace_id=d.workspace_id AND s.slot_id=d.slot_id"
                " WHERE d.workspace_id=? AND d.channel=? AND d.session_date IS NOT NULL",
                (ws, Channel.WATCH.value)).fetchone()
            return row["day"] if row and row["day"] else None

    def preferences(self, ws, enabled):
        with self._tx() as tx:
            tx.execute('INSERT OR REPLACE INTO desk_preferences VALUES (?,?)', (ws, int(enabled)))
            self._audit(tx, ws, 'desk_notifications', {'enabled': enabled})
        return {'notifications': enabled}

    def enqueue(self, ws, job_id, binding, revision, mode, day, request):
        encoded = json.dumps(request, sort_keys=True)
        with self._tx() as tx:
            found = tx.execute('SELECT * FROM desk_jobs WHERE ws=? AND id=?', (ws, job_id)).fetchone()
            if found is not None:
                same = (found['request'] == encoded and found['binding'] == binding and found['mode'] == mode
                        and found['day'] == day and found['revision'] == revision)
                if not same:
                    refuse('conflict')
                return _job(found)
            if tx.execute("SELECT 1 FROM desk_jobs WHERE ws=? AND binding=? AND ended IS NULL",
                          (ws, binding)).fetchone():
                refuse('job_busy')
            tx.execute("INSERT INTO desk_jobs (ws,id,binding,revision,mode,day,request,state,stage,created) "
                       "VALUES (?,?,?,?,?,?,?,'queued','queued',?)",
                       (ws, job_id, binding, revision, mode, day, encoded, self._now()))
            return self.job(ws, job_id)

    def job(self, ws, job_id):
        with self._lock:
            return _job(self._conn().execute('SELECT * FROM desk_jobs WHERE ws=? AND id=?', (ws, job_id)).fetchone())

    def claim(self):
        with self._tx() as tx:
            row = tx.execute("SELECT * FROM desk_jobs WHERE state='queued' ORDER BY created,rowid LIMIT 1").fetchone()
            if not row:
                return None
            stage = 'importing' if row['mode'] == 'import' else 'reading'
            tx.execute("UPDATE desk_jobs SET state='running',stage=? WHERE ws=? AND id=?", (stage, row['ws'], row['id']))
            return row['ws'], self.job(row['ws'], row['id']), json.loads(row['request'])

    def acquire_lease(self, workspace_id, slot_id, owner, ttl_ms, *, explicit_validation=False):
        lease = super().acquire_lease(workspace_id, slot_id, owner, ttl_ms, explicit_validation=explicit_validation)
        if owner.startswith('desk:'):
            with self._tx() as tx:
                changed = tx.execute("UPDATE desk_jobs SET stage='publishing' WHERE ws=? AND id=? AND state='running'",
                                     (workspace_id, owner[5:])).rowcount
            if not changed:
                # A cancel landed between the lease and this transaction: nothing may publish under it.
                self.release_lease(workspace_id, slot_id, lease.token)
                refuse('attempt_cancelled')
        return lease

    def cancel(self, ws, job_id):
        with self._tx() as tx:
            job = self.job(ws, job_id)
            if not job['cancellable']:
                refuse('not_cancellable')
            tx.execute("UPDATE desk_jobs SET state='cancelled',stage='cancelled',ended=? WHERE ws=? AND id=?",
                       (self._now(), ws, job_id))
            return self.job(ws, job_id)

    def finish(self, ws, job_id, state, stage, result):
        with self._tx() as tx:
            row = tx.execute("SELECT * FROM desk_jobs WHERE ws=? AND id=? AND state='running'", (ws, job_id)).fetchone()
            if row:
                self._finish(tx, row, state, stage, result)

    def _finish(self, tx, row, state, stage, result):
        now, ws, binding, day = self._now(), row['ws'], row['binding'], row['day']
        tx.execute('UPDATE desk_jobs SET state=?,stage=?,result=?,ended=? WHERE ws=? AND id=?',
                   (state, stage, json.dumps(result), now, ws, row['id']))
        if row['mode'] != 'forward' or not tx.execute(
                'SELECT 1 FROM desk_preferences WHERE ws=? AND notifications=1', (ws,)).fetchone():
            return
        kind = 'blocked'
        if state == 'succeeded':
            if result.get('reused'):
                return
            prior = tx.execute('SELECT kind FROM desk_alerts WHERE ws=? AND binding=? ORDER BY created DESC LIMIT 1',
                               (ws, binding)).fetchone()
            kind = 'recovered' if prior and prior[0] == 'blocked' else 'published'
        notice = {'id': row['id'], 'bindingId': binding, 'sessionDate': day, 'kind': kind, 'createdAtMs': now, **result}
        tx.execute('INSERT OR IGNORE INTO desk_alerts VALUES (?,?,?,?,?,?)',
                   (ws, binding, day, kind, json.dumps(notice), now))

    def enabled(self):
        with self._lock:
            return [tuple(r) for r in self._conn().execute('''SELECT b.workspace_id,b.binding_id,b.active_revision,
                    json_extract(r.config_json,'$.rollingPolicy') FROM bindings b JOIN binding_revisions r
                    ON b.workspace_id=r.workspace_id AND b.binding_id=r.binding_id AND b.active_revision=r.revision
                    WHERE b.activation=?''', (Activation.ENABLED.value,))]

    def already_ran(self, ws, binding, revision, day):
        with self._lock:
            return bool(self._conn().execute("SELECT 1 FROM desk_jobs WHERE ws=? AND binding=? AND revision=? "
                                             "AND mode='forward' AND day=? AND state!='cancelled'",
                                             (ws, binding, revision, day)).fetchone())
