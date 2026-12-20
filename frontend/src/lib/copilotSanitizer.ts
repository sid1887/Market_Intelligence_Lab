/**
 * Defense-in-depth sanitizer for Copilot assistant text so private reasoning
 * or scratchpad planning notes never enter UI chat history or Markdown exports.
 */

const REASONING_TAG_RE =
  /<\s*(?:think|thought|reasoning|scratchpad|analysis)\s*>[\s\S]*?<\s*\/\s*(?:think|thought|reasoning|scratchpad|analysis)\s*>/gi;

const UNCLOSED_REASONING_TAG_RE =
  /<\s*(?:think|thought|reasoning|scratchpad|analysis)\s*>[\s\S]*$/gi;

const SCRATCHPAD_PATTERNS: RegExp[] = [
  /^\s*we need to (?:produce|provide|craft|write|answer|generate)\b/i,
  /^\s*let'?s (?:craft|produce|write|think|analyze|draft)\b/i,
  /\blet'?s (?:craft answer|produce final|draft the final)\b/i,
  /^\s*(?:internal|private)\s+(?:planning|reasoning|scratchpad|monologue)\s*:/i,
  /\bPRIVATE_PLANNING_SENTINEL\b/i,
];

export function looksLikePrivateReasoning(text: string): boolean {
  const sample = (text || "").trim();
  if (!sample) return false;
  const head = sample.slice(0, 600);
  for (const pat of SCRATCHPAD_PATTERNS) {
    const target = pat.source.includes("PRIVATE_PLANNING_SENTINEL") ? sample : head;
    if (pat.test(target)) return true;
  }
  const lower = sample.toLowerCase();
  if (lower.includes("follow rules:") && (lower.includes("let's craft answer") || lower.includes("let's produce final"))) {
    return true;
  }
  return false;
}

export function sanitizeCopilotOutput(text: string | null | undefined): string {
  if (!text) return "";
  const cleaned = String(text)
    .replace(REASONING_TAG_RE, "")
    .replace(UNCLOSED_REASONING_TAG_RE, "")
    .trim();
  if (!cleaned) return "";
  if (looksLikePrivateReasoning(cleaned)) return "";
  return cleaned;
}
