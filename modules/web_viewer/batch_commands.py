"""Admin-only web entry points for remote repeater batches."""

import json
import time

from flask import Blueprint, abort, jsonify, render_template, request, session

from ..batch_commands import (
    MAX_TARGETS,
    OPERATION,
    active_targets,
    make_plan,
    repeater_targets,
    resume_position,
    skipped_repeater,
)

API = '/api/admin/batch-commands'


def _job(conn, job_id):
    return conn.execute(
        """SELECT id, status, created_at, payload_data, result_data, error_message
           FROM channel_operations WHERE id = ? AND operation_type = ?""",
        (job_id, OPERATION),
    ).fetchone()


def _queue(conn, plan):
    if conn.execute(
        """SELECT 1 FROM channel_operations
           WHERE operation_type = ? AND status IN ('pending', 'processing') LIMIT 1""",
        (OPERATION,),
    ).fetchone():
        raise ValueError('A batch is already queued or running.')
    return conn.execute(
        "INSERT INTO channel_operations (operation_type, status, payload_data) VALUES (?, 'pending', ?)",
        (OPERATION, json.dumps(plan)),
    ).lastrowid


def register_batch_commands(viewer):
    blueprint = Blueprint('batch_commands', __name__)

    @blueprint.before_request
    def admin_only():
        # This feature stays closed even on viewers running in legacy open mode.
        if not (session.get('authenticated_admin') or viewer.is_ha_ingress_request()):
            if request.path.startswith('/api/'):
                return jsonify({'error': 'Admin authentication required.'}), 401
            abort(403)
        return None

    @blueprint.after_request
    def no_store(response):
        response.headers['Cache-Control'] = 'no-store'
        return response

    @blueprint.get('/admin/batch-commands')
    def page():
        with viewer.db_manager.connection() as conn:
            targets = repeater_targets(conn)
        return render_template('batch_commands.html', targets=targets, max_targets=MAX_TARGETS)

    @blueprint.get(API)
    def list_jobs():
        with viewer.db_manager.connection() as conn:
            rows = conn.execute(
                """SELECT id, status, created_at, json_extract(payload_data, '$.phase')
                   FROM channel_operations WHERE operation_type = ?
                   ORDER BY id DESC LIMIT 25""",
                (OPERATION,),
            ).fetchall()
        return jsonify(jobs=[
            {'id': job_id, 'status': status, 'created_at': created, 'phase': phase}
            for job_id, status, created, phase in rows
        ])

    @blueprint.post(API)
    def start():
        with viewer.db_manager.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            try:
                plan = make_plan(request.get_json(silent=True), repeater_targets(conn))
                job_id = _queue(conn, plan)
            except ValueError as exc:
                conn.rollback()
                return jsonify({'error': str(exc)}), 400
            conn.commit()
        return jsonify(id=job_id), 202

    @blueprint.get(API + '/<int:job_id>')
    def status(job_id):
        with viewer.db_manager.connection() as conn:
            row = _job(conn, job_id)
            if row is None:
                return jsonify({'error': 'Batch not found.'}), 404
            child = conn.execute(
                """SELECT id FROM channel_operations WHERE operation_type = ?
                   AND json_extract(payload_data, '$.previous_job') = ?""",
                (OPERATION, job_id),
            ).fetchone()
        _, job_status, created, raw_plan, raw_result, error = row
        plan = json.loads(raw_plan)
        result = json.loads(raw_result) if raw_result else {}
        result.setdefault('skipped', plan.get('skipped', []))
        result.setdefault('rows', plan.get('resume_rows', []))
        continuation = None
        resume = None
        if job_status == 'completed' and not child:
            if result.get('state') == 'pilot_passed':
                continuation = 'run'
            elif (plan['phase'] == 'batch' and result.get('state') == 'paused'
                  and result['next_index'] < len(plan['targets'])):
                continuation = 'skip'
            elif result.get('state') == 'finished_with_skips' and result['skipped']:
                continuation = 'retry'
            elif result.get('state') == 'stopped':
                position = resume_position(plan, result)
                if position is not None:
                    index, line = position
                    continuation = 'resume'
                    resume = {'target': active_targets(plan)[index]['name'], 'line': line}
        return jsonify(
            id=job_id, status=job_status, created_at=created, phase=plan['phase'], server_time=time.time(),
            result=result, error=error, continuation=continuation, next_job=child[0] if child else None,
            targets=[target['name'] for target in plan['targets']],
            repeaters=active_targets(plan), resume=resume,
            step_count=len(plan['steps']), stop_requested=bool(plan.get('stop_requested')),
        )

    @blueprint.post(API + '/<int:job_id>/stop')
    def stop(job_id):
        with viewer.db_manager.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = _job(conn, job_id)
            if row is None:
                return jsonify({'error': 'Batch not found.'}), 404
            _, status, _, raw_plan, raw_result, _ = row
            if status in {'pending', 'processing'}:
                plan = json.loads(raw_plan)
                plan['stop_requested'] = True
                conn.execute('UPDATE channel_operations SET payload_data = ? WHERE id = ?',
                             (json.dumps(plan), job_id))
                if status == 'pending':
                    # A queued job cannot be claimed once this transaction commits.
                    result = {'phase': plan['phase'], 'state': 'stopped', 'rows': plan.get('resume_rows', []),
                              'skipped': plan.get('skipped', [])}
                    conn.execute(
                        """UPDATE channel_operations SET status = 'completed', result_data = ?,
                           processed_at = CURRENT_TIMESTAMP WHERE id = ?""",
                        (json.dumps(result), job_id),
                    )
                conn.commit()
                return jsonify(id=job_id, stop_requested=True), 202 if status == 'processing' else 200
            result = json.loads(raw_result) if raw_result else {}
            if result.get('state') == 'stopped':
                return jsonify(id=job_id, stop_requested=True)
            return jsonify({'error': 'This batch is already finished.'}), 409

    @blueprint.post(API + '/<int:job_id>/continue')
    def continue_batch(job_id):
        data = request.get_json(silent=True)
        action = data.get('action') if isinstance(data, dict) else None
        with viewer.db_manager.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = _job(conn, job_id)
            if row is None:
                return jsonify({'error': 'Batch not found.'}), 404
            if row[1] != 'completed' or not row[4]:
                return jsonify({'error': 'This batch cannot be continued.'}), 409
            existing = conn.execute(
                """SELECT id FROM channel_operations WHERE operation_type = ?
                   AND json_extract(payload_data, '$.previous_job') = ?""",
                (OPERATION, job_id),
            ).fetchone()
            if existing:
                return jsonify(id=existing[0]), 200
            plan, result = json.loads(row[3]), json.loads(row[4])
            phase = 'batch'
            plan.pop('stop_requested', None)
            plan.pop('resume_rows', None)
            if (action == 'run' and plan['phase'] == 'pilot' and result.get('state') == 'pilot_passed'):
                targets = plan['targets'][1:]
            elif action == 'skip' and plan['phase'] == 'batch' and result.get('state') == 'paused':
                targets = plan['targets'][result['next_index']:]
                plan['skipped'] = [*result.get('skipped', []), skipped_repeater(result['rows'][-1])]
            elif action == 'retry' and result.get('state') == 'finished_with_skips':
                # Replay the original plan only for its skipped targets. They
                # can come from earlier segments after explicit manual skips.
                targets = [
                    {'key': entry['target_key'], 'name': entry['target']}
                    for entry in result.get('skipped', [])
                ]
                plan.pop('skipped', None)
            elif action == 'resume' and result.get('state') == 'stopped' and (
                position := resume_position(plan, result)
            ) is not None:
                index, line = position
                key = active_targets(plan)[index]['key']
                latest = {(entry['target_key'], entry['line']): entry for entry in result.get('rows', [])}
                # Keep the confirmed prefix of the current repeater. The
                # interrupted exchange remains in the stopped run's journal.
                plan['resume_rows'] = [
                    entry for (target_key, number), entry in latest.items()
                    if target_key != key or 0 < number < line or (number == line and 'silent_sent_at' in entry)
                ]
                plan['skipped'] = result.get('skipped', [])
                targets = plan['targets']
                phase = plan['phase']
            else:
                return jsonify({'error': 'This batch cannot be continued.'}), 409
            if not targets:
                return jsonify({'error': 'There are no remaining repeaters.'}), 409
            plan.update(phase=phase, targets=targets, previous_job=job_id)
            try:
                new_id = _queue(conn, plan)
            except ValueError as exc:
                conn.rollback()
                return jsonify({'error': str(exc)}), 409
            conn.commit()
        return jsonify(id=new_id), 202

    viewer.app.register_blueprint(blueprint)
