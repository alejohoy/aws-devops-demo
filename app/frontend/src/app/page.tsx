import { fetchBackendStatus } from "../lib/backend-status";
import { readRuntimeConfig } from "../lib/config";

// Forced SSR: the page is rendered on the server for every incoming request,
// never as static content pre-generated at build time.
// (Requirements 3.1, 3.4, 7.3)
export const dynamic = "force-dynamic";

export default async function HomePage() {
  // Environment configuration read at runtime (Requirement 3.3).
  const config = readRuntimeConfig();

  const status = config.backendApiUrl
    ? await fetchBackendStatus(config.backendApiUrl)
    : null;
  const connected = status?.connected ?? false;

  return (
    <main style={{ maxWidth: "44rem", margin: "0 auto" }}>
      <h1>AWS DevOps Demo — Frontend (Next.js SSR)</h1>
      <p>
        Server-side rendered on this request:{" "}
        <code>{new Date().toISOString()}</code>
      </p>

      <section
        aria-labelledby="backend-status"
        style={{
          padding: "1rem 1.5rem",
          borderRadius: "0.5rem",
          border: `2px solid ${connected ? "#22c55e" : "#ef4444"}`,
          marginBottom: "1.5rem",
        }}
      >
        <h2 id="backend-status" style={{ marginTop: 0 }}>
          Backend_API connectivity
        </h2>
        {status === null ? (
          <p role="status">
            Status: <strong>not configured</strong> — the{" "}
            <code>BACKEND_API_URL</code> environment variable is missing.
          </p>
        ) : (
          <>
            <p role="status">
              Status: <strong>{connected ? "connected" : "disconnected"}</strong>
            </p>
            <ul>
              <li>
                Endpoint queried: <code>{status.url}</code>
              </li>
              <li>
                Backend reachable: <code>{String(status.reachable)}</code>
              </li>
              <li>
                HTTP code: <code>{status.httpStatus ?? "n/a"}</code>
              </li>
              <li>
                Database: <code>{status.database}</code>
              </li>
              {status.detail !== null && (
                <li>
                  Detail: <code>{status.detail}</code>
                </li>
              )}
            </ul>
          </>
        )}
      </section>

      <section aria-labelledby="environment-config">
        <h2 id="environment-config">Environment configuration (runtime)</h2>
        <ul>
          <li>
            <code>BACKEND_API_URL</code>: {config.backendApiUrl ?? "(not defined)"}
          </li>
          <li>
            <code>COGNITO_USER_POOL_ID</code>:{" "}
            {config.cognitoUserPoolId ?? "(not defined)"}
          </li>
          <li>
            <code>COGNITO_CLIENT_ID</code>:{" "}
            {config.cognitoClientId ?? "(not defined)"}
          </li>
          <li>
            <code>AWS_REGION</code>: {config.awsRegion ?? "(not defined)"}
          </li>
        </ul>
      </section>
    </main>
  );
}
