import {
  useEffect,
  useEffectEvent,
  useRef,
  useState,
  type Dispatch,
  type PointerEvent,
  type SetStateAction,
} from 'react';
import { elapsed, timeWindow, zoomAt, type TimeRange } from './profile-model';

export type AxisProps = {
  bounds: TimeRange;
  view: TimeRange;
  onView: Dispatch<SetStateAction<TimeRange | undefined>>;
};

function fraction(x: number, rect: DOMRect) {
  return Math.max(0, Math.min(1, (x - rect.left) / rect.width));
}

export function useProfileAxis({ bounds, view, onView }: AxisProps) {
  const ruler = useRef<HTMLDivElement>(null);
  const chart = useRef<HTMLDivElement>(null);
  const cursor = useRef<HTMLSpanElement>(null);
  const brushDuration = useRef<HTMLSpanElement>(null);
  const [width, setWidth] = useState(0);
  const span = view.end - view.start;
  const total = bounds.end - bounds.start;
  const drag = useRef<{ x: number; pan: boolean; start: number } | null>(null);

  const wheel = useEffectEvent((e: WheelEvent) => {
    // Trackpad pinches arrive as Ctrl+wheel. Leave vertical swipes to native scrolling.
    if (!e.ctrlKey && Math.abs(e.deltaY) >= Math.abs(e.deltaX)) return;
    const rect = ruler.current!.getBoundingClientRect();
    if (e.clientX < rect.left || e.clientX > rect.right || !total) return;
    e.preventDefault();
    chart.current!.style.removeProperty('--cursor');
    const unit = e.deltaMode === 1 ? 16 : e.deltaMode === 2 ? rect.width : 1;
    const anchor = fraction(e.clientX, rect);
    onView((prev) => {
      const current = prev ?? bounds;
      const duration = current.end - current.start;
      const next = e.ctrlKey
        ? zoomAt(bounds, current, anchor, Math.exp(e.deltaY * unit * 0.012))
        : timeWindow(bounds, current.start + (e.deltaX * unit * duration) / rect.width, duration);
      return next.end - next.start >= total ? undefined : next;
    });
  });

  useEffect(() => {
    const node = chart.current!;
    const observer = new ResizeObserver(([entry]) => setWidth(entry.contentRect.width));
    observer.observe(ruler.current!);
    // React delegates wheel passively. Only capture gestures over the time axis.
    const handler = (e: WheelEvent) => wheel(e);
    node.addEventListener('wheel', handler, { passive: false });
    return () => {
      observer.disconnect();
      node.removeEventListener('wheel', handler);
    };
  }, []);

  function down(e: PointerEvent<HTMLDivElement>) {
    if (e.button !== 0 || !e.isPrimary || !total) return;
    const rect = ruler.current!.getBoundingClientRect();
    if (e.clientX < rect.left || e.clientX > rect.right) return;
    const x = fraction(e.clientX, rect);
    const pan = !!(e.target as Element).closest('.profile-overview');
    const start =
      pan && !(e.target as Element).closest('.view-window')
        ? bounds.start + x * total - span / 2
        : view.start;
    drag.current = { x, pan, start };
    if (pan) {
      e.currentTarget.setPointerCapture(e.pointerId);
      onView(timeWindow(bounds, start, span));
    }
  }

  function move(e: PointerEvent<HTMLDivElement>) {
    const rect = ruler.current!.getBoundingClientRect();
    const el = e.currentTarget;
    const x = fraction(e.clientX, rect);
    const from = drag.current;
    if (
      from &&
      e.buttons &&
      (el.hasPointerCapture(e.pointerId) || Math.abs(x - from.x) * rect.width > 4)
    ) {
      el.setPointerCapture(e.pointerId);
      el.style.removeProperty('--cursor');
      if (from.pan) {
        onView(timeWindow(bounds, from.start + (x - from.x) * total, span));
      } else {
        const size = Math.abs(x - from.x);
        el.style.setProperty('--brush', Math.min(x, from.x) * 100 + '%');
        el.style.setProperty('--brush-size', size * 100 + '%');
        brushDuration.current!.textContent = elapsed(size * span);
      }
    } else if (
      e.clientX >= rect.left &&
      e.clientX <= rect.right &&
      !(e.target as Element).closest('.profile-overview, .event-tick')
    ) {
      el.style.setProperty('--cursor', x * 100 + '%');
      const offset = view.start - bounds.start + span * x;
      cursor.current!.textContent = '+' + (span < 10 ? offset.toFixed(3) + 's' : elapsed(offset));
    } else el.style.removeProperty('--cursor');
  }

  function finish(e: PointerEvent<HTMLDivElement>) {
    const from = drag.current;
    if (
      from &&
      !from.pan &&
      e.type === 'pointerup' &&
      e.currentTarget.hasPointerCapture(e.pointerId)
    ) {
      const x = fraction(e.clientX, ruler.current!.getBoundingClientRect());
      onView(
        timeWindow(bounds, from.start + Math.min(x, from.x) * span, Math.abs(x - from.x) * span),
      );
    }
    drag.current = null;
    e.currentTarget.style.removeProperty('--brush');
    e.currentTarget.style.removeProperty('--brush-size');
  }

  return {
    ruler,
    cursor,
    brushDuration,
    width,
    gestures: {
      ref: chart,
      onPointerDown: down,
      onPointerMove: move,
      onPointerUp: finish,
      onPointerCancel: finish,
      onPointerLeave: (e: PointerEvent<HTMLDivElement>) => {
        if (!e.currentTarget.hasPointerCapture(e.pointerId)) drag.current = null;
        e.currentTarget.style.removeProperty('--cursor');
      },
    },
  };
}
