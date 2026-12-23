import type { ProfileCall, ProfileStream } from './api-types';
import type { TimeRange } from './profile-model';

const compact = new Intl.NumberFormat('en-US', {
  notation: 'compact',
  maximumSignificantDigits: 3,
});
export function tokens(n: number) {
  return n < 1000 ? String(n) : compact.format(n);
}

export function totalUsage(calls: ProfileCall[]) {
  let input = 0,
    cached = 0,
    writes = 0,
    output = 0,
    cost = 0,
    priced = 0;
  for (const c of calls) {
    input += c.input_tokens;
    cached += c.cached_input_tokens;
    writes += c.cache_write_tokens;
    output += c.output_tokens;
    cost += c.cost_usd ?? 0;
    priced += c.priced_calls;
  }
  return {
    total: input + output,
    input,
    cached,
    writes,
    output,
    cost_usd: priced ? cost : null,
    priced_calls: priced,
    calls: calls.length,
  };
}
export type Usage = ReturnType<typeof totalUsage>;

export function streamUsage(streams: ProfileStream[]) {
  const calls = streams.flatMap((s) => s.calls);
  const turns = streams.reduce((n, s) => n + s.turns.length, 0);
  const recorded = streams.reduce((n, s) => n + new Set(s.calls.map((c) => c.turn)).size, 0);
  return { ...totalUsage(calls), turns, recorded };
}

export function usageBuckets(streams: ProfileStream[], view: TimeRange, count: number) {
  const step = (view.end - view.start) / count;
  const buckets = Array.from({ length: count }, (_, i) => ({
    start: view.start + i * step,
    end: view.start + (i + 1) * step,
    calls: [] as ProfileCall[],
    tasks: new Map<ProfileStream, number>(),
  }));
  for (const s of streams) {
    for (const c of s.calls) {
      if (c.at < view.start || c.at > view.end) continue;
      const b = buckets[step ? Math.min(count - 1, Math.floor((c.at - view.start) / step)) : 0];
      b.calls.push(c);
      b.tasks.set(s, (b.tasks.get(s) ?? 0) + c.input_tokens + c.output_tokens);
    }
  }
  return buckets.map(({ start, end, calls, tasks }) => ({
    start,
    end,
    usage: totalUsage(calls),
    tasks: [...tasks].sort((a, b) => b[1] - a[1]),
  }));
}
