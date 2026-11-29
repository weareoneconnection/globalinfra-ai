'use client';

import { FormEvent, useCallback, useEffect, useMemo, useState } from 'react';
import { useLocale } from 'next-intl';

/* Corrective-action closure (整改闭环). Every AI-produced item is an advisory gap hint.
   Pass/fail, sign-off and closure are human actions recorded by the API. */

type Evidence = {
  id: string; phase: 'BEFORE' | 'AFTER'; media_sha256: string; media_url: string | null; media_type: string;
  captured_at: string | null; latitude: number | null; longitude: number | null; description: string;
  submitted_by: string; submitted_at: string; record_digest: string;
};
type Gap = { code: string; message_en: string; message_zh: string; evidence_id?: string; requirement_index?: number };
type GapCheck = { id: string; evidence_digest: string; result: string; gaps: Gap[]; items: { index: number; requirement: string; coverage: number; addressed_in_descriptions: boolean }[]; requested_by: string; created_at: string; record_digest: string };
type Inspection = { id: string; outcome: string; inspector_subject: string; qualification_ref: string; comments: string; gap_check_id: string; gap_override_reason: string | null; created_at: string; record_digest: string };
type Task = {
  id: string; project_id: number | null; case_id: string; source_ref: string; source_kind: string; issue_key: string | null;
  requirement_items: string[]; responsible_subject: string; responsible_name: string; due_at: string; status: string;
  overdue: boolean; days_overdue: number; escalation_level: number; recurrence_of: string | null; created_by: string;
  dispatch: { decided_by: string | null; decided_at: string | null; digest: string | null; signature: string | null };
  closure: { accepted_by: string | null; accepted_role: string | null; accepted_at: string | null; digest: string | null };
  chain_head: string | null; evidence?: Evidence[]; inspections?: Inspection[]; latest_gap_check?: GapCheck | null;
  evidence_set_digest?: string;
};
type Stats = {
  total: number; closed: number; closure_rate: number | null; overdue_open: number; late_closed: number;
  overdue_rate: number | null; recurrences_created: number; recurrence_rate: number | null;
};

