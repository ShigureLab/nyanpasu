import type { ReactNode } from 'react';
import type { ModelUsageSnapshot, ModelUsageTotals, ModelUsageWindow } from './api-types';
import { query, useResource, type Navigate } from './api';
import { Time } from './Time';
import { Cost, UsageCostChart, coverage } from './UsageCostChart';

const count = new Intl.NumberFormat('en-US');
const compact = new Intl.NumberFormat('en-US', { notation: 'compact', maximumFractionDigits: 1 });
const percent = new Intl.NumberFormat('en-US', { style: 'percent', maximumFractionDigits: 1 });
const usagePath = '/api/model-usage';
const preview = {
  path: query(usagePath, { prefer_cached: true }),
  stale: (data: ModelUsageSnapshot) => data.stale,
};
const periods = [
  { key: 'last_24h', short: '24h', label: 'Last 24 hours' },
  { key: 'last_7d', short: '7d', label: 'Last 7 days' },
  { key: 'last_30d', short: '30d', label: 'Last 30 days' },
] as const;
const dimensions = [
  { key: 'by_agent', label: 'Agents', column: 'Agent' },
  { key: 'by_model', label: 'Models', column: 'Model' },
  { key: 'top_sessions', label: 'Sessions', column: 'Session' },
] as const;
type Dimension = (typeof dimensions)[number];
type UsageRow = { key: string; name: ReactNode; usage: ModelUsageTotals };

function rate(hits: number, total: number) {
  return total ? hits / total : null;
}

function rateLabel(value: number | null) {
  return value === null ? '—' : percent.format(value);
}

function Count({ value }: { value: number }) {
  return <span title={count.format(value)}>{compact.format(value)}</span>;
}

function dimensionRows(usage: ModelUsageWindow, dimension: Dimension): UsageRow[] {
  switch (dimension.key) {
    case 'by_agent':
      return usage.by_agent.map((item) => ({
        key: JSON.stringify(item.agent),
        name: item.agent ?? 'Unattributed',
        usage: item,
      }));
    case 'by_model':
      return usage.by_model.map((item) => ({
        key: JSON.stringify([item.backend, item.model]),
        name: (
          <>
            {item.model ?? 'Unknown model'} <small>{item.backend}</small>
          </>
        ),
        usage: item,
      }));
    case 'top_sessions':
      return usage.top_sessions.map((item) => ({
        key: JSON.stringify([item.backend, item.thread_id]),
        name: (
          <>
            {item.session_id ? (
              <a
                href={query('', { view: 'sessions', session: item.session_id })}
                title={item.thread_id}
              >
                {item.context_key}
              </a>
            ) : (
              <span title={item.thread_id}>{item.context_key}</span>
            )}
            <small>{item.backend}</small>
          </>
        ),
        usage: item,
      }));
  }
}

const usageColumns: [string, (usage: ModelUsageTotals) => ReactNode][] = [
  ['Est. USD', (usage) => <Cost usage={usage} />],
  ['Total tokens', (usage) => <Count value={usage.input_tokens + usage.output_tokens} />],
  ['Calls', (usage) => <Count value={usage.calls} />],
  ['Input', (usage) => <Count value={usage.input_tokens} />],
  ['Output', (usage) => <Count value={usage.output_tokens} />],
  ['Token cache hit', (usage) => rateLabel(rate(usage.cached_input_tokens, usage.input_tokens))],
];

