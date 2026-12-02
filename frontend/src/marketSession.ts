import type { UTCTimestamp, WhitespaceData } from "lightweight-charts";

export interface MarketSession {
  date: string;
  open: number;
  close: number;
  label: string;
}

// Fill the trading-session timeline with whitespace entries only. These carry
// timestamps, never invented price/OI values. Actual observations replace them.
export function sessionData<T extends { time: UTCTimestamp }>(
  points: T[],
  session: MarketSession
): (T | WhitespaceData<UTCTimestamp>)[] {
  const entries = new Map<number, T | WhitespaceData<UTCTimestamp>>();

  for (let time = session.open; time <= session.close; time += 60) {
    entries.set(time, { time: time as UTCTimestamp });
  }
  entries.set(session.close, { time: session.close as UTCTimestamp });

  for (const point of points) {
    const time = Number(point.time);
    if (time >= session.open && time <= session.close) {
      entries.set(time, point);
    }
  }

  return Array.from(entries.values()).sort(
    (a, b) => Number(a.time) - Number(b.time)
  );
}

// Display one real observation per minute; raw observations remain in API/DB.
export function minuteSnapshots<T extends { time: number }>(
  points: T[]
): (Omit<T, "time"> & { time: UTCTimestamp })[] {
  const minutes = new Map<number, Omit<T, "time"> & { time: UTCTimestamp }>();

  for (const point of points) {
    const minute = Math.floor(point.time / 60) * 60;
    minutes.set(minute, {
      ...point,
      time: minute as UTCTimestamp
    });
  }

  return Array.from(minutes.values()).sort((a, b) => a.time - b.time);
}
