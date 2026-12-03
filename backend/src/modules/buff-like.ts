import { Router } from 'express';
import { z } from 'zod';
import { sqlClient } from '../db/sql.js';
import { AppError, parse, requireAdmin, requireUser } from '../lib/core.js';

// Separate from Chung Suc's outbox: a claimed engine job must never be
// automatically reassigned or submitted again after a network timeout.
export const buffLikeRouter = Router();
export const buffLikeCustomerRouter = Router();
buffLikeCustomerRouter.use(requireUser);
buffLikeCustomerRouter.get('/jobs', async (req, res) => {
  const result = await sqlClient.query(`SELECT b.order_id,b.target_name,b.requested,b.done,b.state,
    b.engine_status,b.engine_message,b.updated_at,o.order_code,o.status FROM buff_like_jobs b JOIN orders o ON o.id=b.order_id
    WHERE o.user_id=$1 AND o.deleted_at IS NULL ORDER BY b.created_at DESC LIMIT 100`, [req.user!.id]);
  res.json(result.rows);
});
buffLikeRouter.use(requireUser, requireAdmin);
const owner = z.object({ deviceId: z.uuid(), claimToken: z.uuid() });

export function canDeleteBuffLike(job: Record<string, any>) {
  if (job.order_status === 'sending' || ['claimed', 'running'].includes(job.state)) return false;
  // A refund or an offline PC is NOT proof that its engine has stopped.
  if (!job.engine_stopped && (job.engine_order_id || job.device_id || job.claim_token || job.state === 'needs_review')) return false;
  return ['queued', 'needs_review', 'completed'].includes(job.state);
}

buffLikeRouter.delete('/:id', async (req, res) => {
  const id = parse(z.uuid(), req.params.id);
  const client = await sqlClient.connect();
  try {
    await client.query('BEGIN');
    // Same lock order as /claim: deletion cannot race a PC receiving the job.
    await client.query('SELECT pg_advisory_xact_lock(741026, 18801)');
    const result = await client.query(`SELECT b.*,o.status AS order_status,o.order_code,o.deleted_at
      FROM buff_like_jobs b JOIN orders o ON o.id=b.order_id WHERE b.order_id=$1 FOR UPDATE OF b,o`, [id]);
    const row = result.rows[0];
    if (!row) throw new AppError(404, 'NOT_FOUND', 'Không tìm thấy đơn Buff Like');
    if (row.deleted_at) {
      await client.query('COMMIT');
      res.json({ ok: true, deleted: true }); return;
    }
    if (!canDeleteBuffLike(row)) throw new AppError(409, 'BUFF_ORDER_RUNNING', 'Không thể xóa: PC đã nhận, đơn đang chạy hoặc chưa xác nhận engine đã dừng');
    await client.query('UPDATE orders SET deleted_at=now(),updated_at=now() WHERE id=$1', [id]);
    await client.query(`INSERT INTO audit_logs(actor_id,action,target_type,target_id,metadata)
      VALUES($1,'buff_like.delete','order',$2,$3::jsonb)`, [req.user!.id, id,
      JSON.stringify({ orderCode: row.order_code, orderStatus: row.order_status, state: row.state,
        done: row.done, requested: row.requested, financialChange: false })]);
    await client.query('COMMIT');
    res.json({ ok: true, deleted: true });
  } catch (error) { await client.query('ROLLBACK'); throw error; } finally { client.release(); }
});

