import type { ProfileStream } from './api-types';
import { elapsed, streamName, type TimeRange } from './profile-model';
import { time } from './ProfileEvents';
import { Cost, formatUsd } from './UsageCostChart';
import { tokens, streamUsage, usageBuckets, type Usage } from './profile-usage';

const number = (n: number) => n.toLocaleString('en-US');
export function usageTip(u: Usage) {
  if (!u.calls) return 'No token records for this interval';
  const cost =
    u.cost_usd === null
      ? 'No matching API rates'
      : `Estimated API cost   ${formatUsd(u.cost_usd)}   ·   ${u.priced_calls}/${u.calls} calls priced`;
  return [
    `${number(u.total)} tokens   ·   ${u.calls} model calls`,
    `Input   ${number(u.input)}   ·   ${number(u.input - u.cached)} uncached`,
    `Cache reads   ${number(u.cached)}   ·   Writes   ${number(u.writes)}`,
    `Output   ${number(u.output)}`,
    cost,
  ].join('\n');
}

export function TokenCount({ streams }: { streams: ProfileStream[] }) {
  const u = streamUsage(streams);
  return (
    <span
      className="token-count"
      data-tip={usageTip(u) + `\nUsage recorded for ${u.recorded}/${u.turns} turns`}
    >
      {u.calls ? tokens(u.total) : '—'}
      {u.calls > 0 && u.recorded < u.turns && <sup>*</sup>}
      {u.priced_calls > 0 && (
        <small>
          ≈ <Cost usage={u} />
        </small>
      )}
    </span>
  );
}

function Breakdown({ usage: u }: { usage: Usage }) {
  return (
    <>
      <span className="cache-read" style={{ flexGrow: u.cached }} />
      <span className="new-input" style={{ flexGrow: u.input - u.cached }} />
      <span className="generation" style={{ flexGrow: u.output }} />
    </>
  );
}

export function TokenSummary({
  streams,
  subtasks,
}: {
  streams: ProfileStream[];
  subtasks: ProfileStream[];
}) {
  const u = streamUsage(streams);
  const child = streamUsage(subtasks);
  if (!u.calls)
    return <div className="token-summary">No token usage recorded for these turns.</div>;
  const fraction = u.input ? Math.round((100 * u.cached) / u.input) : 0;
  return (
    <div className="token-summary" aria-label="Token usage" data-tip={usageTip(u)}>
      <strong>{number(u.total)} tokens</strong>
      <span className="token-stack">
        <Breakdown usage={u} />
      </span>
      <span>
        <i className="cache-read" />
        Cached {tokens(u.cached)} ({fraction}% of input)
      </span>
      <span>
        <i className="new-input" />
        Uncached {tokens(u.input - u.cached)}
      </span>
      <span>
        <i className="generation" />
        Output {tokens(u.output)}
      </span>
      {subtasks.length > 0 && (
        <span data-tip={usageTip(child)}>
          Subtasks <b>{child.calls ? tokens(child.total) : '—'}</b>
        </span>
      )}
      <span
        className="usage-price"
        data-tip="Estimated at listed API rates for priced calls. Subscription quota usage may differ."
      >
        Est. <Cost usage={u} />
      </span>
      {u.recorded < u.turns && (
        <span className="usage-partial">
          * Usage for {u.recorded}/{u.turns} turns
        </span>
      )}
    </div>
  );
}

export function TokenTrack({
  streams,
  width,
  view,
}: {
  streams: ProfileStream[];
  width: number;
  view: TimeRange;
}) {
  const buckets = usageBuckets(streams, view, Math.max(1, Math.floor(width / 6)));
  const peak = Math.max(1, ...buckets.map((b) => b.usage.total));
  const sum = buckets.reduce((n, b) => n + b.usage.total, 0);
  return (
    <div className="profile-grid token-track">
      <span>
        Tokens <small> / {elapsed(buckets[0].end - view.start)}</small>
      </span>
      <div className="token-plot">
        {buckets.map(({ start, end, usage, tasks }, i) => (
          <div
            key={i}
            data-tip={[
              `${time(start)} → ${time(end)}   ·   ${elapsed(end - start)}`,
              usageTip(usage),
              ...tasks.slice(0, 5).map(([task, n]) => streamName(task.title) + '    ' + number(n)),
              tasks.length > 5 && `+ ${tasks.length - 5} more streams`,
            ]
              .filter(Boolean)
              .join('\n')}
          >
            {usage.total > 0 && (
              <span style={{ height: Math.max(2, (usage.total / peak) * 100) + '%' }}>
                <Breakdown usage={usage} />
              </span>
            )}
          </div>
        ))}
      </div>
      <span>In view</span>
      <b data-tip={number(sum) + ' recorded tokens in the visible interval'}>
        {sum ? tokens(sum) : '—'}
      </b>
    </div>
  );
}
