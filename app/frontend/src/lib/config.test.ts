import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { readRuntimeConfig } from "./config.ts";

describe("readRuntimeConfig", () => {
  it("reads the four Environment variables", () => {
    const config = readRuntimeConfig({
      BACKEND_API_URL: "https://dev.example.com/api",
      COGNITO_USER_POOL_ID: "us-east-1_abc123",
      COGNITO_CLIENT_ID: "client-abc",
      AWS_REGION: "us-east-1",
    });
    assert.deepEqual(config, {
      backendApiUrl: "https://dev.example.com/api",
      cognitoUserPoolId: "us-east-1_abc123",
      cognitoClientId: "client-abc",
      awsRegion: "us-east-1",
    });
  });

  it("returns null for absent or empty variables, with no hard-coded defaults", () => {
    const config = readRuntimeConfig({ BACKEND_API_URL: "   " });
    assert.deepEqual(config, {
      backendApiUrl: null,
      cognitoUserPoolId: null,
      cognitoClientId: null,
      awsRegion: null,
    });
  });

  it("reflects environment changes on every invocation (runtime read)", () => {
    const env: Record<string, string | undefined> = { AWS_REGION: "us-east-1" };
    assert.equal(readRuntimeConfig(env).awsRegion, "us-east-1");
    env.AWS_REGION = "eu-west-1";
    assert.equal(readRuntimeConfig(env).awsRegion, "eu-west-1");
  });
});