// Reconcile the receiver with the web BEFORE polling an old engine ID. A 404
// is evidence of missing history, not evidence that no likes were delivered.
buffLikeRouter.post('/sync', async (req, res) => {
  const data = parse(owner.extend({ orderId: z.uuid(), generation: z.number().int().min(0),
    missingEngineOrderId: z.string().min(1).max(200).optional(),
    observedDone: z.number().int().min(0).max(1_000_000).optional(),
    uncertainSubmission: z.boolean().optional(),
    autoResumeMissing: z.boolean().optional(),
  }), req.body);
  const client = await sqlClient.connect();
  try {
    await client.query('BEGIN');
    const result = await client.query(`SELECT b.*,o.status AS order_status,o.deleted_at FROM buff_like_jobs b
      JOIN orders o ON o.id=b.order_id WHERE b.order_id=$1 FOR UPDATE OF b,o`, [data.orderId]);
    const row = result.rows[0];
    if (!row) throw new AppError(409, 'JOB_MISSING', 'Đơn không còn trên web; cần kiểm tra trước khi bỏ theo dõi');
    if (row.admin_id !== req.user!.id || row.device_id !== data.deviceId || row.claim_token !== data.claimToken) {
      throw new AppError(409, 'CLAIM_CONFLICT', 'PC không sở hữu đơn này');
    }
    if (row.deleted_at || ['completed','refunded','cancelled'].includes(row.order_status)) {
      await client.query('COMMIT');
      res.json({ ok: true, closed: true, orderStatus: row.deleted_at ? 'deleted' : row.order_status }); return;
    }
    if (data.missingEngineOrderId && data.generation === row.generation && (!row.engine_order_id || data.missingEngineOrderId === row.engine_order_id)) {
      const done = Math.max(row.done, data.observedDone ?? row.done);
      if (done > row.requested) throw new AppError(409, 'INVALID_PROGRESS', 'Tiến độ vượt số like yêu cầu');
      if (data.autoResumeMissing && row.order_status === 'processing' &&
          (['claimed','running'].includes(row.state) || (row.state === 'needs_review' && row.recovery_reason === 'engine_order_missing'))) {
        const completed = done === row.requested;
        const updated = await client.query(`UPDATE buff_like_jobs SET generation=generation+1,
          recovery_base=$2,done=$2,state=$3,engine_order_id=NULL,engine_stopped=$4,
          recovery_reason=NULL,engine_status=NULL,engine_message=NULL,updated_at=now() WHERE order_id=$1 RETURNING *`,
        [row.order_id, done, completed ? 'completed' : 'claimed', completed]);
        await client.query(`INSERT INTO audit_logs(actor_id,action,target_type,target_id,metadata)
          VALUES($1,'buff_like.auto_resume','order',$2,$3::jsonb)`, [req.user!.id, row.order_id,
          JSON.stringify({ previousEngineOrderId: data.missingEngineOrderId, previousGeneration: row.generation,
            resumeBase: done, remaining: row.requested - done, deviceId: row.device_id,
            source: 'last_saved_progress_after_engine_404', financialChange: false })]);
        if (completed) {
          await client.query("UPDATE orders SET status='completed',completed_at=now(),updated_at=now() WHERE id=$1", [row.order_id]);
          await client.query(`INSERT INTO order_status_logs(order_id,from_status,to_status,actor_type,reason)
            VALUES($1,'processing','completed','system','Engine history lost; last saved progress already full quota')`, [row.order_id]);
        }
        await client.query('COMMIT');
        res.json(completed ? { ok: true, closed: true, orderStatus: 'completed' } : { ok: true, job: updated.rows[0] }); return;
      }
      await client.query(`UPDATE buff_like_jobs SET state='needs_review',done=$2,
        engine_order_id=$3,recovery_reason='engine_order_missing',updated_at=now() WHERE order_id=$1`, [row.order_id, done, data.missingEngineOrderId]);
      row.state = 'needs_review'; row.done = done; row.recovery_reason = 'engine_order_missing';
    }
    if (data.uncertainSubmission && data.generation === row.generation) {
      await client.query(`UPDATE buff_like_jobs SET state='needs_review',recovery_reason='submission_unknown',
        engine_status='SUBMISSION_UNKNOWN',engine_message='Chưa xác nhận engine đã nhận lệnh. Giữ đơn để kiểm tra, không tự gửi lại tránh chạy trùng.',updated_at=now() WHERE order_id=$1`, [row.order_id]);
      row.state = 'needs_review'; row.recovery_reason = 'submission_unknown';
      row.engine_status = 'SUBMISSION_UNKNOWN';
      row.engine_message = 'Chưa xác nhận engine đã nhận lệnh. Giữ đơn để kiểm tra, không tự gửi lại tránh chạy trùng.';
    }
    await client.query('COMMIT');
    res.json({ ok: true, job: row });
  } catch (error) { await client.query('ROLLBACK'); throw error; } finally { client.release(); }
});

