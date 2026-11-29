import { str } from "./env.js";
import { type Ask, describe, type Headers, headersOf, rawAsk, Refusal, type ScreenConfig, shortMessage, statusOf, where } from "./screen.js";
import { Gate, retryAfterMs } from "./throttle.js";

// The keys of the screening and each key's rate limit (src/throttle.ts).
// A pool of API keys (#102): FH_EVMAP_SCREENING_POOL_KEY_<n>, any number of them, each its own
// account with its own credit and rate limit. Calls go over the awake keys in turn; a key out of
// credit sleeps for a day and is tried again; when every pool key is asleep the screening's own
// key (the master key) takes the calls. The pool keys use the screening's provider, model and URL.
// Which keys sleep is kept in memory only: after a restart an empty key says so on its first call.
// Without pool keys the master key takes every call, under the same rate-limit handling.

export type PoolKey = { n: number; key: string };
export const poolKeys = (env: NodeJS.ProcessEnv = process.env): PoolKey[] =>
  Object.keys(env).map((k) => /^FH_EVMAP_SCREENING_POOL_KEY_(\d+)$/.exec(k)).filter((m): m is RegExpExecArray => !!m && !!str(m[0], env))
    .map((m) => ({ n: Number(m[1]), key: str(m[0], env) })).sort((a, b) => a.n - b.n);

export const SLEEP_MS = 24 * 3600 * 1000;
// Anthropic, checked with an empty key 2026-11-25: HTTP 400 invalid_request_error, "Your credit
// balance is too low to access the Anthropic API. …", not to be retried.
// A refusal that is about the key, not the request (2026-11-25: HTTP 400 "This API key is not scoped to a workspace …").
export const notAccepted = (message: string): boolean => /api key|api_key|x-api-key/i.test(message);
export const outOfCredit = (message: string): boolean => /credit balance is too low|insufficient_quota/i.test(message);

// Calls at once per key. One key at 10 million input tokens and 13,000 requests a minute carries
// the screening's 400 calls at once; a key's share follows the limits its answers state
// (anthropic-ratelimit-*): 2 million input tokens a minute → 80. Until a key has answered: 80.
export const PER_KEY = 80;
export function capacity(h: Headers): number | null {
  const tokens = Number(h.get("anthropic-ratelimit-input-tokens-limit")), requests = Number(h.get("anthropic-ratelimit-requests-limit"));
  const by = [tokens > 0 ? tokens / 25_000 : null, requests > 0 ? requests / 50 : null].filter((x): x is number => x !== null);
  return by.length ? Math.max(1, Math.min(400, Math.floor(Math.min(...by)))) : null;
}

type Slot = { n: number; name: string; setting: string; ask: Ask; gate: Gate; until: number; calls: number; used: number };
const OUT = Number.POSITIVE_INFINITY;   // a key the provider does not accept: out until the server restarts
// A call refused for the rate limit waits for its key's pause and goes out again, this often at most.
export const MAX_REFUSALS = 6;

