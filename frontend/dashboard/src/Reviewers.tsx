import { useRef, useState } from 'react';
import { useResource, type Navigate } from './api';
import type { ReviewerPage, ReviewerUses, ReviewPreference } from './api-types';
import { Time } from './Time';

export function ReviewerList({
  domain,
  search,
  filter,
  live,
  refresh,
  navigate,
}: {
  domain: string;
  search: string;
  filter: string;
  live: boolean;
  refresh: number;
  navigate: Navigate;
}) {
  const page = useResource<ReviewerPage>('/api/memory/reviewers', live, refresh, 30000);
  const [selected, setSelected] = useState('');
  const reader = useRef<HTMLDivElement>(null);
  const term = search.toLowerCase().replace(/^@/, '');
  const people = (page.data?.items ?? []).flatMap((person) => {
    if (domain && person.domain !== domain) return [];
    const matches = [person.actor, person.repository].some((value) =>
      value.toLowerCase().includes(term),
    );
    const checks = person.preferences.filter((p) => {
      if (filter && (filter === 'once') !== (p.pr_count === 1)) return false;
      return (
        matches ||
        [
          p.subject,
          p.applies_to,
          p.body,
          p.id,
          ...p.topics,
          ...p.sources.flatMap((s) => [s.path, s.context]),
        ]
          .join(' ')
          .toLowerCase()
          .includes(term)
      );
    });
    if (!checks.length && (filter || !matches || person.preferences.length)) return [];
    return [{ ...person, checks, key: [person.domain, person.repository, person.actor].join(':') }];
  });
  const current = people.find((p) => p.key === selected) ?? people[0];
  if (page.error)
    return (
      <p role="alert" className="notice error">
        {page.error}
      </p>
    );
  if (!page.data) return <p className="empty">Loading reviewers…</p>;
  return (
    <section aria-label="Reviewer memory">
      <p className="memory-section-hint">
        Requested reviewers can contribute relevant checks from a single PR. Other checks require
        feedback on multiple PRs. Each suggestion is verified against the current diff.
      </p>
      <div className="memory-layout">
        <div className="memory-list" aria-label="Reviewers">
          <div className="memory-list-heading">
            <span>{people.length} reviewers</span>
            <span>{people.reduce((sum, p) => sum + p.checks.length, 0)} checks</span>
          </div>
          {!people.length && <p className="empty">No matching reviewers.</p>}
          {people.map((person) => (
            <button
              key={person.key}
              aria-pressed={current?.key === person.key}
              className={'memory-row' + (current?.key === person.key ? ' selected' : '')}
              onClick={() => {
                setSelected(person.key);
                if (window.matchMedia('(max-width: 780px)').matches)
                  reader.current?.scrollIntoView({ block: 'start' });
              }}
            >
              <strong>@{person.actor}</strong>
              <span>{person.repository}</span>
              <small>
                {person.checks.length} checks · {person.reviewed_prs} PRs with feedback
              </small>
            </button>
          ))}
        </div>
        <div ref={reader} className="memory-reader" key={current?.key}>
          {current && (
            <article className="memory-document" aria-label="Reviewer details">
              <div className="memory-document-heading">
                <h2>@{current.actor}</h2>
                <span className="memory-state ready">{current.checks.length} checks</span>
              </div>
              <p className="memory-byline">
                {current.domain} · {current.reviewed_prs} PRs with feedback ·{' '}
                <Time value={current.updated_at} label="Updated" />
              </p>
              {!current.checks.length && (
                <p className="subtle">No concrete checks retained from this feedback.</p>
              )}
              {current.checks.map((check) => (
                <Check key={check.id} check={check} navigate={navigate} refresh={refresh} />
              ))}
            </article>
          )}
        </div>
      </div>
    </section>
  );
}

function Check({
  check,
  navigate,
  refresh,
}: {
  check: ReviewPreference;
  navigate: Navigate;
  refresh: number;
}) {
  const [open, setOpen] = useState(false);
  const uses = useResource<ReviewerUses>(
    open ? '/api/memory/reviewers/' + check.id + '/uses' : null,
    false,
    refresh,
  );
  return (
    <section className="reviewer-check">
      <div className="memory-document-heading">
        <h3>{check.subject}</h3>
        <span className={'memory-state ' + (check.pr_count > 1 ? 'ready' : '')}>
          {check.pr_count === 1 ? 'Single PR' : check.pr_count + ' PRs'}
        </span>
      </div>
      <p className="subtle">{check.applies_to}</p>
      <p className="memory-conclusion">{check.body}</p>
      <div className="memory-tags">
        {check.topics.map((topic) => (
          <code key={topic}>{topic}</code>
        ))}
      </div>
      <details className="memory-disclosure">
        <summary>Original feedback ({check.sources.length})</summary>
        <ul className="memory-sources">
          {check.sources.map((ref) => (
            <li key={ref.url}>
              <a
                href={ref.url.startsWith('https://') ? ref.url : undefined}
                target="_blank"
                rel="noreferrer"
              >
                {ref.context.replace(/^github:/, '')}
                {ref.path && ' · ' + ref.path}
              </a>{' '}
              <Time value={ref.observed_at} />
            </li>
          ))}
        </ul>
      </details>
      <details
        className="memory-disclosure"
        onToggle={(event) => setOpen(event.currentTarget.open)}
      >
        <summary>Recent injections</summary>
        {uses.error && <p role="alert">{uses.error}</p>}
        {uses.loading && !uses.data && <p>Loading…</p>}
        {uses.data?.items.length === 0 && <p className="subtle">No recorded injections.</p>}
        <ul className="memory-sources">
          {uses.data?.items.map((use) => (
            <li key={use.task_id + use.turn_id}>
              <button
                className="quiet"
                onClick={() =>
                  navigate({ view: 'memory', memory_task: use.task_id, memory_reviewer: null })
                }
              >
                {use.task_id} · {use.turn_id}
              </button>{' '}
              <Time value={use.started_at} />
              {use.revision !== check.revision && ' · Earlier revision'}
            </li>
          ))}
        </ul>
      </details>
    </section>
  );
}