const COPY = {
  zh: {
    eyebrow: '整改闭环', title: '整改任务与复检', subtitle: '派发 → 现场整改留证 → AI 缺口提示 → 工程师复检签字 → 业主或监理接受后关闭',
    disclaimer: 'AI 缺口提示，不是合格结论。复检与签字必须由具备资质的工程师完成。',
    stats: '闭合率', overdue: '超期率', recurrence: '复发率', total: '任务数', created: '已创建', none: '—',
    list: '任务', noTasks: '暂无整改任务。', status: '状态', due: '期限', owner: '责任人', escalation: '升级',
    overdueBadge: '超期', escalated: '已升级 L', recurredFrom: '复发自',
    detail: '任务详情', requirements: '整改要求', source: '来源编号', dispatchTitle: '派发审批（人工）',
    approve: '批准派发', reject: '驳回', dispatchedBy: '派发批准人', signed: '签名',
    loading: '加载中…', evidenceTitle: '现场留证', phase: '阶段', before: '整改前', after: '整改后', photo: '照片', description: '说明',
    submit: '提交留证', submitting: '提交中…', evidenceList: '已留证据', noEvidence: '暂无证据。',
    capturedAt: '拍摄时间', location: '位置', hash: '哈希', submittedBy: '提交人',
    gapTitle: 'AI 缺口提示', gapRun: '刷新缺口提示', gapOpen: '存在缺口', gapNone: '未发现缺口提示',
    gapNote: 'AI 缺口提示，不是合格结论', covered: '已覆盖', uncovered: '未覆盖',
    reinspect: '提交复检', inspectTitle: '工程师复检（人工签字）', qualification: '资质证书编号',
    comments: '复检意见', pass: '复检通过', fail: '复检不通过', override: '覆盖缺口的理由（仅在存在缺口时必填）',
    inspections: '复检记录', acceptTitle: '业主或监理接受并关闭', accept: '接受并关闭',
    closedBy: '关闭签名人', chainHead: '链头哈希', staleHint: '证据已变更，请先刷新缺口提示。',
    createTitle: '新建整改任务（需审批后派发）', caseId: '案例编号', sourceRef: '来源编号', sourceKind: '来源类型',
    issueKey: '复发识别键（可选）', requirementsLines: '整改要求（每行一条）', responsibleSubject: '责任人账号',
    responsibleName: '责任人姓名', dueAt: '期限', createTask: '创建任务', refresh: '刷新', failed: '操作失败，请查看后端返回。',
    syntheticNote: '演示数据均为 SYNTHETIC（合成样例）。',
  },
  en: {
    eyebrow: 'Rectification closure', title: 'Corrective actions and re-inspection',
    subtitle: 'Dispatch → on-site evidence → AI gap hints → engineer re-inspection and sign-off → owner or supervisor acceptance',
    disclaimer: 'AI gap hint, not a pass/fail conclusion. Re-inspection and sign-off must be done by a qualified engineer.',
    stats: 'Closure rate', overdue: 'Overdue rate', recurrence: 'Recurrence rate', total: 'Tasks', created: 'created', none: '—',
    list: 'Tasks', noTasks: 'No corrective-action tasks yet.', status: 'Status', due: 'Due', owner: 'Responsible', escalation: 'Escalation',
    overdueBadge: 'Overdue', escalated: 'Escalated L', recurredFrom: 'Recurrence of',
    detail: 'Task detail', requirements: 'Requirements', source: 'Source ref', dispatchTitle: 'Dispatch approval (human)',
    approve: 'Approve dispatch', reject: 'Reject', dispatchedBy: 'Approved by', signed: 'signed',
    loading: 'Loading…', evidenceTitle: 'On-site evidence', phase: 'Phase', before: 'Before', after: 'After', photo: 'Photo', description: 'Description',
    submit: 'Submit evidence', submitting: 'Submitting…', evidenceList: 'Evidence on record', noEvidence: 'No evidence yet.',
    capturedAt: 'Captured', location: 'Location', hash: 'Hash', submittedBy: 'Submitted by',
    gapTitle: 'AI gap hints', gapRun: 'Refresh gap hints', gapOpen: 'Gaps open', gapNone: 'No gap hints raised',
    gapNote: 'AI gap hint, not a pass/fail conclusion', covered: 'addressed', uncovered: 'not addressed',
    reinspect: 'Request re-inspection', inspectTitle: 'Engineer re-inspection (human sign-off)', qualification: 'Qualification ref',
    comments: 'Inspection comments', pass: 'Re-inspection passes', fail: 'Re-inspection fails', override: 'Override reason (required only when gaps are open)',
    inspections: 'Inspection record', acceptTitle: 'Owner or supervisor acceptance', accept: 'Accept and close',
    closedBy: 'Closed by', chainHead: 'Chain head', staleHint: 'Evidence changed since the last hint; refresh gap hints first.',
    createTitle: 'New corrective action (needs approval before dispatch)', caseId: 'Case ID', sourceRef: 'Source ref', sourceKind: 'Source kind',
    issueKey: 'Recurrence key (optional)', requirementsLines: 'Requirements (one per line)', responsibleSubject: 'Responsible account',
    responsibleName: 'Responsible name', dueAt: 'Due date', createTask: 'Create task', refresh: 'Refresh', failed: 'Action failed. See the backend response.',
    syntheticNote: 'Demo data is SYNTHETIC.',
  },
};

type Copy = Record<keyof typeof COPY.zh, string>;

function pct(value: number | null, copy: Copy) {
  return value === null ? copy.none : `${Math.round(value * 100)}%`;
}

function shortHash(value: string | null | undefined) {
  return value ? `${value.slice(0, 12)}…` : '—';
}

