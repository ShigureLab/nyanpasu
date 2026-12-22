import type { PointerEvent } from 'react';
import type { ProfileStream } from './api-types';
import { Status } from './Entry';
import {
  eventProps,
  eventTitle,
  phaseLabels,
  sourceTime,
  time,
  type EventLinks,
} from './ProfileEvents';
import {
  coverage,
  elapsed,
  type SessionLane,
  eventClusters,
  idleGaps,
  streamColor,
  streamName,
  zoomAt,
  timeWindow,
  type InputEvent,
  type TimeRange,
} from './profile-model';
import { useProfileAxis, type AxisProps } from './useProfileAxis';

// One immediate tooltip for the table and plot. Keep pointer movement off the React render path.
export function profileTooltip(e: PointerEvent, tip: HTMLDivElement) {
  const content = (e.target as Element).closest<HTMLElement>('[data-tip]')?.dataset.tip;
  tip.hidden = !content || !!e.buttons;
  if (tip.hidden) return;
  if (tip.textContent !== content) tip.textContent = content!;
  const x = Math.min(e.clientX + 16, window.innerWidth - tip.offsetWidth - 8);
  const y =
    e.clientY + 16 + tip.offsetHeight < window.innerHeight
      ? e.clientY + 16
      : e.clientY - tip.offsetHeight - 16;
  tip.style.left = Math.max(8, x) + 'px';
  tip.style.top = Math.max(8, y) + 'px';
}

function interval(start: number, end: number) {
  return `${time(start)} → ${time(end)}   ·   ${elapsed(end - start)}`;
}

function gapTip({ start, end, next }: ReturnType<typeof idleGaps>[number]) {
  const notes = ['No open tasks in this session', interval(start, end)];
  const input = next.inputs.find((m) => m.route === 'trigger');
  let previous = start;
  if (input) {
    const origin = sourceTime(input);
    const observed = input.observed_at;
    if (origin > start && origin <= (observed ?? end) && origin <= end) {
      notes.push(`Until source time   ${elapsed(origin - start)}   ·   ${time(origin)}`);
      previous = origin;
    }
    if (observed && observed > previous && observed <= end) {
      notes.push(`Until observed   ${elapsed(observed - previous)}   ·   ${time(observed)}`);
      previous = observed;
    }
    if (previous > start)
      notes.push(`Until admission   ${elapsed(end - previous)}   ·   ${time(end)}`);
  }
  notes.push('Next stream   ·   ' + streamName(next.title));
  return notes.join('\n');
}

function turnTip(stream: ProfileStream, index: number, events: InputEvent[]) {
  const at = stream.turns[index];
  const previous = stream.turns[index - 1] ?? -Infinity;
  const arrived = events.filter(({ input }) => previous < input.at && input.at <= at);
  return [
    `${streamName(stream.title)} · Turn ${index + 1} started`,
    `${time(at)}   ·   +${elapsed(at - stream.start)} in stream`,
    arrived.length
      ? 'Inputs before this turn   ' + arrived.map((e) => e.id).join(', ')
      : 'No new inputs before this turn',
  ].join('\n');
}

function scale(view: TimeRange) {
  const duration = view.end - view.start || 1;
  const x = (at: number) => (at - view.start) / duration;
  const visible = (at: number) => at >= view.start && at <= view.end;
  const intersects = (p: TimeRange) => p.end > view.start && p.start < view.end;
  const left = (at: number) => x(at) * 100 + '%';
  const rect = (p: TimeRange) => {
    const start = Math.max(p.start, view.start);
    return {
      left: left(start),
      width: ((Math.min(p.end, view.end) - start) / duration) * 100 + '%',
    };
  };
  return { duration, left, rect, visible, intersects };
}

type ChartProps = AxisProps & {
  lanes: SessionLane[];
  selected: ProfileStream;
  onSelect: (id: string) => void;
  events: InputEvent[];
  links: EventLinks;
};

