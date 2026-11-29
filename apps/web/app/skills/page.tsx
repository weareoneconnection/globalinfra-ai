import Link from 'next/link';
import { getTranslations } from 'next-intl/server';
import { api } from '@/lib/api';

export type SkillCard = {
  id: string; version: string; name: string; stage: string; stage_label: string; summary: string; example: string;
  deliverable: string; boundary: string; needs_text: boolean;
  steps: { agent: string; name: string; authority: string; purpose: string }[];
  experts: { id: string; name: string }[];
  gates: { name: string; owner: string; href: string }[];
};

export default async function Skills() {
  const t = await getTranslations('Skills');
  const skills = await api<SkillCard[]>('/assistant/skills');
  const stages = [...new Map(skills.map(skill => [skill.stage, skill.stage_label])).entries()];

  return <>
    <div className="header-row">
      <div><div className="eyebrow">{t('eyebrow')}</div><h2 className="page-title">{t('title')}</h2><p className="page-subtitle">{t('subtitle')}</p></div>
      <span className="badge ok">{t('count', { count: skills.length, version: skills[0]?.version ?? '' })}</span>
    </div>

    {stages.map(([stage, label]) => <section className="card section" key={stage}>
      <h3>{label}</h3>
      <div className="skill-grid">{skills.filter(skill => skill.stage === stage).map(skill => <article className="skill-card" key={skill.id}>
        <div className="skill-card-head"><b>{skill.name}</b><span className="muted small">v{skill.version}</span></div>
        <p>{skill.summary}</p>
        <div className="skill-label">{t('steps')}</div>
        <ol className="skill-steps">{skill.steps.map((step, index) => <li key={index}>
          <span>S{index + 1}</span>{step.purpose} <small className="muted">· {step.name}</small>
        </li>)}</ol>
        <div className="skill-label">{t('experts')}</div>
        <div className="skill-chips">{skill.experts.map(expert => <span key={expert.id} className="assistant-cite">{expert.name}</span>)}</div>
        <div className="skill-label">{t('gates')}</div>
        <ol className="skill-gates">{skill.gates.map(gate => <li key={gate.name}><b>{gate.name}</b> · <span className="muted">{gate.owner}</span></li>)}</ol>
        <div className="skill-label">{t('deliverable')}</div>
        <p className="small">{skill.deliverable}</p>
        <p className="skill-boundary small">{t('boundary')}：{skill.boundary}</p>
        <div className="skill-foot">
          <span className="muted small">{t('example')}：{skill.example}</span>
          <Link className="button" href={`/?skill=${skill.id}`}>{t('run')}</Link>
        </div>
      </article>)}</div>
    </section>)}

    <section className="card section skill-roadmap">
      <h3>{t('roadmap')}</h3>
      <p className="muted">{t('roadmapText')}</p>
    </section>
  </>;
}