export type Pool = { ask: Ask; counts: () => string };
// make: the call for one key (tests); note: a line for the log; now: the clock (tests).
export function keyPool(c: Extract<ScreenConfig, { ok: true }>, keys: PoolKey[], o: { note?: (line: string) => void; now?: () => number; make?: (key: string, seen: (h: Headers) => void) => Ask } = {}): Pool {
  const note = o.note ?? (() => {}), now = o.now ?? Date.now;
  const make = o.make ?? ((key, seen) => rawAsk({ ...c, key }, seen));
  const slot = (n: number, key: string, name: string, setting: string, ceiling: number): Slot => {
    const s: Slot = { n, name, setting, ask: async () => { throw new Error("no call"); }, gate: new Gate(ceiling, now), until: 0, calls: 0, used: 0 };
    s.ask = make(key, (h) => { const cap = capacity(h); if (cap) s.gate.limit(cap); s.gate.seen(h); });
    return s;
  };
  const slots = keys.map((k) => slot(k.n, k.key, `pool key ${k.n} …${k.key.slice(-4)}`, `FH_EVMAP_SCREENING_POOL_KEY_${k.n}`, PER_KEY));
  // The master key carries what the screening sends at once until its answers state its limits.
  const master = slot(0, c.key, keys.length ? "the master key" : "the screening key", c.vars?.key ?? "FH_EVMAP_SCREENING_API_KEY", 400);
  let onMaster = false, turn = 0;
  let waiting: (() => void)[] = [];
  const wake = () => { const w = waiting; waiting = []; for (const f of w) f(); };
  // One timer for all waiting calls, for the moment the first pause among the keys ends. (A timer
  // per waiting call wakes every call, which each set another: the timers multiply and block the
  // process — a build stood still for 50 s that way, 2026-11-29.)
  let timer: ReturnType<typeof setTimeout> | null = null, timerAt = 0;
  const wakeAt = (at: number) => {
    if (timer && timerAt <= at) return;
    if (timer) clearTimeout(timer);
    timerAt = at;
    timer = setTimeout(() => { timer = null; wake(); }, Math.max(1, at - Date.now()));
    timer.unref?.();
  };

  // A key with room for one more call (its place taken): an awake pool key, the least used first;
  // the master key when no pool key is awake. Waits while every such key is full or pausing.
  const take = async (): Promise<Slot> => {
    for (;;) {
      const t = now();
      for (const s of slots) if (s.until > 0 && s.until <= t) { s.until = 0; note(`${s.name} awake again after a day: tried`); }
      const awake = slots.filter((s) => s.until === 0);
      const from = awake.length ? awake : [master];
      const free = from.filter((s) => s.gate.free()).sort((a, b) => a.gate.busy / a.gate.cap - b.gate.busy / b.gate.cap || a.used - b.used);
      if (free.length) { free[0].gate.busy++; return free[0]; }   // the place is taken here: several calls ask at once
      // woken by a call that ends, or when the first pause among these keys is over
      const pause = Math.min(...from.filter((s) => s.gate.busy < s.gate.cap).map((s) => s.gate.until - t));
      await new Promise<void>((ok) => { waiting.push(ok); if (Number.isFinite(pause)) wakeAt(Date.now() + pause); });
    }
  };

  const ask: Ask = async (text, timing) => {
    for (let refusals = 0; ;) {
      const s = await take();
      if (keys.length && (s === master) !== onMaster) {
        onMaster = s === master;
        note(onMaster ? "every pool key asleep: the master key takes the screening" : `${s.name} takes the screening again, the master key rests`);
      }
      s.calls++; s.used = ++turn;
      const began = Date.now(), epoch = s.gate.epoch;
      try { const a = await s.ask(text); s.gate.answered(); if (timing) timing.ms = Date.now() - began; return a; } catch (e) {
        if (e instanceof Refusal) throw e;
        const status = statusOf(e), message = e instanceof Error ? e.message : String(e);
        const vars = { key: s.setting, model: c.vars?.model ?? "FH_EVMAP_SCREENING_MODEL", url: c.vars?.url ?? "FH_EVMAP_SCREENING_URL" };
        if (s !== master && outOfCredit(message)) {
          if (s.until === 0) { s.until = now() + SLEEP_MS; note(`${s.name} out of credit: asleep until ${new Date(s.until).toISOString().slice(0, 16).replace("T", " ")} UTC`); }
        } else if (s !== master && (status === 401 || status === 403 || notAccepted(message))) {
          if (s.until === 0) { s.until = OUT; note(`!! ${s.name} not accepted (${shortMessage(message)}): out until the server restarts — ${s.setting}`); }
        } else if (status === 429 && !outOfCredit(message) && !/quota|spend|billing/i.test(message)) {
          // the key pauses and slows down; the call goes out again, on whichever key is free first
          const line = s.gate.refused(retryAfterMs(headersOf(e), now()), epoch);
          if (line) note(`backoff ${s.name}: rate limit, ${line}`);   // "backoff" first: the word to look for in the log
          if (++refusals >= MAX_REFUSALS) throw new Error(describe(e, where(c), vars));
        } else throw new Error(describe(e, where(c), vars));
      } finally { s.gate.busy--; wake(); }
    }
  };

  // The calls per key since the last count, in the order of the keys' numbers, for one log line
  // after a screening, with each key's pauses and slow-downs; "" when no call was made.
  const counts = () => {
    const t = now();
    const about = (s: Slot) => { const r = s.gate.report(); return r ? ` (${r})` : ""; };
    const own = about(master);
    const line = [...slots.map((s) => `${s.calls}${s.until === OUT ? " (out)" : s.until > t ? " (asleep)" : ""}${about(s)}`), `master ${master.calls}${own}`].join(" · ");
    const any = master.calls > 0 || slots.some((s) => s.calls > 0);
    for (const s of [...slots, master]) s.calls = 0;
    if (!keys.length) return own ? own.slice(2, -1) : "";   // one key: only its pauses and slow-downs are news
    return any ? line : "";   // nothing to say when every abstract came from the cache
  };
  return { ask, counts };
}

// One pool per process for the same settings: which keys sleep has to hold across the rounds of a
// build and from one map to the next (each takes its screener anew).
const shared = new Map<string, Pool>();
export function sharedPool(c: Extract<ScreenConfig, { ok: true }>, keys: PoolKey[], note: (line: string) => void): Pool {
  const id = JSON.stringify([c.provider, c.url, c.model, c.key, keys]);
  let p = shared.get(id);
  if (!p) shared.set(id, p = keyPool(c, keys, { note }));
  return p;
}

// The screening's call without pool keys: its own key, with the same rate-limit handling, errors
// described with where they came from.
export const askFor = (c: Extract<ScreenConfig, { ok: true }>): Ask => sharedPool(c, [], () => {}).ask;