export function StreamChart(props: ChartProps) {
  const { bounds, view, onView, lanes, events, links, selected, onSelect } = props;
  const { width, ruler, cursor, gestures } = useProfileAxis(props);
  const axis = scale(view);
  const { left, rect, visible, intersects } = axis;
  const streams = lanes.flatMap((lane) => lane.tasks);
  const gaps = idleGaps(streams);
  const names = new Map(streams.map((s) => [s.task_id, streamName(s.title)]));
  const active = events.find((e) => e.id === links.active && visible(e.input.at));
  const span = view.end - view.start;
  const total = bounds.end - bounds.start;
  const full = scale(bounds);

  const zoom = (factor: number) =>
    onView(factor * span >= total ? undefined : zoomAt(bounds, view, 0.5, factor));
  return (
    <div className="profile-chart" {...gestures}>
      <div className="chart-header">
        <div className="profile-grid chart-tools">
          <div className="zoom-controls">
            <button aria-label="Zoom out" disabled={span >= total} onClick={() => zoom(2)}>
              −
            </button>
            <button aria-label="Zoom in" disabled={span <= 0.1} onClick={() => zoom(0.5)}>
              +
            </button>
            <button aria-label="Reset zoom" onClick={() => onView(undefined)}>
              Fit
            </button>
            <span>{elapsed(span)}</span>
          </div>
          <div
            className="profile-overview"
            data-tip={
              'Full range · ' +
              interval(bounds.start, bounds.end) +
              '\nDrag the window to pan or click to recenter.'
            }
          >
            {gaps.map((gap) => (
              <span key={gap.start} style={full.rect(gap)} />
            ))}
            <b className="view-window" style={full.rect(view)} />
          </div>
          <small data-tip="Scroll vertically to browse streams. Pinch, Ctrl+scroll or drag a range to zoom.">
            ↔ Pan　Pinch / Ctrl + ↕ Zoom
          </small>
        </div>
        <div className="profile-row profile-ruler">
          <span>Stream</span>
          <div ref={ruler}>
            {[0, 0.25, 0.5, 0.75, 1].map((tick) => {
              const offset = view.start - bounds.start + span * tick;
              return (
                <span key={tick}>
                  {span < 10
                    ? offset.toFixed(3) + 's'
                    : span < 3600 && total >= 3600
                      ? time(bounds.start + offset)
                      : offset
                        ? elapsed(offset)
                        : '0s'}
                </span>
              );
            })}
            {active && (
              <span
                className="event-time"
                data-route={active.input.route}
                style={{ left: left(active.input.at) }}
              >
                {active.id} · {time(active.input.at)}
              </span>
            )}
            <span className="profile-cursor" ref={cursor} aria-hidden="true" />
          </div>
          <span>Status</span>
          <span>Elapsed</span>
        </div>
      </div>
      <div className="profile-plot">
        {lanes.map((lane) => (
          <StreamLane
            key={lane.tasks[0].task_id}
            lane={lane}
            axis={axis}
            names={names}
            inputs={events.filter((e) => lane.tasks.includes(e.stream))}
            links={links}
            selected={selected}
            onSelect={onSelect}
            width={width}
            onZoom={(at, duration) => onView(timeWindow(bounds, at - duration / 2, duration))}
          />
        ))}
        <div className="profile-grid profile-overlay">
          <div className="plot-guides">
            {gaps.filter(intersects).map((gap) => (
              <div key={gap.start} className="profile-gap" style={rect(gap)} data-tip={gapTip(gap)}>
                <span>Idle · {elapsed(gap.end - gap.start)}</span>
              </div>
            ))}
            {active && (
              <div
                className="event-guide"
                data-route={active.input.route}
                style={{ left: left(active.input.at) }}
              />
            )}
          </div>
        </div>
      </div>
    </div>
  );
}

type LaneProps = Pick<ChartProps, 'selected' | 'onSelect' | 'links'> & {
  lane: SessionLane;
  axis: ReturnType<typeof scale>;
  names: Map<string, string>;
  inputs: InputEvent[];
  width: number;
  onZoom: (at: number, duration: number) => void;
};

