import { useEffect, useRef, useState, type ReactNode } from 'react';
import Markdown, { defaultUrlTransform } from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { ReviewerList } from './Reviewers';
import type { MemoryInjectionPage, MemoryPage, MemorySource, Knowledge } from './api-types';
import { backendLabel, query, useResource, type Navigate } from './api';
import { Time } from './Time';

type MemorySection = 'reviewers' | 'knowledge' | 'sources' | 'injections';
const PAGE_SIZE = 50;

export function MemoryView({
  taskId,
  reviewer,
  navigate,
  live,
  refresh,
}: {
  taskId: string | null;
  reviewer: string | null;
  navigate: Navigate;
  live: boolean;
  refresh: number;
}) {
  const [section, setSection] = useState<MemorySection>(
    taskId ? 'injections' : reviewer ? 'reviewers' : 'knowledge',
  );
  const initial = reviewer && reviewer !== 'all' ? reviewer : '';
  const [input, setInput] = useState(initial);
  const [search, setSearch] = useState(initial);
  const [role, setRole] = useState('');
  const [turnOffset, setTurnOffset] = useState(0);
  const [offset, setOffset] = useState(0);
  const [topic, setTopic] = useState('');
  const [domain, setDomain] = useState('');
  const [selected, setSelected] = useState<string | null>(null);
  const [selectedKnowledge, setSelectedKnowledge] = useState<string | null>(null);
  const [reveal, setReveal] = useState(false);
  const reader = useRef<HTMLDivElement>(null);
  const page = useResource<MemoryPage>(
    query('/api/memory', {
      task_id: taskId,
      domain,
      knowledge_q: section === 'knowledge' ? search : '',
      audience: section === 'knowledge' ? role : '',
      offset: section === 'sources' ? offset : 0,
      knowledge_offset: section === 'knowledge' ? offset : 0,
      limit: PAGE_SIZE,
      q: section === 'sources' ? search : '',
      topic: section === 'sources' ? topic : '',
    }),
    live,
    refresh,
  );
  const injections = useResource<MemoryInjectionPage>(
    taskId ? query('/api/memory/injections', { task_id: taskId, offset: turnOffset }) : null,
    live,
    refresh,
  );
  const source = useResource<MemorySource>(
    selected ? query('/api/memory/' + encodeURIComponent(selected), { task_id: taskId }) : null,
    live,
    refresh,
  );
  const entries = page.data?.knowledge ?? [];
  const current = entries.find((item) => item.id === selectedKnowledge) ?? entries[0];
  const sourceTitles = new Map(page.data?.items.map((item) => [item.id, item.title]));

  useEffect(() => {
    if (!reveal || !reader.current || !page.data) return;
    if (section === 'sources' && source.data?.id !== selected) return;
    const viewport = reader.current.closest<HTMLElement>('.memory-view');
    if (!viewport) return;
    viewport.scrollTo({
      top:
        reader.current.getBoundingClientRect().top -
        viewport.getBoundingClientRect().top +
        viewport.scrollTop -
        14,
      behavior: window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth',
    });
    setReveal(false);
  }, [reveal, section, selected, current?.id, source.data, page.data]);

  function changeSection(value: MemorySection) {
    setReveal(false);
    if (reviewer) navigate({ memory_reviewer: null }, true);
    setSection(value);
    setRole('');
    setOffset(0);
    setInput('');
    setSearch('');
    setTopic('');
  }
  function revealReader() {
    if (window.matchMedia('(max-width: 780px)').matches) setReveal(true);
  }
  function openSource(id: string) {
    changeSection('sources');
    setSelected(id);
    // A cited source may be outside the currently selected audience filter.
    setDomain('');
    revealReader();
  }

  return (
    <section className="full-view memory-view">
      <header className="memory-heading">
        <div>
          <h1>Memory</h1>
          <p className="subtle">
            Explore knowledge, source records and the evidence used in each turn.{' '}
            {page.data?.enabled && <> · {page.data.language}</>}
          </p>
        </div>
        <details className="memory-maintenance">
          <summary>Maintenance tasks</summary>
          <div>
            <button
              onClick={() =>
                navigate({ view: 'tasks', kind: 'memory_extraction', backend: null, task: null })
              }
            >
              Extraction tasks
            </button>
            <button
              onClick={() =>
                navigate({ view: 'tasks', kind: 'memory_consolidation', backend: null, task: null })
              }
            >
              Consolidation tasks
            </button>
            <button
              onClick={() =>
                navigate({ view: 'tasks', kind: 'memory_reviewer', backend: null, task: null })
              }
            >
              Reviewer memory tasks
            </button>
          </div>
        </details>
      </header>
      {taskId && (
        <div className="memory-context">
          <span>
            Task scope <code>{taskId}</code>
          </span>
          <button onClick={() => navigate({ view: 'tasks', task: taskId })}>Open task</button>
          <button onClick={() => navigate({ memory_task: null })}>All memory</button>
        </div>
      )}
      {page.error && (
        <p className="notice error" role="alert">
          {page.error}
        </p>
      )}
      {!page.data && page.loading && <p className="empty">Loading memory…</p>}
      {page.data?.enabled === false && <p className="empty">Memory is disabled.</p>}
      {page.data?.enabled && (
        <>
          <nav className="memory-tabs" aria-label="Memory sections">
            <button
              aria-pressed={section === 'knowledge'}
              onClick={() => changeSection('knowledge')}
            >
              Knowledge <span aria-hidden="true">{page.data.knowledge_count}</span>
            </button>
            <button aria-pressed={section === 'sources'} onClick={() => changeSection('sources')}>
              Sources <span aria-hidden="true">{page.data.count}</span>
            </button>
            {!taskId && (
              <button
                aria-pressed={section === 'reviewers'}
                onClick={() => {
                  changeSection('reviewers');
                  navigate({ memory_reviewer: 'all' });
                }}
              >
                Reviewers
              </button>
            )}
            {taskId && (
              <button
                aria-pressed={section === 'injections'}
                onClick={() => changeSection('injections')}
              >
                Injections{' '}
                <span aria-hidden="true">
                  {injections.data ? turnOffset + injections.data.items.length : '…'}
                  {injections.data?.has_more ? '+' : ''}
                </span>
              </button>
            )}
          </nav>
          {section !== 'injections' && (
            <form
              className="memory-search"
              onSubmit={(event) => {
                event.preventDefault();
                setOffset(0);
                setSelectedKnowledge(null);
                setSearch(input.trim());
                setSelected(null);
              }}
            >
              <label className="memory-query">
                <input
                  aria-label="Search memory"
                  placeholder={
                    section === 'knowledge'
                      ? 'Search knowledge, PRs, symbols or paths…'
                      : section === 'reviewers'
                        ? 'Search reviewers, checks, paths or PRs…'
                        : 'Search source summaries…'
                  }
                  maxLength={256}
                  value={input}
                  onChange={(event) => setInput(event.target.value)}
                />
              </label>
              <select
                aria-label="Memory audience"
                value={domain}
                onChange={(event) => {
                  setOffset(0);
                  setRole('');
                  setDomain(event.target.value);
                  setTopic('');
                  setSelected(null);
                  setSelectedKnowledge(null);
                }}
              >
                <option value="">All audiences</option>
                {page.data.domains.map((item) => (
                  <option key={item.id} value={item.id}>
                    {audienceLabel(item.id)} ({item.count})
                  </option>
                ))}
              </select>
              {section === 'knowledge' && (
                <select
                  aria-label="Knowledge role"
                  value={role}
                  onChange={(event) => {
                    setRole(event.target.value);
                    setSelectedKnowledge(null);
                    setOffset(0);
                  }}
                >
                  <option value="">All roles</option>
                  {page.data.audiences.map((value) => (
                    <option key={value} value={value}>
                      {roleLabel(value)}
                    </option>
                  ))}
                </select>
              )}
              {section === 'reviewers' && (
                <select
                  aria-label="Review evidence"
                  value={role}
                  onChange={(e) => setRole(e.target.value)}
                >
                  <option value="">All evidence</option>
                  <option value="repeated">Multiple PRs</option>
                  <option value="once">Single PR</option>
                </select>
              )}
              {section === 'sources' && (
                <select
                  aria-label="Memory topic"
                  value={topic}
                  onChange={(event) => {
                    setOffset(0);
                    setTopic(event.target.value);
                    setSelected(null);
                  }}
                >
                  <option value="">All topics</option>
                  {page.data.topics.map((item) => (
                    <option key={item.name} value={item.name}>
                      {item.name} ({item.count})
                    </option>
                  ))}
                </select>
              )}
              <button type="submit">Search</button>
              {(search || topic || domain || role) && (
                <button
                  type="button"
                  className="quiet"
                  onClick={() => {
                    setOffset(0);
                    setRole('');
                    setSelectedKnowledge(null);
                    setInput('');
                    setSearch('');
                    setTopic('');
                    setDomain('');
                    setSelected(null);
                  }}
                >
                  Clear filters
                </button>
              )}
            </form>
          )}
          {section === 'knowledge' && (
            <section aria-label="Knowledge entries">
              <p className="memory-section-hint">
                Project knowledge is shared within its audience. Role-specific entries are used only
                by that role.
              </p>
              <div className="memory-layout">
                <div key={offset} className="memory-list" aria-label="Knowledge results">
                  <Pages
                    offset={offset}
                    count={entries.length}
                    total={page.data.knowledge_matches}
                    more={offset + entries.length < page.data.knowledge_matches}
                    go={setOffset}
                  />
                  {!entries.length && <p className="empty">No matching knowledge.</p>}
                  {entries.map((item) => (
                    <button
                      key={item.id}
                      className={
                        'memory-knowledge-row' + (current?.id === item.id ? ' selected' : '')
                      }
                      aria-pressed={current?.id === item.id}
                      onClick={() => {
                        setSelectedKnowledge(item.id);
                        revealReader();
                      }}
                    >
                      <strong>{item.subject}</strong>
                      <span>{item.context_key.replace(/^github:/, '')}</span>
                      <small>
                        {roleLabel(item.audience)} · {audienceLabel(item.domain)}{' '}
                        {item.stale && <span className="memory-state stale"> · Needs refresh</span>}
                      </small>
                    </button>
                  ))}
                </div>
                <div ref={reader} className="memory-reader">
                  {current && (
                    <KnowledgeReader
                      key={current.id}
                      item={current}
                      sourceTitles={sourceTitles}
                      openSource={openSource}
                    />
                  )}
                </div>
              </div>
            </section>
          )}
          {section === 'sources' && (
            <section aria-label="Source summaries">
              <p className="memory-section-hint">
                One detailed account per session and audience, updated as tasks add evidence. Select
                a source to read the full account and its task references.
              </p>
              <div className="memory-layout">
                <div
                  key={offset}
                  className="memory-list"
                  aria-label="Memory results"
                  aria-busy={page.loading}
                >
                  <Pages
                    offset={offset}
                    count={page.data.items.length}
                    more={page.data.has_more}
                    go={(value) => {
                      setOffset(value);
                      setSelected(null);
                    }}
                  />
                  {page.data.items.map((item) => (
                    <button
                      key={item.id}
                      className={'memory-row' + (selected === item.id ? ' selected' : '')}
                      aria-pressed={selected === item.id}
                      onClick={() => {
                        setSelected(item.id);
                        revealReader();
                      }}
                    >
                      <strong>{item.title}</strong>
                      <span>{item.topics.join(' · ') || audienceLabel(item.domain)}</span>
                      <small>
                        <Time value={item.updated_at} label="Updated" />
                      </small>
                    </button>
                  ))}
                  {page.data.items.length === 0 && (
                    <p className="empty">No matching source summaries.</p>
                  )}
                </div>
                <div ref={reader} className="memory-reader">
                  <article className="memory-document" aria-label="Source summary details">
                    {!selected && (
                      <div className="memory-placeholder">
                        <h2>Follow the evidence</h2>
                        <p>
                          Select a source from the list, or open a reference from a knowledge entry.
                        </p>
                      </div>
                    )}
                    {selected && source.loading && !source.data && (
                      <p className="empty">Loading source…</p>
                    )}
                    {source.error && (
                      <p className="notice error" role="alert">
                        {source.error}
                      </p>
                    )}
                    {source.data && (
                      <SourceReader
                        key={source.data.id}
                        source={source.data}
                        navigate={navigate}
                        openSource={openSource}
                      />
                    )}
                  </article>
                </div>
              </div>
            </section>
          )}
          {section === 'reviewers' && !taskId && (
            <ReviewerList
              search={search}
              domain={domain}
              filter={role}
              navigate={navigate}
              live={live}
              refresh={refresh}
            />
          )}
          {section === 'injections' && taskId && (
            <section aria-label="Injected memory" className="memory-injections">
              <p className="memory-section-hint">
                What was supplied to each turn, across all authorized audiences. This does not prove
                the agent used or cited it.
              </p>
              {injections.error && (
                <p className="notice error" role="alert">
                  {injections.error}
                </p>
              )}
              {injections.loading && !injections.data && (
                <p className="empty">Loading injections…</p>
              )}
              {injections.data?.items.length === 0 && (
                <p className="empty">No recorded memory injections for this task.</p>
              )}
              {injections.data?.items.map((injection, index) => (
                <details
                  className="memory-injection-card"
                  key={injection.backend + ':' + injection.thread_id + ':' + injection.turn_id}
                  open={index === 0}
                >
                  <summary>
                    <span className="memory-turn-heading">
                      <strong>{backendLabel(injection.backend)}</strong>
                      <Time value={injection.started_at} />
                    </span>
                    <span className="memory-turn-count">
                      {injection.selected.length} selected · {injection.bytes.toLocaleString()}{' '}
                      bytes
                    </span>
                  </summary>
                  <div className="memory-injection-content">
                    <p className="subtle">
                      {injection.selected.length} selected · {injection.skipped.length} skipped
                    </p>
                    <details className="memory-disclosure">
                      <summary>Exact injected text</summary>
                      <pre className="memory-injection" tabIndex={0}>
                        {injection.prompt || 'No memory was injected.'}
                      </pre>
                    </details>
                    <details className="memory-disclosure">
                      <summary>Selection decisions</summary>
                      <ul className="memory-decisions">
                        {[
                          ...injection.selected.map((item) => ({ ...item, selected: true })),
                          ...injection.skipped.map((item) => ({ ...item, selected: false })),
                        ].map((item) => (
                          <li key={item.id}>
                            <div>
                              <span className={'memory-state ' + (item.selected ? 'ready' : '')}>
                                {item.selected ? 'Selected' : 'Skipped'}
                              </span>{' '}
                              {selectionReason(item.reason)}
                            </div>
                            <details>
                              <summary>
                                {entries.find(
                                  (entry) =>
                                    entry.id === item.id && entry.revision === item.revision,
                                )?.context_key ?? item.id.slice(0, 12)}
                              </summary>
                              <button
                                className="quiet"
                                onClick={() => {
                                  if (item.reason.includes('reviewer:')) {
                                    navigate({ memory_task: null, memory_reviewer: item.id });
                                    return;
                                  }
                                  changeSection('knowledge');
                                  setDomain('');
                                  setSearch(item.id);
                                  setInput(item.id);
                                }}
                              >
                                Find current record
                              </button>
                              <dl className="memory-record">
                                <div>
                                  <dt>Record ID</dt>
                                  <dd>
                                    <code>{item.id}</code>
                                  </dd>
                                </div>
                                <div>
                                  <dt>Revision</dt>
                                  <dd>
                                    <code>{item.revision}</code>
                                  </dd>
                                </div>
                                <div>
                                  <dt>Reason</dt>
                                  <dd>
                                    <code>{item.reason}</code>
                                  </dd>
                                </div>
                              </dl>
                            </details>
                          </li>
                        ))}
                      </ul>
                      {!injection.selected.length && !injection.skipped.length && (
                        <p className="subtle">No matching entries.</p>
                      )}
                    </details>
                    <RecordDetails>
                      <div>
                        <dt>Backend</dt>
                        <dd>{backendLabel(injection.backend)}</dd>
                      </div>
                      <div>
                        <dt>Session</dt>
                        <dd>
                          <code>{injection.thread_id}</code>
                        </dd>
                      </div>
                      <div>
                        <dt>Turn</dt>
                        <dd>
                          <code>{injection.turn_id}</code>
                        </dd>
                      </div>
                    </RecordDetails>
                  </div>
                </details>
              ))}
              {turnOffset > 0 && (
                <button onClick={() => setTurnOffset(turnOffset - 20)}>Newer turns</button>
              )}
              {injections.data?.has_more && (
                <button onClick={() => setTurnOffset(turnOffset + 20)}>Older turns</button>
              )}
            </section>
          )}
        </>
      )}
    </section>
  );
}

