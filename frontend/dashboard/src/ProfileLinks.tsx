import type { ProfileStream, TaskPhase } from './api-types';
import {
  childrenByParent,
  elapsed,
  streamName,
  type SessionLane,
  type TimeRange,
} from './profile-model';
import { time } from './ProfileEvents';

export type Focus = { task: string; wait?: number; launches?: string[] };

export function plotLayout(lanes: SessionLane[]) {
  const streams = lanes.flatMap((l) => l.tasks);
  const children = childrenByParent(streams);
  const positions = new Map<string, number>();
  const tasks = new Map(streams.map((s) => [s.task_id, s]));
  let y = 0;
  const rows = lanes.map((lane) => {
    const extra = lane.tasks.some((s) => s.inputs.length) ? 15 : 0;
    const launches = lane.tasks.some((s) => children.has(s.task_id));
    const step = launches ? 44 : 22;
    const height = 36 + extra + Math.max(...lane.levels) * step + (launches ? 17 : 0);
    const tops = lane.levels.map((level) => extra + level * step);
    lane.tasks.forEach((s, i) => positions.set(s.task_id, y + tops[i] + 17));
    y += height;
    return { lane, tops, height };
  });
  return { tasks, children, rows, positions, height: y };
}

export function launchTip(parent: ProfileStream, children: ProfileStream[], zoom: boolean) {
  return [
    `${streamName(parent.title)} · Launch ${children.length > 1 ? children.length + ' subtasks' : 'subtask'}`,
    ...children.map((c) => {
      const delay = c.turns.length
        ? '   ·   first turn +' + elapsed(c.turns[0] - c.start)
        : '   ·   ' + c.status;
      const queue =
        c.phases[0]?.state === 'queued'
          ? '   ·   queued ' + elapsed(c.phases[0].end - c.start)
          : '';
      return `${preciseTime(c.start)}   ${streamName(c.title)}${queue}${delay}`;
    }),
    zoom
      ? 'Click to zoom in on these admissions.'
      : 'Click to inspect ' + streamName(children[0].title) + '.',
  ].join('\n');
}

function preciseTime(at: number) {
  return time(at) + '.' + String(new Date(at * 1000).getMilliseconds()).padStart(3, '0');
}

export function waitTip(p: TaskPhase, tasks: Map<string, ProfileStream>) {
  const notes = p.waiting_for.map((id) => {
    const child = tasks.get(id);
    if (!child) return id;
    const name = streamName(child.title);
    if (child.end > p.end || !['completed', 'failed', 'cancelled'].includes(child.status))
      return name + '   ·   pending';
    return `${name}   ·   ${child.status} ${child.end <= p.start ? 'before wait' : '+' + elapsed(child.end - p.start)}`;
  });
  return [
    `Wait ${p.wait_mode ?? ''} · ${notes.length} ${notes.length === 1 ? 'subtask' : 'subtasks'}`,
    ...notes,
  ].join('\n');
}

export function relatedTasks(focus: Focus, layout: ReturnType<typeof plotLayout>) {
  const { tasks, children } = layout;
  const target = tasks.get(focus.task);
  const wait = target?.phases.find((p) => p.state === 'waiting' && p.start === focus.wait);
  const ids = wait?.waiting_for ?? focus.launches;
  const edges: { parent: ProfileStream; child: ProfileStream; wait?: TaskPhase }[] = [];
  function add(parent: ProfileStream, child: ProfileStream) {
    const match =
      wait ??
      parent.phases.find(
        (p) =>
          p.state === 'waiting' &&
          p.waiting_for.includes(child.task_id) &&
          child.end >= p.start &&
          child.end <= p.end,
      );
    edges.push({ parent, child, wait: match });
  }
  if (target) {
    const parent = target.parent_id && tasks.get(target.parent_id);
    if (parent && !ids) add(parent, target);
    for (const child of children.get(focus.task) ?? []) {
      if (!ids || ids.includes(child.task_id)) add(target, child);
    }
  }
  const related = new Set(edges.flatMap((e) => [e.parent.task_id, e.child.task_id]));
  return { edges, related };
}

export function FlowLines({
  layout,
  edges,
  view,
  width,
}: {
  layout: ReturnType<typeof plotLayout>;
  edges: ReturnType<typeof relatedTasks>['edges'];
  view: TimeRange;
  width: number;
}) {
  if (!width || !edges.length || view.start >= view.end) return null;
  function line(at: number, from: number, to: number, kind: 'launch' | 'wait') {
    if (at < view.start || at > view.end || from === to) return null;
    const x = ((at - view.start) / (view.end - view.start)) * width;
    const dir = Math.sign(to - from);
    const end = to - dir * 8;
    return (
      <g className={kind + '-flow'} transform={`translate(${x} 0)`}>
        <path d={`M0 ${from + dir * 7} V${end}`} />
        <path d={`M-4 ${end - dir * 6} L0 ${end} l4 ${-dir * 6} Z`} />
      </g>
    );
  }
  return (
    <svg className="profile-flows" aria-hidden="true" width={width} height={layout.height}>
      {edges.map(({ parent, child, wait }) => {
        const a = layout.positions.get(parent.task_id)!;
        const b = layout.positions.get(child.task_id)!;
        const finished = ['completed', 'failed', 'cancelled'].includes(child.status);
        return (
          <g key={child.task_id} data-child={child.task_id}>
            {line(child.start, a, b, 'launch')}
            {wait &&
              finished &&
              child.end >= wait.start &&
              child.end <= wait.end &&
              line(child.end, b, a, 'wait')}
          </g>
        );
      })}
    </svg>
  );
}
