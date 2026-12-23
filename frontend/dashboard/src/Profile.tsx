import { useRef, useState } from 'react';
import type { ProfileStream, SessionProfile, TaskPhase } from './api-types';
import { type Navigate, useResource } from './api';
import { Status } from './Entry';
import { openTask } from './SessionTasks';
import { Time } from './Time';
import { StreamChart, profileTooltip } from './ProfileChart';
import { TokenSummary } from './ProfileUsage';
import {
  Activity,
  Failures,
  InputEvents,
  phaseLabels as labels,
  type EventLinks,
} from './ProfileEvents';
import {
  coverage,
  elapsed,
  groupStreams,
  inputEvents,
  sessionLanes,
  streamColor,
  streamName,
  timeWindow,
  type TimeRange,
} from './profile-model';
import './profile.css';

export function Profile({
  session,
  live,
  refresh,
  navigate,
}: {
  session: string;
  live: boolean;
  refresh: number;
  navigate: Navigate;
}) {
  const { data, error } = useResource<SessionProfile>(
    `/api/sessions/${encodeURIComponent(session)}/profile`,
    live,
    refresh,
  );
  if (error) return <p className="notice error">{error}</p>;
  if (!data) return <p className="empty">Loading profile…</p>;
  return <Timeline streams={data.streams} navigate={navigate} />;
}

function Timeline({ streams, navigate }: { streams: ProfileStream[]; navigate: Navigate }) {
  const groups = groupStreams(streams);
  const [round, setRound] = useState<string | undefined>(groups.length > 1 ? 'all' : undefined);
  const [selection, setSelection] = useState<string>();
  const [pinned, setPinned] = useState<string>();
  const [hovered, setHovered] = useState<string>();
  const [zoom, setZoom] = useState<TimeRange>();
  const profile = useRef<HTMLElement>(null);
  const tooltip = useRef<HTMLDivElement>(null);
  const current = groups.find((g) => g.root.task_id === round) ?? groups.at(-1)!;
  const failed = streams.filter((s) => s.status === 'failed').sort((a, b) => b.end - a.end);
  const latestFailure = failed[0];
  const all = round === 'all';
  const rows = all ? groups.flatMap((g) => g.rows) : current.rows;
  const lanes = sessionLanes(rows);
  const visible = rows.map((r) => r.stream);
  const selected = visible.find((s) => s.task_id === selection) ?? current.root;
  const children = rows.filter((r) => r.depth).map((r) => r.stream);
  const start = Math.min(...visible.map((s) => s.start));
  const end = Math.max(...visible.map((s) => s.end));
  const span = end - start;

  const overlap = coverage(children);
  const running = visible.flatMap((s) => s.phases.filter((p) => p.state === 'running'));
  const phases = new Set(visible.flatMap((s) => s.phases.map((p) => p.state)));
  const events = inputEvents(streams).filter(({ stream }) => all || visible.includes(stream));
  const merged = events.filter(({ input }) => input.route !== 'trigger').length;
  const bounds = { start, end };
  const view = zoom ? timeWindow(bounds, zoom.start, zoom.end - zoom.start) : bounds;

  function selectStream(id?: string) {
    setSelection(id);
    setPinned(undefined);
    setHovered(undefined);
  }

  const links: EventLinks = {
    active: hovered ?? pinned,
    pinned,
    hover: setHovered,
    select: ({ stream, input, id }) => {
      setSelection(stream.task_id);
      setPinned(id);
      if (input.at < view.start || input.at > view.end) {
        const width = view.end - view.start;
        setZoom(timeWindow(bounds, input.at - width / 2, width));
      }
      requestAnimationFrame(() => {
        for (const el of profile.current?.querySelectorAll(
          `button.input-row[data-event="${id}"], button[data-events~="${id}"]`,
        ) ?? []) {
          el.scrollIntoView({ block: 'nearest', inline: 'nearest' });
        }
      });
    },
  };

  function hideTip() {
    if (tooltip.current) tooltip.current.hidden = true;
  }
  return (
    <section
      ref={profile}
      className="profile"
      aria-label="Session profile"
      onPointerMove={(e) => profileTooltip(e, tooltip.current!)}
      onPointerDownCapture={hideTip}
      onPointerLeave={hideTip}
      onScrollCapture={hideTip}
      onWheelCapture={hideTip}
      onKeyDown={hideTip}
    >
      <div ref={tooltip} className="profile-tip" role="tooltip" hidden />
      <header>
        <div>
          <h2>Session profile</h2>
          <Time value={start} /> · {lanes.length} {lanes.length === 1 ? 'stream' : 'streams'}
        </div>
        {latestFailure && (
          <button
            className="profile-failures"
            onClick={() => {
              const group = groups.find((g) => g.rows.some((row) => row.stream === latestFailure))!;
              setRound(group.root.task_id);
              selectStream(latestFailure.task_id);
              setZoom(undefined);
            }}
          >
            {failed.length} failed {failed.length === 1 ? 'task' : 'tasks'} · Inspect latest failure
          </button>
        )}
        <select
          aria-label="Profile range"
          value={all ? 'all' : current.root.task_id}
          onChange={(event) => {
            setRound(event.target.value);
            selectStream();
            setZoom(undefined);
          }}
        >
          <option value="all">All rounds ({groups.length})</option>
          {groups
            .map(({ root }, i) => (
              <option key={root.task_id} value={root.task_id}>
                {i + 1} · {root.status} · {streamName(root.title)}{' '}
                {root.revision && ' · ' + root.revision.slice(0, 8)} ·{' '}
                {elapsed(root.end - root.start)}
              </option>
            ))
            .reverse()}
        </select>
      </header>
      <div className="profile-box">
        <div className="profile-stats">
          <div>
            <small>Elapsed</small>
            <strong>{elapsed(span)}</strong>
          </div>
          {all ? (
            <div title="Union of task lifetimes, including queue and wait time">
              <small>Time in tasks</small>
              <strong>{elapsed(coverage(visible).covered)}</strong>
            </div>
          ) : (
            <div title="From admission to the first recorded turn of this round">
              <small>Time to first turn</small>
              <strong>
                {current.root.turns.length ? elapsed(current.root.turns[0] - start) : '—'}
              </strong>
            </div>
          )}
          <div title="Time with at least two unfinished subtasks, including queued and waiting ones">
            <small>Subtask overlap</small>
            <strong>{elapsed(overlap.parallel)}</strong>
          </div>
          <div data-tip="Time with at least two streams in the Running phase, including parent tasks. Excludes queues, setup and waits.">
            <small>Run overlap</small>
            <strong>{running.length ? elapsed(coverage(running).parallel) : '—'}</strong>
          </div>
          <div>
            <small>Peak open subtasks</small>
            <strong>{overlap.peak}</strong>
          </div>
          <div>
            <small>Turns / merged inputs</small>
            <strong>
              {visible.reduce((n, s) => n + s.turns.length, 0)} / {merged}
            </strong>
          </div>
        </div>
        <TokenSummary streams={visible} subtasks={children} />
        <Failures streams={visible} onSelect={selectStream} />
        <InputEvents events={events} links={links} />
        <div className="profile-legend">
          {children.length > 0 && <span className="launch-key">↓ Launch subtask</span>}
          {Object.entries(labels)
            .filter(([key]) => phases.has(key as TaskPhase['state']))
            .map(([key, label]) => (
              <span key={key}>
                <i data-phase={key} />
                {label}
              </span>
            ))}
          <span>
            <i className="turn-mark" />
            Turn start
          </span>
          {events.length > 0 && (
            <span>
              <i className="tick-key" />
              Event admitted
            </span>
          )}
        </div>
        <StreamChart
          lanes={lanes}
          bounds={bounds}
          view={view}
          onView={setZoom}
          events={events}
          links={links}
          selected={selected}
          onSelect={selectStream}
        />
        <div className="profile-note">
          {children.length > 0 &&
            'Hover a launch or wait to trace its children. Arrows point down at admission and back at completion during a wait. '}
          {lanes.some((lane) => lane.tasks.length > 1) &&
            'Each session shares one row. Click a segment for task details. '}
          Subtask overlap includes queues and waits. Run overlap counts simultaneous running time,
          including tools. Token bars use recorded call times. Costs are API estimates.
          {phases.has('untracked') &&
            ' Tinted bars show elapsed time without phase history. Dots precede the first recorded turn.'}
        </div>
      </div>
      <StreamDetails
        stream={selected}
        streams={visible}
        start={start}
        navigate={navigate}
        onSelect={selectStream}
      />
    </section>
  );
}