buffLikeRouter.post('/:id/recover', async (req, res) => {
  const data = parse(z.object({ generation: z.number().int().min(0), confirmedDone: z.number().int().min(0).max(1_000_000),
    oldEngineStopped: z.literal(true), reason: z.string().trim().min(5).max(500),
  }), req.body);
  const client = await sqlClient.connect();
  try {
    await client.query('BEGIN');
    const result = await client.query(`SELECT b.*,o.status AS order_status,o.deleted_at FROM buff_like_jobs b
      JOIN orders o ON o.id=b.order_id WHERE b.order_id=$1 FOR UPDATE OF b,o`, [String(req.params.id)]);
    const row = result.rows[0];
    if (!row || row.deleted_at || row.order_status !== 'processing' || row.state !== 'needs_review' || row.generation !== data.generation) {
      throw new AppError(409, 'RECOVERY_CONFLICT', 'Đơn không chờ khôi phục hoặc đã được xử lý; tải lại danh sách');
    }
    if (data.confirmedDone < row.done || data.confirmedDone > row.requested) {
      throw new AppError(400, 'INVALID_PROGRESS', `Số like đã chạy phải từ ${row.done} đến ${row.requested}`);
    }
    const completed = data.confirmedDone === row.requested;
    await client.query(`UPDATE buff_like_jobs SET generation=generation+1,recovery_base=$2,done=$2,
      state=$3,engine_order_id=NULL,engine_stopped=$4,recovery_reason=NULL,engine_status=NULL,engine_message=NULL,updated_at=now() WHERE order_id=$1`,
    [row.order_id, data.confirmedDone, completed ? 'completed' : 'claimed', completed]);
    if (completed) {
      await client.query("UPDATE orders SET status='completed',completed_at=now(),updated_at=now() WHERE id=$1", [row.order_id]);
      await client.query(`INSERT INTO order_status_logs(order_id,from_status,to_status,actor_type,actor_id,reason)
        VALUES($1,'processing','completed','admin',$2,$3)`, [row.order_id, req.user!.id, data.reason]);
    }
    await client.query(`INSERT INTO audit_logs(actor_id,action,target_type,target_id,metadata)
      VALUES($1,'buff_like.recover','order',$2,$3::jsonb)`, [req.user!.id, row.order_id, JSON.stringify({
      ...data, previousEngineOrderId: row.engine_order_id, deviceId: row.device_id,
      previousDone: row.done, remaining: row.requested - data.confirmedDone, source: 'admin_confirmation',
    })]);
    await client.query('COMMIT');
    res.json({ ok: true, remaining: row.requested - data.confirmedDone });
  } catch (error) { await client.query('ROLLBACK'); throw error; } finally { client.release(); }
});

export function buffLikeInput(schema: Record<string, any>, input: Record<string, unknown>, quantity: number) {
  const targetName = parse(z.string().trim().min(1).max(100), input.targetName);
  const likesPerItem = parse(z.number().int().min(1).max(1_000_000), schema.likesPerItem);
  const requested = likesPerItem * quantity;
  if (!Number.isSafeInteger(requested) || requested > 1_000_000) {
    throw new AppError(400, 'INVALID_LIKE_QUANTITY', 'Mỗi đơn tối đa 1.000.000 like');
  }
  return { productType: 'buff_like', targetName, requested };
}

buffLikeRouter.post('/claim', async (req, res) => {
  const data = parse(owner, req.body);
  const client = await sqlClient.connect();
  try {
    await client.query('BEGIN');
    // Serialize claims while allowing up to ten owned jobs per PC.
    await client.query('SELECT pg_advisory_xact_lock(741026, 18801)');
    const replay = await client.query(`SELECT b.*,o.deleted_at FROM buff_like_jobs b JOIN orders o ON o.id=b.order_id WHERE b.claim_token=$1`, [data.claimToken]);
    if (replay.rows[0]) {
      const row = replay.rows[0];
      if (row.device_id !== data.deviceId || row.admin_id !== req.user!.id) throw new AppError(409, 'CLAIM_CONFLICT', 'Đơn thuộc phiên PC khác');
      await client.query('COMMIT');
      res.json({ job: row.deleted_at ? null : row });
      return;
    }
    const busy = await client.query(`SELECT 1 FROM buff_like_jobs b JOIN orders o ON o.id=b.order_id
       WHERE b.device_id=$1 AND b.state IN ('claimed','running','needs_review') AND o.status='processing' AND o.deleted_at IS NULL
      HAVING count(*) >= 10`, [data.deviceId]);
    if (busy.rows.length) {
      await client.query('COMMIT');
      res.json({ job: null });
      return;
    }
    const next = await client.query(`SELECT b.* FROM buff_like_jobs b JOIN orders o ON o.id=b.order_id
      WHERE b.state='queued' AND o.status='queued' AND o.deleted_at IS NULL ORDER BY b.created_at, b.order_id
      LIMIT 1 FOR UPDATE OF b,o`);
    if (!next.rows[0]) {
      await client.query('COMMIT');
      res.json({ job: null });
      return;
    }
    const result = await client.query(`UPDATE buff_like_jobs SET state='claimed', device_id=$2,
      claim_token=$3, admin_id=$4, updated_at=now() WHERE order_id=$1 RETURNING *`,
    [next.rows[0].order_id, data.deviceId, data.claimToken, req.user!.id]);
    await client.query("UPDATE orders SET status='processing', updated_at=now() WHERE id=$1", [next.rows[0].order_id]);
    await client.query("INSERT INTO order_status_logs(order_id,from_status,to_status,actor_type,reason) VALUES($1,'queued','processing','system','Buff like PC claimed')", [next.rows[0].order_id]);
    await client.query('COMMIT');
    res.json({ job: result.rows[0] });
  } catch (error) {
    await client.query('ROLLBACK');
    throw error;
  } finally { client.release(); }
});

