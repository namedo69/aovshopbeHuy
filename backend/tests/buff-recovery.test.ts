import { beforeEach, describe, expect, it, vi } from 'vitest';
import express from 'express';
import request from 'supertest';

const mocks = vi.hoisted(() => ({ query: vi.fn(), release: vi.fn() }));
vi.mock('../src/db/sql.js', () => ({ sqlClient: { connect: async () => mocks } }));
vi.mock('../src/lib/core.js', async importOriginal => ({
  ...await importOriginal<typeof import('../src/lib/core.js')>(),
  requireUser: (req: any, _res: any, next: any) => { req.user = { id: 'admin' }; next(); },
  requireAdmin: (_req: any, _res: any, next: any) => next(),
}));
import { buffLikeRouter } from '../src/modules/buff-like.js';
const app = express();
app.use(express.json(), buffLikeRouter);
app.use((err: any, _req: any, res: any, _next: any) => res.status(err.status || 500).json({ code: err.code }));
const id = '6813affc-9f98-4320-9269-abdb01ce1746';
const owner = { deviceId: '57328b66-37f1-4d5a-95e0-6985efdbd201', claimToken: '12345678-1234-4234-8234-123456789012' };
let row: Record<string, unknown>;
beforeEach(() => {
  row = { order_id: id, admin_id: 'admin', device_id: owner.deviceId, claim_token: owner.claimToken,
    order_status: 'processing', state: 'needs_review', generation: 0, done: 40, requested: 100, engine_order_id: 'OLD' };
  mocks.query.mockReset();
  mocks.query.mockImplementation(async (sql: string) => ({ rows: sql.startsWith('SELECT b.') ? [row] : [] }));
});
describe('engine recovery fencing', () => {
  it('authorizes only remaining quota and audits confirmed progress', async () => {
    const res = await request(app).post(`/${id}/recover`).send({ generation: 0, confirmedDone: 60, oldEngineStopped: true, reason: 'confirmed old engine stopped' });
    expect(res.status).toBe(200); expect(res.body.remaining).toBe(40);
    expect(mocks.query.mock.calls.some(([sql, args]) => sql.includes('generation=generation+1') && args[1] === 60)).toBe(true);
    expect(mocks.query.mock.calls.some(([sql]) => sql.includes('audit_logs'))).toBe(true);
  });
  it('rejects stale recovery requests', async () => {
    row.generation = 1;
    const res = await request(app).post(`/${id}/recover`).send({ generation: 0, confirmedDone: 60, oldEngineStopped: true, reason: 'confirmed old engine stopped' });
    expect(res.status).toBe(409);
    expect(mocks.query.mock.calls.some(([sql]) => sql.startsWith('UPDATE'))).toBe(false);
  });
  it('never recovers refunded orders', async () => {
    row.order_status = 'refunded';
    const res = await request(app).post(`/${id}/recover`).send({ generation: 0, confirmedDone: 60, oldEngineStopped: true, reason: 'confirmed old engine stopped' });
    expect(res.status).toBe(409);
  });
  it('acknowledges old-generation reports without writing progress', async () => {
    row.generation = 1;
    const res = await request(app).post('/report').send({ ...owner, orderId: id, generation: 0, engineOrderId: 'OLD', state: 'running', done: 41, engineStopped: false });
    expect(res.status).toBe(200); expect(res.body.superseded).toBe(true);
    expect(mocks.query.mock.calls.some(([sql]) => sql.startsWith('UPDATE'))).toBe(false);
  });
  it('returns closed before receiver polls stale engine id', async () => {
    row.order_status = 'refunded';
    const res = await request(app).post('/sync').send({ ...owner, orderId: id, generation: 0 });
    expect(res.status).toBe(200); expect(res.body.closed).toBe(true);
  });
  it('marks missing history for review without claiming engine stopped', async () => {
    const res = await request(app).post('/sync').send({ ...owner, orderId: id, generation: 0, missingEngineOrderId: 'OLD', observedDone: 45 });
    expect(res.status).toBe(200); expect(res.body.job.state).toBe('needs_review');
    const update = mocks.query.mock.calls.find(([sql]) => sql.includes("recovery_reason='engine_order_missing'"));
    expect(update?.[1][1]).toBe(45); expect(update?.[0]).not.toContain('engine_stopped=true');
  });
  it('auto resumes missing history from saved maximum without any wallet change', async () => {
    row.state = 'running';
    const res = await request(app).post('/sync').send({ ...owner, orderId: id, generation: 0,
      missingEngineOrderId: 'OLD', observedDone: 45, autoResumeMissing: true });
    expect(res.status).toBe(200);
    const update = mocks.query.mock.calls.find(([sql]) => sql.includes('generation=generation+1'));
    expect(update?.[1]).toEqual([id, 45, 'claimed', false]);
    expect(mocks.query.mock.calls.some(([sql]) => /wallet|refund/.test(sql))).toBe(false);
  });
  it('never auto resumes refunded orders even when requested', async () => {
    row.order_status = 'refunded';
    const res = await request(app).post('/sync').send({ ...owner, orderId: id, generation: 0,
      missingEngineOrderId: 'OLD', observedDone: 45, autoResumeMissing: true });
    expect(res.body.closed).toBe(true);
    expect(mocks.query.mock.calls.some(([sql]) => sql.startsWith('UPDATE'))).toBe(false);
  });
  it('persists engine rejection reason without changing wallet or financial status', async () => {
    row.state = 'claimed'; row.engine_order_id = null;
    const res = await request(app).post('/report').send({ ...owner, orderId: id, generation: 0,
      engineOrderId: '', state: 'needs_review', done: 40, engineStopped: true,
      engineStatus: 'REJECTED', engineMessage: 'Không tìm thấy nhân vật' });
    expect(res.status).toBe(200);
    const update = mocks.query.mock.calls.find(([sql]) => sql.startsWith('UPDATE buff_like_jobs SET state='));
    expect(update?.[1].slice(-2)).toEqual(['REJECTED', 'Không tìm thấy nhân vật']);
    expect(mocks.query.mock.calls.some(([sql]) => /wallet|UPDATE orders/.test(sql))).toBe(false);
  });
  it('does not let stale attempts overwrite the new engine feedback', async () => {
    row.generation = 1;
    const res = await request(app).post('/report').send({ ...owner, orderId: id, generation: 0,
      engineOrderId: 'OLD', state: 'needs_review', done: 40, engineStopped: true,
      engineStatus: 'ERROR', engineMessage: 'old error' });
    expect(res.body.superseded).toBe(true);
    expect(mocks.query.mock.calls.some(([sql]) => sql.startsWith('UPDATE'))).toBe(false);
  });
  it('rejects oversized engine messages', async () => {
    const res = await request(app).post('/report').send({ ...owner, orderId: id, generation: 0,
      engineOrderId: 'OLD', state: 'needs_review', done: 40, engineStopped: true, engineMessage: 'x'.repeat(1001) });
    expect(res.status).toBe(400); expect(mocks.query).not.toHaveBeenCalled();
  });
});