async function uploadPhoto(projectId: number, file: File): Promise<{ sha256: string; storage_ref: string }> {
  const form = new FormData();
  form.append('project_id', String(projectId));
  form.append('file', file, file.name);
  const response = await fetch('/backend/field/media', { method: 'POST', body: form });
  if (!response.ok) throw new Error(`media ${response.status}`);
  const body = await response.json();
  return { sha256: body.sha256, storage_ref: body.storage_ref };
}

function currentPosition(): Promise<{ latitude: number; longitude: number } | null> {
  return new Promise((resolve) => {
    if (typeof navigator === 'undefined' || !navigator.geolocation) return resolve(null);
    navigator.geolocation.getCurrentPosition(
      (pos) => resolve({ latitude: pos.coords.latitude, longitude: pos.coords.longitude }),
      () => resolve(null),
      { timeout: 4000 },
    );
  });
}

export function RectificationBoard() {
  const locale = useLocale();
  const copy: Copy = locale === 'zh' ? COPY.zh : COPY.en;
  const isZh = locale === 'zh';
  const [tasks, setTasks] = useState<Task[]>([]);
  const [stats, setStats] = useState<Stats | null>(null);
  const [selectedId, setSelectedId] = useState<string>('');
  const [detail, setDetail] = useState<Task | null>(null);
  const [busy, setBusy] = useState('');
  const [message, setMessage] = useState('');
  const [loaded, setLoaded] = useState(false);

  const load = useCallback(async () => {
    const [listResponse, statsResponse] = await Promise.all([
      fetch('/backend/rectification/tasks'),
      fetch('/backend/rectification/stats'),
    ]);
    if (listResponse.ok) {
      const body = await listResponse.json();
      setTasks(body.tasks as Task[]);
      setSelectedId((current) => current || (body.tasks[0]?.id ?? ''));
    }
    if (statsResponse.ok) setStats(await statsResponse.json());
    setLoaded(true);
  }, []);

  const loadDetail = useCallback(async (id: string) => {
    if (!id) return setDetail(null);
    const response = await fetch(`/backend/rectification/tasks/${id}`);
    if (response.ok) setDetail(await response.json());
  }, []);

  useEffect(() => { load(); }, [load]);
  useEffect(() => { loadDetail(selectedId); }, [selectedId, loadDetail]);

  async function run(name: string, action: () => Promise<Response>, onOk?: (body: unknown) => void) {
    setBusy(name);
    setMessage('');
    try {
      const response = await action();
      const body = await response.json().catch(() => ({}));
      if (!response.ok) {
        const detailMessage = body?.detail?.message || body?.detail || copy.failed;
        setMessage(typeof detailMessage === 'string' ? detailMessage : copy.failed);
        return;
      }
      onOk?.(body);
      await load();
      await loadDetail(selectedId);
    } catch {
      setMessage(copy.failed);
    } finally {
      setBusy('');
    }
  }

  const selectedTask = useMemo(() => tasks.find((task) => task.id === selectedId) ?? null, [tasks, selectedId]);
  const detailTask = detail && detail.id === selectedId ? detail : null;

  return <div style={{ display: 'grid', gap: 14 }}>
    <div className="header-row"><div><div className="eyebrow">{copy.eyebrow}</div><h2 className="page-title">{copy.title}</h2><p className="page-subtitle">{copy.subtitle}</p></div></div>
    <div className="card card-pad" style={{ background: 'rgba(255,196,0,.08)', border: '1px solid rgba(255,196,0,.35)' }}>
      <strong>{copy.disclaimer}</strong>
      <div className="muted" style={{ fontSize: 12, marginTop: 4 }}>{copy.syntheticNote}</div>
    </div>

    <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit,minmax(150px,1fr))', gap: 10 }}>
      {[
        [copy.stats, pct(stats?.closure_rate ?? null, copy)],
        [copy.overdue, pct(stats?.overdue_rate ?? null, copy)],
        [copy.recurrence, pct(stats?.recurrence_rate ?? null, copy)],
        [copy.total, String(stats?.total ?? 0)],
      ].map(([label, value]) => <div key={label} className="card card-pad">
        <div className="muted" style={{ fontSize: 12 }}>{label}</div>
        <div style={{ fontSize: 24, fontWeight: 700 }}>{value}</div>
      </div>)}
    </div>

    {message && <div role="alert" className="card card-pad" style={{ color: '#ff9e9e' }}>{message}</div>}

    <div style={{ display: 'grid', gridTemplateColumns: 'minmax(0,1fr)', gap: 14 }}>
      <div className="card card-pad" style={{ overflowX: 'auto' }}>
        <div className="section-title" style={{ padding: 0, border: 0 }}>
          <h3>{copy.list}</h3>
          <button className="button" onClick={() => load()} disabled={!!busy}>{copy.refresh}</button>
        </div>
        {loaded && tasks.length === 0 && <p className="muted">{copy.noTasks}</p>}
        {!loaded && <p className="muted">{copy.loading}</p>}
        {tasks.length > 0 && <table className="table">
          <thead><tr><th>{copy.source}</th><th>{copy.status}</th><th>{copy.due}</th><th>{copy.owner}</th><th>{copy.escalation}</th></tr></thead>
          <tbody>{tasks.map((task) => <tr key={task.id} onClick={() => setSelectedId(task.id)}
            style={{ cursor: 'pointer', background: task.id === selectedId ? 'rgba(120,160,255,.12)' : undefined }}>
            <td className="mono">{task.source_ref}{task.recurrence_of && <div className="muted" style={{ fontSize: 11 }}>{copy.recurredFrom} {task.recurrence_of}</div>}</td>
            <td><span className="badge">{task.status}</span></td>
            <td>{new Date(task.due_at).toLocaleDateString(isZh ? 'zh-CN' : 'en-US')}{task.overdue && <span className="badge" style={{ marginLeft: 6, color: '#ff9e9e' }}>{copy.overdueBadge} {task.days_overdue}d</span>}</td>
            <td>{task.responsible_name}</td>
            <td>{task.escalation_level > 0 ? `${copy.escalated}${task.escalation_level}` : copy.none}</td>
          </tr>)}</tbody>
        </table>}
      </div>

      {selectedTask && detailTask && <TaskDetail
        key={detailTask.id}
        task={detailTask}
        copy={copy}
        isZh={isZh}
        busy={busy}
        run={run}
      />}
    </div>

    <CreateTask copy={copy} busy={busy} run={run} onCreated={(id) => setSelectedId(id)} />
  </div>;
}

