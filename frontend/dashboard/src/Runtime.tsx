import { useLayoutEffect, useRef, useState } from 'react';
import type { ExecutionTarget } from './api-types';
import { backendLabel, useResource, type Diagnostic, type Navigate } from './api';
import { Copy, Status } from './Entry';
import { ExecutionDetails } from './Execution';
import { ModelUsage } from './ModelUsage';
import { Time } from './Time';

interface Runtime {
  default_execution: ExecutionTarget;
  task_kinds: Record<string, ExecutionTarget>;
  concurrency: number;
  turn_concurrency: number;
  leases: Array<{ context_key: string; task_id: string; expires_at: number }>;
  backends: Record<
    string,
    {
      driver: string;
      connection: string;
      command: string[];
      diagnostics: Diagnostic[];
      resources?: {
        cpu_percent: number | null;
        rss_bytes: number | null;
        process_count: number;
        instances: Array<{
          pid: number;
          cpu_percent: number | null;
          rss_bytes: number | null;
          process_count: number;
        }>;
      };
    }
  >;
}

const sections = ['usage', 'backends', 'policies', 'diagnostics'] as const;

export function RuntimeView({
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
  const section = sections.find((item) => item === selection.get('runtime')) ?? 'usage';
  const { data, error } = useResource<Runtime>(
    section === 'usage' ? null : '/api/runtime',
    live,
    refresh,
  );
  const view = useRef<HTMLElement>(null);
  useLayoutEffect(() => {
    if (view.current) view.current.scrollTop = 0;
  }, [section]);
  return (
    <section ref={view} className="full-view runtime-view">
      <header className="runtime-heading">
        <h1>Runtime</h1>
        <nav aria-label="Runtime sections">
          {sections.map((item) => (
            <button
              key={item}
              aria-current={section === item ? 'page' : undefined}
              onClick={() => navigate({ runtime: item === 'usage' ? null : item })}
            >
              {item[0]!.toUpperCase() + item.slice(1)}
            </button>
          ))}
        </nav>
      </header>
      {section === 'usage' && (
        <ModelUsage selection={selection} navigate={navigate} live={live} refresh={refresh} />
      )}
      {error && <p className="notice error">{error}</p>}
      {section !== 'usage' && !data && !error && (
        <p className="empty" role="status">
          Loading runtime…
        </p>
      )}
      {section === 'backends' && data && <Backends data={data} />}
      {section === 'policies' && data && <Policies data={data} />}
      {section === 'diagnostics' && data && <Diagnostics data={data} />}
    </section>
  );
}

function Backends({ data }: { data: Runtime }) {
  return (
    <section className="runtime-section" aria-labelledby="runtime-backends-heading">
      <h2 id="runtime-backends-heading">Backends</h2>
      <dl className="runtime-overview">
        <div>
          <dt>Configured backends</dt>
          <dd>{Object.keys(data.backends).length}</dd>
        </div>
        <div>
          <dt>Root task concurrency</dt>
          <dd>{data.concurrency}</dd>
        </div>
        <div>
          <dt>Global turn limit</dt>
          <dd>{data.turn_concurrency}</dd>
        </div>
        <div>
          <dt>Context leases</dt>
          <dd>{data.leases.length}</dd>
        </div>
      </dl>
      <div className="runtime-backend-list">
        <div className="runtime-backend-columns" aria-hidden="true">
          <span>Backend</span>
          <span>Connection</span>
          <div>
            <span>CPU</span>
            <span>RAM (RSS)</span>
            <span>Processes</span>
          </div>
          <span />
        </div>
        {Object.entries(data.backends).map(([name, backend]) => (
          <RuntimeBackend key={name} name={name} backend={backend} />
        ))}
      </div>
      <details className="runtime-notes">
        <summary>How usage is measured</summary>
        <p>
          Usage includes each backend’s child processes. CPU is measured between refreshes, with
          100% representing one core. RAM is summed RSS and may count shared memory more than once.
        </p>
      </details>
    </section>
  );
}

function ramLabel(bytes: number | null) {
  if (bytes === null) return 'Unavailable';
  return bytes >= 1024 ** 3
    ? `${(bytes / 1024 ** 3).toFixed(2)} GiB`
    : `${(bytes / 1024 ** 2).toFixed(1)} MiB`;
}

function cpuLabel(cpu: number | null, rss: number | null) {
  return cpu === null ? (rss === null ? 'Unavailable' : 'Sampling…') : `${cpu.toFixed(1)}%`;
}

function RuntimeBackend({ name, backend }: { name: string; backend: Runtime['backends'][string] }) {
  const resources = backend.resources;
  return (
    <article aria-label={`Backend ${name}`}>
      <details className="runtime-backend">
        <summary>
          <span className="runtime-backend-name">
            <strong>{name}</strong>
            <small>{backendLabel(backend.driver)}</small>
          </span>
          <Status state={backend.connection} />
          <dl className="runtime-resources">
            <div>
              <dt>CPU</dt>
              <dd>
                {resources ? cpuLabel(resources.cpu_percent, resources.rss_bytes) : 'Unavailable'}
              </dd>
            </div>
            <div>
              <dt>RAM (RSS)</dt>
              <dd>{resources ? ramLabel(resources.rss_bytes) : 'Unavailable'}</dd>
            </div>
            <div>
              <dt>Processes</dt>
              <dd>{resources?.process_count ?? 'Unavailable'}</dd>
            </div>
          </dl>
          <span className="runtime-expand" aria-hidden="true">
            Details <span className="runtime-chevron">⌄</span>
          </span>
        </summary>
        <div className="runtime-backend-detail">
          <div className="runtime-command-heading">
            <h3>Launch command</h3>
            <Copy text={backend.command.join(' ')} label="Copy command" />
          </div>
          <pre className="runtime-command">
            <code>{backend.command.join(' ')}</code>
          </pre>
          {resources && resources.instances.length > 0 && (
            <div className="runtime-processes">
              <h3>Backend processes ({resources.instances.length})</h3>
              <div className="runtime-process-table">
                <table aria-label={`${name} process resources`}>
                  <thead>
                    <tr>
                      <th>PID</th>
                      <th>CPU</th>
                      <th>RAM (RSS)</th>
                      <th>Processes</th>
                    </tr>
                  </thead>
                  <tbody>
                    {resources.instances.map((instance) => (
                      <tr key={instance.pid}>
                        <td>{instance.pid}</td>
                        <td>{cpuLabel(instance.cpu_percent, instance.rss_bytes)}</td>
                        <td>{ramLabel(instance.rss_bytes)}</td>
                        <td>{instance.process_count}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}
        </div>
      </details>
    </article>
  );
}

function Policies({ data }: { data: Runtime }) {
  return (
    <section className="runtime-section" aria-labelledby="runtime-policies-heading">
      <h2 id="runtime-policies-heading">Execution policies</h2>
      <p className="subtle">
        These defaults apply to new tasks. Existing tasks keep their assigned settings.
      </p>
      <div className="execution-policies">
        <div className="policy-columns" aria-hidden="true">
          <span>Task kind</span>
          <span>Backend</span>
          <span>Model</span>
          <span>Reasoning</span>
        </div>
        {Object.entries({ default: data.default_execution, ...data.task_kinds }).map(
          ([kind, target]) => (
            <details key={kind}>
              <summary>
                <strong>{kind}</strong>
                <span>{target.backend}</span>
                <span>{target.model ?? 'Backend default'}</span>
                <span>{target.reasoning ?? 'Default'}</span>
                <span className="runtime-chevron" aria-hidden="true">
                  ⌄
                </span>
              </summary>
              <ExecutionDetails kind={kind} execution={target} />
            </details>
          ),
        )}
      </div>
    </section>
  );
}

function Diagnostics({ data }: { data: Runtime }) {
  const [level, setLevel] = useState('');
  const [backend, setBackend] = useState(data.default_execution.backend);
  const diagnostics = (data.backends[backend]?.diagnostics ?? []).filter(
    (item) => !level || item.level === level,
  );
  return (
    <section className="runtime-section" aria-labelledby="runtime-diagnostics-heading">
      <div className="diagnostics-heading">
        <h2 id="runtime-diagnostics-heading">Backend diagnostics</h2>
        <div className="runtime-diagnostic-filters">
          <select
            aria-label="Diagnostic backend"
            value={backend}
            onChange={(event) => setBackend(event.target.value)}
          >
            {Object.keys(data.backends).map((name) => (
              <option key={name} value={name}>
                {name}
              </option>
            ))}
          </select>
          <select
            aria-label="Diagnostic level"
            value={level}
            onChange={(event) => setLevel(event.target.value)}
          >
            <option value="">All levels</option>
            {['error', 'warn', 'info', 'debug', 'trace', 'stderr'].map((value) => (
              <option key={value}>{value}</option>
            ))}
          </select>
        </div>
      </div>
      <p className="subtle">Recent backend log messages. Times use your local timezone.</p>
      <div className="diagnostic-list">
        {diagnostics.length === 0 && (
          <p className="empty">{level ? 'No matching diagnostics.' : 'No backend diagnostics.'}</p>
        )}
        {diagnostics.map((item, index) => (
          <article className="diagnostic" key={`${item.timestamp}:${index}`}>
            <header>
              <Time value={item.timestamp} />
              <span className={`diagnostic-level ${item.level}`}>{item.level}</span>
              {item.target && <code>{item.target}</code>}
            </header>
            <div className="diagnostic-message">{item.message}</div>
          </article>
        ))}
      </div>
    </section>
  );
}
