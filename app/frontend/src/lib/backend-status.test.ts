import assert from "node:assert/strict";
import { createServer } from "node:http";
import type { Server } from "node:http";
import { after, before, describe, it } from "node:test";
import { buildStatusUrl, fetchBackendStatus } from "./backend-status.ts";

/** Real HTTP server that emulates the Backend_API responses. */
function startServer(
  handler: (path: string) => { code: number; body: string },
): Promise<{ server: Server; baseUrl: string }> {
  const server = createServer((req, res) => {
    const { code, body } = handler(req.url ?? "/");
    res.writeHead(code, { "content-type": "application/json" });
    res.end(body);
  });
  return new Promise((resolve) => {
    server.listen(0, "127.0.0.1", () => {
      const address = server.address();
      const port = typeof address === "object" && address !== null ? address.port : 0;
      resolve({ server, baseUrl: `http://127.0.0.1:${port}` });
    });
  });
}

function stopServer(server: Server): Promise<void> {
  return new Promise((resolve) => server.close(() => resolve()));
}

describe("buildStatusUrl", () => {
  it("builds the /api/status path on top of the Backend_API URL", () => {
    assert.equal(buildStatusUrl("https://dev.example.com"), "https://dev.example.com/api/status");
  });

  it("does not duplicate the trailing slash of the configured URL", () => {
    assert.equal(buildStatusUrl("https://dev.example.com/"), "https://dev.example.com/api/status");
    assert.equal(buildStatusUrl("https://dev.example.com//"), "https://dev.example.com/api/status");
  });

  it("does not duplicate the /api segment when the injected URL already includes it", () => {
    assert.equal(buildStatusUrl("https://dev.example.com/api"), "https://dev.example.com/api/status");
    assert.equal(buildStatusUrl("https://dev.example.com/api/"), "https://dev.example.com/api/status");
  });
});

describe("fetchBackendStatus", () => {
  let server: Server;
  let baseUrl: string;
  const responses = new Map<string, { code: number; body: string }>([
    ["/api/status", { code: 200, body: JSON.stringify({ database: "connected" }) }],
  ]);

  before(async () => {
    const started = await startServer(
      (path) => responses.get(path) ?? { code: 404, body: "{}" },
    );
    server = started.server;
    baseUrl = started.baseUrl;
  });

  after(async () => {
    await stopServer(server);
  });

  it("reports connected when the Backend_API responds 200 with database connected", async () => {
    responses.set("/api/status", {
      code: 200,
      body: JSON.stringify({ database: "connected" }),
    });
    const status = await fetchBackendStatus(baseUrl);
    assert.equal(status.reachable, true);
    assert.equal(status.httpStatus, 200);
    assert.equal(status.database, "connected");
    assert.equal(status.connected, true);
  });

  it("distinguishes the 503 Database connectivity error", async () => {
    responses.set("/api/status", {
      code: 503,
      body: JSON.stringify({ database: "error", detail: "connection refused" }),
    });
    const status = await fetchBackendStatus(baseUrl);
    assert.equal(status.reachable, true);
    assert.equal(status.httpStatus, 503);
    assert.equal(status.database, "error");
    assert.equal(status.detail, "connection refused");
    assert.equal(status.connected, false);
  });

  it("marks database unknown if the response does not carry the expected field", async () => {
    responses.set("/api/status", { code: 200, body: "no-json" });
    const status = await fetchBackendStatus(baseUrl);
    assert.equal(status.reachable, true);
    assert.equal(status.database, "unknown");
    assert.equal(status.connected, false);
  });

  it("reports not reachable without throwing when the Backend_API does not respond", async () => {
    const closed = await startServer(() => ({ code: 200, body: "{}" }));
    const unreachableUrl = closed.baseUrl;
    await stopServer(closed.server);

    const status = await fetchBackendStatus(unreachableUrl, 1000);
    assert.equal(status.reachable, false);
    assert.equal(status.httpStatus, null);
    assert.equal(status.database, "error");
    assert.equal(status.connected, false);
    assert.ok(status.detail && status.detail.length > 0);
  });
});