type RunFn = (name: string, action: () => Promise<Response>, onOk?: (body: unknown) => void) => Promise<void>;

function TaskDetail({ task, copy, isZh, busy, run }: { task: Task; copy: Copy; isZh: boolean; busy: string; run: RunFn }) {
  const [phase, setPhase] = useState<'BEFORE' | 'AFTER'>('AFTER');
  const [description, setDescription] = useState('');
  const [file, setFile] = useState<File | null>(null);
  const [qualification, setQualification] = useState('');
  const [inspectComments, setInspectComments] = useState('');
  const [override, setOverride] = useState('');
  const [acceptComments, setAcceptComments] = useState('');
  const latest = task.latest_gap_check ?? null;
  const gapStale = !!latest && !!task.evidence_set_digest && latest.evidence_digest !== task.evidence_set_digest;
  const canSubmitEvidence = ['DISPATCHED', 'EVIDENCE_SUBMITTED', 'REWORK_REQUIRED'].includes(task.status);

  async function submitEvidence(event: FormEvent) {
    event.preventDefault();
    if (!file || task.project_id === null) return;
    const media = await uploadPhoto(task.project_id, file).catch(() => null);
    if (!media) return;
    const position = await currentPosition();
    await run('evidence', () => fetch(`/backend/rectification/tasks/${task.id}/evidence`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        phase, media_sha256: media.sha256, storage_ref: media.storage_ref,
        captured_at: new Date().toISOString(), description,
        latitude: position?.latitude ?? null, longitude: position?.longitude ?? null,
      }),
    }), () => { setDescription(''); setFile(null); });
  }

  const requirementList = task.requirement_items.map((item, index) => {
    const row = latest?.items.find((candidate) => candidate.index === index);
    return <li key={index} style={{ marginBottom: 4 }}>
      {item}
      {row && <span className="badge" style={{ marginLeft: 8 }}>{row.addressed_in_descriptions ? copy.covered : copy.uncovered} · {Math.round(row.coverage * 100)}%</span>}
    </li>;
  });

  return <div className="card card-pad" style={{ display: 'grid', gap: 14 }}>
    <div className="section-title" style={{ padding: 0, border: 0 }}>
      <div><span className="section-kicker">{copy.eyebrow}</span><h3>{copy.detail} · <span className="mono">{task.source_ref}</span></h3></div>
      <span className="badge info">{task.status}</span>
    </div>

    <div>
      <div className="muted" style={{ fontSize: 12 }}>{copy.requirements}</div>
      <ol style={{ paddingLeft: 18 }}>{requirementList}</ol>
      <div className="muted" style={{ fontSize: 12 }}>{copy.owner}: {task.responsible_name} · {copy.due}: {new Date(task.due_at).toLocaleString(isZh ? 'zh-CN' : 'en-US')} · {copy.chainHead}: <span className="mono">{shortHash(task.chain_head)}</span></div>
    </div>

    {task.status === 'PENDING_DISPATCH' && <section>
      <h4>{copy.dispatchTitle}</h4>
      <div style={{ display: 'flex', gap: 8 }}>
        <button className="button" disabled={!!busy} onClick={() => run('dispatch', () => fetch(`/backend/rectification/tasks/${task.id}/dispatch-decision`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ decision: 'APPROVED' }) }))}>{copy.approve}</button>
        <button className="button" disabled={!!busy} onClick={() => run('dispatch', () => fetch(`/backend/rectification/tasks/${task.id}/dispatch-decision`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ decision: 'REJECTED' }) }))}>{copy.reject}</button>
      </div>
    </section>}

    {task.dispatch.decided_by && <div className="muted" style={{ fontSize: 12 }}>{copy.dispatchedBy}: {task.dispatch.decided_by} · {copy.signed} · <span className="mono">{shortHash(task.dispatch.digest)}</span></div>}

    <section>
      <h4>{copy.evidenceTitle}</h4>
      {canSubmitEvidence && <form onSubmit={submitEvidence} style={{ display: 'grid', gap: 8, marginBottom: 12 }}>
        <label>{copy.phase}
          <select value={phase} onChange={(event) => setPhase(event.target.value as 'BEFORE' | 'AFTER')} style={{ marginLeft: 8 }}>
            <option value="BEFORE">{copy.before}</option>
            <option value="AFTER">{copy.after}</option>
          </select>
        </label>
        <input type="file" accept="image/*" capture="environment" onChange={(event) => setFile(event.target.files?.[0] ?? null)} aria-label={copy.photo} />
        <textarea value={description} onChange={(event) => setDescription(event.target.value)} rows={3} placeholder={copy.description} aria-label={copy.description} />
        <button className="button" type="submit" disabled={!file || !!busy}>{busy === 'evidence' ? copy.submitting : copy.submit}</button>
      </form>}
      <div className="muted" style={{ fontSize: 12, marginBottom: 6 }}>{copy.evidenceList}</div>
      {(task.evidence ?? []).length === 0 && <p className="muted">{copy.noEvidence}</p>}
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill,minmax(180px,1fr))', gap: 10 }}>
        {(task.evidence ?? []).map((item) => <figure key={item.id} style={{ margin: 0 }}>
          {item.media_url && item.media_type.startsWith('image/') && (
            // eslint-disable-next-line @next/next/no-img-element
            <img src={item.media_url} alt={`${item.phase} ${item.id}`} style={{ width: '100%', borderRadius: 8 }} />
          )}
          <figcaption style={{ fontSize: 12 }}>
            <strong>{item.phase === 'BEFORE' ? copy.before : copy.after}</strong> · {item.description || copy.none}
            <div className="muted">{copy.capturedAt}: {item.captured_at ? new Date(item.captured_at).toLocaleString(isZh ? 'zh-CN' : 'en-US') : copy.none}</div>
            <div className="muted">{copy.location}: {item.latitude !== null && item.longitude !== null ? `${item.latitude.toFixed(4)}, ${item.longitude.toFixed(4)}` : copy.none}</div>
            <div className="muted">{copy.hash}: <span className="mono">{shortHash(item.media_sha256)}</span> · {copy.submittedBy}: {item.submitted_by}</div>
          </figcaption>
        </figure>)}
      </div>
    </section>

    <section>
      <h4>{copy.gapTitle}</h4>
      <div className="muted" style={{ fontSize: 12, marginBottom: 6 }}>{copy.gapNote}</div>
      <button className="button" disabled={!!busy} onClick={() => run('gap', () => fetch(`/backend/rectification/tasks/${task.id}/gap-check`, { method: 'POST' }))}>{copy.gapRun}</button>
      {gapStale && <p style={{ color: '#ffd27a' }}>{copy.staleHint}</p>}
      {latest && <div style={{ marginTop: 8 }}>
        <span className="badge">{latest.result === 'GAPS_OPEN' ? copy.gapOpen : copy.gapNone}</span>
        <ul style={{ paddingLeft: 18 }}>{latest.gaps.map((gap, index) => <li key={index}>{isZh ? gap.message_zh : gap.message_en}</li>)}</ul>
        <div className="muted" style={{ fontSize: 12 }}>{copy.gapNote} · <span className="mono">{latest.id}</span></div>
      </div>}
      {task.status === 'EVIDENCE_SUBMITTED' && <button className="button" style={{ marginTop: 8 }} disabled={!!busy} onClick={() => run('reinspect', () => fetch(`/backend/rectification/tasks/${task.id}/request-reinspection`, { method: 'POST' }))}>{copy.reinspect}</button>}
    </section>

    {task.status === 'REINSPECTION_PENDING' && latest && <section>
      <h4>{copy.inspectTitle}</h4>
      <div style={{ display: 'grid', gap: 8 }}>
        <input value={qualification} onChange={(event) => setQualification(event.target.value)} placeholder={copy.qualification} aria-label={copy.qualification} />
        <textarea value={inspectComments} onChange={(event) => setInspectComments(event.target.value)} rows={2} placeholder={copy.comments} aria-label={copy.comments} />
        {latest.result === 'GAPS_OPEN' && <input value={override} onChange={(event) => setOverride(event.target.value)} placeholder={copy.override} aria-label={copy.override} />}
        <div style={{ display: 'flex', gap: 8 }}>
          <button className="button" disabled={!!busy || qualification.trim().length < 3} onClick={() => run('pass', () => fetch(`/backend/rectification/tasks/${task.id}/inspections`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ outcome: 'PASS', qualification_ref: qualification, comments: inspectComments, gap_check_id: latest.id, gap_override_reason: override || null }) }))}>{copy.pass}</button>
          <button className="button" disabled={!!busy || qualification.trim().length < 3 || inspectComments.trim().length < 3} onClick={() => run('fail', () => fetch(`/backend/rectification/tasks/${task.id}/inspections`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ outcome: 'FAIL', qualification_ref: qualification, comments: inspectComments, gap_check_id: latest.id }) }))}>{copy.fail}</button>
        </div>
      </div>
    </section>}

    {(task.inspections ?? []).length > 0 && <section>
      <h4>{copy.inspections}</h4>
      <ul style={{ paddingLeft: 18 }}>{(task.inspections ?? []).map((row) => <li key={row.id}>
        <span className="badge">{row.outcome}</span> {row.qualification_ref} · {row.inspector_subject} · <span className="mono">{shortHash(row.record_digest)}</span>
        {row.gap_override_reason && <div className="muted" style={{ fontSize: 12 }}>{row.gap_override_reason}</div>}
      </li>)}</ul>
    </section>}

    {task.status === 'REINSPECTION_PASSED' && <section>
      <h4>{copy.acceptTitle}</h4>
      <textarea value={acceptComments} onChange={(event) => setAcceptComments(event.target.value)} rows={2} aria-label={copy.comments} />
      <button className="button" style={{ marginTop: 8 }} disabled={!!busy} onClick={() => run('accept', () => fetch(`/backend/rectification/tasks/${task.id}/accept`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ comments: acceptComments }) }))}>{copy.accept}</button>
    </section>}

    {task.status === 'CLOSED' && <div className="muted" style={{ fontSize: 12 }}>{copy.closedBy}: {task.closure.accepted_by} ({task.closure.accepted_role}) · {copy.signed} · <span className="mono">{shortHash(task.closure.digest)}</span></div>}
  </div>;
}

