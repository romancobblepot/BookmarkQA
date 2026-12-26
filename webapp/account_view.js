// "Delete my account" (crawler_architecture.md 11.203): the exact words the person types, when the red button may be used, and what to say after each answer of
// `POST /account/delete`. Pure functions: nothing here touches the page.

/** The text the server wants (`DELETE_CONFIRMATION` in indexer/config.py); the person types it, the page sends it. */
export const CONFIRMATION = "delete my account and all my data";

/** True only for the exact words (spaces around them do not count; capitals and other words do). */
export const matches = (typed) => typeof typed === "string" && typed.trim() === CONFIRMATION;

export const DONE_TEXT = "Your account is being deleted. This finishes in the background and may take a few minutes. Signing in again later makes a new, empty account. Reload this page to start again.";

/** What to tell the person when the request failed (a 401 is handled by the page: it signs in again). */
export function failureText(error) {
  if (error?.kind === "network" || error?.status === 0) return "Could not reach the server. Nothing was deleted. Try again.";
  if (error?.status === 502) return "Your data is being deleted, but your login could not be removed. Try again: repeating it is safe.";
  if (error?.status === 400) return "The server did not accept the request. Nothing was deleted.";
  return `Could not delete the account${typeof error?.message === "string" && error.message ? `: ${error.message}` : ""}. Nothing was deleted.`;
}
