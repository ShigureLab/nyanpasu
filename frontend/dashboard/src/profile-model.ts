import type { ProfileInput, ProfileStream } from './api-types';

export type InputEvent = { stream: ProfileStream; input: ProfileInput; id: string };

export function inputEvents(streams: ProfileStream[]): InputEvent[] {
  return streams
    .flatMap((stream) => stream.inputs.map((input) => ({ stream, input })))
    .sort((a, b) => a.input.at - b.input.at)
    .map((event, i) => ({ ...event, id: 'E' + (i + 1) }));
}

// Cluster only at the current pixel scale. Each event retains its own admission time.
export function eventClusters(events: InputEvent[], secondsPerPixel: number) {
  return cluster(events, (e) => e.input.at, 24 * secondsPerPixel);
}

export function cluster<T>(items: T[], at: (item: T) => number, span: number) {
  const clusters: T[][] = [];
  for (const event of items) {
    const last = clusters.at(-1);
    if (last && at(event) - at(last[0]) < span) last.push(event);
    else clusters.push([event]);
  }
  return clusters;
}

export function childrenByParent(streams: ProfileStream[]) {
  const children = new Map<string, ProfileStream[]>();
  for (const stream of streams) {
    if (!stream.parent_id) continue;
    if (!children.has(stream.parent_id)) children.set(stream.parent_id, []);
    children.get(stream.parent_id)!.push(stream);
  }
  for (const group of children.values()) group.sort((a, b) => a.start - b.start);
  return children;
}

// A root finishing does not imply an idle session if any descendant is still open.
export function idleGaps(streams: ProfileStream[]) {
  const gaps: { start: number; end: number; next: ProfileStream }[] = [];
  let end = -Infinity;
  for (const next of [...streams].sort((a, b) => a.start - b.start)) {
    if (end !== -Infinity && next.start > end) gaps.push({ start: end, end: next.start, next });
    end = Math.max(end, next.end);
  }
  return gaps;
}

export function groupStreams(streams: ProfileStream[]) {
  const ids = new Set(streams.map((s) => s.task_id));
  const children = childrenByParent(streams);
  const roots = streams.filter((s) => !s.parent_id || !ids.has(s.parent_id));
  function rows(stream: ProfileStream, depth: number): { stream: ProfileStream; depth: number }[] {
    return [
      { stream, depth },
      ...(children.get(stream.task_id) ?? []).flatMap((s) => rows(s, depth + 1)),
    ];
  }
  return roots.map((root) => ({ root, rows: rows(root, 0) }));
}

export type SessionLane = {
  depth: number;
  tasks: ProfileStream[];
  levels: number[];
};

export function sessionLanes(rows: { stream: ProfileStream; depth: number }[]): SessionLane[] {
  const lanes = new Map<string, SessionLane>();
  for (const { stream, depth } of rows) {
    const key = stream.session_id ? 'session:' + stream.session_id : 'task:' + stream.task_id;
    if (!lanes.has(key)) lanes.set(key, { depth, tasks: [], levels: [] });
    lanes.get(key)!.tasks.push(stream);
  }
  for (const { tasks, levels } of lanes.values()) {
    // Admission can overlap a previous turn. Stack only the overlapping intervals within the lane.
    const ends: number[] = [];
    tasks.sort((a, b) => a.start - b.start);
    for (const task of tasks) {
      const free = ends.findIndex((end) => end <= task.start);
      const level = free < 0 ? ends.length : free;
      ends[level] = task.end;
      levels.push(level);
    }
  }
  return [...lanes.values()];
}

// Sweep half-open lifetimes. Adjacent streams never count as concurrent.
export function coverage(intervals: { start: number; end: number }[]) {
  const edges = intervals.flatMap(({ start, end }) => [
    { at: start, delta: 1 },
    { at: end, delta: -1 },
  ]);
  edges.sort((a, b) => a.at - b.at || a.delta - b.delta);
  let previous = 0;
  let count = 0;
  let covered = 0;
  let parallel = 0;
  let peak = 0;
  for (const { at, delta } of edges) {
    if (count > 0) covered += at - previous;
    if (count > 1) parallel += at - previous;
    previous = at;
    count += delta;
    peak = Math.max(count, peak);
  }
  return { covered, parallel, peak };
}

export function elapsed(seconds: number) {
  if (seconds < 1) return `${Math.round(seconds * 1000)}ms`;
  if (seconds < 60) return `${Number(seconds.toFixed(1))}s`;
  const rounded = Math.round(seconds);
  const hours = Math.floor(rounded / 3600);
  const minutes = Math.floor((rounded % 3600) / 60);
  return hours ? `${hours}h ${minutes}m` : `${minutes}m ${rounded % 60}s`;
}

const eventLabels: Record<string, string> = {
  pull_request_opened: 'PR opened',
  pull_request_synchronize: 'Head sync',
  pull_request_edited: 'PR edited',
  reviewer_perspective: 'Reviewer requested',
  review_requested: 'Review requested',
  review_thread_comment: 'Thread reply',
  review_command: 'Review command',
  ci_changed: 'CI changed',
  pull_request_ready_for_review: 'Ready for review',
  pull_request_reopened: 'PR reopened',
  mentioned_issue_comment: 'Mention',
};

export function streamName(title: string) {
  return eventLabels[title] ?? title.replace(/^codenip-rule · /, 'Rule · ');
}

export function streamColor(stream: ProfileStream) {
  if (stream.inputs.length) return 'blue';
  const key = stream.title.split(' · ')[0];
  if (key === 'codenip') return 'purple';
  if (key === 'ci-analysis') return 'amber';
  if (key === 'codenip-rule') return 'indigo';
  return stream.parent_id ? 'teal' : 'blue';
}

export type TimeRange = { start: number; end: number };

export function timeWindow(bounds: TimeRange, start: number, span: number): TimeRange {
  const width = Math.min(bounds.end - bounds.start, Math.max(0.1, span));
  const left = Math.max(bounds.start, Math.min(start, bounds.end - width));
  return { start: left, end: left + width };
}

export function zoomAt(bounds: TimeRange, view: TimeRange, anchor: number, factor: number) {
  const span = view.end - view.start;
  const width = Math.max(0.1, span * factor);
  return timeWindow(bounds, view.start + (span - width) * anchor, width);
}