function StreamDetails({
  stream: s,
  streams,
  start,
  navigate,
  onSelect,
}: {
  stream: ProfileStream;
  streams: ProfileStream[];
  start: number;
  navigate: Navigate;
  onSelect: (id: string) => void;
}) {
  const waits = s.phases.filter((p) => p.state === 'waiting');
  return (
    <section
      className="profile-box stream-detail"
      data-stream={streamColor(s)}
      aria-label="Stream details"
    >
      <header>
        <div>
          <h2>
            <i className="stream-dot" />
            {streamName(s.title)} <Status state={s.status} />
          </h2>
          <span className="subtle">
            {s.backend} {s.model && ' · ' + s.model}{' '}
            {s.revision && <code>· {s.revision.slice(0, 8)}</code>}
          </span>
        </div>
        <div>
          {s.session_id && (
            <button className="quiet" onClick={() => openTask(s, navigate)}>
              Conversation ↗
            </button>
          )}
          <button onClick={() => navigate({ view: 'tasks', task: s.task_id })}>Task details</button>
        </div>
      </header>
      <div className="profile-facts">
        <span>
          Start <Time value={s.start} />
        </span>
        <span>
          Elapsed <b>{elapsed(s.end - s.start)}</b>
        </span>
        <span>
          First turn <b>{s.turns.length ? '+' + elapsed(s.turns[0] - s.start) : '—'}</b>
        </span>
        <span>
          Turns <b>{s.turns.length}</b>
        </span>
        {s.phases.some((p) => p.state === 'running') && (
          <span>
            Running{' '}
            <b>{elapsed(coverage(s.phases.filter((p) => p.state === 'running')).covered)}</b>
          </span>
        )}
        {waits.length > 0 && (
          <span>
            Waiting <b>{elapsed(coverage(waits).covered)}</b>
          </span>
        )}
      </div>
      {s.calls.length > 0 && <TokenSummary streams={[s]} subtasks={[]} />}
      {s.error && <p className="error-text">{s.error}</p>}
      <Activity stream={s} streams={streams} start={start} onSelect={onSelect} />
    </section>
  );
}
