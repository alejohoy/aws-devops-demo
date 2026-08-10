// Backend_API connectivity status check, executed server-side on every
// request.

export interface BackendStatus {
  /** URL queried, useful for diagnostics on the rendered page. */
  url: string;
  /** true if the Backend_API responded (regardless of the HTTP code). */
  reachable: boolean;
  /** HTTP code of the response, or null if there was no response. */
  httpStatus: number | null;
  /** Status reported by the Backend_API: "connected" | "error" | "unknown". */
  database: string;
  /** Error detail, if applicable. */
  detail: string | null;
  /** true only if the Backend_API confirmed connectivity with the Database. */
  connected: boolean;
}

/** Maximum wait time to keep the SSR response under 5 s. */
export const STATUS_TIMEOUT_MS = 4000;

/**
 * Builds the `GET /api/status` URL. Accepts both the entry point root
 * (`https://domain`) and the Backend_API URL with its path prefix
 * (`https://domain/api`), which is the form injected by the IaC, without
 * duplicating the `/api` segment.
 */
export function buildStatusUrl(backendApiUrl: string): string {
  const base = backendApiUrl.replace(/\/+$/, "").replace(/\/api$/, "");
  return `${base}/api/status`;
}

/**
 * Calls the Backend_API `GET /api/status` without caching. A network failure or
 * a Backend_API error is translated into a renderable status instead of
 * breaking the page.
 */
export async function fetchBackendStatus(
  backendApiUrl: string,
  timeoutMs: number = STATUS_TIMEOUT_MS,
): Promise<BackendStatus> {
  const url = buildStatusUrl(backendApiUrl);
  try {
    const response = await fetch(url, {
      cache: "no-store",
      signal: AbortSignal.timeout(timeoutMs),
    });
    const body: unknown = await response.json().catch(() => null);
    const payload = (body ?? {}) as Record<string, unknown>;
    const database = typeof payload.database === "string" ? payload.database : "unknown";
    const detail = typeof payload.detail === "string" ? payload.detail : null;
    return {
      url,
      reachable: true,
      httpStatus: response.status,
      database,
      detail,
      connected: response.ok && database === "connected",
    };
  } catch (error) {
    return {
      url,
      reachable: false,
      httpStatus: null,
      database: "error",
      detail: error instanceof Error ? error.message : "Unknown network error",
      connected: false,
    };
  }
}