function UsageTable({
  label,
  dimension,
  rows,
}: {
  label: string;
  dimension: string;
  rows: UsageRow[];
}) {
  return (
    <div className="runtime-usage-table">
      <table aria-label={label}>
        <thead>
          <tr>
            <th scope="col">{dimension}</th>
            {usageColumns.map(([name]) => (
              <th key={name} scope="col">
                {name}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map(({ key, name, usage }) => (
            <tr key={key}>
              <th scope="row">{name}</th>
              {usageColumns.map(([column, render]) => (
                <td key={column}>
                  <span className="usage-column-label" aria-hidden="true">
                    {column}
                  </span>
                  {render(usage)}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export function ModelUsage({
  selection,
  navigate,
  live,
  refresh,
}: {
  selection: URLSearchParams;
  navigate: Navigate;
  live: boolean;
  refresh: number;
}) {
  const { data, error, loading } = useResource(usagePath, live, refresh, 30000, preview);
  const period = periods.find((item) => item.short === selection.get('period')) ?? periods[0];
  const dimension = dimensions.find((item) => item.key === selection.get('group')) ?? dimensions[0];
  const current = data?.periods[period.key];
  const rows = current ? dimensionRows(current, dimension) : [];
  const tokenHit = current ? rate(current.cached_input_tokens, current.input_tokens) : null;
  const requestHit = current ? rate(current.cached_calls, current.calls) : null;
  const uncachedInput = current
    ? current.input_tokens - current.cached_input_tokens - current.cache_write_tokens
    : 0;
  return (
    <section className="runtime-section runtime-usage" aria-labelledby="runtime-usage-heading">
      <div className="runtime-usage-heading">
        <h2 id="runtime-usage-heading">Model usage</h2>
        <div className="runtime-usage-switch" role="group" aria-label="Usage time range">
          {periods.map((item) => (
            <button
              type="button"
              key={item.key}
              aria-pressed={period.key === item.key}
              title={item.label}
              onClick={() => navigate({ period: item.short }, true)}
            >
              {item.short}
            </button>
          ))}
        </div>
      </div>
      {error && (
        <p className="notice error">
          {data
            ? 'Could not refresh usage. Showing the last snapshot.'
            : 'Model usage is temporarily unavailable.'}
        </p>
      )}
      {data?.stale && (
        <p className="subtle" role="status">
          {loading && 'Refreshing usage… '}Showing data through{' '}
          <Time value={data.periods.last_24h.cost_buckets.at(-1)?.end_at} />
        </p>
      )}
      {!data && !error && (
        <p className="empty" role="status">
          Reading native session usage…
        </p>
      )}
      {data && current && (
        <>
          <dl className="runtime-usage-metrics">
            <div>
              <dt>Estimated cost</dt>
              <dd className="runtime-usage-value">
                <Cost usage={current} />
              </dd>
              <dd>
                {current.priced_calls > 0 && 'USD · '}
                {coverage(current)}
              </dd>
            </div>
            <div>
              <dt>Total tokens</dt>
              <dd className="runtime-usage-value">
                <Count value={current.input_tokens + current.output_tokens} />
              </dd>
              <dd>
                <Count value={current.input_tokens} /> in · <Count value={current.output_tokens} />{' '}
                out
              </dd>
            </div>
            <div>
              <dt>Model calls</dt>
              <dd className="runtime-usage-value">{count.format(current.calls)}</dd>
              <dd>{count.format(current.cached_calls)} reused cache</dd>
            </div>
            <div>
              <dt>Token cache hit</dt>
              <dd className="runtime-usage-value">{rateLabel(tokenHit)}</dd>
              <dd>
                <Count value={current.cached_input_tokens} /> cached ·{' '}
                <Count value={uncachedInput} /> uncached
              </dd>
              {tokenHit !== null && (
                <dd>
                  <meter aria-label="Token cache hit rate" value={tokenHit} />
                </dd>
              )}
            </div>
          </dl>
          <UsageCostChart
            key={period.key}
            buckets={current.cost_buckets}
            hourly={period.key === 'last_24h'}
          />
          <div className="runtime-usage-toolbar">
            <div className="runtime-usage-switch" role="group" aria-label="Group usage by">
              {dimensions.map((item) => (
                <button
                  type="button"
                  key={item.key}
                  aria-pressed={dimension.key === item.key}
                  onClick={() => navigate({ group: item.key }, true)}
                >
                  {item.label}
                </button>
              ))}
            </div>
            {rows.length > 0 && (
              <span>
                {dimension.key === 'top_sessions' ? 'Top ' : ''}
                {count.format(rows.length)}{' '}
                {rows.length === 1 ? dimension.column.toLowerCase() : dimension.label.toLowerCase()}
                {' · by total tokens'}
              </span>
            )}
          </div>
          {rows.length ? (
            <UsageTable
              label={`Usage by ${dimension.column.toLowerCase()}`}
              dimension={dimension.column}
              rows={rows}
            />
          ) : (
            <p className="empty">No recorded usage in this period.</p>
          )}
          <details className="runtime-notes runtime-usage-details">
            <summary>Token details</summary>
            <dl className="runtime-usage-tokens">
              <div>
                <dt>Uncached input</dt>
                <dd>
                  <Count value={uncachedInput} />
                </dd>
              </div>
              <div>
                <dt>Cache read</dt>
                <dd>
                  <Count value={current.cached_input_tokens} />
                </dd>
              </div>
              <div>
                <dt>Cache write</dt>
                <dd>
                  <Count value={current.cache_write_tokens} />
                </dd>
              </div>
              <div>
                <dt>Output</dt>
                <dd>
                  <Count value={current.output_tokens} />
                </dd>
              </div>
              <div>
                <dt>Request cache hit</dt>
                <dd>{rateLabel(requestHit)}</dd>
              </div>
            </dl>
            <h3>Usage by period</h3>
            <UsageTable
              label="Usage by period"
              dimension="Period"
              rows={[
                ...periods.map(({ key, label }) => ({
                  key,
                  name: label,
                  usage: data.periods[key],
                })),
                { key: 'all', name: 'All recorded time', usage: data.periods.all_time },
              ]}
            />
            <p>Agents are grouped by recorded task kind. Input includes cache reads and writes.</p>
            <p>
              USD estimates use OpenAI Standard, Gemini Standard and DeepSeek peak API token rates.
              They exclude subscription charges. * indicates partial coverage.
            </p>
          </details>
          <footer className="runtime-usage-footer">
            {current.calls > 0 && data.latest_at != null && (
              <span>
                Latest call <Time value={data.latest_at} />
              </span>
            )}
            {data.unavailable_sessions > 0 && (
              <span>
                Session logs unavailable for {count.format(data.unavailable_sessions)} sessions.
              </span>
            )}
          </footer>
        </>
      )}
    </section>
  );
}
