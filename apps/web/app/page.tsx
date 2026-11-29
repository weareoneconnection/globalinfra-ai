import { api } from '@/lib/api';
import { AssistantChat, AssistantProject, type SkillOption } from '@/components/AssistantChat';

type Summary = { pending_approvals: number };
type Agent = { id: string; name: string };

export default async function Page({ searchParams }: { searchParams: Promise<{ skill?: string }> }) {
  const [projects, summary, agents, skills, params] = await Promise.all([
    api<AssistantProject[]>('/projects'),
    api<Summary>('/dashboard/summary'),
    api<Agent[]>('/agents'),
    api<SkillOption[]>('/assistant/skills').catch(() => [] as SkillOption[]),
    searchParams,
  ]);
  const planningAgent = agents.find(agent => agent.id === 'planning')?.name ?? '';
  return <AssistantChat projects={projects} pendingApprovals={summary.pending_approvals} planningAgent={planningAgent}
    skills={skills} initialSkill={params.skill ?? null} />;
}
