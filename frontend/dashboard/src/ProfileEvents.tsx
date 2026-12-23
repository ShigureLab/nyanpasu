import type { ProfileInput, ProfileStream, TaskPhase } from './api-types';
import { elapsed, streamName, type InputEvent } from './profile-model';
import { Time } from './Time';
import { tokens, totalUsage } from './profile-usage';

export const phaseLabels = {
  queued: 'Queued',
  setup: 'Before turn',
  running: 'Running',
  waiting: 'Waiting for children',
  retry: 'Retry delay',
  untracked: 'Elapsed only',
};

const clock = new Intl.DateTimeFormat(undefined, {
  hour: '2-digit',
  minute: '2-digit',
  second: '2-digit',
  hourCycle: 'h23',
});
export function time(at: number) {
  return clock.format(new Date(at * 1000));
}

const route = { trigger: 'Trigger', merged: 'Merged', steered: 'Steered' };

export function sourceTime(input: ProfileInput) {
  return input.occurred_at ? Date.parse(input.occurred_at) / 1000 : NaN;
}

function relativeTurn({ stream, input }: InputEvent) {
  const index = stream.turns.filter((t) => t <= input.at).length - 1;
  if (!stream.turns.length) return '—';
  if (index < 0) return 'T1 − ' + elapsed(stream.turns[0] - input.at);
  return `T${index + 1} + ${elapsed(input.at - stream.turns[index])}`;
}

export function eventTitle({ id, input }: InputEvent) {
  const reviewer = input.reviewer ? ' → @' + input.reviewer : '';
  const actor = input.actor ? ' @' + input.actor : '';
  return `${id} · ${streamName(input.label)}${actor}${reviewer}`;
}

export function eventTip(event: InputEvent) {
  const { stream, input } = event;
  const origin = sourceTime(input);
  return [
    eventTitle(event),
    `${route[input.route]} · ${streamName(stream.title)} · ${relativeTurn(event)}`,
    Number.isFinite(origin) &&
      'Source time   ' + time(origin) + (input.source ? ' · ' + input.source : ''),
    input.observed_at && 'Observed   ' + time(input.observed_at),
    'Admitted   ' + time(input.at) + '   ·   +' + elapsed(input.at - stream.start) + ' in stream',
  ]
    .filter(Boolean)
    .join('\n');
}

export type EventLinks = {
  active?: string;
  pinned?: string;
  hover: (id?: string) => void;
  select: (event: InputEvent) => void;
};

export function eventProps(event: InputEvent, links: EventLinks) {
  return {
    'data-route': event.input.route,
    'data-event': event.id,
    'data-tip': eventTip(event),
    'data-active': links.active === event.id,
    'aria-pressed': links.pinned === event.id,
    onPointerEnter: () => links.hover(event.id),
    onPointerLeave: () => links.hover(),
    onFocus: () => links.hover(event.id),
    onBlur: () => links.hover(),
    onClick: () => links.select(event),
  };
}

export function InputEvents({ events, links }: { events: InputEvent[]; links: EventLinks }) {
  if (!events.length) return null;
  return (
    <section className="profile-inputs" aria-label="Input events">
      <header>
        <h3>
          Events <small>{events.length}</small>
        </h3>
        <small>Ordered by task admission · local time</small>
      </header>
      <div className="input-scroll">
        <div className="input-row input-columns">
          <span>Event</span>
          <span>Route</span>
          <span>Turn offset</span>
          <span>Source time</span>
          <span>Observed</span>
          <span>Admitted</span>
        </div>
        {events.map((event) => {
          const { id, input } = event;
          const origin = sourceTime(input);
          return (
            <button key={id} className="input-row" {...eventProps(event, links)}>
              <span>
                <b className="event-id">{id}</b> {streamName(input.label)}
                {input.actor && <small> @{input.actor}</small>}
                {input.reviewer && <small> → @{input.reviewer}</small>}
              </span>
              <span>
                <b>{route[input.route]}</b>
              </span>
              <span>{relativeTurn(event)}</span>
              <span>{Number.isFinite(origin) ? time(origin) : '—'}</span>
              <span>{input.observed_at ? time(input.observed_at) : '—'}</span>
              <span>{time(input.at)}</span>
            </button>
          );
        })}
      </div>
    </section>
  );
}

export function Activity({
  stream,
  streams,
  start,
  onSelect,
}: {
  stream: ProfileStream;
  streams: ProfileStream[];
  start: number;
  onSelect: (id: string) => void;
}) {
  const items: {
    at: number;
    name: string;
    note?: string;
    phase?: TaskPhase;
    input?: ProfileInput;
    child?: ProfileStream;
  }[] = [];
  for (const p of stream.phases) {
    items.push({
      at: p.start,
      name: phaseLabels[p.state],
      phase: p,
      note: elapsed(p.end - p.start),
    });
  }
  for (const child of streams.filter((s) => s.parent_id === stream.task_id)) {
    items.push({
      at: child.start,
      name: 'Launch subtask',
      child,
      note: child.turns.length
        ? 'First turn +' + elapsed(child.turns[0] - child.start)
        : child.status,
    });
  }
  stream.turns.forEach((at, i) => {
    const usage = totalUsage(stream.calls.filter((c) => c.turn === i + 1));
    const previous = stream.turns[i - 1] ?? -Infinity;
    const resumed = stream.phases.some(
      (p) => p.state === 'waiting' && p.end > previous && p.end <= at,
    );
    items.push({
      at,
      name: `Turn ${i + 1} started` + (resumed ? ' · Resumed after wait' : ''),
      note: usage.calls ? tokens(usage.total) + ' tokens' : undefined,
    });
  });
  stream.inputs.forEach((input) =>
    items.push({ at: input.at, name: streamName(input.label), note: route[input.route], input }),
  );
  const finished = ['completed', 'failed', 'cancelled'].includes(stream.status);
  if (finished) items.push({ at: stream.end, name: stream.status });
  items.sort((a, b) => a.at - b.at);
  return (
    <div className="profile-activity">
      {items.map(({ at, name, phase, input, child, note }, i) => (
        <div key={i} className="profile-event" data-status={name} data-route={input?.route}>
          <code title={new Date(at * 1000).toLocaleString()}>{time(at)}</code>
          <code>+{elapsed(at - start)}</code>
          <span>
            {child ? (
              <span className="launch-key">↓ </span>
            ) : phase ? (
              <i data-phase={phase.state} />
            ) : input ? (
              <i className="input-mark" />
            ) : (
              <i className="event-point" />
            )}
            {name}
            {child && (
              <button className="launch-link" onClick={() => onSelect(child.task_id)}>
                {streamName(child.title)} ↗
              </button>
            )}
            {!!phase?.waiting_for.length && (
              <small>
                {' '}
                ({phase.wait_mode}) ·{' '}
                {phase.waiting_for
                  .map((id) => streamName(streams.find((x) => x.task_id === id)?.title ?? id))
                  .join(', ')}
              </small>
            )}
          </span>
          <code>{note}</code>
        </div>
      ))}
    </div>
  );
}

export function Failures({
  streams,
  onSelect,
}: {
  streams: ProfileStream[];
  onSelect: (id: string) => void;
}) {
  const failed = streams.filter((s) => s.status === 'failed');
  if (!failed.length) return null;
  return (
    <div className="profile-errors" aria-label="Failed streams">
      {failed.map((s) => (
        <button key={s.task_id} onClick={() => onSelect(s.task_id)}>
          <strong>× {streamName(s.title)} failed</strong>
          <span>{s.error ?? 'No error message recorded'}</span>
          <Time value={s.end} />
        </button>
      ))}
    </div>
  );
}