function audienceLabel(domain: string) {
  return domain === 'public' ? 'Public' : domain.replace(/^shared:github:/, '');
}

function roleLabel(role: string) {
  return (
    (
      {
        project: 'Project',
        'github_reviewer.codenip': 'Codenip router',
        'github_reviewer.review': 'Reviewer',
        'github_pr_maker.create': 'PR maker',
        'github_pr_maker.followup': 'PR follow-up',
      } as Record<string, string>
    )[role] ?? role
  );
}

function Pages({
  offset,
  count,
  total,
  more,
  go,
}: {
  offset: number;
  count: number;
  total?: number;
  more: boolean;
  go: (v: number) => void;
}) {
  return (
    <div className="memory-list-heading">
      <span>
        {count ? offset + 1 + '–' + (offset + count) : 0}
        {total !== undefined && ' of ' + total.toLocaleString()}
      </span>
      {offset > 0 && <button onClick={() => go(offset - PAGE_SIZE)}>Previous</button>}
      {more && <button onClick={() => go(offset + PAGE_SIZE)}>Next</button>}
    </div>
  );
}

function KnowledgeReader({
  item,
  sourceTitles,
  openSource,
}: {
  item: Knowledge;
  sourceTitles: Map<string, string>;
  openSource: (id: string) => void;
}) {
  return (
    <article className="memory-document" aria-label="Knowledge details">
      <div className="memory-document-heading">
        <h2>{item.subject}</h2>
        <span className="memory-state ready">{roleLabel(item.audience)}</span>
      </div>
      <p className="memory-byline">
        {item.context_key} · generation {item.context_generation} ·{' '}
        <Time value={item.updated_at} label="Updated" />
      </p>
      {item.stale && (
        <p className="notice">
          Source changed. This entry is excluded from recall until refreshed.
        </p>
      )}
      <p className="memory-conclusion">{item.body}</p>
      <dl className="memory-record">
        {(
          [
            ['Topics', item.topics],
            ['Symbols', item.symbols],
            ['Paths', item.paths],
          ] as const
        ).map(
          ([label, values]) =>
            values.length > 0 && (
              <div key={label}>
                <dt>{label}</dt>
                <dd className="memory-tags">
                  {values.map((value) => (
                    <code key={value}>{value}</code>
                  ))}
                </dd>
              </div>
            ),
        )}
      </dl>
      <h3>Supporting sources</h3>
      <ul className="memory-sources">
        {item.sources.map((id) => (
          <li key={id}>
            <button className="quiet" onClick={() => openSource(id)}>
              {sourceTitles.get(id) ?? item.context_key}
            </button>
          </li>
        ))}
      </ul>
      <RecordDetails>
        <div>
          <dt>Audience</dt>
          <dd>{item.domain}</dd>
        </div>
        <div>
          <dt>Role</dt>
          <dd>{item.audience}</dd>
        </div>
        <div>
          <dt>Knowledge ID</dt>
          <dd>
            <code>{item.id}</code>
          </dd>
        </div>
        <div>
          <dt>Revision</dt>
          <dd>
            <code>{item.revision}</code>
          </dd>
        </div>
      </RecordDetails>
    </article>
  );
}

