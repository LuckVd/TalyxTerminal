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
from .recipes import RECIPES, DailyWatchRecipe, template_catalog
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
    keys = row.keys() if hasattr(row, "keys") else []
    progress_raw = row["progress"] if "progress" in keys else "{}"
    updated = row["updated"] if "updated" in keys else row["created"]
    progress = json.loads(progress_raw or "{}")
    if not isinstance(progress, dict):
        progress = {}
    return {"id": row["id"], "bindingId": row["binding"], "revision": row["revision"],
            "mode": row["mode"], "sessionDate": row["day"], "state": row["state"], "stage": row["stage"],
            "createdAtMs": row["created"], "finishedAtMs": row["ended"], "updatedAtMs": updated,
            "result": json.loads(row["result"]), "progress": progress,
            "cancellable": row["state"] == "queued" or (row["state"] == "running" and row["stage"] in {"reading", "computing", "validating"})}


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
            job_columns = {row[1] for row in tx.execute("PRAGMA table_info(desk_jobs)").fetchall()}
            if "progress" not in job_columns:
                tx.execute("ALTER TABLE desk_jobs ADD COLUMN progress TEXT NOT NULL DEFAULT '{}'")
            if "updated" not in job_columns:
                tx.execute("ALTER TABLE desk_jobs ADD COLUMN updated INTEGER")
            if "requested_by" not in job_columns:
                tx.execute("ALTER TABLE desk_jobs ADD COLUMN requested_by TEXT")
            tx.execute("""CREATE TABLE IF NOT EXISTS desk_backfill (
                ws TEXT NOT NULL, binding TEXT NOT NULL, revision INTEGER NOT NULL, recipe TEXT NOT NULL,
                day TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
                next_at_ms INTEGER, last_attempt_ms INTEGER, last_error TEXT, last_error_code TEXT,
                missing_json TEXT NOT NULL DEFAULT '[]', fields_json TEXT NOT NULL DEFAULT '{}',
                download_keys_json TEXT NOT NULL DEFAULT '[]', last_job_id TEXT,
                created_ms INTEGER NOT NULL, updated_ms INTEGER NOT NULL,
                PRIMARY KEY(ws, binding, revision, day))""")
            tx.execute("CREATE INDEX IF NOT EXISTS desk_backfill_due ON desk_backfill(state, next_at_ms)")
            tx.execute("""CREATE TABLE IF NOT EXISTS desk_recipes (
                ws TEXT NOT NULL, recipe_id TEXT NOT NULL, template_id TEXT, recipe_json TEXT NOT NULL,
                version TEXT NOT NULL, created_ms INTEGER NOT NULL, updated_ms INTEGER NOT NULL,
                PRIMARY KEY(ws, recipe_id))""")
            tx.execute("""CREATE TABLE IF NOT EXISTS desk_retry (
                ws TEXT NOT NULL, binding TEXT NOT NULL, revision INTEGER NOT NULL, day TEXT NOT NULL,
                recipe TEXT NOT NULL, state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                next_at_ms INTEGER, last_error_code TEXT, last_error TEXT, input_token TEXT,
                last_attempt_ms INTEGER, created_ms INTEGER NOT NULL, updated_ms INTEGER NOT NULL,
                PRIMARY KEY(ws, binding, revision, day))""")
            tx.execute("CREATE INDEX IF NOT EXISTS desk_retry_due ON desk_retry(state, next_at_ms)")
            tx.execute("""CREATE TABLE IF NOT EXISTS desk_receipts (
                ws TEXT NOT NULL, binding TEXT NOT NULL, revision INTEGER NOT NULL, day TEXT NOT NULL,
                receipt_job_id TEXT NOT NULL, consumed_ms INTEGER NOT NULL,
                PRIMARY KEY (ws, binding, revision, day))""")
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
                COALESCE(json_extract(s.payload_json,'$.tentative'),0) AS tentative,
                json_extract(s.payload_json,'$.revisionKind') AS revisionKind,
                json_extract(s.payload_json,'$.nextBackfillAt') AS nextBackfillAt,
                json_extract(s.payload_json,'$.realtime') AS realtime,
                json_extract(s.payload_json,'$.decisionId') AS decisionId, json_extract(s.payload_json,'$.sourceRunId') AS sourceRunId,
                json_array_length(s.payload_json,'$.targets') AS targetCounts,
                json_array_length(s.payload_json,'$.ranking') AS rankingCount,
                json_array_length(s.payload_json,'$.events') AS eventCounts
                FROM day_slots d JOIN snapshots s USING (workspace_id,slot_id)
                WHERE d.workspace_id=? AND (? IS NULL OR d.session_date<?)
                ORDER BY d.session_date DESC,s.published_at_ms DESC,s.revision_no DESC,s.snapshot_id LIMIT ?''',
                (ws, before, before, limit)).fetchall()
        return [{**dict(r), 'isLatest': bool(r['isLatest']), 'tentative': bool(r['tentative']),
                 'realtime': (True if r['realtime'] is None else bool(r['realtime']))} for r in rows]

    def dashboard(self, ws):
        with self._lock:
            db = self._conn()
            bindings, imported, names = [], {}, {}
            all_recipes = [*RECIPES.values(), *self.list_custom_recipes(ws)]
            recipe_map = {r.recipe_id: r for r in all_recipes}
            for b in self.list_bindings(ws):
                rev = self.get_revision_config(ws, b['bindingId'], b['currentRevision'])
                cfg = rev['config']
                recipe_id = cfg.get('rollingPolicy') if 'watch' in cfg['channels'] else None
                recipe = recipe_map.get(recipe_id) if recipe_id else None
                if not recipe_id:
                    imported[cfg['baselineRunId']] = b['bindingId']
                names[b['bindingId']] = recipe.strategy_name if recipe else (
                    (rev['validation'] or {}).get('strategyName') or None)
                bindings.append({**b, 'baselineRunId': cfg['baselineRunId'], 'recipeId': recipe_id,
                                 'name': names[b['bindingId']],
                                 'verified': bool(rev['verifiedAtMs'] and (rev['validation'] or {}).get('parity') == 'passed'
                                                  and (not recipe_id or (recipe and cfg['paramsDigest'] == recipe.digest())))})
            queued = [r['id'] for r in db.execute("SELECT id FROM desk_jobs WHERE ws=? AND state='queued' ORDER BY created,rowid", (ws,))]
            queue_pos = {job_id: idx + 1 for idx, job_id in enumerate(queued)}
            jobs = []
            for r in db.execute('SELECT * FROM desk_jobs WHERE ws=? ORDER BY created DESC,rowid DESC LIMIT 200', (ws,)):
                job = _job(r)
                if job['id'] in queue_pos:
                    job['queuePosition'] = queue_pos[job['id']]
                    job['progress'] = {**(job.get('progress') or {}), 'queuePosition': queue_pos[job['id']]}
                jobs.append(job)
            preferences = db.execute('SELECT notifications FROM desk_preferences WHERE ws=?', (ws,)).fetchone()
            notices = [json.loads(r[0]) for r in db.execute('SELECT body FROM desk_alerts WHERE ws=? ORDER BY created DESC LIMIT 20', (ws,))]
            custom_meta = {row['recipe_id']: dict(row) for row in db.execute('SELECT * FROM desk_recipes WHERE ws=?', (ws,))}
            recipes = []
            for r in all_recipes:
                meta = custom_meta.get(r.recipe_id)
                spec = r.specification()
                is_custom = bool(meta) and r.source_kind != "quant_signal"
                recipes.append({
                    **spec, **r.identity(), 'bindingId': watch_config(ws, r).binding_id,
                    'historyBindingId': imported.get(r.derived_from.get('baselineRunId')),
                    'custom': is_custom, 'templateId': (meta['template_id'] if meta else r.recipe_id) if r.source_kind != "quant_signal" else "quant_signal",
                    'customVersion': meta['version'] if meta else None,
                    'sourceKind': r.api_source_kind(custom=is_custom),
                    **({'quant': spec['quant']} if r.source_kind == "quant_signal" else {}),
                    'factor': {**spec['factor'], 'turnoverLog': r.turnover_log, 'skipBars': r.factor_skip_bars},
                })
            history = [{**row, 'bindingName': names.get(row['bindingId'])} for row in self.summaries(ws)]
            backfills = [self._backfill_row(r) for r in db.execute(
                "SELECT * FROM desk_backfill WHERE ws=? AND state='pending' ORDER BY day DESC, binding", (ws,))]
            retries = [self._retry_row(r) for r in db.execute(
                "SELECT * FROM desk_retry WHERE ws=? ORDER BY day DESC, binding", (ws,))]
            unresolved: dict[tuple, dict] = {}
            latest_by_key: dict[tuple, dict] = {}
            for job in sorted(jobs, key=lambda j: (j['createdAtMs'], j['id'])):
                if job['mode'] == 'import':
                    continue
                key = (job['bindingId'], job['revision'], job['mode'], job['sessionDate'])
                latest_by_key[key] = job
            for job in latest_by_key.values():
                if job['state'] in {'blocked', 'failed'}:
                    if job['state'] == 'blocked' and (job.get('result') or {}).get('waitingMarket'):
                        continue  # post-close waiting for market data is a normal state, not an unresolved issue
                    unresolved[(job['bindingId'], job['revision'], job['mode'], job['sessionDate'])] = job
            return {'recipes': recipes, 'bindings': bindings, 'history': history, 'jobs': jobs,
                    'notifications': bool(preferences and preferences[0]), 'notices': notices,
                    'templates': template_catalog(),
                    'backfills': backfills,
                    'retries': retries,
                    'unresolvedIssues': list(unresolved.values()),
                    'unresolvedCount': len(unresolved)}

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
            active = tx.execute("SELECT * FROM desk_jobs WHERE ws=? AND binding=? AND ended IS NULL "
                                "ORDER BY created DESC,rowid DESC LIMIT 1", (ws, binding)).fetchone()
            if active is not None:
                # Manual and automatic triggers for the exact same strategy version, target day and input
                # (semantic request) dedupe to the one in-flight job instead of failing or publishing twice.
                same_identity = (active['binding'] == binding and active['revision'] == revision
                                 and active['mode'] == mode and active['day'] == day)
                if same_identity:
                    if active['request'] == encoded:
                        return _job(active)
                    try:
                        active_req = json.loads(active['request'])
                    except Exception:  # noqa: BLE001
                        active_req = {}
                    if mode == 'forward' and active_req.get('recipeId') == request.get('recipeId'):
                        # Manual and automatic triggers for the same strategy version/target day are one job.
                        return _job(active)
                refuse('job_busy')
            tx.execute("INSERT INTO desk_jobs (ws,id,binding,revision,mode,day,request,state,stage,created,updated,progress) "
                       "VALUES (?,?,?,?,?,?,?,'queued','queued',?,?,'{}')",
                       (ws, job_id, binding, revision, mode, day, encoded, self._now(), self._now()))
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
            tx.execute("UPDATE desk_jobs SET state='cancelled',stage='cancelled',ended=?,updated=? WHERE ws=? AND id=?",
                       (self._now(), self._now(), ws, job_id))
            return self.job(ws, job_id)

    def update_progress(self, ws, job_id, progress):
        with self._tx() as tx:
            row = tx.execute("SELECT state FROM desk_jobs WHERE ws=? AND id=?", (ws, job_id)).fetchone()
            if row is None or row['state'] != 'running':
                return
            tx.execute("UPDATE desk_jobs SET progress=?, updated=? WHERE ws=? AND id=?",
                       (json.dumps(progress, ensure_ascii=False, sort_keys=True), self._now(), ws, job_id))

    def update_job_day(self, ws, job_id, day):
        with self._tx() as tx:
            tx.execute("UPDATE desk_jobs SET day=?, updated=? WHERE ws=? AND id=? AND state='running'",
                       (day, self._now(), ws, job_id))

    def update_job_request(self, ws, job_id, request):
        with self._tx() as tx:
            tx.execute("UPDATE desk_jobs SET request=?, updated=? WHERE ws=? AND id=? AND state='running'",
                       (json.dumps(request, sort_keys=True), self._now(), ws, job_id))

    def job_by_id(self, job_id):
        with self._lock:
            return _job(self._conn().execute('SELECT * FROM desk_jobs WHERE id=?', (job_id,)).fetchone())

    def finish(self, ws, job_id, state, stage, result):
        with self._tx() as tx:
            row = tx.execute("SELECT * FROM desk_jobs WHERE ws=? AND id=? AND state='running'", (ws, job_id)).fetchone()
            if row:
                self._finish(tx, row, state, stage, result)

    def _finish(self, tx, row, state, stage, result):
        now, ws, binding, day = self._now(), row['ws'], row['binding'], row['day']
        tx.execute('UPDATE desk_jobs SET state=?,stage=?,result=?,ended=?,updated=? WHERE ws=? AND id=?',
                   (state, stage, json.dumps(result), now, now, ws, row['id']))
        if row['mode'] != 'forward':
            return
        # Historical backfills, tentative lists and post-close waiting-for-market blocks never generate real-time alerts.
        if result.get('realtime') is False or result.get('tentative') or result.get('waitingMarket'):
            if state == 'succeeded':
                tx.execute("DELETE FROM desk_alerts WHERE ws=? AND binding=? AND day=? AND kind='blocked'",
                           (ws, binding, day))
            return
        if not tx.execute('SELECT 1 FROM desk_preferences WHERE ws=? AND notifications=1', (ws,)).fetchone():
            return
        kind = 'blocked'
        if state == 'succeeded':
            # A successful publication clears the earlier unresolved alert for this binding/day.
            tx.execute("DELETE FROM desk_alerts WHERE ws=? AND binding=? AND day=? AND kind='blocked'",
                       (ws, binding, day))
            if result.get('reused'):
                return
            if result.get('revisionKind') == 'data_revision' or (result.get('revisionNo') or 1) > 1:
                # Same-day data revision must not duplicate the original published alert.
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
        """A day is consumed only by a successful publication or an in-flight job, never by waiting/cancel/failure."""
        with self._lock:
            return bool(self._conn().execute(
                "SELECT 1 FROM desk_jobs WHERE ws=? AND binding=? AND revision=? "
                "AND mode='forward' AND day=? AND (state='succeeded' OR state IN ('queued','running'))",
                (ws, binding, revision, day)).fetchone())

    def latest_forward_job(self, ws, binding, revision, day):
        with self._lock:
            row = self._conn().execute(
                "SELECT * FROM desk_jobs WHERE ws=? AND binding=? AND revision=? AND mode='forward' AND day=? "
                "ORDER BY created DESC,rowid DESC LIMIT 1", (ws, binding, revision, day)).fetchone()
            return _job(row) if row is not None else None

    # ── persisted backfill targets ────────────────────────────────────────────────────────────────────────────────

    def _backfill_row(self, row):
        data = dict(row)
        return {
            "workspaceId": data['ws'], "bindingId": data['binding'], "revision": data['revision'],
            "recipeId": data['recipe'], "sessionDate": data['day'], "state": data['state'],
            "attempts": data['attempts'], "nextAtMs": data['next_at_ms'],
            "lastAttemptAtMs": data['last_attempt_ms'], "lastError": data['last_error'],
            "lastErrorCode": data['last_error_code'],
            "missingStocks": json.loads(data['missing_json'] or '[]'),
            "fields": json.loads(data['fields_json'] or '{}'),
            "downloadKeys": json.loads(data['download_keys_json'] or '[]'),
            "lastJobId": data['last_job_id'],
            "createdAtMs": data['created_ms'], "updatedAtMs": data['updated_ms'],
        }

    def upsert_backfill(self, ws, binding, revision, recipe_id, day, *, missing_stocks, fields=None,
                        next_at_ms=None, last_error=None, last_error_code=None, attempts_delta=0,
                        download_key=None, last_job_id=None):
        now = self._now()
        missing_json = json.dumps(missing_stocks or [], ensure_ascii=False, sort_keys=True)
        fields_json = json.dumps(fields or {}, ensure_ascii=False, sort_keys=True)
        with self._tx() as tx:
            found = tx.execute("SELECT * FROM desk_backfill WHERE ws=? AND binding=? AND revision=? AND day=?",
                               (ws, binding, revision, day)).fetchone()
            if found is None:
                keys = [download_key] if download_key else []
                tx.execute("INSERT INTO desk_backfill (ws,binding,revision,recipe,day,state,attempts,next_at_ms,"
                           "last_attempt_ms,last_error,last_error_code,missing_json,fields_json,download_keys_json,"
                           "last_job_id,created_ms,updated_ms) VALUES (?,?,?,?,?,'pending',?,?,?,?,?,?,?,?,?,?,?)",
                           (ws, binding, revision, recipe_id, day, attempts_delta, next_at_ms, now, last_error,
                            last_error_code, missing_json, fields_json, json.dumps(keys), last_job_id, now, now))
            else:
                keys = json.loads(found['download_keys_json'] or '[]')
                if download_key and download_key not in keys:
                    keys.append(download_key)
                tx.execute("UPDATE desk_backfill SET recipe=?, state='pending', attempts=attempts+?, next_at_ms=?, "
                           "last_attempt_ms=?, last_error=?, last_error_code=?, missing_json=?, fields_json=?, "
                           "download_keys_json=?, last_job_id=COALESCE(?, last_job_id), updated_ms=? "
                           "WHERE ws=? AND binding=? AND revision=? AND day=?",
                           (recipe_id, attempts_delta, next_at_ms, now, last_error, last_error_code, missing_json,
                            fields_json, json.dumps(keys), last_job_id, now, ws, binding, revision, day))
        return self.get_backfill(ws, binding, revision, day)

    def get_backfill(self, ws, binding, revision, day):
        with self._lock:
            row = self._conn().execute("SELECT * FROM desk_backfill WHERE ws=? AND binding=? AND revision=? AND day=?",
                                       (ws, binding, revision, day)).fetchone()
            return self._backfill_row(row) if row is not None else None

    def binding_updated_at(self, ws, binding):
        with self._lock:
            row = self._conn().execute("SELECT updated_at_ms FROM bindings WHERE workspace_id=? AND binding_id=?",
                                       (ws, binding)).fetchone()
            return int(row["updated_at_ms"]) if row is not None else None

    def pending_backfills(self, now_ms=None, limit=100):
        with self._lock:
            rows = self._conn().execute(
                "SELECT * FROM desk_backfill WHERE state='pending' AND next_at_ms IS NOT NULL AND next_at_ms<=? "
                "ORDER BY next_at_ms, updated_ms LIMIT ?", (now_ms if now_ms is not None else self._now(), limit)
            ).fetchall()
            return [self._backfill_row(r) for r in rows]

    def all_pending_backfills(self, limit=500):
        with self._lock:
            rows = self._conn().execute(
                "SELECT * FROM desk_backfill WHERE state='pending' ORDER BY day DESC, updated_ms LIMIT ?",
                (limit,)).fetchall()
            return [self._backfill_row(r) for r in rows]

    def complete_backfill(self, ws, binding, revision, day):
        with self._tx() as tx:
            tx.execute("UPDATE desk_backfill SET state='done', updated_ms=?, last_error=NULL, last_error_code=NULL "
                       "WHERE ws=? AND binding=? AND revision=? AND day=?",
                       (self._now(), ws, binding, revision, day))

    def drop_backfill(self, ws, binding, revision, day, *, reason='manual_only'):
        with self._tx() as tx:
            tx.execute("UPDATE desk_backfill SET state=?, last_error=?, last_error_code=?, next_at_ms=NULL, updated_ms=? "
                       "WHERE ws=? AND binding=? AND revision=? AND day=?",
                       ('expired', reason, reason, self._now(), ws, binding, revision, day))

    # ── persistent automatic retry conditions per strategy revision/day ─────────────────────────────────────────

    def _retry_row(self, row):
        data = dict(row)
        return {
            "workspaceId": data["ws"], "bindingId": data["binding"], "revision": data["revision"],
            "sessionDate": data["day"], "recipeId": data["recipe"], "state": data["state"],
            "attempts": data["attempts"], "nextAtMs": data["next_at_ms"],
            "lastErrorCode": data["last_error_code"], "lastError": data["last_error"],
            "inputToken": data["input_token"], "lastAttemptAtMs": data["last_attempt_ms"],
            "createdAtMs": data["created_ms"], "updatedAtMs": data["updated_ms"],
        }

    def get_retry(self, ws, binding, revision, day):
        with self._lock:
            row = self._conn().execute(
                "SELECT * FROM desk_retry WHERE ws=? AND binding=? AND revision=? AND day=?",
                (ws, binding, revision, day)).fetchone()
            return self._retry_row(row) if row is not None else None

    def save_retry(self, ws, binding, revision, day, recipe_id, *, state, attempts=0,
                   next_at_ms=None, error_code=None, error=None, input_token=None,
                   last_attempt_ms=None):
        now = self._now()
        with self._tx() as tx:
            found = tx.execute(
                "SELECT created_ms FROM desk_retry WHERE ws=? AND binding=? AND revision=? AND day=?",
                (ws, binding, revision, day)).fetchone()
            if found is None:
                tx.execute(
                    "INSERT INTO desk_retry (ws,binding,revision,day,recipe,state,attempts,next_at_ms,"
                    "last_error_code,last_error,input_token,last_attempt_ms,created_ms,updated_ms)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (ws, binding, revision, day, recipe_id, state, attempts, next_at_ms, error_code, error,
                     input_token, last_attempt_ms if last_attempt_ms is not None else now, now, now))
            else:
                tx.execute(
                    "UPDATE desk_retry SET recipe=?, state=?, attempts=?, next_at_ms=?, last_error_code=?,"
                    " last_error=?, input_token=?, last_attempt_ms=?, updated_ms=?"
                    " WHERE ws=? AND binding=? AND revision=? AND day=?",
                    (recipe_id, state, attempts, next_at_ms, error_code, error, input_token,
                     last_attempt_ms if last_attempt_ms is not None else now, now,
                     ws, binding, revision, day))
        return self.get_retry(ws, binding, revision, day)

    def clear_retry(self, ws, binding, revision, day):
        with self._tx() as tx:
            tx.execute("DELETE FROM desk_retry WHERE ws=? AND binding=? AND revision=? AND day=?",
                       (ws, binding, revision, day))

    # ── consumed forward download receipts per strategy revision/day ─────────────────────────────────────────────

    def consumed_receipt(self, ws, binding, revision, day):
        with self._lock:
            row = self._conn().execute(
                "SELECT receipt_job_id FROM desk_receipts WHERE ws=? AND binding=? AND revision=? AND day=?",
                (ws, binding, revision, day)).fetchone()
            return row["receipt_job_id"] if row is not None else None

    def mark_receipt_consumed(self, ws, binding, revision, day, receipt_job_id):
        with self._tx() as tx:
            tx.execute(
                "INSERT INTO desk_receipts (ws,binding,revision,day,receipt_job_id,consumed_ms)"
                " VALUES (?,?,?,?,?,?) ON CONFLICT(ws,binding,revision,day) DO UPDATE SET"
                " receipt_job_id=excluded.receipt_job_id, consumed_ms=excluded.consumed_ms",
                (ws, binding, revision, day, str(receipt_job_id), self._now()))

    # ── workspace custom strategies ───────────────────────────────────────────────────────────────────────────────

    def list_custom_recipes(self, ws):
        from .recipes import recipe_from_specification
        with self._lock:
            rows = self._conn().execute("SELECT recipe_json FROM desk_recipes WHERE ws=? ORDER BY created_ms, recipe_id",
                                        (ws,)).fetchall()
        return [recipe_from_specification(json.loads(r['recipe_json'])) for r in rows]

    def get_custom_recipe(self, ws, recipe_id):
        from .recipes import recipe_from_specification
        with self._lock:
            row = self._conn().execute("SELECT recipe_json FROM desk_recipes WHERE ws=? AND recipe_id=?",
                                       (ws, recipe_id)).fetchone()
        return recipe_from_specification(json.loads(row['recipe_json'])) if row is not None else None

    def get_custom_recipe_meta(self, ws, recipe_id):
        with self._lock:
            row = self._conn().execute("SELECT recipe_id, template_id, version, created_ms, updated_ms FROM desk_recipes "
                                       "WHERE ws=? AND recipe_id=?", (ws, recipe_id)).fetchone()
        return dict(row) if row is not None else None

    def save_custom_recipe(self, ws, recipe, *, template_id=None):
        now = self._now()
        spec = recipe.specification()
        with self._tx() as tx:
            found = tx.execute("SELECT created_ms, template_id FROM desk_recipes WHERE ws=? AND recipe_id=?",
                               (ws, recipe.recipe_id)).fetchone()
            if found is None:
                tx.execute("INSERT INTO desk_recipes (ws,recipe_id,template_id,recipe_json,version,created_ms,updated_ms)"
                           " VALUES (?,?,?,?,?,?,?)",
                           (ws, recipe.recipe_id, template_id, json.dumps(spec, ensure_ascii=False, sort_keys=True),
                            recipe.recipe_version, now, now))
            else:
                tx.execute("UPDATE desk_recipes SET template_id=COALESCE(?, template_id), recipe_json=?, version=?, "
                           "updated_ms=? WHERE ws=? AND recipe_id=?",
                           (template_id, json.dumps(spec, ensure_ascii=False, sort_keys=True),
                            recipe.recipe_version, now, ws, recipe.recipe_id))
            self._audit(tx, ws, 'save_custom_recipe',
                        {'recipeId': recipe.recipe_id, 'version': recipe.recipe_version,
                         'templateId': template_id})
        return recipe
