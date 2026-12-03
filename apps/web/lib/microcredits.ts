/**
 * Integer-only money helpers for the admin console.
 *
 * Amounts on the wire are integer microcredits (`1,000,000 microcredits =
 * 1.00 credit`). Formatting and parsing both work on whole-number strings and
 * `BigInt` so no value ever passes through binary floating point.
 */

export const MICROCREDITS_PER_CREDIT = 1_000_000;

const countFormatter = new Intl.NumberFormat("en-US", {
  maximumFractionDigits: 0,
});

/** Group an integer for display: `1234567` -> `1,234,567`. */
export function formatMicrocredits(value: number): string {
  if (!Number.isSafeInteger(value)) return String(value);
  return countFormatter.format(BigInt(value));
}

/**
 * Render microcredits as credits with at least two decimals and no more than
 * six: `1_000_000` -> `1.00`, `1_230_000` -> `1.23`, `1_234_567` -> `1.234567`.
 */
export function formatCredits(value: number): string {
  if (!Number.isSafeInteger(value)) return String(value);
  const raw = BigInt(value);
  const negative = raw < 0n;
  const absolute = negative ? -raw : raw;
  const whole = absolute / BigInt(MICROCREDITS_PER_CREDIT);
  const fraction = absolute % BigInt(MICROCREDITS_PER_CREDIT);

  let digits = fraction
    .toString()
    .padStart(6, "0")
    .replace(/0+$/, "");
  if (digits.length < 2) digits = digits.padEnd(2, "0");

  const wholeText = countFormatter.format(whole);
  return `${negative ? "-" : ""}${wholeText}.${digits}`;
}

/** `1_500_000` -> `1.50 credits`; sign kept for adjustments. */
export function formatCreditsLabel(value: number): string {
  return `${formatCredits(value)} credits`;
}

export type ParsedAmount =
  | { ok: true; value: number }
  | { ok: false; error: string };

const SAFE_MAX = BigInt(Number.MAX_SAFE_INTEGER);
const SAFE_MIN = BigInt(Number.MIN_SAFE_INTEGER);

function toSafeNumber(value: bigint): ParsedAmount {
  if (value > SAFE_MAX || value < SAFE_MIN) {
    return { ok: false, error: "Amount is too large." };
  }
  return { ok: true, value: Number(value) };
}

/**
 * Parse a credits string such as `12`, `12.5` or `-0.25` into integer
 * microcredits using decimal-string arithmetic. Up to six decimals are
 * accepted; more are rejected rather than rounded.
 */
export function parseCreditsToMicrocredits(raw: string): ParsedAmount {
  const trimmed = raw.trim();
  if (!trimmed) return { ok: false, error: "Enter an amount in credits." };

  const match = /^([+-]?)(\d+)(?:\.(\d{1,6}))?$/.exec(trimmed);
  if (!match) {
    return {
      ok: false,
      error: "Use a number with up to 6 decimal places (for example 12.5).",
    };
  }

  const [, sign, whole, fraction = ""] = match;
  const fractionMicrocredits = BigInt(fraction.padEnd(6, "0") || "0");
  const magnitude =
    BigInt(whole) * BigInt(MICROCREDITS_PER_CREDIT) + fractionMicrocredits;

  return toSafeNumber(sign === "-" ? -magnitude : magnitude);
}

/** Parse a microcredits string; fractions and exponents are rejected. */
export function parseMicrocredits(raw: string): ParsedAmount {
  const trimmed = raw.trim();
  if (!trimmed) {
    return { ok: false, error: "Enter an amount in microcredits." };
  }

  const match = /^([+-]?)(\d+)$/.exec(trimmed);
  if (!match) {
    return {
      ok: false,
      error: "Microcredits must be a whole number (for example 1500000).",
    };
  }

  const [, sign, digits] = match;
  const magnitude = BigInt(digits);
  return toSafeNumber(sign === "-" ? -magnitude : magnitude);
}
