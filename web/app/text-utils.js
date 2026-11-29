// Plain-text helpers shared across UI modules.

// Status-strip separator: a spaced middle dot.
export const MIDDOT_SEP = " · ";
// Truncation mark for shortened names and ids.
export const ELLIPSIS = "…";

// `keep` chars of `text`, head-heavy, around a middle ellipsis.
export function keepEnds(text, keep) {
  const head = Math.ceil(keep / 2);
  return text.slice(0, head) + ELLIPSIS + text.slice(text.length - (keep - head));
}

// Shorten to `max` chars (ellipsis included), keeping both ends -- FENs carry
// back-rank info at both extremes. Short text comes back unchanged.
export function truncateMiddle(text, max) {
  if (!text || text.length <= max) return text;
  if (max <= ELLIPSIS.length) return text.slice(0, Math.max(0, max));
  return keepEnds(text, max - ELLIPSIS.length);
}

const WHITESPACE_RUN_RE = /\s+/g;

// Every whitespace run (newlines included) becomes one space; trimmed.
export function collapseWhitespace(text) {
  return text.replace(WHITESPACE_RUN_RE, " ").trim();
}