buffLikeRouter.post('/report', async (req, res) => {
  const data = parse(owner.extend({
    orderId: z.uuid(), engineOrderId: z.string().max(200),
    generation: z.number().int().min(0).default(0),
    state: z.enum(['running', 'completed', 'needs_review']),
    done: z.number().int().min(0).max(1_000_000), engineStopped: z.boolean(),
    engineStatus: z.string().trim().max(50).optional(),
    engineMessage: z.string().trim().max(1000).optional(),
  }), req.body);
  const client = await sqlClient.connect();
  try {
    await client.query('BEGIN');
    const result = await client.query(`SELECT b.*, o.status AS order_status,o.deleted_at FROM buff_like_jobs b
      JOIN orders o ON o.id=b.order_id WHERE b.order_id=$1 FOR UPDATE OF b,o`, [data.orderId]);
    const row = result.rows[0];
    if (!row || row.admin_id !== req.user!.id || row.device_id !== data.deviceId || row.claim_token !== data.claimToken) {
      throw new AppError(409, 'CLAIM_CONFLICT', 'PC không sở hữu đơn này');
    }
    if (row.deleted_at || ['refunded', 'cancelled'].includes(row.order_status)) {
      await client.query('COMMIT');
      res.json({ ok: true, closed: true, orderStatus: row.deleted_at ? 'deleted' : row.order_status });
      return;
    }
    if (data.generation !== row.generation) {
      await client.query('COMMIT');
      res.json({ ok: true, superseded: true }); return;
    }
    if (data.done < row.done || data.done > row.requested ||
        (row.engine_order_id && row.engine_order_id !== data.engineOrderId) ||
        (data.state === 'completed' && (!data.engineStopped || data.done !== row.requested || !data.engineOrderId)) ||
        (data.state === 'running' && (data.engineStopped || !data.engineOrderId)) ||
        (row.state === 'needs_review' && data.state === 'running') ||
        (row.state === 'completed' && data.state !== 'completed')) {
      throw new AppError(409, 'INVALID_PROGRESS', 'Tiến độ hoặc trạng thái engine không hợp lệ');
    }
    if (!['processing','completed'].includes(row.order_status) || (row.order_status === 'completed' && row.state !== 'completed')) {
      throw new AppError(409, 'ORDER_CLOSED', 'Đơn đã được quản trị thay đổi; dừng engine và kiểm tra');
    }
    await client.query(`UPDATE buff_like_jobs SET state=$2, done=$3, engine_order_id=$4,
      engine_stopped=$5,engine_status=$6,engine_message=$7, updated_at=now() WHERE order_id=$1`,
    [data.orderId, data.state, data.done, data.engineOrderId || null, data.engineStopped,
      data.engineStatus ?? null, data.engineMessage ?? null]);
    if (data.state === 'completed' && row.state !== 'completed') {
      await client.query("UPDATE orders SET status='completed',completed_at=now(),updated_at=now() WHERE id=$1", [data.orderId]);
      await client.query("INSERT INTO order_status_logs(order_id,from_status,to_status,actor_type,reason) VALUES($1,'processing','completed','system','Buff like engine DONE, full quota')", [data.orderId]);
    }
    await client.query('COMMIT');
    res.json({ ok: true });
  } catch (error) {
    await client.query('ROLLBACK');
    throw error;
  } finally { client.release(); }
});

buffLikeRouter.get('/jobs', async (_req, res) => {
  const result = await sqlClient.query(`SELECT b.order_id,b.target_name,b.requested,b.done,b.state,
    b.engine_stopped,b.engine_order_id,b.device_id,b.claim_token,b.generation,b.recovery_reason,b.engine_status,b.engine_message,b.updated_at,o.order_code,o.status FROM buff_like_jobs b JOIN orders o ON o.id=b.order_id
    WHERE o.deleted_at IS NULL ORDER BY b.created_at DESC LIMIT 100`);
  res.json(result.rows.map(({ claim_token, device_id, engine_order_id, ...job }) => ({ ...job,
    can_delete: canDeleteBuffLike({ ...job, claim_token, device_id, engine_order_id, order_status: job.status }) })));
});
