// PV-16 -- the pure helpers behind the per-key "Requests today" list on the
// Token Usage tab (components/tabs/TokenUsageTab.jsx, QuotaPanel). Moved out
// of the .jsx so plain `node` can test them (see lib/__tests__/usage.test.mjs).
// Dependency-free on purpose: no imports.
//
// The data is GET /api/quota, i.e. backend eo/quota_sentinel.get_quota_snapshot():
//   { "<key variable name>": { used, quota, pct, unit, unit_mismatch,
//                              unmetered, cooldown_until, cooling_down } }
// one row per configured production key (PROD_GROQ_120B_KEY_1, PROD_GEMINI_KEY_1,
// PROD_ANTHROPIC_KEY_1, ...) plus PERPLEXITY_API_KEY. Since PV-15 there is no
// free-tier ceiling: `quota` and `pct` are null, `unmetered` is true, `unit` is
// "requests", `used` is today's request count. Every field is read defensively
// so a null, a missing field or an older snapshot shape never renders "NaN".

// Distinct, saturated per-provider colours on purpose: these identify DATA series
// in charts, not chrome, so they stay separate from the app's accent colours.
// The old providers keep their colours (usage history from before the switch to
// Groq, Gemini and Anthropic can still be shown). `anthropic` and `perplexity`
// were added in PV-16; they were picked as the two colours furthest, in CIE Lab
// distance, from every colour already here (and from each other).
export const PROVIDER_COLOR = {
  groq: "#f97316",
  openrouter: "#3b82f6",
  cloudflare: "#fb923c",
  mistral: "#ef4444",
  github: "#a1a1aa",
  huggingface: "#eab308",
  gemini: "#10b981",
  anthropic: "#ec4899",
  perplexity: "#84cc16",
};

// Used for a provider with no entry above.
export const FALLBACK_COLOR = "#a78bfa";

export const colorFor = (provider) => PROVIDER_COLOR[provider] || FALLBACK_COLOR;

// Best-effort provider guess from a key variable's name, by upper-case
// substring (PROD_ANTHROPIC_KEY_1 -> "anthropic", PROD_GROQ_120B_KEY_2 ->
// "groq", PERPLEXITY_API_KEY -> "perplexity"). Display-only: it picks a colour
// and is never used for grouping or arithmetic.
export function guessProvider(agentKey) {
  const upper = String(agentKey || "").toUpperCase();
  return Object.keys(PROVIDER_COLOR).find((p) => upper.includes(p.toUpperCase())) || null;
}

// A usable, whole, non-negative count, or 0.
export function usedCount(value) {
  const n = Number(value);
  return Number.isFinite(n) && n > 0 ? Math.round(n) : 0;
}

// 0..100 for a 0..1 fraction, or null when there is no figure (null, missing,
// not a number). Never NaN.
export function percentDisplay(pct) {
  if (pct === null || pct === undefined) return null;
  const n = Number(pct);
  if (!Number.isFinite(n)) return null;
  return Math.max(0, Math.min(100, Math.round(n * 100)));
}

// True from 80% of a real ceiling. Always false without one.
export function isNearLimit(pct) {
  const shown = percentDisplay(pct);
  return shown !== null && shown >= 80;
}

// The right-hand text of a row: "12 requests today", or, for a row that does
// carry a ceiling (an older snapshot shape), "480 / 1,000 requests (48%)".
export function formatUsedQuota(r) {
  const row = r || {};
  const unit = row.unit || "requests";
  const used = usedCount(row.used).toLocaleString("en-US");
  const quota = Number(row.quota);
  if (row.unmetered || !Number.isFinite(quota) || quota <= 0) {
    return `${used} ${unit} today`;
  }
  const shown = percentDisplay(row.pct);
  const suffix = shown !== null ? ` (${shown}%)` : "";
  return `${used} / ${Math.round(quota).toLocaleString("en-US")} ${unit}${suffix}`;
}

// The snapshot object -> display rows. A non-object (null, an error body, an
// array) gives []. Busiest first: by pct when any row has one, then by today's
// count, then by name, so the order is stable.
export function quotaRows(snapshot) {
  if (!snapshot || typeof snapshot !== "object" || Array.isArray(snapshot)) return [];
  return Object.entries(snapshot)
    .filter(([, info]) => info && typeof info === "object")
    .map(([agentKey, info]) => ({
      ...info,
      agentKey,
      provider: guessProvider(agentKey),
      used: usedCount(info.used),
      pct: info.pct === undefined ? null : info.pct,
      quota: info.quota === undefined ? null : info.quota,
      cooling: info.cooling_down === true,
    }))
    .sort((a, b) =>
      (b.pct ?? -1) - (a.pct ?? -1)
      || b.used - a.used
      || a.agentKey.localeCompare(b.agentKey));
}