function StreamLane({
  lane,
  axis,
  names,
  inputs,
  links,
  selected,
  onSelect,
  width,
  onZoom,
}: LaneProps) {
  const { depth, tasks, levels } = lane;
  const markers = inputs.filter(({ input }) => axis.visible(input.at));
  const clusters = eventClusters(markers, axis.duration / width);
  const extra = inputs.length ? 15 : 0;
  const failed = tasks.filter((s) => s.status === 'failed');
  const current =
    failed.at(-1) ??
    tasks.find((s) => s.status !== 'completed' && s.status !== 'cancelled') ??
    tasks.at(-1)!;
  const name =
    tasks.length === 1
      ? streamName(current.title)
      : depth
        ? streamName(tasks[0].title) + ' × ' + tasks.length
        : `Session · ${tasks.length} rounds`;
  const duration = coverage(tasks).covered;
  const active = tasks.includes(selected);

  return (
    <div className="profile-stream">
      <button
        className="profile-row"
        data-stream={streamColor(tasks[0])}
        data-status={current.status}
        aria-pressed={active}
        style={{ height: 36 + extra + Math.max(...levels) * 22 }}
        onClick={(e) =>
          onSelect(
            (e.target as Element).closest<HTMLElement>('[data-task]')?.dataset.task ??
              current.task_id,
          )
        }
      >
        <span
          className="stream-label"
          style={{ paddingLeft: depth * 14 }}
          data-tip={
            tasks.length === 1
              ? name + ' · ' + current.status + '\n' + interval(current.start, current.end)
              : name +
                '\nTime in tasks   ' +
                elapsed(duration) +
                '\nClick a segment for task details.'
          }
        >
          {depth > 0 && <span className="stream-branch">↳ </span>}
          <i className="stream-dot" />
          {name}
        </span>
        <span className="profile-track">
          {tasks.map((s, i) => (
            <TaskSegment
              key={s.task_id}
              stream={s}
              top={extra + levels[i] * 22}
              names={names}
              axis={axis}
              inputs={inputs.filter((event) => event.stream === s)}
              highlight={
                tasks.length > 1 &&
                (links.active
                  ? inputs.some((e) => e.stream === s && e.id === links.active)
                  : s === selected)
              }
            />
          ))}
        </span>
        <span>
          {tasks.length > 1 && failed.length > 0 ? (
            <span className="status failed">× {failed.length} failed</span>
          ) : (
            <Status state={current.status} />
          )}
        </span>
        <span>{elapsed(duration)}</span>
      </button>
      {markers.length > 0 && width > 0 && (
        <div className="profile-grid profile-overlay">
          <div className="profile-flags">
            {clusters.map((group) => {
              const first = group[0];
              const start = first.input.at;
              const delta = group.at(-1)!.input.at - start;
              const active = group.find((e) => e.id === links.active);
              const event = active ?? first;
              const attrs = eventProps(event, links);
              const zoom = delta > 0 && axis.duration > 0.101;
              const tip =
                group.length === 1
                  ? attrs['data-tip']
                  : [
                      group.length + ' events · ' + (zoom ? 'Click to zoom in' : 'Click to cycle'),
                      ...group.slice(0, 8).map((e) => time(e.input.at) + '   ' + eventTitle(e)),
                      group.length > 8 && '… ' + (group.length - 8) + ' more in Events',
                    ]
                      .filter(Boolean)
                      .join('\n');
              return (
                <button
                  key={first.id}
                  className="event-tick"
                  {...attrs}
                  aria-label={tip}
                  data-tip={tip}
                  data-events={group.map((e) => e.id).join(' ')}
                  style={{ left: axis.left(start), width: group.length > 1 ? 22 : 14 }}
                  onClick={() => {
                    if (zoom) {
                      links.hover();
                      onZoom(start + delta / 2, delta * 1.6);
                    } else {
                      const next =
                        (group.findIndex((e) => e.id === links.pinned) + 1) % group.length;
                      links.hover();
                      links.select(group[next]);
                    }
                  }}
                >
                  {group.length > 1 && <b>{group.length}</b>}
                </button>
              );
            })}
          </div>
        </div>
      )}
    </div>
  );
}

function TaskSegment({
  stream: s,
  top,
  names,
  axis,
  inputs,
  highlight,
}: Pick<LaneProps, 'names' | 'axis' | 'inputs'> & {
  stream: ProfileStream;
  top: number;
  highlight: boolean;
}) {
  const { intersects, visible, left, rect } = axis;
  if (!intersects(s) && !visible(s.end) && !visible(s.start)) return null;
  const first = { start: s.start, end: s.turns[0] };
  const name = streamName(s.title);
  return (
    <span className="profile-segment" data-task={s.task_id} data-status={s.status} style={{ top }}>
      {highlight && <i className="segment-highlight" style={rect(s)} />}
      {s.phases.filter(intersects).map((p, i) => (
        <i
          key={i}
          data-phase={p.state}
          style={rect(p)}
          data-tip={[
            `${name} · ${phaseLabels[p.state]}`,
            interval(p.start, p.end),
            p.state === 'untracked' && 'No phase history recorded for this interval.',
            p.waiting_for.length &&
              'Waiting for ' + p.waiting_for.map((id) => names.get(id) ?? id).join(', '),
          ]
            .filter(Boolean)
            .join('\n')}
        />
      ))}
      {s.phases[0]?.state === 'untracked' && first.end < s.phases[0].end && intersects(first) && (
        <i
          className="profile-lead"
          style={rect(first)}
          data-tip={name + ' · Before first turn\n' + interval(first.start, first.end)}
        />
      )}
      {s.turns.map(
        (t, i) =>
          visible(t) && (
            <i
              key={i}
              className="turn-mark"
              style={{ left: left(t) }}
              data-tip={turnTip(s, i, inputs)}
            />
          ),
      )}
      {s.status === 'failed' && visible(s.end) && (
        <b
          className="failure-mark"
          style={{ left: left(s.end) }}
          data-tip={
            name + ' · Failed at ' + time(s.end) + '\n' + (s.error ?? 'No error message recorded')
          }
        >
          ×
        </b>
      )}
    </span>
  );
}
