import { useResource } from './api';
import type { AgyQuota } from './api-types';
import { Time } from './Time';

const percent = new Intl.NumberFormat('en-US', { style: 'percent', maximumFractionDigits: 2 });
const windows: Record<string, string> = { '5h': '5 hours', weekly: 'Weekly' };

export function AgyQuotaPanel({ live, refresh }: { live: boolean; refresh: number }) {
  const { data, error } = useResource<AgyQuota[]>('/api/agy-quota', live, refresh, 60000);
  if (data?.length === 0 && !error) return null;
  return (
    <section className="runtime-section runtime-usage" aria-labelledby="agy-quota-heading">
      <div className="runtime-usage-heading">
        <h2 id="agy-quota-heading">Antigravity quota</h2>
        <span className="subtle">Remaining across all account activity</span>
      </div>
      {error && <p className="notice error">Could not refresh account quota.</p>}
      {!data && !error && <p role="status">Checking account quota…</p>}
      {data?.map(({ backends, groups, checked_at }) => (
        <div key={JSON.stringify(backends)}>
          <div className="runtime-usage-toolbar">
            <span>{backends.join(' · ')}</span>
            <span>
              Checked <Time value={checked_at} />
            </span>
          </div>
          {groups === null && (
            <p className="notice">Quota unavailable. Check the CLI login and subscription.</p>
          )}
          {groups?.map(({ name, buckets }) => (
            <div key={name} className="quota-group">
              <h3>{name}</h3>
              {buckets.map(({ window, remaining_fraction, reset_time }) => (
                <div key={window}>
                  <div className="runtime-usage-heading">
                    <span>{windows[window] ?? window}</span>
                    <strong>{percent.format(remaining_fraction)}</strong>
                  </div>
                  <meter
                    aria-label={name + ' ' + window + ' remaining'}
                    value={remaining_fraction}
                  />
                  {reset_time ? (
                    <span>
                      Resets <Time value={reset_time} />
                    </span>
                  ) : (
                    <span>Reset time unavailable</span>
                  )}
                </div>
              ))}
            </div>
          ))}
        </div>
      ))}
    </section>
  );
}
