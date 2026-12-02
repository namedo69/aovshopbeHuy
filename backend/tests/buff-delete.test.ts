import { beforeEach, describe, expect, it, vi } from 'vitest';
import express from 'express';
import request from 'supertest';

const mocks = vi.hoisted(() => ({ query: vi.fn(), release: vi.fn() }));
vi.mock('../src/db/sql.js', () => ({ sqlClient: { connect: async () => mocks, query: mocks.query } }));
vi.mock('../src/lib/core.js', async importOriginal => ({
  ...await importOriginal<typeof import('../src/lib/core.js')>(),
  requireUser: (req: any, _res: any, next: any) => {
    req.user = { id: 'admin', role: req.headers['x-test-role'] || 'admin' }; next();
  },
}));
import { buffLikeRouter, canDeleteBuffLike } from '../src/modules/buff-like.js';
const app = express();
app.use(express.json(), buffLikeRouter);
app.use((err: any, _req: any, res: any, _next: any) => res.status(err.status || 500).json({ code: err.code }));
const id = '6813affc-9f98-4320-9269-abdb01ce1746';
let row: Record<string, any> | undefined;
beforeEach(() => {
  row = { order_id: id, order_code: 'ORDTEST', order_status: 'queued', state: 'queued',
    done: 0, requested: 100, engine_stopped: false, deleted_at: null };
  mocks.query.mockReset(); mocks.release.mockReset();
  mocks.query.mockImplementation(async (sql: string) => ({ rows: sql.startsWith('SELECT b.') && row ? [row] : [] }));
});

describe('admin Buff Like deletion', () => {
  it.each(['queued', 'completed', 'refunded', 'cancelled', 'failed'])('allows non-running %s without financial writes or hard deletion', async status => {
    row!.order_status = status;
    if (status !== 'queued') Object.assign(row!, { state: 'needs_review', engine_stopped: true, engine_order_id: 'OLD' });
    const res = await request(app).delete(`/${id}`);
    expect(res.status).toBe(200); expect(res.body.deleted).toBe(true);
    const sqls = mocks.query.mock.calls.map(([sql]) => sql);
    expect(sqls[1]).toContain('pg_advisory_xact_lock(741026, 18801)');
    expect(sqls[2]).toContain('FOR UPDATE OF b,o');
    expect(sqls.some(sql => sql.startsWith('UPDATE orders SET deleted_at='))).toBe(true);
    expect(sqls.some(sql => sql.includes("'buff_like.delete'"))).toBe(true);
    expect(sqls.some(sql => /wallet|DELETE FROM|UPDATE vouchers|UPDATE voucher_usages/i.test(sql))).toBe(false);
    expect(sqls.at(-1)).toBe('COMMIT'); expect(mocks.release).toHaveBeenCalled();
  });
  it.each(['claimed', 'running'])('blocks %s even if the financial order was closed', async state => {
    Object.assign(row!, { order_status: 'refunded', state, device_id: 'PC' });
    const res = await request(app).delete(`/${id}`);
    expect(res.status).toBe(409); expect(res.body.code).toBe('BUFF_ORDER_RUNNING');
    expect(mocks.query.mock.calls.some(([sql]) => sql.startsWith('UPDATE'))).toBe(false);
  });
  it.each(['engine_order_id', 'device_id', 'claim_token'])('blocks unresolved engine work identified by %s', async field => {
    Object.assign(row!, { state: 'needs_review', [field]: 'unknown', engine_stopped: false });
    expect((await request(app).delete(`/${id}`)).status).toBe(409);
  });
  it('does not treat missing engine history as proof that it stopped', async () => {
    Object.assign(row!, { state: 'needs_review', recovery_reason: 'engine_order_missing' });
    expect(canDeleteBuffLike(row!)).toBe(false);
  });
  it('cannot delete a non-Buff Like order or a missing order', async () => {
    row = undefined;
    expect((await request(app).delete(`/${id}`)).status).toBe(404);
  });
  it('rejects non-admin without touching the database', async () => {
    expect((await request(app).delete(`/${id}`).set('x-test-role', 'customer')).status).toBe(403);
    expect(mocks.query).not.toHaveBeenCalled();
  });
  it('rejects malformed ids without database writes', async () => {
    expect((await request(app).delete('/bad-id')).status).toBe(400);
    expect(mocks.query).not.toHaveBeenCalled();
  });
  it('is idempotent without deleting the checkout idempotency record', async () => {
    row!.deleted_at = new Date().toISOString();
    expect((await request(app).delete(`/${id}`)).status).toBe(200);
    expect(mocks.query.mock.calls.some(([sql]) => /^(UPDATE|INSERT|DELETE)/.test(sql))).toBe(false);
  });
  it.each(['/sync', '/report'])('acknowledges a deleted job as closed on %s', async path => {
    Object.assign(row!, { deleted_at: '2026-12-02', admin_id: 'admin', device_id: id, claim_token: id });
    const res = await request(app).post(path).send({ orderId: id, deviceId: id, claimToken: id,
      generation: 0, state: 'running', engineOrderId: 'OLD', done: 1, engineStopped: false });
    expect(res.status).toBe(200); expect(res.body.closed).toBe(true); expect(res.body.orderStatus).toBe('deleted');
    expect(mocks.query.mock.calls.some(([sql]) => sql.startsWith('UPDATE'))).toBe(false);
  });
  it('prevents recovery of a deleted stopped job', async () => {
    Object.assign(row!, { deleted_at: '2026-12-02', order_status: 'processing', state: 'needs_review', generation: 0 });
    expect((await request(app).post(`/${id}/recover`).send({ generation: 0, confirmedDone: 0,
      oldEngineStopped: true, reason: 'admin recovery attempt' })).status).toBe(409);
  });
  it('lists only nondeleted jobs, exposes delete eligibility, and never leaks claim tokens', async () => {
    Object.assign(row!, { status: 'queued', claim_token: null, device_id: null });
    const res = await request(app).get('/jobs');
    expect(res.status).toBe(200); expect(res.body[0].can_delete).toBe(true);
    expect(res.body[0]).not.toHaveProperty('claim_token');
    expect(mocks.query.mock.calls[0][0]).toContain('o.deleted_at IS NULL');
  });
  it('never replays a deleted claim back to a PC', async () => {
    Object.assign(row!, { deleted_at: '2026-12-02', admin_id: 'admin', device_id: id });
    const res = await request(app).post('/claim').send({ deviceId: id, claimToken: id });
    expect(res.status).toBe(200); expect(res.body.job).toBeNull();
  });
});