function CreateTask({ copy, busy, run, onCreated }: { copy: Copy; busy: string; run: RunFn; onCreated: (id: string) => void }) {
  const [caseId, setCaseId] = useState('');
  const [sourceRef, setSourceRef] = useState('');
  const [sourceKind, setSourceKind] = useState('NCR');
  const [issueKey, setIssueKey] = useState('');
  const [requirements, setRequirements] = useState('');
  const [subject, setSubject] = useState('');
  const [name, setName] = useState('');
  const [dueAt, setDueAt] = useState('');

  async function submit(event: FormEvent) {
    event.preventDefault();
    const items = requirements.split('\n').map((line) => line.trim()).filter(Boolean);
    await run('create', () => fetch('/backend/rectification/tasks', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        case_id: caseId, source_ref: sourceRef, source_kind: sourceKind, issue_key: issueKey || null,
        requirement_items: items, responsible_subject: subject, responsible_name: name,
        due_at: new Date(dueAt).toISOString(),
      }),
    }), (body) => {
      const created = body as { id: string };
      onCreated(created.id);
      setRequirements(''); setSourceRef('');
    });
  }

  return <form className="card card-pad" onSubmit={submit} style={{ display: 'grid', gap: 8 }}>
    <h3>{copy.createTitle}</h3>
    <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit,minmax(200px,1fr))', gap: 8 }}>
      <input required value={caseId} onChange={(e) => setCaseId(e.target.value)} placeholder={copy.caseId} aria-label={copy.caseId} />
      <input required value={sourceRef} onChange={(e) => setSourceRef(e.target.value)} placeholder={copy.sourceRef} aria-label={copy.sourceRef} />
      <select value={sourceKind} onChange={(e) => setSourceKind(e.target.value)} aria-label={copy.sourceKind}>
        <option value="NCR">NCR</option><option value="SIR">SIR</option><option value="SAFETY_NCR">SAFETY_NCR</option><option value="OTHER">OTHER</option>
      </select>
      <input value={issueKey} onChange={(e) => setIssueKey(e.target.value)} placeholder={copy.issueKey} aria-label={copy.issueKey} />
      <input required value={subject} onChange={(e) => setSubject(e.target.value)} placeholder={copy.responsibleSubject} aria-label={copy.responsibleSubject} />
      <input required value={name} onChange={(e) => setName(e.target.value)} placeholder={copy.responsibleName} aria-label={copy.responsibleName} />
      <input required type="datetime-local" value={dueAt} onChange={(e) => setDueAt(e.target.value)} aria-label={copy.dueAt} />
    </div>
    <textarea required rows={3} value={requirements} onChange={(e) => setRequirements(e.target.value)} placeholder={copy.requirementsLines} aria-label={copy.requirementsLines} />
    <div><button className="button" type="submit" disabled={!!busy}>{copy.createTask}</button></div>
  </form>;
}
