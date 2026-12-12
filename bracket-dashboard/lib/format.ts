import type { Check } from "./types";

export const STALE_AFTER_SECONDS = 120;

export function money(value: number, signed = false): string {
  const abs = Math.abs(value).toLocaleString("en-US", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });
  if (!signed) return `$${abs}`;
  if (value > 0) return `+$${abs}`;
  if (value < 0) return `-$${abs}`;
  return `$${abs}`;
}

export function percent(fraction: number | null): string {
  if (fraction == null || Number.isNaN(fraction)) return "—";
  const value = fraction * 100;
  if (value > 0) return `+${value.toFixed(1)}%`;
  return `${value.toFixed(1)}%`;
}

export function winRate(fraction: number | null): string {
  if (fraction == null || Number.isNaN(fraction)) return "—";
  return `${Math.round(fraction * 100)}%`;
}

export function price(value: number | null): string {
  if (value == null || Number.isNaN(value)) return "—";
  return value.toFixed(3);
}

export function updatedLabel(
  iso: string,
  now: number,
): { text: string; stale: boolean; seconds: number } {
  const then = Date.parse(iso);
  if (Number.isNaN(then)) return { text: "updated unknown", stale: true, seconds: Number.POSITIVE_INFINITY };
  const seconds = Math.max(0, Math.round((now - then) / 1000));
  return {
    text: `updated ${seconds}s ago`,
    stale: seconds >= STALE_AFTER_SECONDS,
    seconds,
  };
}

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

export function clock(iso: string): string {
  const then = Date.parse(iso);
  if (Number.isNaN(then)) return "—";
  const date = new Date(then);
  const hours = String(date.getHours()).padStart(2, "0");
  const minutes = String(date.getMinutes()).padStart(2, "0");
  return `${MONTHS[date.getMonth()]} ${date.getDate()} ${hours}:${minutes}`;
}

export function checkLine(check: Check): string {
  if (check.id === "daily_halt") return check.passed ? "clear" : "halted";
  if (check.id === "window_budget" || check.id === "max_open") {
    return `${fmtCount(check.value)} of ${fmtCount(check.threshold)}`;
  }
  if (check.id === "top_name") return `rank ${fmtCount(check.value)}`;
  if (check.value_label && check.value == null) return check.value_label;
  return `${formatCheckNumber(check.id, check.value)} ${check.compare} ${formatCheckNumber(check.id, check.threshold)}`;
}

function fmtCount(value: number | null): string {
  if (value == null || Number.isNaN(value)) return "—";
  return String(Math.round(value));
}

function formatCheckNumber(id: string, value: number | null): string {
  if (value == null || Number.isNaN(value)) return "—";
  if (id === "min_depth" || id === "min_volume") return money(value, false);
  if (id === "quote_age" || id === "time_to_event" || id === "fresh_event" || id === "commit_window") {
    return duration(value);
  }
  const digits = Math.abs(value) >= 0.1 ? 2 : 3;
  return value.toFixed(digits);
}

function duration(seconds: number): string {
  const sign = seconds < 0 ? "-" : "";
  const abs = Math.abs(seconds);
  if (abs < 90) return `${sign}${Math.round(abs)}s`;
  if (abs < 90 * 60) return `${sign}${Math.round(abs / 60)}m`;
  return `${sign}${(abs / 3600).toFixed(1)}h`;
}
