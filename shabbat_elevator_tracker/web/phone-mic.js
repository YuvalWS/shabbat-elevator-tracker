// Phone mode: is the microphone really open, and if not, why and how to fix it. No page access
// here (phone.js does that), so it is tested in tests/web/phone-mic.test.mjs.

export const AUDIO_SILENCE_MS = 20000; // an open microphone delivers sound all the time: none for this long is a fault
export const ASK_WARN_MS = 4000; // Chrome's question left open this long: say that it waits for an answer
export const MUTE_WARN_MS = 5000; // Android may mute the microphone for a moment

/** Why the microphone could not be opened, from getUserMedia's error and the Permissions API state
 * (null when unknown):
 *  denied       blocked for this site in Chrome (or for every site)
 *  system       the site is allowed, but Android does not let Chrome use the microphone
 *  dismissed    the question was closed or refused this time: asking again with a tap may work
 *  busy         another app has it
 *  none         no microphone
 *  unsupported  this browser gives pages no microphone (an app's built-in browser, or no HTTPS) */
export function micRefusal(error, permission, supported = true) {
  if (!supported) return "unsupported";
  const name = error && error.name;
  if (name === "NotFoundError" || name === "OverconstrainedError") return "none";
  if (name === "NotReadableError" || name === "AbortError") return "busy";
  if (/system/i.test(String(error && error.message))) return "system";
  if (permission === "denied") return "denied";
  if (permission === "granted") return "system"; // Chrome said yes and it was refused all the same
  return "dismissed";
}

/** Why this phone does not listen now (a reason with a phone.micwarn.<reason> text), or null.
 * mic: { state, reason, askedAt, mutedAt }. */
export function micProblem(mic, now) {
  if (mic.state === "blocked") return mic.reason || "dismissed";
  if (mic.state === "lost") return "lost";
  if (mic.state === "asking" && now - mic.askedAt > ASK_WARN_MS) return "asking";
  if (mic.state === "on" && mic.mutedAt && now - mic.mutedAt > MUTE_WARN_MS) return "muted";
  return null;
}

/** Only an open microphone that delivers sound is "listening". */
export function isListening({ mic, ctxState, lastChunkAt, now }) {
  if (ctxState !== "running") return false;
  if (mic.state === "test") return true;
  return mic.state === "on" && !mic.mutedAt && now - Math.max(lastChunkAt, mic.openedAt || 0) < AUDIO_SILENCE_MS;
}

/** The "how to allow it" lists for a reason, the likely one first: site (Chrome's setting for this
 * site), app (Android's permission for Chrome), device (Android's switch for every app). Chrome
 * does not always tell which one refused, so a refusal shows both of the first two. */
export function micHelp(reason) {
  return { denied: ["site", "app"], dismissed: ["site", "app"], asking: ["site", "app"], system: ["app", "device", "site"], muted: ["device", "app"] }[reason] || [];
}