function SourceReader({
  source,
  navigate,
  openSource,
}: {
  source: MemorySource;
  navigate: Navigate;
  openSource: (id: string) => void;
}) {
  return (
    <>
      <div className="memory-document-heading">
        <h2>{source.title}</h2>
        <span className="memory-state ready">{source.complete ? 'Published' : 'Extracting'}</span>
      </div>
      <p className="memory-byline">
        {audienceLabel(source.domain)} · Updated <Time value={source.updated_at} />
      </p>
      <p className="memory-byline">
        {source.context_key} · generation {source.context_generation}
      </p>
      <MemoryMarkdown onSelect={openSource}>{source.body}</MemoryMarkdown>
      <div className="memory-source-task">
        <span>Last updated by task</span>
        <button className="quiet" onClick={() => navigate({ view: 'tasks', task: source.task_id })}>
          task:{source.task_id}
        </button>
      </div>
      <details className="memory-disclosure">
        <summary>Evidence references ({source.sources.length})</summary>
        <ul className="memory-sources">
          {source.sources.map((reference) => (
            <li key={reference}>
              {reference.startsWith('task:') ? (
                <button
                  className="quiet"
                  onClick={() => navigate({ view: 'tasks', task: reference.slice(5) })}
                >
                  {reference}
                </button>
              ) : (
                reference
              )}
            </li>
          ))}
        </ul>
      </details>
      <RecordDetails>
        <div>
          <dt>Source ID</dt>
          <dd>
            <code>{source.id}</code>
          </dd>
        </div>
        <div>
          <dt>Context</dt>
          <dd>
            {source.context_key} · generation {source.context_generation}
          </dd>
        </div>
        <div>
          <dt>Audience</dt>
          <dd>{source.domain}</dd>
        </div>
        <div>
          <dt>Topics</dt>
          <dd>{source.topics.join(' · ') || 'None'}</dd>
        </div>
        <div>
          <dt>Revision</dt>
          <dd>
            <code>{source.revision}</code>
          </dd>
        </div>
      </RecordDetails>
    </>
  );
}

