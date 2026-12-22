import { expect, test } from 'vitest';
import {
  coverage,
  groupStreams,
  sessionLanes,
  idleGaps,
  zoomAt,
  timeWindow,
} from './profile-model';
import type { ProfileStream } from './api-types';

test('elapsed task coverage excludes gaps and never double-counts nested work', () => {
  const intervals = [
    { start: 20, end: 30 },
    { start: 0, end: 12 },
    { start: 1, end: 3 },
    { start: 3, end: 8 },
    { start: 5, end: 7 },
    { start: 5, end: 5 },
  ];
  expect(coverage(intervals)).toEqual({ covered: 22, parallel: 7, peak: 3 });
  expect(coverage([])).toEqual({ covered: 0, parallel: 0, peak: 0 });
});

test('sessions can start at a child and repeat in later rounds', () => {
  const stream = (task_id: string, parent_id: string) => ({ task_id, parent_id }) as ProfileStream;
  const groups = groupStreams([
    stream('one', 'outside'),
    stream('a', 'one'),
    stream('b', 'one'),
    stream('two', 'outside'),
    stream('leaf', 'a'),
  ]);
  expect(groups.map((g) => g.rows.map(({ stream, depth }) => [stream.task_id, depth]))).toEqual([
    [
      ['one', 0],
      ['a', 1],
      ['leaf', 2],
      ['b', 1],
    ],
    [['two', 0]],
  ]);
});

test('reused sessions share a lane even when admission overlaps, and unbound tasks stay distinct', () => {
  function row(task_id: string, session_id: string | null, start: number, end: number, depth = 0) {
    return { stream: { task_id, session_id, start, end } as ProfileStream, depth };
  }
  const rows = [
    row('later', 'thread', 12, 18),
    row('child', 'child-thread', 6, 8, 1),
    row('first', 'thread', 0, 5),
    row('second', 'thread', 3, 7),
    row('again', 'child-thread', 9, 11, 1),
    row('x', null, 1, 2),
    row('y', null, 2, 3),
  ];
  const lanes = sessionLanes(rows);
  expect(lanes.map((l) => l.tasks.map((s) => s.task_id))).toEqual([
    ['first', 'second', 'later'],
    ['child', 'again'],
    ['x'],
    ['y'],
  ]);
  expect(lanes[0].levels).toEqual([0, 1, 0]);
  expect(idleGaps(rows.map((r) => r.stream)).map((g) => [g.start, g.end])).toEqual([
    [8, 9],
    [11, 12],
  ]);
});

test('zoom keeps the pointer time fixed and clamps pan to the session bounds', () => {
  const bounds = { start: 100, end: 300 };
  expect(zoomAt(bounds, bounds, 0.25, 0.5)).toEqual({ start: 125, end: 225 });
  expect(zoomAt(bounds, bounds, 0.75, 2)).toEqual(bounds);
  expect(timeWindow(bounds, 70, 75)).toEqual({ start: 100, end: 175 });
  expect(timeWindow(bounds, 240, 75)).toEqual({ start: 225, end: 300 });
});
