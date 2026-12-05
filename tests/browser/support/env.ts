/**
 * The two origins the suite needs. Both come from the environment; neither is
 * hardcoded, so the same suite runs against a local runner, a staging host or
 * a CI service container without an edit.
 */

function required(name: string): string {
  const value = process.env[name];
  if (!value) {
    throw new Error(
      `${name} is required. Run the suite through ` +
        `scripts/v6_32/run_browser_smoke.py, which starts the API and the SPA ` +
        `and exports it.`,
    );
  }
  return value.replace(/\/+$/, '');
}

/** The origin serving the built SPA (the router's own origin). */
export const BASE_URL = required('BASE_URL');

/** The origin serving the API: `/api`, `/widget.js` and `/chat/{website_id}`. */
export const API_URL = required('API_URL');