function RecordDetails({ children }: { children: ReactNode }) {
  return (
    <details className="memory-disclosure">
      <summary>Record details</summary>
      <dl className="memory-record">{children}</dl>
    </details>
  );
}

function selectionReason(reason: string): string {
  const [match, role] = reason.split(' · ');
  if (role)
    return (
      selectionReason(match) +
      ' · ' +
      (role.includes('reviewer:') ? selectionReason(role) : roleLabel(role))
    );
  if (reason.startsWith('requested_reviewer:'))
    return 'Requested reviewer @' + reason.split(':')[1];
  if (reason.startsWith('reviewer:')) return 'Repeated feedback from @' + reason.split(':')[1];
  if (reason.startsWith('topic:')) return 'Topic match: ' + reason.slice(6).split(',').join(', ');
  return (
    (
      {
        current_context: 'Current context',
        related_context: 'Related context',
        other_generation: 'Different context generation',
        unauthorized: 'Outside this task’s access',
        empty: 'Empty summary',
        stale: 'Awaiting refresh',
        irrelevant: 'No topic match',
        duplicate: 'Duplicate evidence',
        budget: 'Would exceed the turn budget',
      } as Record<string, string>
    )[reason] ?? reason
  );
}

function MemoryMarkdown({
  children,
  onSelect,
}: {
  children: string;
  onSelect: (id: string) => void;
}) {
  return (
    <div className="markdown">
      <Markdown
        remarkPlugins={[remarkGfm]}
        urlTransform={(url) => (/^memory:[a-f0-9]{32}$/.test(url) ? url : defaultUrlTransform(url))}
        components={{
          a: ({ href, children }) =>
            href?.startsWith('memory:') ? (
              <button className="quiet" onClick={() => onSelect(href.slice(7))}>
                {children}
              </button>
            ) : (
              <a href={href}>{children}</a>
            ),
        }}
      >
        {children}
      </Markdown>
    </div>
  );
}
